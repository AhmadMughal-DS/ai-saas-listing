"""Multi-account API key pool for the email-finder / verifier providers.

Keys come from two places, in this order:
  1. ``api keys by email and name tool.txt`` (gitignored) — one block per account,
     blocks separated by a line of dashes. Each block starts with the account's email,
     then a provider URL line (hunter.io / snov.io / zerobounce.net / apollo.io / ...)
     followed by that provider's key(s). Labels such as ``api_key``, ``api_user_id``,
     ``api_secret``, ``master_key`` are optional. Add a new block to add an account.
  2. The single keys in ``.env`` (HUNTER_API_KEY, SNOV_CLIENT_ID/SECRET,
     EMAIL_VERIFY_API_KEY, APOLLO_API_KEY) — used as one more account.

``KeyPool.keys(provider)`` returns the accounts that still have credits, most credits
first. When a call answers "quota exhausted" the caller does ``pool.exhaust(key)`` and the
next account is used. Credit checks use each provider's free account/balance endpoint, so
looking does not spend credits. Nothing here ever prints a key.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
KEYS_FILE = BASE_DIR / "api keys by email and name tool.txt"
STATE_FILE = BASE_DIR / "key-pool-state.json"

PROVIDER_HOSTS = {
    "hunter": "hunter.io", "snov": "snov.io", "zerobounce": "zerobounce.net", "apollo": "apollo.io",
    "prospeo": "prospeo.io", "tomba": "tomba.io", "anymailfinder": "anymailfinder.com",
}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{12,}$")
# label → slot. Snov uses (client_id, client_secret); everything else a single key.
LABEL_SLOT = {
    "api_user_id": "id", "user_id": "id", "client_id": "id", "api_id": "id",
    "api_secret": "secret", "secret": "secret", "client_secret": "secret",
    "api_key": "key", "master_key": "key", "master": "key", "key": "key",
}
# An exhausted account is skipped this long before its balance is looked at again.
EXHAUSTED_FOR = timedelta(hours=20)


@dataclass
class ApiKey:
    provider: str
    account: str          # the account email the key belongs to ("env" for .env keys)
    key: str = ""
    secret: str = ""      # Snov only: the API secret (key holds the API user id)
    # remaining credits per kind ("search" / "verify"), None when the provider won't say
    left: dict = field(default_factory=dict, repr=False)
    _token: str = field(default="", repr=False)

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.account}:{self.key[-4:]}"

    def masked(self) -> str:
        return f"{self.provider} · {self.account} · …{self.key[-4:]}"


def _provider_of(line: str) -> str | None:
    low = line.lower()
    for name, host in PROVIDER_HOSTS.items():
        if host in low:
            return name
    return None


def parse_keys_file(path: Path = KEYS_FILE) -> list[ApiKey]:
    if not path.exists():
        return []
    out: list[ApiKey] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for block in re.split(r"(?m)^\s*-{3,}\s*$", text):
        account, provider, slot = "", None, None
        current: ApiKey | None = None
        for raw in block.splitlines():
            line = raw.strip()
            if not line:
                continue
            if not account and "@" in line and "://" not in line and " " not in line:
                account = line.lower()
                continue
            p = _provider_of(line)
            if p:
                provider, slot = p, None
                current = ApiKey(p, account or "unknown")
                out.append(current)
                continue
            parts = line.split()
            label = parts[0].lower().rstrip(":=")
            if label in LABEL_SLOT:
                slot = LABEL_SLOT[label]
                if len(parts) > 1 and TOKEN_RE.match(parts[-1]):
                    line = parts[-1]          # "api_key 21fb..." on one line
                else:
                    continue
            if current is None or not TOKEN_RE.match(line):
                continue
            if current.provider == "snov":
                if slot == "secret" or (slot is None and current.key):
                    current.secret = line
                else:
                    current.key = line
            else:
                current.key = line
            slot = None
    return [k for k in out if k.key and (k.provider != "snov" or k.secret)]


def env_keys(env_path: Path = BASE_DIR / ".env") -> list[ApiKey]:
    e = dotenv_values(env_path) if env_path.exists() else {}
    out = []
    if e.get("HUNTER_API_KEY"):
        out.append(ApiKey("hunter", "env", e["HUNTER_API_KEY"]))
    if e.get("SNOV_CLIENT_ID") and e.get("SNOV_CLIENT_SECRET"):
        out.append(ApiKey("snov", "env", e["SNOV_CLIENT_ID"], e["SNOV_CLIENT_SECRET"]))
    if e.get("EMAIL_VERIFY_API_KEY"):
        out.append(ApiKey("zerobounce", "env", e["EMAIL_VERIFY_API_KEY"]))
    if e.get("APOLLO_API_KEY"):
        out.append(ApiKey("apollo", "env", e["APOLLO_API_KEY"]))
    return out


class KeyPool:
    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        seen: set[tuple[str, str]] = set()
        self.all: list[ApiKey] = []
        for k in parse_keys_file() + env_keys():
            if (k.provider, k.key) in seen:
                continue
            seen.add((k.provider, k.key))
            self.all.append(k)
        self._checked: set[str] = set()
        self._state = self._load_state()

    # ── persisted "exhausted until" marks ────────────────────────────────────
    @staticmethod
    def _load_state() -> dict:
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            STATE_FILE.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _is_marked(self, k: ApiKey) -> bool:
        until = self._state.get(k.id)
        if not until:
            return False
        try:
            return datetime.fromisoformat(until) > datetime.now(timezone.utc)
        except ValueError:
            return False

    def exhaust(self, k: ApiKey, why: str = "") -> None:
        """Mark an account as out of credits (skipped for EXHAUSTED_FOR)."""
        k.left = {"search": 0.0, "verify": 0.0}
        self._state[k.id] = (datetime.now(timezone.utc) + EXHAUSTED_FOR).isoformat()
        self._save_state()
        if self.verbose:
            print(f"      (key pool: {k.masked()} out of credits{': ' + why if why else ''} — next account)")

    def spend(self, k: ApiKey, kind: str = "search", n: float = 1.0) -> None:
        if k.left.get(kind) is not None:
            k.left[kind] = max(0.0, k.left[kind] - n)

    # ── credit lookups (free endpoints) ──────────────────────────────────────
    def snov_token(self, k: ApiKey) -> str:
        if k._token:
            return k._token
        r = requests.post("https://api.snov.io/v1/oauth/access_token",
                          data={"grant_type": "client_credentials", "client_id": k.key,
                                "client_secret": k.secret}, timeout=20)
        k._token = (r.json() or {}).get("access_token") or ""
        return k._token

    def credits(self, k: ApiKey, kind: str = "search") -> float | None:
        """Remaining credits for this account, or None when the provider won't say."""
        try:
            if k.provider == "hunter":
                d = requests.get("https://api.hunter.io/v2/account", params={"api_key": k.key},
                                 timeout=20).json().get("data") or {}
                req = d.get("requests") or {}
                bucket = req.get("searches" if kind == "search" else "verifications") or req.get("credits") or {}
                if "remaining" in bucket:
                    return float(bucket.get("remaining") or 0)
                if "available" in bucket:
                    return float(bucket.get("available") or 0) - float(bucket.get("used") or 0)
                return None
            if k.provider == "snov":
                tok = self.snov_token(k)
                if not tok:
                    return 0.0
                d = requests.get("https://api.snov.io/v1/get-balance", params={"access_token": tok},
                                 timeout=20).json()
                bal = (d.get("data") or {}).get("balance")
                return float(bal) if bal is not None else None
            if k.provider == "zerobounce":
                d = requests.get("https://api.zerobounce.net/v2/getcredits", params={"api_key": k.key},
                                 timeout=20).json()
                c = float(d.get("Credits", -1))
                return 0.0 if c < 0 else c
        except Exception:
            return None
        return None

    def keys(self, provider: str, kind: str = "search") -> list[ApiKey]:
        """Accounts for this provider that still have credits, most credits first."""
        live = []
        for k in self.all:
            if k.provider != provider or self._is_marked(k):
                continue
            check_id = f"{k.id}:{kind}"
            if check_id not in self._checked:
                k.left[kind] = self.credits(k, kind)
                self._checked.add(check_id)
                if k.left[kind] is not None and k.left[kind] <= 0:
                    if self.verbose:
                        print(f"      (key pool: {k.masked()} has no {kind} credits left)")
                    continue
            left = k.left.get(kind)
            if left is not None and left < 1:
                continue
            live.append(k)
        live.sort(key=lambda x: -(x.left.get(kind) if x.left.get(kind) is not None else 1))
        return live

    def total(self, provider: str, kind: str = "search") -> float:
        """Known credits left across every account of a provider."""
        return sum(k.left.get(kind) or 0 for k in self.keys(provider, kind))

    def report(self) -> list[str]:
        lines = []
        for k in self.all:
            c = self.credits(k, "search")
            v = self.credits(k, "verify") if k.provider == "hunter" else None
            extra = f" · verifications {v:g}" if v is not None else ""
            shown = "?" if c is None else f"{c:g}"
            lines.append(f"{k.masked():<52} credits {shown}{extra}")
        return lines


def quota_error(provider: str, status: int, body: dict | str) -> bool:
    """Does this response mean "this account is out of credits / not allowed"?"""
    if status in (401, 402, 429):
        return True
    if status == 403 and provider in ("hunter", "apollo"):
        return True
    if status < 400 and isinstance(body, dict) and not (
            body.get("error") or body.get("errors") or body.get("success") is False):
        return False
    text = json.dumps(body).lower() if not isinstance(body, str) else body.lower()
    words = ("quota", "limit reached", "usage limit", "not enough credits", "insufficient credits",
             "no credits", "out of credits", "credits limit", "exceeded", "upgrade")
    return any(w in text for w in words)


if __name__ == "__main__":
    pool = KeyPool()
    print(f"{len(pool.all)} key(s) loaded from {KEYS_FILE.name} + .env")
    for line in pool.report():
        print("  " + line)
