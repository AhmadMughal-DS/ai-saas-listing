"""Startup job outreach — DevOps / Cloud / Data Analyst / Data Engineer services.

Every day: find NEW small startups (team 1–10) in Germany, the rest of Europe, Saudi Arabia,
the UAE (Dubai) and Qatar, find the founder's verified email, and send each one short
English email offering your DevOps / Cloud / Data services.

    python startup_outreach.py run                # find startups + write previews (nothing sent)
    python startup_outreach.py run --live         # find + send today's emails (default 20)
    python startup_outreach.py run --live --limit 10
    python startup_outreach.py monitor            # inbox pass: bounces + replies
    python startup_outreach.py status             # counts, credits left, today's sends
    python startup_outreach.py send --test-to you@example.com   # one sample email to yourself

How a startup is found (free first, credits only for the email):
  1. Hunter Discover (free, no credits): companies by country + headcount 1-10 + a tech
     keyword (saas, fintech, ai, data, cloud ...). A different country/keyword pair every call.
  2. Apollo organization lookup (free plan): real team size + founded year. A company with
     more than MAX_TEAM_SIZE people or founded before MIN_FOUNDED_YEAR is skipped.
  3. ../contacts.py owner finder: Snov → Hunter → Impressum/About-page names → email-finder.
     Only an address a verifier confirmed is ever emailed (no guesses, no bounces).
API keys: every account in "../api keys by email and name tool.txt"; when one account runs
out of credits the next one is used (../keypool.py).

Sender + your profile live in startup-jobs/.env (copy .env.example). Nothing is emailed
without --live, and --live refuses to run until the profile in .env is filled in.
"""
from __future__ import annotations

import argparse
import csv
import imaplib
import json
import random
import re
import smtplib
import ssl
import sys
import time
from datetime import date, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from pathlib import Path

import requests
from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
PARENT = HERE.parent
sys.path.insert(0, str(PARENT))

from config import load_settings          # noqa: E402  (parent outreach settings, for the finder)
from contacts import ContactFinder        # noqa: E402
from keypool import quota_error           # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

STATE_PATH = HERE / "startups-state.json"
CSV_PATH = HERE / "startups.csv"
PREVIEW_DIR = HERE / "previews"

EUROPE = ["NL", "FR", "ES", "IE", "SE", "DK", "FI", "PL", "PT", "AT", "CH", "BE", "EE", "GB", "IT", "CZ", "NO", "LT"]
MAIN = [("DE", ""), ("AE", "Dubai"), ("SA", ""), ("QA", "")]
COUNTRY_NAME = {"DE": "Germany", "AE": "the UAE", "SA": "Saudi Arabia", "QA": "Qatar", "NL": "the Netherlands",
                "FR": "France", "ES": "Spain", "IE": "Ireland", "SE": "Sweden", "DK": "Denmark", "FI": "Finland",
                "PL": "Poland", "PT": "Portugal", "AT": "Austria", "CH": "Switzerland", "BE": "Belgium",
                "EE": "Estonia", "GB": "the UK", "IT": "Italy", "CZ": "Czechia", "NO": "Norway", "LT": "Lithuania"}
# Keywords for companies that run software in production (they need DevOps / cloud / data).
KEYWORDS = ["saas", "fintech", "artificial intelligence", "data", "cloud", "software", "marketplace",
            "e-commerce", "healthtech", "logistics", "edtech", "proptech", "cybersecurity", "machine learning",
            "platform", "mobile app", "analytics"]
BAD_TLD = re.compile(r"\.(gov|edu|mil|int|ac|gob)(\.[a-z]{2})?$|\.gov\.|\.edu\.", re.I)
BAD_NAME = re.compile(r"(?i)\b(university|universit|ministry|government|municipality|embassy|school|"
                      r"college|hospital|bank|foundation|association|church|federation|council)\b")
WEBMAIL = {"gmail.com", "yahoo.com", "yahoomail.com", "outlook.com", "hotmail.com", "icloud.com", "proton.me"}


# ─── settings ────────────────────────────────────────────────────────────────
def load_env() -> dict:
    e = dotenv_values(HERE / ".env") if (HERE / ".env").exists() else {}
    get = lambda k, d="": (e.get(k) or d).strip()
    return {
        "sender_email": get("SENDER_EMAIL"),
        "sender_name": get("SENDER_NAME"),
        "app_password": get("SENDER_APP_PASSWORD"),
        "smtp_host": get("SMTP_HOST", "smtp.gmail.com"),
        "smtp_port": int(get("SMTP_PORT", "465")),
        "imap_host": get("IMAP_HOST", "imap.gmail.com"),
        "imap_port": int(get("IMAP_PORT", "993")),
        "headline": get("HEADLINE", "DevOps, Cloud & Data Engineer"),
        "linkedin": get("LINKEDIN_URL"),
        "portfolio": get("PORTFOLIO_URL"),
        "skills": [s.strip() for s in get("SKILL_LINES",
                   "Set up CI/CD and cloud infrastructure (AWS / Azure / GCP, Docker, Kubernetes, Terraform)|"
                   "Build data pipelines, warehouses and dashboards (SQL, Python, ETL, Power BI)|"
                   "Cut cloud costs and keep production stable (monitoring, alerts, backups)").split("|") if s.strip()],
        "work_modes": get("WORK_MODES", "remote, part-time, contract or full-time"),
        "daily_limit": int(get("DAILY_LIMIT", "20")),
        "min_delay": int(get("MIN_DELAY_SECONDS", "180")),
        "max_delay": int(get("MAX_DELAY_SECONDS", "360")),
        "max_team": int(get("MAX_TEAM_SIZE", "10")),
        "min_founded": int(get("MIN_FOUNDED_YEAR", "2018")),
        "skip_days": {d.strip().lower()[:3] for d in get("SKIP_DAYS", "sat,sun").split(",") if d.strip()},
        "europe": [c.strip().upper() for c in get("EUROPE_COUNTRIES", ",".join(EUROPE)).split(",") if c.strip()],
    }


def profile_problems(cfg: dict) -> list[str]:
    need = {"SENDER_EMAIL": cfg["sender_email"], "SENDER_NAME": cfg["sender_name"],
            "SENDER_APP_PASSWORD": cfg["app_password"], "LINKEDIN_URL": cfg["linkedin"]}
    return [k for k, v in need.items() if not v]


# ─── state ───────────────────────────────────────────────────────────────────
def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"cursor": 0, "companies": {}, "daily": {}, "suppressed": []}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_PATH)
    export_csv(state)


def export_csv(state: dict) -> None:
    cols = ["found_at", "status", "company", "domain", "country", "city", "team_size", "founded", "industry",
            "contact_email", "contact_name", "contact_title", "verification", "sent_at", "note"]
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for dom, c in sorted(state["companies"].items(), key=lambda x: x[1].get("found_at", ""), reverse=True):
            ct = c.get("contact") or {}
            w.writerow([c.get("found_at", ""), c.get("status", ""), c.get("name", ""), dom, c.get("country", ""),
                        c.get("city", ""), c.get("team_size", ""), c.get("founded", ""), c.get("industry", ""),
                        ct.get("email", ""), ct.get("person", ""), ct.get("title", ""), ct.get("verification", ""),
                        c.get("sent_at", ""), c.get("note", "")])


def sent_today(state: dict) -> int:
    return int(state["daily"].get(date.today().isoformat(), 0))


# ─── 1. sourcing: Hunter Discover (free) ─────────────────────────────────────
def next_combo(state: dict, cfg: dict) -> tuple[str, str, str]:
    """Alternates a main market (DE / Dubai / KSA / Qatar) with one other European country;
    the keyword changes every call, so each call returns a fresh top-100."""
    i = state["cursor"]
    state["cursor"] = i + 1
    if i % 2 == 0:
        country, city = MAIN[(i // 2) % len(MAIN)]
    else:
        country, city = cfg["europe"][(i // 2) % len(cfg["europe"])], ""
    return country, city, KEYWORDS[i % len(KEYWORDS)]


def hunter_discover(finder: ContactFinder, country: str, city: str, keyword: str) -> list[dict]:
    loc = {"country": country} | ({"city": city} if city else {})
    body = {"headquarters_location": {"include": [loc]}, "headcount": ["1-10"],
            "keywords": {"include": [keyword], "match": "any"}}
    for k in [k for k in finder.pool.all if k.provider == "hunter" and not finder.pool._is_marked(k)]:
        try:
            r = requests.post("https://api.hunter.io/v2/discover", params={"api_key": k.key}, json=body, timeout=40)
            data = r.json()
        except Exception as exc:
            print(f"    (Hunter Discover error: {exc})")
            continue
        if r.status_code == 400 and city:
            return hunter_discover(finder, country, "", keyword)     # city filter refused: country only
        if quota_error("hunter", r.status_code, data):
            finder.pool.exhaust(k, f"discover HTTP {r.status_code}")
            continue
        return data.get("data") or []
    return []


def prefilter(item: dict, state: dict) -> str:
    """Free checks before any lookup. Returns a reason to skip, or ''."""
    dom = (item.get("domain") or "").lower()
    name = item.get("organization") or ""
    counts = item.get("emails_count") or {}
    if not dom or dom in state["companies"] or dom in WEBMAIL:
        return "seen"
    if BAD_TLD.search(dom) or dom.endswith(".org") or BAD_NAME.search(name):
        return "not a startup (public body / school / non-profit)"
    if (counts.get("total") or 0) > 60:
        return "too many addresses for a 1-10 team"
    if (counts.get("personal") or 0) == 0 and (counts.get("generic") or 0) == 0:
        return "no addresses known"
    return ""


# ─── 2. qualifying: Apollo organization lookup (free plan) ───────────────────
def apollo_org(finder: ContactFinder, domain: str) -> dict | None:
    """Apollo org enrich → {} when Apollo doesn't know it, None when every key is used up."""
    for k in finder.pool.keys("apollo"):
        try:
            r = requests.get("https://api.apollo.io/api/v1/organizations/enrich", params={"domain": domain},
                             headers={"X-Api-Key": k.key, "Cache-Control": "no-cache"}, timeout=30)
            body = r.json()
        except Exception:
            continue
        if quota_error("apollo", r.status_code, body):
            finder.pool.exhaust(k, f"HTTP {r.status_code}")
            continue
        return body.get("organization") or {}
    return None


# Apollo industries of companies that run software (and so need DevOps / cloud / data people).
TECH_INDUSTRY = re.compile(r"(?i)(software|information technology|internet|computer|network|security|"
                           r"telecommunication|e-learning|online|fintech|financial services|artificial|"
                           r"machine learning|data|analytics|saas|platform|apps|games|biotech|health ?tech|"
                           r"logistics and supply chain|marketing & advertising|venture)")


def qualify(org: dict | None, cfg: dict) -> str:
    if not org:
        return ""   # Apollo has no record: trust Hunter's 1-10 headcount + keyword
    industry = (org.get("industry") or "").strip()
    if industry and not TECH_INDUSTRY.search(industry):
        return f"not a tech company ({industry})"
    team = org.get("estimated_num_employees")
    if team and team > cfg["max_team"]:
        return f"team of {team} (> {cfg['max_team']})"
    founded = org.get("founded_year")
    if founded and founded < cfg["min_founded"]:
        return f"founded {founded} (before {cfg['min_founded']})"
    return ""


# ─── 3. contact: owner-first, verified only ──────────────────────────────────
def new_finder() -> ContactFinder:
    f = ContactFinder(load_settings(), verbose=True, store=None)
    f._stored, f._stored_by_name = {}, {}   # the tools-campaign lead sheets are irrelevant here
    return f


def credits_left(finder: ContactFinder) -> bool:
    return finder.pool.total("snov") >= 1 or finder.pool.total("hunter") >= 1


# ─── email ───────────────────────────────────────────────────────────────────
def first_name(c: dict) -> str:
    ct = c.get("contact") or {}
    person = (ct.get("person") or "").strip()
    local = (ct.get("email") or "").split("@")[0].lower()
    first = person.split()[0] if person else ""
    return first if first.isalpha() and first.lower()[:1] == local[:1] else ""


def compose(c: dict, cfg: dict) -> tuple[str, str]:
    company = re.sub(r"[™®©]", "", c.get("name") or c["domain"]).strip()
    hi = f"Hi {first_name(c)}," if first_name(c) else f"Hi {company} team,"
    where = c.get("city") or COUNTRY_NAME.get(c.get("country", ""), "")
    what = (c.get("industry") or "").strip().lower()
    article = "an" if what[:1] in "aeiou" else "a"
    intro = (f"I came across {company}" + (f", {article} {what} team" if what else "")
             + (f" in {where}" if where else "") + ", and wanted to reach out to you directly.")
    skills = "\n".join(f"  • {s}" for s in cfg["skills"])
    links = " · ".join(x for x in (cfg["linkedin"], cfg["portfolio"]) if x)
    subject = f"DevOps, cloud & data help for {company}"
    body = (
        f"{hi}\n\n"
        f"{intro}\n\n"
        f"I'm {cfg['sender_name']}, a {cfg['headline']}. Small teams like yours usually bring me in to:\n"
        f"{skills}\n\n"
        f"I can work {cfg['work_modes']} — whatever fits a team of your size right now.\n\n"
        f"Would a 15-minute call next week make sense? If the timing isn't right, no problem at all.\n\n"
        f"Best regards,\n{cfg['sender_name']}\n{cfg['headline']}\n{links}\n\n"
        f"—\nNot relevant for you? Reply \"no thanks\" and I won't contact you again.\n"
    )
    return subject, body


def build(cfg: dict, to: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["sender_name"], cfg["sender_email"]))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["sender_email"].split("@", 1)[1])
    msg["Reply-To"] = cfg["sender_email"]
    msg["List-Unsubscribe"] = f"<mailto:{cfg['sender_email']}?subject=unsubscribe>"
    msg.set_content(body)
    return msg


def smtp_send(cfg: dict, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if cfg["smtp_port"] == 465:
        server = smtplib.SMTP_SSL(cfg["smtp_host"], 465, context=ctx, timeout=40)
    else:
        server = smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=40)
        server.starttls(context=ctx)
    with server:
        server.login(cfg["sender_email"], cfg["app_password"])
        refused = server.send_message(msg)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)


# ─── daily run ───────────────────────────────────────────────────────────────
def discover(state: dict, cfg: dict, finder: ContactFinder, want: int, max_calls: int = 8) -> int:
    """Add up to `want` new READY startups (verified founder email). Returns how many."""
    added, calls = 0, 0
    while added < want and calls < max_calls:
        if not credits_left(finder):
            print("[!] Snov + Hunter credits are used up on every account. Add more accounts to "
                  "'api keys by email and name tool.txt' to find more startups today.")
            break
        country, city, kw = next_combo(state, cfg)
        calls += 1
        items = hunter_discover(finder, country, city, kw)
        print(f"\n[*] Discover {country}{'/' + city if city else ''} · '{kw}': {len(items)} companies")
        for it in items:
            if added >= want or not credits_left(finder):
                break
            why = prefilter(it, state)
            dom = (it.get("domain") or "").lower()
            if why:
                continue
            rec = {"name": it.get("organization") or dom, "country": country, "city": city,
                   "found_at": now_iso(), "source": f"hunter-discover:{country}:{kw}"}
            state["companies"][dom] = rec
            org = apollo_org(finder, dom)
            if org:
                rec.update({"name": org.get("name") or rec["name"], "team_size": org.get("estimated_num_employees"),
                            "founded": org.get("founded_year"), "industry": org.get("industry") or "",
                            "city": org.get("city") or city, "linkedin": org.get("linkedin_url") or ""})
            reason = qualify(org, cfg)
            if reason:
                rec.update(status="rejected", note=reason)
                print(f"  ✗ {dom}: {reason}")
                save_state(state)
                continue
            print(f"  → {rec['name']} ({dom}) · team {rec.get('team_size') or '1-10'} · founded {rec.get('founded') or '?'}")
            try:
                contact, why = finder.find(dom, f"https://{dom}", None, tool_name=rec["name"])
            except Exception as exc:
                contact, why = None, f"error: {exc}"
            if contact and contact.email.lower() in state["suppressed"]:
                contact, why = None, f"{contact.email} is suppressed"
            if contact:
                rec.update(status="ready", contact=contact.to_dict(), note=why)
                added += 1
                print(f"    ✅ {contact.email} ({contact.person or 'no name'}, {contact.title or '-'}) · {why}")
            else:
                rec.update(status="no_contact", note=why)
                print(f"    🔍 {why}")
            save_state(state)
    return added


def send_ready(state: dict, cfg: dict, live: bool, limit: int) -> int:
    ready = [d for d, c in state["companies"].items() if c.get("status") == "ready"]
    # mix markets: round-robin by country
    by_c: dict[str, list[str]] = {}
    for d in ready:
        by_c.setdefault(state["companies"][d].get("country", ""), []).append(d)
    order = []
    while any(by_c.values()):
        for lst in by_c.values():
            if lst:
                order.append(lst.pop(0))
    PREVIEW_DIR.mkdir(exist_ok=True)
    sent = 0
    for dom in order[:limit]:
        c = state["companies"][dom]
        to = c["contact"]["email"]
        subject, body = compose(c, cfg)
        (PREVIEW_DIR / f"{dom}.txt").write_text(f"To: {to}\nSubject: {subject}\n\n{body}", encoding="utf-8")
        if not live:
            print(f"  [dry-run] → {to} · {subject}")
            continue
        if sent:
            wait = random.randint(cfg["min_delay"], cfg["max_delay"])
            print(f"  ⏱  waiting {wait // 60}m{wait % 60:02d}s ...")
            time.sleep(wait)
        msg = build(cfg, to, subject, body)
        try:
            smtp_send(cfg, msg)
        except Exception as exc:
            text = str(exc)
            if "Recipients" in type(exc).__name__ or " 55" in text:
                state["suppressed"].append(to.lower())
                c.update(status="bounced", note=f"smtp refused: {text[:120]}")
            print(f"  ❌ {to}: {exc}")
            save_state(state)
            continue
        c.update(status="sent", sent_at=now_iso(), message_id=msg["Message-ID"], subject=subject)
        k = date.today().isoformat()
        state["daily"][k] = int(state["daily"].get(k, 0)) + 1
        sent += 1
        save_state(state)
        print(f"  📤 {to} ({c.get('name')}) · today {sent_today(state)}/{cfg['daily_limit']}")
    return sent


def run(live: bool, limit: int | None) -> None:
    cfg = load_env()
    limit = limit or cfg["daily_limit"]
    if live and (missing := profile_problems(cfg)):
        raise SystemExit(f"[!] Fill these in startup-jobs/.env before a live run: {', '.join(missing)}")
    if live and date.today().strftime("%a").lower() in cfg["skip_days"]:
        print(f"[i] {date.today():%A} is in SKIP_DAYS — nothing sent today.")
        return
    state = load_state()
    remaining = max(0, limit - sent_today(state)) if live else limit
    if remaining == 0:
        print(f"[i] Already sent {sent_today(state)} today.")
        return
    finder = new_finder()
    ready = sum(1 for c in state["companies"].values() if c.get("status") == "ready")
    print(f"[*] {'LIVE' if live else 'DRY-RUN'} · want {remaining} today · {ready} already ready")
    if ready < remaining:
        discover(state, cfg, finder, remaining - ready)
    n = send_ready(state, cfg, live, remaining)
    save_state(state)
    ready_now = sum(1 for c in state["companies"].values() if c.get("status") == "ready")
    done = n if live else min(remaining, ready_now)
    print(f"\n[✓] {'Sent' if live else 'Previewed'} {done} · previews in {PREVIEW_DIR.name}/ · list: {CSV_PATH.name}")


# ─── inbox: bounces + replies ────────────────────────────────────────────────
def monitor(days: int = 10) -> None:
    cfg = load_env()
    if profile_problems(cfg):
        raise SystemExit("[!] SENDER_EMAIL / SENDER_APP_PASSWORD missing in startup-jobs/.env")
    state = load_state()
    sent = {(c.get("contact") or {}).get("email", "").lower(): d
            for d, c in state["companies"].items() if c.get("status") in ("sent", "replied")}
    conn = imaplib.IMAP4_SSL(cfg["imap_host"], cfg["imap_port"], timeout=40)
    conn.login(cfg["sender_email"], cfg["app_password"])
    conn.select("INBOX", readonly=True)
    since = (date.today() - timedelta(days=days)).strftime("%d-%b-%Y")
    _, data = conn.search(None, f'(SINCE "{since}")')
    bounces = replies = 0
    for num in (data[0] or b"").split():
        _, msg_data = conn.fetch(num, "(RFC822)")
        msg = message_from_bytes(msg_data[0][1])
        sender = parseaddr(msg.get("From", ""))[1].lower()
        if re.match(r"(mailer-daemon|postmaster)", sender):
            text = msg.as_string().lower()
            for addr, dom in sent.items():
                if addr and addr in text and state["companies"][dom].get("status") != "bounced":
                    state["companies"][dom].update(status="bounced", note="hard bounce")
                    state["suppressed"].append(addr)
                    bounces += 1
        elif sender in sent and state["companies"][sent[sender]].get("status") != "replied":
            state["companies"][sent[sender]].update(status="replied", replied_at=now_iso(),
                                                    note=(msg.get("Subject") or "")[:120])
            replies += 1
            print(f"  💬 reply from {sender} ({state['companies'][sent[sender]].get('name')})")
    conn.logout()
    save_state(state)
    print(f"[✓] Inbox: {bounces} bounce(s), {replies} new repl(ies)")


def status() -> None:
    state = load_state()
    from collections import Counter
    c = Counter(x.get("status", "?") for x in state["companies"].values())
    print(f"Startups tracked: {len(state['companies'])} · sent today: {sent_today(state)}")
    for k, v in c.most_common():
        print(f"  {k:<12} {v}")
    f = new_finder()
    f.verbose = False
    print(f"Credits left · Snov {f.pool.total('snov'):g} · Hunter searches {f.pool.total('hunter'):g} · "
          f"Hunter verifications {f.pool.total('hunter', 'verify'):g} · ZeroBounce {f.pool.total('zerobounce', 'verify'):g}")


def send_test(to: str) -> None:
    cfg = load_env()
    if missing := profile_problems(cfg):
        raise SystemExit(f"[!] Fill these in startup-jobs/.env first: {', '.join(missing)}")
    state = load_state()
    c = next((c for c in state["companies"].values() if c.get("contact")), None) or {
        "name": "Example GmbH", "domain": "example.com", "city": "Berlin", "industry": "software",
        "contact": {"email": "jane@example.com", "person": "Jane Doe"}}
    subject, body = compose(c, cfg)
    smtp_send(cfg, build(cfg, to, "[TEST] " + subject, body))
    print(f"[✓] Test email sent to {to}")


def main() -> None:
    p = argparse.ArgumentParser(description="Startup job outreach (DevOps / Cloud / Data)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--live", action="store_true", help="actually send (default: previews only)")
    r.add_argument("--limit", type=int, default=None)
    sub.add_parser("monitor")
    sub.add_parser("status")
    t = sub.add_parser("send")
    t.add_argument("--test-to", required=True)
    a = p.parse_args()
    if a.cmd == "run":
        run(a.live, a.limit)
    elif a.cmd == "monitor":
        monitor()
    elif a.cmd == "status":
        status()
    elif a.cmd == "send":
        send_test(a.test_to)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[i] Stopped.")
