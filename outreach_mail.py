"""
outreach_mail.py - send outreach from the user's own mailbox and pick up replies.

- SMTP (app password) sends plain-text email from the user's own address; follow-ups
  carry In-Reply-To/References so they land in the same thread.
- IMAP (port 993) finds replies from contacts and bounce notices, so sequences stop
  on their own.
- The app password is encrypted at rest (Fernet, key derived from the app secret).

Hosting note: Render's free web services block outbound SMTP ports (25/465/587).
`test_smtp` reports that as "blocked" so the UI falls back to "Open in Gmail".
IMAP (993) is not affected, so reply checking still works there.
"""

from __future__ import annotations

import base64
import email
import email.utils
import hashlib
import imaplib
import re
import smtplib
import socket
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional

PRESETS = {
    "gmail.com": ("smtp.gmail.com", 465, "imap.gmail.com", 993),
    "googlemail.com": ("smtp.gmail.com", 465, "imap.gmail.com", 993),
    "outlook.com": ("smtp-mail.outlook.com", 587, "outlook.office365.com", 993),
    "hotmail.com": ("smtp-mail.outlook.com", 587, "outlook.office365.com", 993),
    "live.com": ("smtp-mail.outlook.com", 587, "outlook.office365.com", 993),
    "yahoo.com": ("smtp.mail.yahoo.com", 465, "imap.mail.yahoo.com", 993),
    "icloud.com": ("smtp.mail.me.com", 587, "imap.mail.me.com", 993),
    "zoho.com": ("smtp.zoho.com", 465, "imap.zoho.com", 993),
}

DEFAULT_DAILY_CAP = 25
MAX_DAILY_CAP = 40


# ── Secrets ────────────────────────────────────────────────────────────────────

def _fernet(secret: str):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(f"{secret}::outreach-mail".encode()).digest())
    return Fernet(key)


def encrypt(secret: str, value: str) -> str:
    return _fernet(secret).encrypt(value.encode()).decode() if value else ""


def decrypt(secret: str, token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet(secret).decrypt(token.encode()).decode()
    except Exception:
        return ""  # secret changed: the user re-enters the password


# ── Config ─────────────────────────────────────────────────────────────────────

def preset_for(address: str) -> Optional[tuple]:
    domain = (address or "").split("@")[-1].lower()
    return PRESETS.get(domain)


def normalize_config(data: dict, existing: dict | None = None) -> dict:
    """Validated settings to store (password handled separately)."""
    existing = existing or {}
    address = str(data.get("email", existing.get("email", "")) or "").strip().lower()
    if address and not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", address):
        raise ValueError("That email address doesn't look right.")
    preset = preset_for(address) or (None, None, None, None)

    def pick(key, default):
        v = data.get(key)
        if v in (None, ""):
            v = existing.get(key) or default
        return v

    smtp_host = str(pick("smtp_host", preset[0] or "")).strip()
    imap_host = str(pick("imap_host", preset[2] or "")).strip()
    try:
        smtp_port = int(pick("smtp_port", preset[1] or 465))
        imap_port = int(pick("imap_port", preset[3] or 993))
        cap = int(pick("daily_cap", DEFAULT_DAILY_CAP))
    except (TypeError, ValueError):
        raise ValueError("Ports and the daily limit must be numbers.")
    if address and (not smtp_host or not imap_host):
        raise ValueError("Enter the SMTP and IMAP server for this email provider.")
    return {
        "email": address,
        "from_name": str(pick("from_name", "")).strip()[:80],
        "smtp_host": smtp_host, "smtp_port": smtp_port,
        "imap_host": imap_host, "imap_port": imap_port,
        "daily_cap": max(1, min(cap, MAX_DAILY_CAP)),
    }


# ── SMTP ───────────────────────────────────────────────────────────────────────

class MailError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # blocked | auth | error


def _smtp_connect(cfg: dict, password: str, timeout: float):
    host, port = cfg["smtp_host"], int(cfg["smtp_port"])
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
            server.starttls(context=ctx)
        server.login(cfg["email"], password)
        return server
    except smtplib.SMTPAuthenticationError:
        raise MailError("auth", "The email provider rejected the login. Use an app password, not your normal password.")
    except (socket.timeout, TimeoutError, ConnectionRefusedError, OSError) as e:
        if isinstance(e, smtplib.SMTPException):
            raise MailError("error", f"Mail server error: {e}")
        raise MailError("blocked", "This server can't reach the mail server (free Render instances block "
                                   "outgoing SMTP). Use 'Open in Gmail' instead, or run the app locally.")
    except smtplib.SMTPException as e:
        raise MailError("error", f"Mail server error: {e}")


def test_smtp(cfg: dict, password: str, timeout: float = 8.0) -> dict:
    try:
        server = _smtp_connect(cfg, password, timeout)
        try:
            server.quit()
        except Exception:
            pass
        return {"ok": True, "kind": "ok", "message": "Sending works."}
    except MailError as e:
        return {"ok": False, "kind": e.kind, "message": str(e)}


def send(cfg: dict, password: str, to: str, subject: str, body: str,
         in_reply_to: str = "", references: str = "", timeout: float = 20.0) -> str:
    """Send one plain-text email. Returns its Message-ID."""
    msg = EmailMessage()
    sender_domain = cfg["email"].split("@")[-1]
    msg["From"] = email.utils.formataddr((cfg.get("from_name") or "", cfg["email"]))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    message_id = email.utils.make_msgid(domain=sender_domain)
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip() if references else in_reply_to
    msg.set_content(body)
    server = _smtp_connect(cfg, password, timeout)
    try:
        server.send_message(msg)
    except smtplib.SMTPRecipientsRefused:
        raise MailError("error", "The mail server refused that address.")
    except smtplib.SMTPException as e:
        raise MailError("error", f"Sending failed: {e}")
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return message_id


# ── IMAP ───────────────────────────────────────────────────────────────────────

def _imap(cfg: dict, password: str, timeout: float):
    try:
        conn = imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), timeout=timeout)
    except (socket.timeout, TimeoutError, OSError):
        raise MailError("blocked", "Couldn't reach the IMAP server.")
    try:
        conn.login(cfg["email"], password)
    except imaplib.IMAP4.error:
        raise MailError("auth", "The email provider rejected the login. Use an app password and make sure IMAP is on.")
    return conn


def test_imap(cfg: dict, password: str, timeout: float = 8.0) -> dict:
    try:
        conn = _imap(cfg, password, timeout)
        conn.logout()
        return {"ok": True, "kind": "ok", "message": "Reply checking works."}
    except MailError as e:
        return {"ok": False, "kind": e.kind, "message": str(e)}


_QUOTE_START = re.compile(r"^(On .{5,200} wrote:|-----Original Message-----|From: .+|Sent from my )", re.IGNORECASE)


def _plain_text(msg) -> str:
    part_text = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
                part_text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
        if not part_text:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    html = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                    part_text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", html))
                    break
    else:
        payload = msg.get_payload(decode=True) or b""
        part_text = payload.decode(msg.get_content_charset() or "utf-8", "replace")
    return part_text


def strip_quoted(text: str) -> str:
    """The new part of a reply, without the quoted thread below it."""
    out = []
    for line in (text or "").splitlines():
        if line.startswith(">") or _QUOTE_START.match(line.strip()):
            break
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _since(dt: datetime) -> str:
    return dt.strftime("%d-%b-%Y")


def fetch_messages(cfg: dict, password: str, watch: list[dict], timeout: float = 15.0,
                   per_contact: int = 5) -> list[dict]:
    """New replies and bounces for watched contacts.

    watch: [{"contact_id", "email", "since" (datetime), "seen" (set of Message-IDs)}]
    Returns [{"contact_id", "kind": "reply"|"bounce", "message_id", "text", "subject", "date"}].
    """
    if not watch:
        return []
    conn = _imap(cfg, password, timeout)
    found: list[dict] = []
    try:
        conn.select("INBOX", readonly=True)
        oldest = min(w["since"] for w in watch) - timedelta(days=1)

        def fetch(ids: list[bytes]):
            for num in ids:
                typ, data = conn.fetch(num, "(BODY.PEEK[])")
                if typ == "OK" and data and isinstance(data[0], tuple):
                    yield email.message_from_bytes(data[0][1])

        for w in watch:
            addr = w["email"].replace('"', "")
            typ, data = conn.search(None, f'(FROM "{addr}" SINCE {_since(w["since"] - timedelta(days=1))})')
            if typ != "OK":
                continue
            ids = (data[0] or b"").split()[-per_contact:]
            for msg in fetch(ids):
                mid = (msg.get("Message-ID") or "").strip()
                if not mid or mid in w["seen"]:
                    continue
                found.append({"contact_id": w["contact_id"], "kind": "reply", "message_id": mid,
                              "subject": str(msg.get("Subject") or "")[:200],
                              "date": str(msg.get("Date") or ""),
                              "text": strip_quoted(_plain_text(msg))[:6000]})

        typ, data = conn.search(None, f'(OR FROM "mailer-daemon" FROM "postmaster" SINCE {_since(oldest)})')
        if typ == "OK":
            by_email = {w["email"].lower(): w for w in watch}
            for msg in fetch((data[0] or b"").split()[-30:]):
                mid = (msg.get("Message-ID") or "").strip()
                body = _plain_text(msg).lower()
                for addr, w in by_email.items():
                    if addr in body and mid and mid not in w["seen"]:
                        found.append({"contact_id": w["contact_id"], "kind": "bounce", "message_id": mid,
                                      "subject": str(msg.get("Subject") or "")[:200], "date": str(msg.get("Date") or ""),
                                      "text": "Delivery Status Notification (Failure): address not found"})
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return found


def utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()
