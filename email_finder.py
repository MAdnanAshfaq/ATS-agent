"""
email_finder.py - free work-email guessing, no paid API.

Most companies build addresses from one pattern (first.last@, first@, flast@ ...).
Given a name and the company domain this module:

- lists likely addresses, the company's known pattern first, then the most common ones
- learns a company's pattern from any address the user confirms (Apollo-verified,
  or one that got a reply), and drops patterns that bounced
- checks the domain can receive email (MX record) over DNS-over-HTTPS, cached

It never probes mail servers (SMTP RCPT checks): home ISPs and hosts block port 25,
many companies accept every address anyway, and probing can get an IP blacklisted.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import Optional

PATTERNS = [
    # (id, how common it is, builder)
    ("first.last", "{first}.{last}"),
    ("first", "{first}"),
    ("flast", "{f}{last}"),
    ("firstlast", "{first}{last}"),
    ("first_last", "{first}_{last}"),
    ("firstl", "{first}{l}"),
    ("f.last", "{f}.{last}"),
    ("last.first", "{last}.{first}"),
    ("last", "{last}"),
    ("first-last", "{first}-{last}"),
]
PATTERN_IDS = [p[0] for p in PATTERNS]

FREE_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com",
    "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "yandex.com", "mail.com", "zoho.com",
}

_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")


def name_parts(full_name: str) -> Optional[dict]:
    """first/last tokens for email building; drops titles, suffixes and middle names."""
    cleaned = re.sub(r"\(.*?\)|,.*$", " ", full_name or "")
    tokens = [re.sub(r"[^a-z]", "", _ascii(t).lower()) for t in cleaned.split()]
    tokens = [t for t in tokens if t and t not in {"dr", "mr", "mrs", "ms", "jr", "sr", "ii", "iii", "phd", "mba"}]
    if not tokens:
        return None
    first, last = tokens[0], (tokens[-1] if len(tokens) > 1 else "")
    return {"first": first, "last": last, "f": first[0], "l": last[:1]}


def normalize_domain(value: str) -> str:
    d = (value or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0].split("@")[-1]
    if d.startswith("www."):
        d = d[4:]
    return d if _DOMAIN_RE.match(d) else ""


def build(pattern_id: str, parts: dict, domain: str) -> Optional[str]:
    tpl = dict(PATTERNS).get(pattern_id)
    if not tpl or not parts:
        return None
    if ("{last}" in tpl or "{l}" in tpl) and not parts["last"]:
        return None
    return tpl.format(**parts) + "@" + domain


def detect_pattern(email: str, full_name: str) -> Optional[str]:
    """Which pattern an address follows for this person, if any."""
    parts = name_parts(full_name)
    if not parts or "@" not in (email or ""):
        return None
    local, domain = email.lower().split("@", 1)
    for pid in PATTERN_IDS:
        built = build(pid, parts, domain)
        if built and built.split("@", 1)[0] == local:
            return pid
    return None


def candidates(full_name: str, domain: str, known: Optional[dict] = None, limit: int = 4) -> list[dict]:
    """Likely addresses, best first. `known` is the learned record for this domain."""
    parts = name_parts(full_name)
    domain = normalize_domain(domain)
    if not parts or not domain:
        return []
    known = known or {}
    failed = set(known.get("failed") or [])
    order = []
    if known.get("pattern") and known["pattern"] not in failed:
        order.append(known["pattern"])
    order += [p for p in PATTERN_IDS if p not in order and p not in failed]
    out = []
    for pid in order:
        email = build(pid, parts, domain)
        if not email or any(c["email"] == email for c in out):
            continue
        if pid == known.get("pattern"):
            why = f"{domain} uses this format ({known.get('source', 'learned')})"
        elif not out and not known.get("pattern"):
            why = "Most common format"
        else:
            why = "Common format"
        out.append({"email": email, "pattern": pid, "why": why})
        if len(out) >= limit:
            break
    return out


# ── Domain mail check (MX over DNS-over-HTTPS) ─────────────────────────────────

_MX_CACHE: dict[str, tuple[float, Optional[bool]]] = {}
_MX_LOCK = threading.Lock()
_MX_TTL = 6 * 3600


def domain_accepts_mail(domain: str, timeout: float = 3.0) -> Optional[bool]:
    """True if the domain has MX records, False if it has none, None if unknown."""
    domain = normalize_domain(domain)
    if not domain:
        return False
    now = time.time()
    with _MX_LOCK:
        hit = _MX_CACHE.get(domain)
        if hit and now - hit[0] < _MX_TTL:
            return hit[1]
    result: Optional[bool] = None
    try:
        import httpx
        for url in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
            try:
                r = httpx.get(url, params={"name": domain, "type": "MX"},
                              headers={"accept": "application/dns-json"}, timeout=timeout)
                if r.status_code != 200:
                    continue
                data = r.json()
                if data.get("Status") == 3:  # NXDOMAIN
                    result = False
                else:
                    result = any(a.get("type") == 15 for a in data.get("Answer") or [])
                break
            except Exception:
                continue
    except Exception:
        result = None
    with _MX_LOCK:
        _MX_CACHE[domain] = (now, result)
    return result


# ── Learning per domain ────────────────────────────────────────────────────────

def learn(patterns: dict, email: str, full_name: str, source: str) -> Optional[str]:
    """Record a confirmed address's pattern for its domain. Returns the pattern."""
    if not email or "@" not in email:
        return None
    domain = email.lower().split("@", 1)[1]
    if domain in FREE_MAIL:
        return None
    pid = detect_pattern(email, full_name)
    if not pid:
        return None
    rec = patterns.setdefault(domain, {"pattern": None, "source": "", "failed": [], "confirmed": 0})
    rec["pattern"], rec["source"] = pid, source
    rec["confirmed"] = int(rec.get("confirmed") or 0) + 1
    rec["failed"] = [f for f in rec.get("failed") or [] if f != pid]
    return pid


def mark_failed(patterns: dict, email: str, full_name: str) -> Optional[str]:
    """A guessed address bounced: never suggest that pattern first for this domain again."""
    if not email or "@" not in email:
        return None
    domain = email.lower().split("@", 1)[1]
    pid = detect_pattern(email, full_name)
    if not pid:
        return None
    rec = patterns.setdefault(domain, {"pattern": None, "source": "", "failed": [], "confirmed": 0})
    if rec.get("pattern") == pid and rec.get("confirmed"):
        return pid  # the format is proven; this person probably left the company
    if pid not in rec["failed"]:
        rec["failed"].append(pid)
    if rec.get("pattern") == pid:
        rec["pattern"] = None
    return pid
