"""ToolverAI Sponsorship & Partnership Outreach — command-line entry point.

    python outreach.py check                 # verify SMTP, IMAP, Sheet, DNS, assets
    python outreach.py sync                  # load the 120 tools from the Google Sheet
    python outreach.py discover --limit 10   # find + verify contacts
    python outreach.py preview --tool devin  # render emails to previews/ (nothing sent)
    python outreach.py send --test-to me@x   # send ONE sample to yourself
    python outreach.py send --live --limit 5 # real initial emails (3–5 min apart)
    python outreach.py followup --live       # day-3 business-day follow-ups
    python outreach.py monitor               # one inbox pass (bounces / replies / hot leads)
    python outreach.py run --live            # continuous: monitor + send + follow-up
    python outreach.py status                # pipeline summary

Nothing is ever emailed to a prospect without the explicit --live flag.
"""
from __future__ import annotations

import argparse
import random
import socket
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta

import listing_sync
import store as st
from config import PREVIEW_DIR, Settings, load_settings
from contacts import ContactFinder, base_domain, is_platform_domain
from inbox import InboxMonitor
from mailer import Mailer, build_message
from sheet import Sheet, ToolRow
from templates import followup_email, initial_email
from videos import VideoMatcher


# First emails sent before this moment used the old pitch and, for most tools, a listing link
# that returned 404. Those tools get one corrected re-pitch (see App.due_repitches).
REPITCH_BEFORE = "2026-11-10T12:00:00+00:00"

# One email per recipient address per send night. Companies with several listed products
# (partner@godofprompt.ai got two emails 5 minutes apart on 2026-11-10) get the next one
# on a later night. 20 h covers one overnight run without blocking the next night's run.
SAME_ADDRESS_GAP_HOURS = 20

# A tool where no verifiable address was found is looked at again after this many days.
REDISCOVER_AFTER_DAYS = 14

# Contacts saved before 2026-11-29 as mx_only / must_send were never confirmed by a verifier;
# they are checked right before sending (App._verified_before_send). Guesses never pass on a
# catch-all domain, since a catch-all accepts any address and proves nothing.
GUESSED_SOURCES = {"learned_bounce_recovery", "mandatory_role_fallback", "role_fallback", "role_guess"}


# ─── helpers ─────────────────────────────────────────────────────────────────
def business_days_since(iso_ts: str) -> int:
    start = datetime.fromisoformat(iso_ts).astimezone().date()
    today = date.today()
    days, d = 0, start
    while d < today:
        d += timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return days


def tool_from_record(rec: dict) -> ToolRow:
    return ToolRow(
        row_number=rec.get("row_number", 0), name=rec["tool_name"], category=rec.get("category", ""),
        traffic=rec.get("traffic", ""), website=rec.get("website", ""), live_page=rec.get("live_page", ""),
        deal=rec.get("deal", ""), features=rec.get("features", []), caption=rec.get("caption", ""),
        video_url=rec.get("video_url", ""), notes="",
    )


def greeting_for(rec: dict) -> str:
    """The owner's first name, when a finder tied the address to that person."""
    c = rec.get("contact") or {}
    person = (c.get("person") or "").strip()
    if not person or c.get("source") not in ("Snov.io", "Hunter.io", "Hunter email-finder"):
        return ""
    first = person.split()[0]
    local = (c.get("email") or "").split("@")[0].lower()
    return first if first.isalpha() and (first.lower() in local or local[:1] == first[:1].lower()) else ""


class App:
    def __init__(self, settings: Settings, live: bool = False):
        self.s = settings
        self.live = live
        self.store = st.Store()
        self._sheet: Sheet | None = None
        self._mailer: Mailer | None = None
        self._finder: ContactFinder | None = None

    @property
    def sheet(self) -> Sheet:
        if self._sheet is None:
            self._sheet = Sheet(self.s)
        return self._sheet

    @property
    def mailer(self) -> Mailer:
        if self._mailer is None:
            self._mailer = Mailer(self.s)
        return self._mailer

    def notify(self, key: str, text: str) -> None:
        """Mirror the latest status into Google Sheet CRM and append to Activity History."""
        rec = self.store.tools.get(key, {})
        label = st.STATUS_LABEL.get(rec.get("status", ""), rec.get("status", ""))
        note = f"{label} · {datetime.now().strftime('%Y-%m-%d %H:%M')} · {text}"
        rec["sheet_note"] = note
        tool_name = rec.get("tool_name", key)
        email = (rec.get("contact") or {}).get("email", "")

        # 1. Update source sheet notes column if row_number exists
        if rec.get("row_number"):
            try:
                self.sheet.write_note(rec["row_number"], note)
            except Exception:
                pass

        # 2. Append event to Tab 2 of the dedicated tracking sheet
        try:
            self.sheet.record_activity(tool_name, label, email, rec.get("last_subject", ""), text)
        except Exception as exc:
            print(f"      (activity log notice: {exc})")

    # ── sync ─────────────────────────────────────────────────────────────────
    def sync(self) -> list[str]:
        tools = self.sheet.read_tools()
        vm = VideoMatcher(self.s)
        vm.load()
        print(f"[*] Sheet rows: {len(tools)} · YouTube: {vm.status}")
        keys = []
        for t in tools:
            video = vm.match(t.name, t.video_url)
            rec = self.store.upsert_tool(t.key, {
                "tool_name": t.name, "row_number": t.row_number, "category": t.category, "traffic": t.traffic,
                "website": t.website, "domain": t.domain, "live_page": t.live_page, "deal": t.deal,
                "features": t.features, "caption": t.caption, "video_url": video,
            })
            if rec["status"] == st.PENDING:
                if not t.website or not t.domain:
                    self.store.set_status(t.key, st.SKIPPED, "no official website in sheet")
                elif base_domain(t.domain) in self.s.exclude_domains:
                    self.store.set_status(t.key, st.SKIPPED, f"excluded domain {t.domain}")
            keys.append(t.key)
        # Listing sync: stamp every record with whether its page is really live on the website.
        res = listing_sync.apply(self.store.tools)
        if res["ok"]:
            print(f"[✓] Listing sync: {res['live']} live on website · {res['missing']} not live (held back from outreach)")
        else:
            print("[!] Listing sync: could not read the website sitemap — keeping the previous live/not-live flags")
        self.store.save()
        c = Counter(self.store.tools[k]["status"] for k in keys)
        print(f"[✓] Synced {len(keys)} tools · " + ", ".join(f"{st.STATUS_LABEL[s]}: {n}" for s, n in c.items()))
        return keys

    # ── discover ─────────────────────────────────────────────────────────────
    def discover(self, limit: int, only: str = "", retry: bool = True) -> None:
        finder = ContactFinder(self.s, store=self.store)
        statuses = {st.PENDING} | ({st.NEEDS_REVIEW} if retry else set())
        cutoff = (datetime.now().astimezone() - timedelta(days=REDISCOVER_AFTER_DAYS)).isoformat()

        def due(r: dict) -> bool:
            # a tool that found nothing verifiable is retried every REDISCOVER_AFTER_DAYS, not
            # every night: each attempt spends finder credits
            return r["status"] == st.PENDING or only or (r.get("discover_attempted_at") or "") < cutoff

        todo = [k for k, r in self.store.tools.items()
                if r["status"] in statuses and (not only or k == only) and listing_sync.is_live(r) and due(r)]
        todo.sort(key=lambda k: self.store.tools[k]["status"] != st.PENDING)   # never-tried first
        print(f"[*] Discovering contacts for {min(limit, len(todo))} of {len(todo)} tools...")
        for i, key in enumerate(todo[:limit], 1):
            rec = self.store.tools[key]
            print(f"  [{i}] {rec['tool_name']} ({rec['domain']})")
            rec["discover_attempted_at"] = st.now_iso()
            try:
                contact, why = finder.find(rec["domain"], rec["website"], rec.get("contact"), tool_name=rec.get("tool_name", ""))
            except Exception as exc:
                contact, why = None, f"error: {exc}"
            if contact and self.store.is_suppressed(contact.email):
                contact, why = None, f"{contact.email} is suppressed"
            if contact:
                rec["contact"] = contact.to_dict() | {"verified_at": st.now_iso()}
                self.store.set_status(key, st.READY, why)
                print(f"      ✅ {contact.email} · {why} · confidence={contact.confidence}")
            else:
                self.store.set_status(key, st.NEEDS_REVIEW, why)
                print(f"      🔍 {why}")
            self.store.save()

    # ── preview ──────────────────────────────────────────────────────────────
    def preview(self, limit: int, only: str = "") -> None:
        PREVIEW_DIR.mkdir(exist_ok=True)
        keys = [k for k in self.store.tools if not only or k == only][:limit]
        for key in keys:
            rec = self.store.tools[key]
            subject, body = initial_email(tool_from_record(rec), self.s, rec.get("video_url", ""))
            to = (rec.get("contact") or {}).get("email", "<contact not discovered yet>")
            text = f"To: {to}\nSubject: {subject}\n\n{body}"
            (PREVIEW_DIR / f"{key}.txt").write_text(text, encoding="utf-8")
        if keys:
            print((PREVIEW_DIR / f"{keys[0]}.txt").read_text(encoding="utf-8"))
            print(f"[✓] {len(keys)} preview(s) written to {PREVIEW_DIR}")

    # ── sending ──────────────────────────────────────────────────────────────
    def _can_send(self) -> bool:
        return self.store.sent_today() < self.s.daily_limit

    @staticmethod
    def _listing_status(url: str) -> int | None:
        """HTTP status of the tool's listing page; 0 = no URL, None = site unreachable."""
        import urllib.error
        import urllib.request
        if not url.startswith("http"):
            return 0
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ToolverAI-outreach-precheck"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:
            return None

    def _deliver(self, key: str, kind: str, subject: str, body: str, in_reply_to: str = "",
                 refs: list[str] | None = None) -> bool:
        rec = self.store.tools[key]
        to = rec["contact"]["email"]
        if self.store.is_suppressed(to):
            self.store.set_status(key, st.OPTED_OUT, f"{to} suppressed")
            return False
        # A site on a shop/builder/app platform has no mail domain of its own; the contact found
        # for it belongs to the platform (3d-ai-studio → contact@lemonsqueezy.com on 2026-11-10).
        if is_platform_domain(rec.get("website", "")):
            note = f"website {rec.get('website')} is hosted on a shared platform — {to} is not the tool's own address"
            self.store.set_status(key, st.NEEDS_REVIEW, note)
            self.store.log_event(key, "platform_contact", note)
            self.store.save()
            print(f"  ⛔ {kind} → {to} NOT sent: {note}")
            return False
        if self._recently_emailed(to, key):
            print(f"  ⏭ {kind} → {to} deferred: this address already got an email in the last "
                  f"{SAME_ADDRESS_GAP_HOURS} h ({rec['tool_name']} goes on a later night)")
            return False
        # Every email says "here's your live listing: <url>". On 2026-11-10, 102 of the 113 tools already
        # emailed pointed at a 404 because the tool was no longer in the site DB. Never send a dead link.
        live = self._listing_status(rec.get("live_page", ""))
        if live != 200:
            if live is None:
                print(f"  ⚠ {kind} → {to} held: could not reach {rec.get('live_page')} (will retry next run)")
                return False
            # Keep the status: once the listing is back, the next listing sync re-opens this tool by itself.
            rec["listing_live"] = False
            rec["listing_checked_at"] = st.now_iso()
            self.store.log_event(key, "listing_missing", f"HTTP {live}: {rec.get('live_page')}")
            self.store.save()
            print(f"  ⛔ {kind} → {to} NOT sent: listing {rec.get('live_page')} returns HTTP {live}")
            return False
        if not self._verified_before_send(key, kind, to):
            return False
        msg = build_message(self.s, to, subject, body, in_reply_to=in_reply_to, references=refs)
        if not self.live:
            print(f"  [dry-run] {kind} → {to} · {subject}")
            return False
        try:
            self.mailer.send(msg)
        except Exception as exc:
            # Recipient refused at SMTP time = hard failure; suppress immediately
            text = str(exc)
            if "Recipients" in type(exc).__name__ or " 55" in text:
                self.store.suppress(to, f"smtp refused: {text[:120]}")
                self.store.set_status(key, st.BOUNCED, text[:200])
                self.notify(key, f"SMTP refused {to}")
            print(f"  ❌ {kind} → {to} failed: {exc}")
            self.store.save()
            return False
        rec["last_subject"] = subject
        rec["messages"].append({"type": kind, "message_id": msg["Message-ID"], "to": to,
                                "subject": subject, "sent_at": st.now_iso()})
        self.store.count_send()
        self.store.set_status(key, st.SENT if kind == "initial" else st.FOLLOWED_UP, f"{kind} → {to}")
        self.notify(key, f"{kind} email sent to {to}")
        self.store.save()
        print(f"  📤 {kind} → {to} ({rec['tool_name']}) · today {self.store.sent_today()}/{self.s.daily_limit}")
        return True

    def _ensure_contact(self, key: str, kind: str) -> bool:
        """Before the email is written: a contact that was only ever a GUESS (contact@/marketing@
        from the old fallback or bounce recovery) is replaced by a fresh owner-first discovery,
        which returns verified addresses only. Verifying the guess itself would spend a scarce
        verification on an address that usually does not exist; one Snov credit usually finds
        the founder, already verified. Returns False when nothing verifiable was found."""
        rec = self.store.tools[key]
        c = rec.get("contact") or {}
        if c.get("source") not in GUESSED_SOURCES or c.get("verification") == "valid":
            return True
        if not self.live:
            print(f"      [dry-run] {c.get('email')} is an unverified guess — a live run re-discovers the owner first")
            return True
        if self._listing_status(rec.get("live_page", "")) != 200:
            return True     # _deliver reports the dead/unreachable listing; no credits spent
        if self._finder is None:
            self._finder = ContactFinder(self.s, store=self.store, verbose=False)
        old = c.get("email", "")
        rec["discover_attempted_at"] = st.now_iso()
        try:
            contact, why = self._finder.find(rec["domain"], rec["website"], None, tool_name=rec.get("tool_name", ""))
        except Exception as exc:
            contact, why = None, f"error: {exc}"
        if contact and not self.store.is_suppressed(contact.email):
            rec["contact"] = contact.to_dict() | {"verified_at": st.now_iso()}
            self.store.log_event(key, "contact_rediscovered", f"{old} (guess) → {contact.email} · {why}")
            self.store.save()
            print(f"      ✔ replaced guess {old} with {contact.email} ({contact.person or 'no name'}, {why})")
            return True
        rec["contact"] = {}
        self.store.set_status(key, st.NEEDS_REVIEW, f"guess {old} not sent; {why}")
        self.store.save()
        print(f"  ⛔ {kind} for {rec['tool_name']} NOT sent: {old} was a guess and no verified address was found")
        return False

    def _verified_before_send(self, key: str, kind: str, to: str) -> bool:
        """No email goes to an address no verifier has confirmed. Contacts saved as mx_only /
        must_send (the source of nearly every bounce so far) are verified now; an invalid one is
        suppressed and the tool goes back to discovery, an undecidable one waits for credits."""
        rec = self.store.tools[key]
        c = rec.get("contact") or {}
        ver, src = c.get("verification"), c.get("source", "")
        if ver == "valid" or (ver == "catch_all" and src not in GUESSED_SOURCES):
            return True
        if not self.live:
            print(f"      [dry-run] {to} is unconfirmed ({ver or 'no check'}) — a live run verifies it first")
            return True
        if self._finder is None:
            self._finder = ContactFinder(self.s, store=self.store, verbose=False)
        self._finder._probe_budget = 1
        verdict = self._finder.probe(to)
        if verdict == "valid" or (verdict == "catch_all" and src not in GUESSED_SOURCES):
            c["verification"] = verdict
            c["verified_at"] = st.now_iso()
            self.store.save()
            print(f"      ✔ {to} verified before sending ({verdict})")
            return True
        if verdict == "invalid":
            self.store.suppress(to, "verifier: address does not exist")
            rec["contact"] = {}
            self.store.set_status(key, st.NEEDS_REVIEW, f"{to} failed verification — re-discover")
            self.store.save()
            print(f"  ⛔ {kind} → {to} NOT sent: the address does not exist (suppressed, tool re-discovered later)")
            return False
        if verdict == "catch_all":
            rec["contact"] = {}
            self.store.set_status(key, st.NEEDS_REVIEW, f"{to} is a guess on a catch-all domain — re-discover")
            self.store.save()
            print(f"  ⛔ {kind} → {to} NOT sent: guessed address on a catch-all domain, cannot be confirmed")
            return False
        print(f"  ⏸ {kind} → {to} held: could not verify it (no verifier credits left) — retried next run")
        return False

    def _recently_emailed(self, to: str, skip_key: str = "") -> bool:
        """Did any tool's email go to this address within SAME_ADDRESS_GAP_HOURS?"""
        to = (to or "").strip().lower()
        cutoff = datetime.now().astimezone() - timedelta(hours=SAME_ADDRESS_GAP_HOURS)
        for rec in self.store.tools.values():
            for m in rec.get("messages") or []:
                if (m.get("to") or "").strip().lower() != to or not m.get("sent_at"):
                    continue
                try:
                    if datetime.fromisoformat(m["sent_at"]) >= cutoff:
                        return True
                except ValueError:
                    continue
        return False

    def due_followups(self) -> list[str]:
        if not getattr(self.s, "send_followups", False):
            return []  # follow-ups disabled: each tool gets exactly one email
        due = []
        for key, rec in self.store.tools.items():
            if rec["status"] != st.SENT or rec.get("replies") or not listing_sync.is_live(rec):
                continue
            initial = next((m for m in rec["messages"] if m["type"] == "initial"), None)
            if initial and business_days_since(initial["sent_at"]) >= self.s.followup_business_days:
                due.append(key)
        return due

    def send_followup(self, key: str) -> bool:
        if not self._ensure_contact(key, "followup"):
            return False
        rec = self.store.tools[key]
        initial = next(m for m in rec["messages"] if m["type"] == "initial")
        subject, body = followup_email(tool_from_record(rec), self.s, initial["subject"],
                                       greeting_name=greeting_for(rec))
        return self._deliver(key, "followup", subject, body, initial["message_id"], [initial["message_id"]])

    def due_repitches(self) -> list[str]:
        """Tools emailed before 2026-11-10, when the listing link in the email was a 404.
        Each gets the new pitch once, with the working link. Never: anyone who replied,
        bounced or opted out (their status is no longer sent/followed_up)."""
        due = []
        for key, rec in self.store.tools.items():
            if rec["status"] not in (st.SENT, st.FOLLOWED_UP) or rec.get("replies"):
                continue
            if not listing_sync.is_live(rec) or not (rec.get("contact") or {}).get("email"):
                continue
            msgs = rec.get("messages", [])
            if any(m["type"] == "repitch" for m in msgs):
                continue
            # only records whose first email used the old pitch
            if any(m["type"] == "initial" and m["sent_at"] < REPITCH_BEFORE for m in msgs):
                due.append(key)
        return due

    def send_repitch(self, key: str) -> bool:
        if not self._ensure_contact(key, "repitch"):
            return False
        rec = self.store.tools[key]
        # Apologise for the broken link only where the link really was broken.
        subject, body = initial_email(tool_from_record(rec), self.s, rec.get("video_url", ""),
                                      correction=rec.get("first_link_was_dead") is True,
                                      greeting_name=greeting_for(rec))
        return self._deliver(key, "repitch", subject, body)

    def send_initial(self, key: str) -> bool:
        if not self._ensure_contact(key, "initial"):
            return False
        rec = self.store.tools[key]
        subject, body = initial_email(tool_from_record(rec), self.s, rec.get("video_url", ""),
                                      greeting_name=greeting_for(rec))
        return self._deliver(key, "initial", subject, body)

    def _pause(self, monitor: InboxMonitor | None = None) -> None:
        wait = random.randint(self.s.min_delay, self.s.max_delay)
        print(f"  ⏱  waiting {wait // 60}m{wait % 60:02d}s before next email...")
        end = time.time() + wait
        while time.time() < end:
            time.sleep(min(30, max(0, end - time.time())))

    def send_batch(self, limit: int, followups_only: bool = False) -> None:
        if self.live and getattr(self.s, "skip_weekends", True) and date.today().weekday() >= 5:
            print(f"[i] Weekend ({date.today():%A}) — sending paused. No emails sent today.")
            return
        queue = [("followup", k) for k in self.due_followups()]
        if not followups_only:
            queue += [("initial", k) for k, r in self.store.tools.items()
                      if r["status"] == st.READY and listing_sync.is_live(r)]
            # after every never-contacted tool: the one-time corrected re-pitch
            queue += [("repitch", k) for k in self.due_repitches()]
        # One email per address per night: keep the first tool per address, and drop addresses
        # that were already emailed in the last SAME_ADDRESS_GAP_HOURS. The rest stay queued.
        seen: set[str] = set()
        deduped = []
        for kind, k in queue:
            addr = ((self.store.tools[k].get("contact") or {}).get("email") or "").strip().lower()
            if addr and (addr in seen or self._recently_emailed(addr, k)):
                continue
            seen.add(addr)
            deduped.append((kind, k))
        if len(deduped) < len(queue):
            print(f"[i] {len(queue) - len(deduped)} email(s) held for a later night (same address as another tool)")
        queue = deduped[:limit]
        if not queue:
            print("[i] Nothing to send. Run `discover` first, or no follow-ups are due yet.")
            return
        print(f"[*] {'LIVE' if self.live else 'DRY-RUN'} · {len(queue)} email(s) queued · "
              f"sent today {self.store.sent_today()}/{self.s.daily_limit}")
        sent_any = False
        for i, (kind, key) in enumerate(queue):
            if self.live and not self._can_send():
                print(f"[i] Daily limit {self.s.daily_limit} reached — stopping. Resume tomorrow.")
                break
            if self.live and sent_any:
                self._pause()
            try:
                ok = (self.send_followup(key) if kind == "followup"
                      else self.send_repitch(key) if kind == "repitch" else self.send_initial(key))
            except Exception as exc:
                # One email failing (timeout, SMTP/IMAP error, bad data) must never stop the run.
                print(f"  ⚠ {kind} for {key} failed — skipping, run continues: {exc}")
                try:
                    self.store.save()
                except Exception:
                    pass
                ok = False
            sent_any = sent_any or ok
        if self.live and sent_any:
            self.sync_crm()

    def send_test(self, to: str, only: str = "") -> None:
        key = only or next(iter(self.store.tools))
        rec = self.store.tools[key]
        subject, body = initial_email(tool_from_record(rec), self.s, rec.get("video_url", ""))
        msg = build_message(self.s, to, "[TEST] " + subject, body)
        self.mailer.send(msg)
        print(f"[✓] Test email for '{rec['tool_name']}' sent to {to} (not logged as outreach).")

    # ── continuous mode ──────────────────────────────────────────────────────
    def run_forever(self) -> None:
        monitor = InboxMonitor(self.s, self.store, self.mailer, self.notify)
        last_sync = last_poll = 0.0
        next_send_at = 0.0
        print(f"[*] Continuous mode ({'LIVE' if self.live else 'DRY-RUN'}). Ctrl+C to stop.")
        while True:
            now = time.time()
            if now - last_sync > 24 * 3600:
                self.sync()
                last_sync = now
            if now - last_poll > self.s.imap_poll_minutes * 60:
                try:
                    stats = monitor.run_once()
                    if stats["checked"]:
                        print(f"  📥 inbox: {stats}")
                except Exception as exc:
                    print(f"  (inbox check failed: {exc})")
                last_poll = now
            if now >= next_send_at and self._can_send():
                due = self.due_followups()
                ready = [k for k, r in self.store.tools.items() if r["status"] == st.READY]
                if not due and not ready:
                    pending = [k for k, r in self.store.tools.items() if r["status"] == st.PENDING]
                    if pending:
                        self.discover(limit=1, only=pending[0])
                        continue
                sent = False
                if due:
                    sent = self.send_followup(due[0])
                elif ready:
                    sent = self.send_initial(ready[0])
                if sent:
                    next_send_at = time.time() + random.randint(self.s.min_delay, self.s.max_delay)
                elif not self.live:
                    print("[i] Dry-run continuous mode only previews one cycle. Use --live to send.")
                    return
            time.sleep(20)

    # ── status / check ───────────────────────────────────────────────────────
    def status(self) -> None:
        c = Counter(r["status"] for r in self.store.tools.values())
        print(f"Tools tracked: {len(self.store.tools)} · sent today: {self.store.sent_today()}/{self.s.daily_limit}")
        for s_, label in st.STATUS_LABEL.items():
            if c.get(s_):
                print(f"  {label:<26} {c[s_]}")
        print(f"  Suppressed addresses       {len(self.store.data['suppression'])}")
        print(f"  Follow-ups due now         {len(self.due_followups())}")
        hot = [r for r in self.store.tools.values() if r["status"] == st.HOT_LEAD]
        for r in hot:
            print(f"  🔥 {r['tool_name']}: {r.get('last_note', '')}")

    def sync_crm(self) -> None:
        print("[*] Syncing live outreach state to Google Sheets...")
        tab_name = self.sheet.sync_crm_tab(self.store.tools)
        print(f"[✓] Tracking CRM updated: Tab '{tab_name}' ({len(self.store.tools)} tools)")
        # Also mirror per-tool outreach status into the 'Present Data in Website' sheet
        try:
            status_tab = self.sheet.sync_outreach_status_tab(self.store.tools)
            print(f"[✓] 'Present Data in Website' updated: Tab '{status_tab}' ({len(self.store.tools)} tools)")
        except Exception as exc:
            print(f"[!] Outreach Status tab sync warning: {exc}")


def check(s: Settings) -> None:
    ok = True

    def line(good: bool, msg: str) -> None:
        nonlocal ok
        ok = ok and good
        print(f"  {'✅' if good else '❌'} {msg}")

    print("[*] Pre-flight checks")
    m = Mailer(s)
    try:
        m.verify_login()
        line(True, f"SMTP login {s.smtp_host}:{s.smtp_port} as {s.sender_email}")
    except Exception as exc:
        line(False, f"SMTP login failed: {exc}")
    try:
        conn = m.imap()
        sent, drafts = Mailer.special_folder(conn, "sent"), Mailer.special_folder(conn, "drafts")
        conn.logout()
        line(True, f"IMAP login {s.imap_host}:{s.imap_port} · Sent='{sent}' Drafts='{drafts}'")
    except Exception as exc:
        line(False, f"IMAP login failed: {exc}")
    try:
        n = len(Sheet(s).read_tools())
        line(n > 0, f"Google Sheet readable · {n} tools in '{s.sheet_tab}'")
    except Exception as exc:
        line(False, f"Google Sheet: {exc}")
    try:
        import dns.resolver
        domain = s.sender_email.split("@", 1)[1]
        txt = " ".join(r.to_text() for r in dns.resolver.resolve(domain, "TXT"))
        line("v=spf1" in txt, "SPF record present" if "v=spf1" in txt else "SPF record missing")
        try:
            dns.resolver.resolve(f"default._domainkey.{domain}", "TXT")
            line(True, "DKIM (selector 'default') present")
        except Exception:
            print("  ⚠️  DKIM record not found for selector 'default' — enable DKIM in Namecheap Private Email "
                  "for best inbox placement")
        try:
            dmarc = " ".join(r.to_text() for r in dns.resolver.resolve(f"_dmarc.{domain}", "TXT"))
            line(True, f"DMARC present ({dmarc.strip(chr(34))[:40]}...)")
        except Exception:
            print("  ⚠️  No DMARC record")
    except Exception as exc:
        print(f"  ⚠️  DNS check skipped: {exc}")
    try:
        socket.create_connection(("gmail-smtp-in.l.google.com", 25), timeout=6).close()
        print("  ✅ Outbound port 25 open — SMTP mailbox probes available")
    except OSError:
        print("  ⚠️  Outbound port 25 blocked — contact checks fall back to MX-only "
              "(role guesses need ALLOW_UNVERIFIED_FALLBACK=true)")
    print("\n[✓] Ready." if ok else "\n[!] Fix the ❌ items above before sending.")


def main() -> None:
    p = argparse.ArgumentParser(description="ToolverAI sponsorship outreach")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("sync")
    sub.add_parser("crm")
    sub.add_parser("status")
    sub.add_parser("monitor")
    d = sub.add_parser("discover")
    d.add_argument("--limit", type=int, default=10)
    d.add_argument("--tool", default="")
    d.add_argument("--retry", action="store_true", help="also retry tools marked needs_review")
    pv = sub.add_parser("preview")
    pv.add_argument("--limit", type=int, default=120)
    pv.add_argument("--tool", default="")
    for name in ("send", "followup"):
        sp = sub.add_parser(name)
        sp.add_argument("--live", action="store_true", help="actually send (default is dry-run)")
        sp.add_argument("--limit", type=int, default=35)
        if name == "send":
            sp.add_argument("--test-to", default="", help="send ONE sample email to this address only")
            sp.add_argument("--tool", default="")
    r = sub.add_parser("run")
    r.add_argument("--live", action="store_true")
    args = p.parse_args()

    s = load_settings()
    if args.cmd == "check":
        return check(s)

    app = App(s, live=getattr(args, "live", False))
    if args.cmd == "sync":
        app.sync()
    elif args.cmd == "crm":
        if not app.store.tools:
            app.sync()
        app.sync_crm()
    elif args.cmd == "status":
        app.status()
    elif args.cmd == "discover":
        if not app.store.tools:
            app.sync()
        app.discover(args.limit, args.tool, args.retry)
    elif args.cmd == "preview":
        if not app.store.tools:
            app.sync()
        app.preview(args.limit, args.tool)
    elif args.cmd == "monitor":
        with st.RunLock():
            stats = InboxMonitor(s, app.store, app.mailer, app.notify).run_once()
            print(f"[✓] Inbox pass: {stats}")
    elif args.cmd in ("send", "followup"):
        if not app.store.tools:
            app.sync()
        if getattr(args, "test_to", ""):
            return app.send_test(args.test_to, args.tool)
        with st.RunLock():
            app.send_batch(args.limit, followups_only=args.cmd == "followup")
    elif args.cmd == "run":
        with st.RunLock():
            app.run_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[i] Stopped.")
        sys.exit(0)
