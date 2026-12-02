"""
outreach_store.py - persistence for cold-outreach campaigns.

One campaign per (user, job). A campaign is stored as a single JSON document so
the same code works in both storage modes the app supports:

- DB mode   -> table `outreach_campaigns` (username, job_key, data, updated_at)
- File mode -> <user_output_dir>/outreach/<job_key>.json

`job_key` is the history entry's `log_file_name` without ".json" (the DB run_id
in DB mode, the log file stem in file mode), so it always points back at one run.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import db as db_layer

logger = logging.getLogger(__name__)

_JOB_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{1,120}$")

# One lock per (username, job_key): the app runs one gunicorn worker with threads,
# so this keeps two requests from overwriting each other's edits to a campaign.
_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_job_key(value: str, allow_meta: bool = False) -> str:
    """Accept a run_id or a log file name ("run_123.json") and return a safe key.
    Keys starting with "_" are reserved for per-user metadata documents."""
    key = (value or "").strip()
    if key.lower().endswith(".json"):
        key = key[:-5]
    if not _JOB_KEY_RE.match(key) or (key.startswith("_") and not allow_meta):
        raise ValueError("Invalid job key")
    return key


@contextmanager
def campaign_lock(username: str, job_key: str) -> Iterator[None]:
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault((username, job_key), threading.Lock())
    with lock:
        yield


# ── Run (job history) loading ──────────────────────────────────────────────────

def load_run(username: str, output_dir: Path, job_key: str) -> Optional[dict]:
    """Load the history run behind a job key, scoped to this user."""
    job_key = normalize_job_key(job_key)
    if db_layer.is_db_available():
        conn = db_layer.get_conn()
        if conn:
            is_bad = False
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT run_data, url, company, job_title FROM job_history "
                        "WHERE run_id = %s AND username = %s",
                        (job_key, username),
                    )
                    row = cur.fetchone()
                if row:
                    entry = json.loads(row[0]) if row[0] else {}
                    entry.setdefault("url", row[1] or "")
                    if not entry.get("company"):
                        entry["company"] = row[2] or ""
                    if not entry.get("role"):
                        entry["role"] = row[3] or ""
                    return entry
            except Exception as e:  # pragma: no cover - depends on live DB
                is_bad = True
                logger.warning(f"[Outreach] load_run DB error: {e}")
            finally:
                db_layer.release_conn(conn, is_bad=is_bad)

    log_path = Path(output_dir) / "logs" / f"{job_key}.json"
    if log_path.exists():
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"[Outreach] load_run file error: {e}")
    return None


# ── Campaign CRUD ──────────────────────────────────────────────────────────────

def _campaign_dir(output_dir: Path) -> Path:
    d = Path(output_dir) / "outreach"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_campaign(username: str, output_dir: Path, job_key: str, _meta: bool = False) -> Optional[dict]:
    job_key = normalize_job_key(job_key, allow_meta=_meta)
    if db_layer.is_db_available():
        conn = db_layer.get_conn()
        if conn:
            is_bad = False
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT data FROM outreach_campaigns WHERE username = %s AND job_key = %s",
                        (username, job_key),
                    )
                    row = cur.fetchone()
                return json.loads(row[0]) if row and row[0] else None
            except Exception as e:  # pragma: no cover
                is_bad = True
                logger.warning(f"[Outreach] get_campaign DB error: {e}")
                return None
            finally:
                db_layer.release_conn(conn, is_bad=is_bad)

    p = _campaign_dir(output_dir) / f"{job_key}.json"
    if not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"[Outreach] get_campaign file error: {e}")
        return None


def save_campaign(username: str, output_dir: Path, campaign: dict, _meta: bool = False) -> bool:
    job_key = normalize_job_key(campaign.get("job_key", ""), allow_meta=_meta)
    campaign["updated_at"] = now_iso()
    payload = json.dumps(campaign, ensure_ascii=False)
    if db_layer.is_db_available():
        conn = db_layer.get_conn()
        if conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO outreach_campaigns (username, job_key, data, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (username, job_key) DO UPDATE SET
                            data = EXCLUDED.data, updated_at = NOW()
                        """,
                        (username, job_key, payload),
                    )
                conn.commit()
                return True
            except Exception as e:  # pragma: no cover
                conn.rollback()
                logger.error(f"[Outreach] save_campaign DB error: {e}")
                return False
            finally:
                db_layer.release_conn(conn)

    p = _campaign_dir(output_dir) / f"{job_key}.json"
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(payload)
    tmp.replace(p)
    return True


def list_campaigns(username: str, output_dir: Path) -> list[dict]:
    if db_layer.is_db_available():
        conn = db_layer.get_conn()
        if conn:
            is_bad = False
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT data FROM outreach_campaigns WHERE username = %s ORDER BY updated_at DESC",
                        (username,),
                    )
                    rows = cur.fetchall()
                out = []
                for (data,) in rows:
                    try:
                        doc = json.loads(data)
                    except Exception:
                        continue
                    if not str(doc.get("job_key", "")).startswith("_"):
                        out.append(doc)
                return out
            except Exception as e:  # pragma: no cover
                is_bad = True
                logger.warning(f"[Outreach] list_campaigns DB error: {e}")
                return []
            finally:
                db_layer.release_conn(conn, is_bad=is_bad)

    out = []
    for p in _campaign_dir(output_dir).glob("*.json"):
        if p.name.startswith("_"):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    out.sort(key=lambda c: c.get("updated_at", ""), reverse=True)
    return out


def delete_campaign(username: str, output_dir: Path, job_key: str) -> bool:
    job_key = normalize_job_key(job_key)
    if db_layer.is_db_available():
        conn = db_layer.get_conn()
        if conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM outreach_campaigns WHERE username = %s AND job_key = %s",
                        (username, job_key),
                    )
                    deleted = cur.rowcount > 0
                conn.commit()
                return deleted
            except Exception as e:  # pragma: no cover
                conn.rollback()
                logger.error(f"[Outreach] delete_campaign DB error: {e}")
                return False
            finally:
                db_layer.release_conn(conn)

    p = _campaign_dir(output_dir) / f"{job_key}.json"
    if p.exists():
        p.unlink()
        return True
    return False


def opted_out_emails(username: str, output_dir: Path) -> set[str]:
    """Every email this user's contacts have opted out of, across all campaigns."""
    out: set[str] = set()
    for c in list_campaigns(username, output_dir):
        for contact in c.get("contacts") or []:
            if contact.get("status") == "opted_out" and contact.get("email"):
                out.add(contact["email"].strip().lower())
    return out


# ── Per-user metadata (e.g. learned email patterns per company domain) ────────

_META_LOCK = threading.Lock()


def get_email_patterns(username: str, output_dir: Path) -> dict:
    doc = get_campaign(username, output_dir, "_email_patterns", _meta=True) or {}
    return doc.get("domains") or {}


@contextmanager
def email_patterns(username: str, output_dir: Path) -> Iterator[dict]:
    """Read-modify-write the user's learned email patterns."""
    with _META_LOCK:
        patterns = get_email_patterns(username, output_dir)
        yield patterns
        save_campaign(username, output_dir, {"job_key": "_email_patterns", "domains": patterns}, _meta=True)


def get_meta(username: str, output_dir: Path, name: str) -> dict:
    """A per-user settings document such as "_mail" (never listed as a campaign)."""
    return get_campaign(username, output_dir, f"_{name}", _meta=True) or {}


def save_meta(username: str, output_dir: Path, name: str, doc: dict) -> None:
    with _META_LOCK:
        save_campaign(username, output_dir, {**doc, "job_key": f"_{name}"}, _meta=True)
