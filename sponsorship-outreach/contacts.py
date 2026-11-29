"""Owner-first contact discovery with bounce protection.

Order (per tool), stopping at the first address that is VERIFIED deliverable:
  1. Previously verified (valid) contact in outreach-log.json
  2. Snov.io domain search → the founder / CEO / owner, with Snov's own verified status
     (Hunter.io domain search only when Snov has nothing for the domain)
  3. The owner's name (from Snov/Hunter, the site's About/Team page, JSON-LD "founder",
     or a German Impressum "Geschäftsführer") → Hunter email-finder
  4. Addresses on the tool's own site / stored leads (sheets, Excel, MongoDB), verified by API
  5. Role addresses (partnerships@, hello@, contact@ …) only when an API says they exist

API keys come from keypool.py: every account in "api keys by email and name tool.txt";
when one account runs out of credits the next one is used.

2026-11-29: an address is only returned when a verifier (Snov / Hunter / ZeroBounce)
says it exists. Port 25 is blocked on this machine, so the old "mandatory contact@ /
marketing@ fallback" and the "bounce recovery" switch sent unverified guesses: 109 of
the 146 recovery sends bounced and 295 addresses ended up suppressed. A domain with no
verifiable address now goes to needs_review instead of getting a guessed email.
"""
from __future__ import annotations

import json
import random
import re
import smtplib
import socket
import string
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import dns.exception
import dns.resolver
import requests
from bs4 import BeautifulSoup
from pathlib import Path

from config import Settings
from keypool import KeyPool, quota_error

UA ={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")
STRICT_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,24}$")
SCRAPE_PATHS = ["", "/contact", "/contact-us", "/about", "/about-us", "/about/team", "/team",
                "/press", "/company", "/partners", "/privacy", "/privacy-policy", "/legal/privacy",
                # German/EU legal notice: names the managing director and a real address
                "/impressum", "/imprint", "/legal-notice", "/legal"]
# Who we want: the person who owns the company.
OWNER_TITLE = re.compile(r"(?i)\b(co-?founder|founder|ceo|chief executive|owner|managing director|"
                         r"gesch[aä]ftsf[uü]hrer(in)?|inhaber(in)?|president|cto|chief technology)")
_NAME = r"([A-ZÄÖÜ][a-zäöüß'\-]{1,20}(?:\s+(?:van|von|de|der|da|di|el|al|bin|ibn)?\s*[A-ZÄÖÜ][a-zäöüß'\-]{1,20}){1,2})"
NAME_AFTER_TITLE = re.compile(
    r"(?i:co-?founder|founder|ceo|gesch[aä]ftsf[uü]hrer(?:in)?|managing director|vertreten durch|"
    r"inhaber(?:in)?|owner)(?i:\s*(?:&|and|und|/)\s*(?:ceo|cto|founder|co-?founder))?\s*[:\-–|,]?\s*" + _NAME)
NAME_BEFORE_TITLE = re.compile(_NAME + r"\s*[,\-–|(]\s*(?i:co-?founder|founder|ceo|managing director)")
NOT_A_NAME = re.compile(r"(?i)\b(our|team|about|privacy|policy|terms|contact|company|ltd|gmbh|inc|llc|"
                        r"limited|founder|ceo|the|and|und|data|cookie|email|support|sales|marketing)\b")
# Role guesses, best outreach target first. Probed one by one; first verified wins.
FALLBACK_ROLES = ["partnerships", "partner", "bd", "founders", "hello", "hi",
                  "marketing", "growth", "press", "media", "team", "contact"]

# Lower number = better outreach target
LOCAL_PRIORITY = [
    (re.compile(r"^(partner|partnership|partnerships|sponsor|sponsorship|bizdev|bd|business|biz|deals)"), 0),
    (re.compile(r"^(founder|founders|ceo|cofounder|co-founder)"), 1),
    (re.compile(r"^(marketing|growth|brand|pr|press|media|affiliates?)"), 2),
    (re.compile(r"^(hello|hi|hey|contact|team|info|general|inquir|enquir|sales)"), 3),
    (re.compile(r"^(support|help|care|customer)"), 6),
]
BLOCKED_LOCAL = re.compile(
    r"^(no-?reply|do-?not-?reply|mailer|postmaster|abuse|privacy|legal|security|dmca|gdpr|dpo|"
    r"careers?|jobs|hr|recruit|billing|invoice|accounts?|unsubscribe|example|test|user|name|email|your)", re.I)
BLOCKED_DOMAIN = re.compile(
    r"(sentry|wixpress|example\.|domain\.|email\.com$|\.png$|\.jpe?g$|\.gif$|\.svg$|\.webp$|"
    r"github\.com$|gitlab\.com$|twitter\.com$|x\.com$|facebook\.com$|linkedin\.com$|instagram\.com$|"
    r"youtube\.com$|google\.com$|apple\.com$|microsoft\.com$|medium\.com$|discord\.gg$|discord\.com$|"
    r"substack\.com$|t\.me$|telegram\.org$|tiktok\.com$|reddit\.com$|threads\.net$)",
    re.I
)
MULTI_PART_TLDS = {"co.uk", "com.au", "co.in", "co.jp", "com.br", "co.nz", "com.sg", "co.za", "com.mx", "com.tr"}

# Shops, site builders, app hosts and helpdesks. A tool whose website lives on one of these
# (3daistudio.lemonsqueezy.com, foo.vercel.app, ...) has no mail domain of its own, so every
# "contact@<domain>" guess reaches the platform company instead of the tool's owner.
# On 2026-11-10 3d-ai-studio was emailed at contact@lemonsqueezy.com this way.
PLATFORM_DOMAINS = {
    # shops / payments / creator storefronts
    "lemonsqueezy.com", "gumroad.com", "stripe.com", "paddle.com", "myshopify.com", "shopify.com",
    "payhip.com", "sellfy.com", "ko-fi.com", "buymeacoffee.com", "patreon.com", "etsy.com",
    "appsumo.com", "kajabi.com", "teachable.com", "podia.com", "systeme.io", "thinkific.com",
    # site builders / blogs / link pages
    "wix.com", "wixsite.com", "webflow.io", "framer.website", "framer.ai", "framer.app",
    "notion.site", "notion.so", "carrd.co", "squarespace.com", "wordpress.com", "blogspot.com",
    "ghost.io", "substack.com", "beehiiv.com", "typedream.app", "super.site", "softr.app",
    "glide.page", "bubbleapps.io", "linktr.ee", "bento.me", "medium.com", "mystrikingly.com",
    "weebly.com", "godaddysites.com", "hashnode.dev", "gitbook.io",
    # app hosting / demos
    "vercel.app", "netlify.app", "pages.dev", "herokuapp.com", "github.io", "onrender.com",
    "fly.dev", "replit.app", "repl.co", "streamlit.app", "huggingface.co", "hf.space",
    "gradio.live", "web.app", "firebaseapp.com", "azurewebsites.net", "lovable.app",
    # marketplaces / launch sites (store listings themselves: STORE_HOSTS below)
    "producthunt.com", "zapier.com", "gpts.ai",
    # helpdesks / form tools
    "zendesk.com", "freshdesk.com", "intercom.io", "helpscoutdocs.com", "typeform.com",
    "tally.so", "jotform.com",
}


# Hosts that are a store listing in themselves (the tool's page sits on the store's own host).
STORE_HOSTS = {"apps.apple.com", "play.google.com", "chromewebstore.google.com",
               "microsoftedge.microsoft.com", "addons.mozilla.org", "producthunt.com"}


def is_platform_domain(url_or_host: str) -> bool:
    """True when a website lives ON a shared platform (shop.lemonsqueezy.com, app.vercel.app,
    a store listing) rather than on its own domain. The platform's own site (notion.so,
    huggingface.co, webflow.com) is not "hosted" — those tools really are that company."""
    s = str(url_or_host or "").strip().lower()
    if "://" not in s:
        s = "https://" + s
    host = (urlparse(s).hostname or "").strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False
    if host in STORE_HOSTS:
        return True
    return any(host.endswith("." + d) for d in PLATFORM_DOMAINS)


def base_domain(host: str) -> str:
    host = host.lower().strip(".")
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def safe_domain(url_or_host: str) -> str:
    if not url_or_host:
        return ""
    try:
        url_str = str(url_or_host).strip()
        if "://" not in url_str:
            url_str = "https://" + url_str
        host = (urlparse(url_str).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return base_domain(host) if host else ""
    except Exception:
        m = re.search(r"([a-zA-Z0-9-]+\.[a-zA-Z]{2,})", str(url_or_host))
        return base_domain(m.group(1).lower()) if m else ""


def norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


@dataclass
class Contact:
    email: str
    source: str            # log | stored_lead | scraped | role_fallback | Hunter.io | Apollo | Snov.io
    verification: str      # valid | catch_all | unknown | mx_only
    confidence: str        # high | medium | low
    person: str = ""       # decision-maker name, when a finder provides it
    title: str = ""        # CEO / CTO / Marketing Head, when known
    confidence_score: str = ""  # finder's own numeric score, e.g. "95%"

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class ContactFinder:
    def __init__(self, settings: Settings, verbose: bool = True, store: object = None):
        self.s = settings
        self.verbose = verbose
        self.store = store
        self._mx_cache: dict[str, list[str]] = {}
        self._catch_all: dict[str, str] = {}
        self._port25: bool | None = None
        self._stored: dict[str, list[tuple[str, str]]] | None = None
        self._stored_by_name: dict[str, list[tuple[str, str]]] | None = None
        self.pool = KeyPool(verbose=verbose)
        self._site_people: list[tuple[str, str]] = []   # (full name, title) from the last scrape
        self._probe_budget = 3                           # API verifications allowed per find()

    def log(self, msg: str) -> None:
        if self.verbose:
            print(f"      {msg}")

    # ── stored leads (Multi-sheet: Hunting Sheet, Excel, MongoDB) ─────────────
    def _load_stored(self) -> None:
        if self._stored is not None:
            return
        self._stored = {}
        self._stored_by_name = {}

        # 1. Load from Google Sheet '🎯 Verified Email Leads'
        if getattr(self.s, "hunting_spreadsheet_id", None) and self.s.service_account_file:
            try:
                import gspread
                from google.oauth2.service_account import Credentials
                creds = Credentials.from_service_account_file(
                    self.s.service_account_file,
                    scopes=['https://www.googleapis.com/auth/spreadsheets']
                )
                gc = gspread.authorize(creds)
                ss_hunt = gc.open_by_key(self.s.hunting_spreadsheet_id)
                ws_ver = ss_hunt.worksheet("🎯 Verified Email Leads")
                records = ws_ver.get_all_records()
                for r in records:
                    em = str(r.get("Primary Contact Email") or r.get("Secondary Email") or "").strip()
                    if em and "@" in em:
                        d = safe_domain(r.get("Website"))
                        n = norm_name(r.get("Tool Name"))
                        if d:
                            self._stored.setdefault(d, []).append((em, "Hunting: Verified Leads"))
                        if n:
                            self._stored_by_name.setdefault(n, []).append((em, "Hunting: Verified Leads"))
                self.log(f"Loaded {len(records)} verified leads from Google Hunting Sheet")
            except Exception as exc:
                self.log(f"(hunting sheet leads unavailable: {exc})")

        # 2. Load from Local Excel 'all_ai_tools_leads_combined.xlsx'
        excel_path = Path(getattr(self.s, "excel_leads_path", "D:/company page/client data scrape-toolverai/all_ai_tools_leads_combined.xlsx"))
        if excel_path.exists():
            try:
                import openpyxl
                wb = openpyxl.load_workbook(str(excel_path), read_only=True)
                for sheet_name in ['Leads With Email', 'All Combined Leads']:
                    if sheet_name in wb.sheetnames:
                        ws_ex = wb[sheet_name]
                        for row in ws_ex.iter_rows(min_row=2, values_only=True):
                            t_name = norm_name(row[0]) if len(row) > 0 and row[0] else ""
                            t_dom = safe_domain(row[3]) if len(row) > 3 and row[3] else ""
                            em = str(row[5] or row[4] or "").strip() if len(row) > 5 else ""
                            if em and "@" in em:
                                if t_dom:
                                    self._stored.setdefault(t_dom, []).append((em, f"Excel: {sheet_name}"))
                                if t_name:
                                    self._stored_by_name.setdefault(t_name, []).append((em, f"Excel: {sheet_name}"))
                self.log("Loaded verified leads from local Excel spreadsheet")
            except Exception as exc:
                self.log(f"(excel leads unavailable: {exc})")

        # 3. Load from MongoDB 'sponsorship_leads'
        if self.s.mongodb_uri:
            try:
                from pymongo import MongoClient
                client = MongoClient(self.s.mongodb_uri, serverSelectionTimeoutMS=8000)
                col = client[self.s.mongodb_db]["sponsorship_leads"]
                for doc in col.find({"emails.0": {"$exists": True}}, {"url": 1, "name": 1, "emails": 1, "_id": 0}):
                    d = safe_domain(doc.get("url"))
                    n = norm_name(doc.get("name"))
                    for em in doc.get("emails", []):
                        if em and "@" in em:
                            if d:
                                self._stored.setdefault(d, []).append((em, "MongoDB: sponsorship_leads"))
                            if n:
                                self._stored_by_name.setdefault(n, []).append((em, "MongoDB: sponsorship_leads"))
                client.close()
                self.log("Loaded leads from MongoDB sponsorship_leads")
            except Exception as exc:
                self.log(f"(mongo leads unavailable: {exc})")

    # ── DNS / SMTP verification ──────────────────────────────────────────────
    def mx_hosts(self, domain: str) -> list[str]:
        if domain in self._mx_cache:
            return self._mx_cache[domain]
        hosts: list[str] = []
        try:
            answers = dns.resolver.resolve(domain, "MX", lifetime=8)
            hosts = [str(r.exchange).rstrip(".") for r in sorted(answers, key=lambda r: r.preference)]
            hosts = [h for h in hosts if h]  # null MX "." → no mail
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers, dns.exception.Timeout):
            hosts = []
        self._mx_cache[domain] = hosts
        return hosts

    def _rcpt(self, mx: str, addresses: list[str]) -> list[int | None]:
        codes: list[int | None] = []
        with smtplib.SMTP(mx, 25, timeout=12) as smtp:
            smtp.ehlo("toolverai.com")
            if smtp.has_extn("starttls"):
                try:
                    smtp.starttls()
                    smtp.ehlo("toolverai.com")
                except Exception:
                    pass
            smtp.mail(self.s.sender_email)
            for addr in addresses:
                try:
                    code, _ = smtp.rcpt(addr)
                except smtplib.SMTPServerDisconnected:
                    code = None
                codes.append(code)
        return codes

    # ── provider calls through the multi-account key pool ────────────────────
    def _call(self, provider: str, kind: str, fn, cost: float = 1.0):
        """Run fn(key) -> (http_status, json) on each account that still has credits, until one
        answers. An account that answers "out of credits" is marked and the next one is tried.
        Returns the JSON body, or None when every account is used up."""
        for k in self.pool.keys(provider, kind):
            try:
                code, body = fn(k)
            except Exception as exc:
                self.log(f"({provider} error: {exc})")
                continue
            if quota_error(provider, code, body):
                self.pool.exhaust(k, f"HTTP {code}")
                continue
            self.pool.spend(k, kind, cost)
            return body
        self.log(f"({provider}: no account with {kind} credits left)")
        return None

    def _hunter_verify(self, email: str) -> str | None:
        """Hunter email-verifier: 0.5 credit = 1 of the 100 verifications per account/month."""
        def call(k):
            r = requests.get("https://api.hunter.io/v2/email-verifier",
                             params={"email": email, "api_key": k.key}, timeout=30)
            return r.status_code, r.json()
        body = self._call("hunter", "verify", call)
        if body is None:
            return None
        status = str((body.get("data") or {}).get("status") or "").lower()
        if status in ("valid", "webmail"):
            return "valid"
        if status in ("invalid", "disposable"):
            return "invalid"
        if status == "accept_all":
            return "catch_all"
        return "unknown"

    def _zerobounce_verify(self, email: str) -> str | None:
        def call(k):
            r = requests.get("https://api.zerobounce.net/v2/validate",
                             params={"api_key": k.key, "email": email}, timeout=20)
            return r.status_code, r.json()
        data = self._call("zerobounce", "verify", call)
        if data is None:
            return None
        status = str(data.get("status") or "").lower()
        sub = str(data.get("sub_status") or "").lower()
        if status == "valid":
            return "valid"
        if status in ("catch-all", "catch_all"):
            return "catch_all"
        if status == "invalid":
            return "invalid"
        if status == "do_not_mail":
            # Role inboxes (partnerships@, marketing@, hello@) are flagged do_not_mail/role_based
            # but they are exactly our outreach targets and do deliver — accept them.
            # Spamtraps / abuse / disposable / toxic addresses genuinely must be avoided.
            return "valid" if sub == "role_based" else "invalid"
        return "unknown"

    def _external_verify(self, email: str) -> str | None:
        """Verify an address over HTTPS, most-available credits first: Hunter (100/mo per
        account) then ZeroBounce. Returns valid|invalid|catch_all, or None when no verifier
        could decide (no credits left / unknown). Works with outbound port 25 blocked."""
        for verifier in (self._hunter_verify, self._zerobounce_verify):
            v = verifier(email)
            if v in ("valid", "invalid", "catch_all"):
                return v
        return None

    def probe(self, email: str) -> str:
        """Return valid | invalid | catch_all | unknown (never sends a message)."""
        domain = email.split("@", 1)[1]
        if not self.mx_hosts(domain):
            return "invalid"                     # no mail server: free check, no credit spent
        if self._probe_budget <= 0:
            return "unknown"
        self._probe_budget -= 1
        verdict = self._external_verify(email)
        if verdict is not None:
            return verdict
        domain = email.split("@", 1)[1]
        mxs = self.mx_hosts(domain)
        if not mxs:
            return "invalid"
        if not self.s.smtp_probe or self._port25 is False:
            return "unknown"
        rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) + "@" + domain
        for mx in mxs[:2]:
            try:
                code, rand_code = self._rcpt(mx, [email, rand])
                self._port25 = True
            except (OSError, smtplib.SMTPException, socket.timeout) as exc:
                if self._port25 is None and isinstance(exc, (TimeoutError, socket.timeout, ConnectionRefusedError)):
                    self._port25 = False
                    self.log("(outbound port 25 blocked — SMTP probes disabled for this run)")
                    return "unknown"
                continue
            if code is None:
                return "unknown"
            if 500 <= code < 600:
                return "invalid"
            if 200 <= code < 300:
                if rand_code is not None and 200 <= rand_code < 300:
                    self._catch_all[domain] = "yes"
                    return "catch_all"
                return "valid"
            return "unknown"  # 4xx greylisting etc.
        return "unknown"

    # ── scraping ─────────────────────────────────────────────────────────────
    @staticmethod
    def _decode_cfemail(hexstr: str) -> str:
        try:
            key = int(hexstr[:2], 16)
            return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
        except ValueError:
            return ""

    def scrape(self, website: str) -> tuple[list[str], set[str]]:
        """Return (emails found, domains the site resolves to)."""
        found: list[str] = []
        domains: set[str] = set()
        self._site_people = []
        if "://" not in website:
            website = "https://" + website
        origin_dom = safe_domain(website)
        origin = None
        session = requests.Session()
        session.headers.update(UA)
        for path in SCRAPE_PATHS:
            url = urljoin(origin or website, path) if path else website
            try:
                r = session.get(url, timeout=10, allow_redirects=True)
            except requests.RequestException:
                if not path:
                    break  # homepage unreachable
                continue
            final_host = urlparse(r.url).hostname or ""
            if final_host:
                final_dom = base_domain(final_host)
                if origin_dom and final_dom != origin_dom and not final_dom.endswith("." + origin_dom):
                    continue
                domains.add(final_dom)
                if origin is None:
                    origin = f"{urlparse(r.url).scheme}://{final_host}"
            if r.status_code >= 400 or "html" not in r.headers.get("content-type", ""):
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.select("a[href^='mailto:']"):
                found.append(a["href"][7:].split("?")[0])
            for el in soup.select("[data-cfemail]"):
                found.append(self._decode_cfemail(el["data-cfemail"]))
            text = soup.get_text(" ")
            found.extend(EMAIL_RE.findall(text))
            self._collect_people(soup, text)
        return found, domains

    def _collect_people(self, soup: BeautifulSoup, text: str) -> None:
        """Owner names from JSON-LD ("founder"), "Founder: Jane Doe" / "Jane Doe, CEO" text and
        a German Impressum ("Geschäftsführer: Max Muster", "Vertreten durch: …")."""
        people = self._site_people
        for tag in soup.select("script[type='application/ld+json']"):
            try:
                data = json.loads(tag.string or "")
            except (ValueError, TypeError):
                continue
            stack = [data]
            while stack:
                node = stack.pop()
                if isinstance(node, list):
                    stack.extend(node)
                elif isinstance(node, dict):
                    for f in (node.get("founder"), node.get("founders")):
                        for p in (f if isinstance(f, list) else [f]):
                            name = p.get("name") if isinstance(p, dict) else p
                            if isinstance(name, str):
                                people.append((name.strip(), "Founder"))
                    stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        flat = re.sub(r"\s+", " ", text)
        for rx in (NAME_AFTER_TITLE, NAME_BEFORE_TITLE):
            for m in rx.finditer(flat):
                people.append((m.group(1).strip(), "Founder"))
        # keep real-looking names only, once each
        seen, clean = set(), []
        for name, title in people:
            parts = name.split()
            if not 2 <= len(parts) <= 3 or NOT_A_NAME.search(name) or name.lower() in seen:
                continue
            seen.add(name.lower())
            clean.append((name, title))
        self._site_people = clean[:5]

    # ── candidate ranking ────────────────────────────────────────────────────
    @staticmethod
    def clean(email: str) -> str:
        email = email.strip().strip(".,;:()<>[]\"'").lower()
        email = re.sub(r"^(u003e|u003c|%20|mailto:)+", "", email)
        return email

    def _acceptable(self, email: str, domains: set[str]) -> bool:
        if not STRICT_RE.match(email):
            return False
        local, dom = email.split("@", 1)
        if BLOCKED_LOCAL.match(local) or BLOCKED_DOMAIN.search(dom):
            return False
        return base_domain(dom) in domains

    @staticmethod
    def _rank(email: str) -> int:
        local = email.split("@", 1)[0]
        for pattern, score in LOCAL_PRIORITY:
            if pattern.match(local):
                return score
        # Looks like a person (first.last / first) — good for founders
        return 4 if re.match(r"^[a-z]+(\.[a-z]+)?$", local) else 5

    # ── external email-finder providers (key pool; each no-ops without keys) ───
    @staticmethod
    def _is_owner(item: dict) -> bool:
        return bool(OWNER_TITLE.search(item.get("title") or ""))

    @classmethod
    def _title_rank(cls, item: dict) -> int:
        """0 owner · 1 senior marketing/partnerships/growth · 2 other senior · 3 anyone else."""
        t = (item.get("title") or "").lower()
        if cls._is_owner(item):
            return 0
        senior = re.search(r"\b(chief|head|vp|vice president|director|lead|manager)\b", t)
        if senior and re.search(r"(marketing|growth|partner|business development|bd|brand|sales|cmo|coo)", t):
            return 1
        return 2 if senior or re.search(r"\b(cmo|coo|cpo)\b", t) else 3

    def _snov_find(self, domain: str, tool_name: str = "") -> list[dict]:
        """Snov v2 domain search: 1 credit per domain, up to 10 people with position and
        Snov's own verification status ("verified" = deliverable)."""
        def call(k):
            tok = self.pool.snov_token(k)
            if not tok:
                return 401, {"error": "no token"}
            r = requests.get("https://api.snov.io/v2/domain-emails-with-info",
                             params={"domain": domain, "type": "all", "limit": 10, "access_token": tok},
                             timeout=30)
            return r.status_code, r.json()
        body = self._call("snov", "search", call)
        out: list[dict] = []
        for em in (body or {}).get("emails") or []:
            email = str(em.get("email") or "").strip()
            if not email:
                continue
            person = " ".join(x for x in (em.get("firstName"), em.get("lastName")) if x).strip()
            out.append({"email": email, "source": "Snov.io", "person": person,
                        "first": em.get("firstName") or "", "last": em.get("lastName") or "",
                        "title": em.get("position") or "", "score": "",
                        "verified": "valid" if str(em.get("status") or "").lower() == "verified" else ""})
        if body is not None:
            self.log(f"Snov.io → {len(out)} candidate(s) for {domain} "
                     f"({sum(self._is_owner(i) for i in out)} owner/founder)")
        return out

    def _hunter_find(self, domain: str, tool_name: str = "") -> list[dict]:
        """Hunter domain search: 1 credit, up to 10 addresses with position + verification."""
        def call(k):
            r = requests.get("https://api.hunter.io/v2/domain-search",
                             params={"domain": domain, "api_key": k.key, "limit": 10}, timeout=30)
            return r.status_code, r.json()
        body = self._call("hunter", "search", call)
        out: list[dict] = []
        for em in ((body or {}).get("data") or {}).get("emails", []):
            email = str(em.get("value") or "").strip()
            if not email:
                continue
            person = " ".join(x for x in (em.get("first_name"), em.get("last_name")) if x).strip()
            score = em.get("confidence")
            vstat = str((em.get("verification") or {}).get("status") or "").lower()
            out.append({"email": email, "source": "Hunter.io", "person": person,
                        "first": em.get("first_name") or "", "last": em.get("last_name") or "",
                        "title": em.get("position") or "", "score": f"{score}%" if score is not None else "",
                        "verified": "valid" if vstat == "valid" else ""})
        if body is not None:
            self.log(f"Hunter.io → {len(out)} candidate(s) for {domain}")
        return out

    def _hunter_email_finder(self, domain: str, first: str, last: str) -> dict | None:
        """Owner's name + domain → their address (Hunter email-finder, 1 credit)."""
        def call(k):
            r = requests.get("https://api.hunter.io/v2/email-finder",
                             params={"domain": domain, "first_name": first, "last_name": last,
                                     "api_key": k.key}, timeout=30)
            return r.status_code, r.json()
        body = self._call("hunter", "search", call)
        d = (body or {}).get("data") or {}
        if not d.get("email"):
            return None
        vstat = str((d.get("verification") or {}).get("status") or "").lower()
        self.log(f"Hunter email-finder → {d['email']} (score {d.get('score')}, {vstat or 'unverified'})")
        return {"email": d["email"], "source": "Hunter email-finder", "person": f"{first} {last}".strip(),
                "first": first, "last": last, "title": d.get("position") or "Founder",
                "score": f"{d.get('score')}%" if d.get("score") is not None else "",
                "verified": "valid" if vstat == "valid" else ""}

    def _run_finders(self, domain: str, tool_name: str = "") -> list[dict]:
        """Snov first (4+ accounts), Hunter domain search only when Snov had nothing."""
        if not domain:
            return []
        items = self._snov_find(domain, tool_name)
        return items or self._hunter_find(domain, tool_name)

    # ── candidate ranking + verification ─────────────────────────────────────
    GUESS_SOURCES = ("role_fallback", "role_guess")

    def _try_candidates(self, items: list[dict], domains: set[str], max_try: int = 6) -> tuple[Contact | None, str]:
        """Clean, filter, rank and verify a pool of candidate dicts. An address is accepted only
        when a provider or verifier says it exists (catch-all accepted for real, non-guessed
        addresses). Returns the first deliverable Contact or (None, reason)."""
        cands: list[tuple[int, dict, str]] = []
        seen: set[str] = set()
        for it in items:
            e = self.clean(it.get("email", ""))
            if not e or e in seen or not self._acceptable(e, domains):
                continue
            if self.store is not None and self.store.is_suppressed(e):
                continue
            seen.add(e)
            cands.append((self._rank(e), it, e))
        cands.sort(key=lambda c: (
            self._title_rank(c[1]),                     # owner, then marketing/partnership head, ...
            0 if c[1].get("verified") == "valid" else 1,  # already verified by the finder: free
            c[0],
            c[1]["source"] == "scraped",
        ))
        if not cands:
            return None, ""
        self.log(f"candidates: {[c[2] for c in cands][:6]}")
        why = ""
        for _, it, email in cands[:max_try]:
            result = it.get("verified") or self.probe(email)
            self.log(f"{email} → {result}{' (finder-verified)' if it.get('verified') else ''}")
            if result == "valid":
                pass
            elif result == "catch_all" and it["source"] not in self.GUESS_SOURCES:
                pass        # the domain accepts everything; a real (not guessed) address is fine
            else:
                why = why or (f"{email}: no verifier credits left" if result == "unknown" else "")
                continue
            owner = self._is_owner(it)
            contact = Contact(email, it["source"], result, "high" if result == "valid" else "medium",
                              it.get("person", ""), it.get("title", ""), str(it.get("score", "")))
            return contact, f"{it['source']} ({result}{', owner' if owner else ''})"
        return None, why

    def _name_parts(self, full: str) -> tuple[str, str]:
        parts = [p for p in full.replace(",", " ").split() if p]
        return (parts[0], parts[-1]) if len(parts) >= 2 else ("", "")

    # ── main entry ───────────────────────────────────────────────────────────
    def find(self, tool_domain: str, website: str, previous: dict | None, tool_name: str = "") -> tuple[Contact | None, str]:
        self._probe_budget = 3
        fields = set(Contact.__dataclass_fields__)
        if (previous and previous.get("email") and previous.get("verification") == "valid"
                and not (self.store is not None and self.store.is_suppressed(previous["email"]))):
            return Contact(**{k: v for k, v in previous.items() if k in fields}), "reused verified contact from log"

        # A site hosted on a shop/builder/app platform has no mail domain of its own: every
        # finder or role guess would land at the platform company. Leave it for a human.
        for src in (website, tool_domain):
            if src and is_platform_domain(src):
                host = urlparse(src if "://" in src else "https://" + src).hostname or src
                return None, (f"website is hosted on a shared platform ({host}) — no own mail domain; "
                              "add the real contact by hand")

        self._load_stored()
        clean_dom = safe_domain(tool_domain or website)
        n_key = norm_name(tool_name)
        domains = {clean_dom} if clean_dom else set()
        mail_domain = clean_dom
        if not mail_domain or not self.mx_hosts(mail_domain):
            return None, f"{mail_domain or website}: domain has no mail server"

        # Free: stored leads + the site itself (also yields owner names from About/Impressum)
        stored_raw: list[tuple[str, str]] = []
        if clean_dom and self._stored and clean_dom in self._stored:
            stored_raw.extend(self._stored[clean_dom])
        if n_key and self._stored_by_name and n_key in self._stored_by_name:
            stored_raw.extend(self._stored_by_name[n_key])
        scraped_raw, site_domains = self.scrape(website)
        domains |= site_domains
        free_items = (
            [{"email": e, "source": s, "person": "", "title": "", "score": ""} for e, s in stored_raw]
            + [{"email": e, "source": "scraped", "person": "", "title": "", "score": ""} for e in scraped_raw]
        )
        notes: list[str] = []

        # 1. The owner, from Snov (Hunter if Snov has nothing): finder-verified, no extra credit
        finder_items = self._run_finders(mail_domain, tool_name)
        owners = [i for i in finder_items if self._is_owner(i)]
        contact, why = self._try_candidates(owners, domains, max_try=3)
        if contact:
            return contact, why
        notes.append(why)

        # 2. Owner's name known (finder without a usable address, or the site) → email-finder
        names: list[tuple[str, str]] = [(i.get("first", ""), i.get("last", "")) for i in owners]
        names += [self._name_parts(n) for n, _ in self._site_people]
        tried: set[str] = set()
        for first, last in names:
            if not (first and last) or f"{first} {last}".lower() in tried:
                continue
            tried.add(f"{first} {last}".lower())
            hit = self._hunter_email_finder(mail_domain, first, last)
            if hit:
                contact, why = self._try_candidates([hit], domains, max_try=1)
                if contact:
                    return contact, why
                notes.append(why)
            break  # one email-finder credit per tool

        # 3. Everything else that is real: other finder results + addresses on the site/leads.
        #    A name-like address (jane@ / jane.doe@) ranks above generic inboxes.
        contact, why = self._try_candidates(
            [i for i in finder_items if not self._is_owner(i)] + free_items, domains, max_try=4)
        if contact:
            return contact, why
        notes.append(why)

        # 4. Role inboxes, only when an API says they exist (never sent on a guess)
        role_items = []
        for role in ("partnerships", "partner", "founders", "hello", "contact", "marketing"):
            if self.store is not None and self.store.is_role_bounced(mail_domain, role):
                continue
            role_items.append({"email": f"{role}@{mail_domain}", "source": "role_guess",
                               "person": "", "title": "", "score": ""})
        contact, why = self._try_candidates(role_items, domains | {mail_domain}, max_try=2)
        if contact:
            return contact, why
        notes.append(why)

        reason = "; ".join(n for n in notes if n) or "no address could be verified"
        return None, f"no verified address for {mail_domain} ({reason}) — left for review, nothing guessed"
