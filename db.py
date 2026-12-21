"""
db.py — NeonDB PostgreSQL database layer for ATS Agent.

Replaces all local JSON file storage with PostgreSQL (NeonDB).
- Users registry  (was: data/users.json)
- User settings   (was: data/users/{username}/settings.json)
- Resume JSON     (was: data/users/{username}/base_resume.json)
- Resume DOCX     (was: data/users/{username}/master_resume_original.docx)
- Job history     (was: data/users/{username}/output/logs/run_*.json)

Set DATABASE_URL env var to enable. Falls back to local file mode if not set.
"""

import json
import logging
import os
import time
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

# ── Connection pool ────────────────────────────────────────────────────────────

_pool = None
_pool_pid = None
RECENT_USE_SKIP_PING_SECONDS = 30.0  # a connection returned to the pool this recently is trusted without a ping
MAX_IDLE_SECONDS = 240.0  # Neon serverless closes connections after 300s; recycle > 4min idle connections proactively

# psycopg2 connection objects are C extension types without __dict__, so we
# cannot attach attributes to them. Track last-used timestamps here instead,
# keyed by id(conn); entries are dropped whenever a connection is closed.
_conn_last_used: dict = {}


def _close_and_forget(p, conn):
    """Close a connection back into the pool and drop its idle-tracking entry."""
    _conn_last_used.pop(id(conn), None)
    p.putconn(conn, close=True)


def get_pool():
    """Return a psycopg2 connection pool (created once per process/worker)."""
    global _pool, _pool_pid
    current_pid = os.getpid()

    # If the process was forked (e.g. by Gunicorn), the inherited pool's sockets are invalid/shared
    if _pool is not None and _pool_pid != current_pid:
        logger.info(f"[DB] Process fork detected (PID {_pool_pid} -> {current_pid}). Resetting connection pool.")
        try:
            _pool.closeall()
        except Exception:
            pass
        _pool = None
        _conn_last_used.clear()

    if _pool is not None:
        return _pool

    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        return None  # No DB configured — caller falls back to file mode

    try:
        from psycopg2 import pool as pg_pool
        # minconn=0 allows pool to scale down cleanly without holding zombie SSL sockets
        # TCP keepalive prevents NAT routers and NeonDB from dropping idle SSL connections silently
        _pool = pg_pool.ThreadedConnectionPool(
            minconn=0,
            maxconn=20,  # request threads (gunicorn.conf.py) plus background runs
            dsn=db_url,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )
        _pool_pid = current_pid
        logger.info(f"[DB] Connected to NeonDB PostgreSQL (PID {current_pid})")
    except Exception as e:
        logger.error(f"[DB] Failed to connect to NeonDB: {e}")
        _pool = None
        _pool_pid = None

    return _pool


def get_conn():
    """Get a healthy, verified connection from the pool with automatic dead socket recycling."""
    p = get_pool()
    if p is None:
        return None

    now = time.time()
    for attempt in range(3):
        conn = None
        try:
            conn = p.getconn()
            if conn.closed != 0:
                _close_and_forget(p, conn)
                continue

            # Proactive idle check: if connection has been idle for > 240s, Neon serverless likely suspended
            last_used = _conn_last_used.get(id(conn), 0)
            if last_used and (now - last_used > MAX_IDLE_SECONDS):
                _close_and_forget(p, conn)
                continue

            # Liveness ping to detect stale or desynced SSL sockets early. Skipped when the
            # connection was used moments ago: the ping is a full network round trip,
            # and a page load makes several DB calls in a row.
            if not (last_used and (now - last_used) < RECENT_USE_SKIP_PING_SECONDS):
                with conn.cursor() as test_cur:
                    test_cur.execute("SELECT 1")

            _conn_last_used[id(conn)] = time.time()
            return conn
        except Exception as e:
            # Idle SSL sockets closed by Neon serverless during scale-to-zero are normal; cleanly recycle
            logger.debug(f"[DB] Recycled idle NeonDB connection (attempt {attempt + 1}): {e}")
            if conn:
                try:
                    _close_and_forget(p, conn)
                except Exception:
                    pass

    logger.warning("[DB] Could not obtain a healthy NeonDB connection after 3 attempts")
    return None


def release_conn(conn, is_bad: bool = False):
    """Return connection to pool, or permanently close and discard if corrupted/broken."""
    p = get_pool()
    if p and conn:
        try:
            if is_bad or conn.closed != 0:
                _close_and_forget(p, conn)
            else:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _conn_last_used[id(conn)] = time.time()
                p.putconn(conn)
        except Exception:
            pass


def is_db_available() -> bool:
    """True if NeonDB connection is configured and reachable."""
    return get_pool() is not None


# ── Schema Init ────────────────────────────────────────────────────────────────

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    username        VARCHAR(50) PRIMARY KEY,
    email           VARCHAR(255) UNIQUE NOT NULL,
    password_hash   TEXT NOT NULL,
    display_name    VARCHAR(100),
    created_at      TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_settings (
    username            VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
    gemini_api_key      TEXT DEFAULT '',
    gemini_api_key_2    TEXT DEFAULT '',
    gemini_api_keys     TEXT DEFAULT '[]',
    simplify_email      TEXT DEFAULT '',
    simplify_password   TEXT DEFAULT '',
    hf_api_key          TEXT DEFAULT '',
    colab_url           TEXT DEFAULT '',
    llm_keys            TEXT DEFAULT '[]',
    active_llm_provider TEXT DEFAULT '',
    updated_at          TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_resumes (
    username        VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
    resume_json     TEXT NOT NULL DEFAULT '{}',
    docx_bytes      BYTEA,
    updated_at      TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS job_history (
    id              SERIAL PRIMARY KEY,
    username        VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
    run_id          VARCHAR(120) UNIQUE,
    job_title       TEXT,
    company         TEXT,
    url             TEXT,
    status          VARCHAR(50) DEFAULT 'complete',
    score_before    FLOAT,
    score_after     FLOAT,
    score_delta     FLOAT,
    run_data        TEXT,
    created_at      TIMESTAMP DEFAULT NOW()
);

-- Keywords extracted once per job description, so the same job is always scored
-- against the same keyword list (no per-user data: job text only).
CREATE TABLE IF NOT EXISTS jd_keyword_cache (
    cache_key       VARCHAR(80) PRIMARY KEY,
    payload         TEXT NOT NULL,
    created_at      TIMESTAMP DEFAULT NOW()
);

-- Cold-outreach campaign per (user, job): contacts, sequences and replies as one JSON document.
CREATE TABLE IF NOT EXISTS outreach_campaigns (
    username        VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
    job_key         VARCHAR(120) NOT NULL,
    data            TEXT NOT NULL DEFAULT '{}',
    updated_at      TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (username, job_key)
);

-- What the system has learned per user, one JSON document per name
-- (e.g. "tailoring": recurring draft mistakes and facts the candidate confirmed).
CREATE TABLE IF NOT EXISTS user_memory (
    username        VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
    name            VARCHAR(40) NOT NULL,
    data            TEXT NOT NULL DEFAULT '{}',
    updated_at      TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (username, name)
);

CREATE INDEX IF NOT EXISTS idx_job_history_username ON job_history(username);
CREATE INDEX IF NOT EXISTS idx_job_history_created ON job_history(created_at DESC);
"""


def init_schema():
    """Create all tables if they don't exist. Call once on startup."""
    conn = get_conn()
    if conn is None:
        logger.warning("[DB] No DB connection — skipping schema init (file mode)")
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            # Ensure newer columns exist in previously-created tables
            cur.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS gemini_api_keys TEXT DEFAULT '[]';")
            cur.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS llm_keys TEXT DEFAULT '[]';")
            cur.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS active_llm_provider TEXT DEFAULT '';")
        conn.commit()
        logger.info("[DB] Schema initialized (tables verified)")
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] Schema init error: {e}")
        return False
    finally:
        release_conn(conn)


# ── Users ──────────────────────────────────────────────────────────────────────

def db_create_user(username: str, email: str, password_hash: str, display_name: str) -> bool:
    """Insert a new user row. Returns True on success."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (username, email, password_hash, display_name, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (username, email.lower(), password_hash, display_name, datetime.utcnow())
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] create_user error: {e}")
        return False
    finally:
        release_conn(conn)


def db_get_user_by_username(username: str) -> Optional[dict]:
    """Return user row dict or None, with auto-retry on transient SSL drop."""
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return None
        is_bad = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT username, email, password_hash, display_name, created_at FROM users WHERE username = %s",
                    (username,)
                )
                row = cur.fetchone()
                if row:
                    return {
                        "username": row[0], "email": row[1], "password_hash": row[2],
                        "display_name": row[3], "created_at": row[4].isoformat() if row[4] else ""
                    }
                return None
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_user_by_username attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return None
        finally:
            release_conn(conn, is_bad=is_bad)
    return None


def db_get_user_by_email(email: str) -> Optional[dict]:
    """Return user row dict or None, with auto-retry on transient SSL drop."""
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return None
        is_bad = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT username, email, password_hash, display_name, created_at FROM users WHERE LOWER(email) = %s",
                    (email.strip().lower(),)
                )
                row = cur.fetchone()
                if row:
                    return {
                        "username": row[0], "email": row[1], "password_hash": row[2],
                        "display_name": row[3], "created_at": row[4].isoformat() if row[4] else ""
                    }
                return None
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_user_by_email attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return None
        finally:
            release_conn(conn, is_bad=is_bad)
    return None


def db_update_password(username: str, new_hash: str) -> bool:
    """Update user's password hash."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET password_hash = %s WHERE username = %s", (new_hash, username))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] update_password error: {e}")
        return False
    finally:
        release_conn(conn)


def db_count_users() -> int:
    """Return total number of registered users."""
    conn = get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM users")
            row = cur.fetchone()
            return row[0] if row else 0
    except Exception as e:
        logger.error(f"[DB] count_users error: {e}")
        return 0
    finally:
        release_conn(conn)


def db_get_all_users() -> list:
    """Return list of all user summary dicts."""
    conn = get_conn()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT username, email, display_name, created_at FROM users ORDER BY created_at")
            rows = cur.fetchall()
            return [
                {"username": r[0], "email": r[1], "display_name": r[2],
                 "created_at": r[3].isoformat() if r[3] else ""}
                for r in rows
            ]
    except Exception as e:
        logger.error(f"[DB] get_all_users error: {e}")
        return []
    finally:
        release_conn(conn)


# ── User Settings ──────────────────────────────────────────────────────────────

def db_get_settings(username: str) -> dict:
    """Return user settings dict (API keys etc), with auto-retry on transient SSL drop."""
    defaults = {
        "GEMINI_API_KEY": "", "GEMINI_API_KEY_2": "",
        "GEMINI_API_KEYS": [],
        "LLM_KEYS": [], "ACTIVE_LLM_PROVIDER": "",
        "SIMPLIFY_EMAIL": "", "SIMPLIFY_PASSWORD": "",
        "HF_API_KEY": "", "COLAB_DETECTOR_URL": "",
    }
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return defaults
        is_bad = False
        try:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "SELECT gemini_api_key, gemini_api_key_2, simplify_email, simplify_password, hf_api_key, colab_url, gemini_api_keys, llm_keys, active_llm_provider FROM user_settings WHERE username = %s",
                        (username,)
                    )
                    row = cur.fetchone()
                    if row:
                        defaults["GEMINI_API_KEY"] = row[0] or ""
                        defaults["GEMINI_API_KEY_2"] = row[1] or ""
                        defaults["SIMPLIFY_EMAIL"] = row[2] or ""
                        defaults["SIMPLIFY_PASSWORD"] = row[3] or ""
                        defaults["HF_API_KEY"] = row[4] or ""
                        defaults["COLAB_DETECTOR_URL"] = row[5] or ""
                        if len(row) > 6 and row[6]:
                            try:
                                defaults["GEMINI_API_KEYS"] = json.loads(row[6])
                            except Exception:
                                defaults["GEMINI_API_KEYS"] = []
                        if len(row) > 7 and row[7]:
                            try:
                                defaults["LLM_KEYS"] = json.loads(row[7])
                            except Exception:
                                defaults["LLM_KEYS"] = []
                        if len(row) > 8:
                            defaults["ACTIVE_LLM_PROVIDER"] = row[8] or ""
                    return defaults
                except Exception:
                    conn.rollback()
                    cur.execute(
                        "SELECT gemini_api_key, gemini_api_key_2, simplify_email, simplify_password, hf_api_key, colab_url FROM user_settings WHERE username = %s",
                        (username,)
                    )
                    row = cur.fetchone()
                    if row:
                        defaults["GEMINI_API_KEY"] = row[0] or ""
                        defaults["GEMINI_API_KEY_2"] = row[1] or ""
                        defaults["SIMPLIFY_EMAIL"] = row[2] or ""
                        defaults["SIMPLIFY_PASSWORD"] = row[3] or ""
                        defaults["HF_API_KEY"] = row[4] or ""
                        defaults["COLAB_DETECTOR_URL"] = row[5] or ""
                    return defaults
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_settings attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return defaults
        finally:
            release_conn(conn, is_bad=is_bad)
    return defaults


def db_save_settings(username: str, settings: dict) -> bool:
    """Upsert user settings."""
    conn = get_conn()
    if not conn:
        return False
    is_bad = False
    try:
        keys_json = json.dumps(settings.get("GEMINI_API_KEYS", []))
        llm_json = json.dumps(settings.get("LLM_KEYS", []))
        with conn.cursor() as cur:
            # Guarantee columns exist
            for col_sql in (
                "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS gemini_api_keys TEXT DEFAULT '[]';",
                "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS llm_keys TEXT DEFAULT '[]';",
                "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS active_llm_provider TEXT DEFAULT '';",
            ):
                try:
                    cur.execute(col_sql)
                except Exception:
                    conn.rollback()

            cur.execute(
                """
                INSERT INTO user_settings (username, gemini_api_key, gemini_api_key_2, gemini_api_keys, simplify_email, simplify_password, hf_api_key, colab_url, llm_keys, active_llm_provider, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (username) DO UPDATE SET
                    gemini_api_key   = EXCLUDED.gemini_api_key,
                    gemini_api_key_2 = EXCLUDED.gemini_api_key_2,
                    gemini_api_keys  = EXCLUDED.gemini_api_keys,
                    simplify_email   = EXCLUDED.simplify_email,
                    simplify_password= EXCLUDED.simplify_password,
                    hf_api_key       = EXCLUDED.hf_api_key,
                    colab_url        = EXCLUDED.colab_url,
                    llm_keys         = EXCLUDED.llm_keys,
                    active_llm_provider = EXCLUDED.active_llm_provider,
                    updated_at       = EXCLUDED.updated_at
                """,
                (
                    username,
                    settings.get("GEMINI_API_KEY", ""),
                    settings.get("GEMINI_API_KEY_2", ""),
                    keys_json,
                    settings.get("SIMPLIFY_EMAIL", ""),
                    settings.get("SIMPLIFY_PASSWORD", ""),
                    settings.get("HF_API_KEY", ""),
                    settings.get("COLAB_DETECTOR_URL", ""),
                    llm_json,
                    settings.get("ACTIVE_LLM_PROVIDER", ""),
                    datetime.utcnow(),
                )
            )
        conn.commit()
        return True
    except Exception as e:
        is_bad = True
        conn.rollback()
        logger.error(f"[DB] save_settings error: {e}")
        return False
    finally:
        release_conn(conn, is_bad=is_bad)


# ── Resumes ────────────────────────────────────────────────────────────────────

def db_get_resume(username: str) -> Optional[dict]:
    """Return parsed resume dict or None, with auto-retry on transient SSL drop."""
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return None
        is_bad = False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT resume_json FROM user_resumes WHERE username = %s", (username,))
                row = cur.fetchone()
                if row and row[0]:
                    return json.loads(row[0])
                return None
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_resume attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return None
        finally:
            release_conn(conn, is_bad=is_bad)
    return None


def db_save_resume(username: str, resume_dict: dict) -> bool:
    """Upsert resume JSON for user."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_resumes (username, resume_json, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (username) DO UPDATE SET
                    resume_json = EXCLUDED.resume_json,
                    updated_at  = EXCLUDED.updated_at
                """,
                (username, json.dumps(resume_dict, ensure_ascii=False), datetime.utcnow())
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] save_resume error: {e}")
        return False
    finally:
        release_conn(conn)


def db_save_resume_docx(username: str, docx_bytes: bytes) -> bool:
    """Store raw DOCX bytes in DB (upsert)."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_resumes (username, resume_json, docx_bytes, updated_at)
                VALUES (%s, '{}', %s, %s)
                ON CONFLICT (username) DO UPDATE SET
                    docx_bytes = EXCLUDED.docx_bytes,
                    updated_at = EXCLUDED.updated_at
                """,
                (username, docx_bytes, datetime.utcnow())
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] save_resume_docx error: {e}")
        return False
    finally:
        release_conn(conn)


def db_get_resume_docx(username: str) -> Optional[bytes]:
    """Return DOCX bytes or None."""
    conn = get_conn()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT docx_bytes FROM user_resumes WHERE username = %s", (username,))
            row = cur.fetchone()
            if row and row[0]:
                return bytes(row[0])
    except Exception as e:
        logger.error(f"[DB] get_resume_docx error: {e}")
    finally:
        release_conn(conn)
    return None


def db_delete_resume(username: str) -> bool:
    """Clear resume data for user."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_resumes SET resume_json = %s, docx_bytes = NULL, updated_at = %s WHERE username = %s",
                (json.dumps({"_empty": True}), datetime.utcnow(), username)
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] delete_resume error: {e}")
        return False
    finally:
        release_conn(conn)


def db_has_resume(username: str) -> bool:
    """Return True if user has a non-empty resume."""
    data = db_get_resume(username)
    if not data:
        return False
    return not data.get("_empty", False) and bool(data.get("name", "").strip())


# ── Job History ────────────────────────────────────────────────────────────────

def db_save_run_log(username: str, run_id: str, log_data: dict) -> bool:
    """Insert a job history run log row."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO job_history (username, run_id, job_title, company, url, status,
                    score_before, score_after, score_delta, run_data, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id) DO UPDATE SET
                    run_data   = EXCLUDED.run_data,
                    score_after = EXCLUDED.score_after,
                    score_delta = EXCLUDED.score_delta
                """,
                (
                    username,
                    run_id,
                    log_data.get("role", ""),
                    log_data.get("company", ""),
                    log_data.get("url", ""),
                    "complete",
                    log_data.get("score_before"),
                    log_data.get("score_after"),
                    log_data.get("score_delta"),
                    json.dumps(log_data, ensure_ascii=False),
                    datetime.utcnow(),
                )
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] save_run_log error: {e}")
        return False
    finally:
        release_conn(conn)


def db_get_history(username: str) -> list:
    """Return list of job history dicts for a user, newest first, with auto-retry on transient SSL drop."""
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return []
        is_bad = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT run_id, run_data, created_at, company, job_title, url FROM job_history WHERE username = %s ORDER BY created_at DESC LIMIT 2000",
                    (username,)
                )
                rows = cur.fetchall()
                results = []
                for row in rows:
                    run_id, run_data_str, created_at, col_company, col_role, col_url = row
                    try:
                        entry = json.loads(run_data_str) if run_data_str else {}
                    except Exception:
                        entry = {}
                    entry["log_file_name"] = f"{run_id}.json"
                    entry["_db_run_id"] = run_id
                    if not entry.get("company") and col_company:
                        entry["company"] = col_company
                    if not entry.get("role") and col_role:
                        entry["role"] = col_role
                    # Always ensure URL is present if either column or run_data has it
                    if not entry.get("url") and col_url:
                        entry["url"] = col_url
                    results.append(entry)
                return results
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_history attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return []
        finally:
            release_conn(conn, is_bad=is_bad)
    return []


def db_get_history_item(run_id: str) -> Optional[dict]:
    """Get a single history item by run_id, with auto-retry on transient SSL drop."""
    for attempt in range(2):
        conn = get_conn()
        if not conn:
            return None
        is_bad = False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT run_data, url, company, job_title FROM job_history WHERE run_id = %s", (run_id,))
                row = cur.fetchone()
                if row and row[0]:
                    entry = json.loads(row[0])
                    if not entry.get("url") and row[1]:
                        entry["url"] = row[1]
                    if not entry.get("company") and row[2]:
                        entry["company"] = row[2]
                    if not entry.get("role") and row[3]:
                        entry["role"] = row[3]
                    return entry
                return None
        except Exception as e:
            is_bad = True
            logger.warning(f"[DB] get_history_item attempt {attempt + 1} error: {e}")
            if attempt == 0:
                continue
            return None
        finally:
            release_conn(conn, is_bad=is_bad)
    return None


def db_update_history_item(run_id: str, company: str = None, role: str = None, url: str = None) -> bool:
    """Update mutable fields on a history row while strictly preserving existing job links."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            # Fetch existing run_data and url
            cur.execute("SELECT run_data, url FROM job_history WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            if not row:
                return False
            data = json.loads(row[0]) if row[0] else {}
            if company and company.strip():
                data["company"] = company.strip()
            if role and role.strip():
                data["role"] = role.strip()

            existing_url = (row[1] or data.get("url") or "").strip()
            # Preserve existing URL: only overwrite if a non-empty string is provided
            if url is not None and url.strip():
                effective_url = url.strip()
                data["url"] = effective_url
            else:
                effective_url = existing_url
                if existing_url:
                    data["url"] = existing_url

            cur.execute(
                """
                UPDATE job_history 
                SET run_data = %s, 
                    company = COALESCE(NULLIF(%s, ''), company), 
                    job_title = COALESCE(NULLIF(%s, ''), job_title), 
                    url = COALESCE(NULLIF(%s, ''), url) 
                WHERE run_id = %s
                """,
                (json.dumps(data, ensure_ascii=False), company if company else None, role if role else None, effective_url if effective_url else None, run_id)
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] update_history_item error: {e}")
        return False
    finally:
        release_conn(conn)


def db_update_history_tailored_resume(run_id: str, tailored_resume: dict, url: str = None) -> bool:
    """Update the tailored resume inside run_data for a specific job run, preserving existing URL."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT run_data, url FROM job_history WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            if not row:
                return False
            data = json.loads(row[0]) if row[0] else {}
            data["tailored_resume"] = tailored_resume
            data["resume_json"] = tailored_resume
            target_role = tailored_resume.get("target_role")
            if target_role:
                data["role"] = target_role

            existing_url = (row[1] or data.get("url") or "").strip()
            effective_url = url.strip() if (url and url.strip()) else existing_url
            if effective_url:
                data["url"] = effective_url

            cur.execute(
                """
                UPDATE job_history 
                SET run_data = %s, 
                    job_title = COALESCE(%s, job_title),
                    url = COALESCE(NULLIF(%s, ''), url)
                WHERE run_id = %s
                """,
                (json.dumps(data, ensure_ascii=False), target_role if target_role else None, effective_url if effective_url else None, run_id)
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] update_history_tailored_resume error: {e}")
        return False
    finally:
        release_conn(conn)


def db_update_history_cover_letter(run_id: str, cover_letter_text: str) -> bool:
    """Update the cover letter text inside run_data for a specific job run."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT run_data FROM job_history WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            if not row:
                return False
            data = json.loads(row[0]) if row[0] else {}
            data["cover_letter_text"] = cover_letter_text
            data["cover_letter"] = cover_letter_text
            cur.execute(
                "UPDATE job_history SET run_data = %s WHERE run_id = %s",
                (json.dumps(data, ensure_ascii=False), run_id)
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] update_history_cover_letter error: {e}")
        return False
    finally:
        release_conn(conn)



def db_delete_history_item(run_id: str, username: str = None) -> bool:
    """Hard delete a single history row by run_id, and prune any orphan clones for that application."""
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT username, company, job_title FROM job_history WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            cur.execute("DELETE FROM job_history WHERE run_id = %s", (run_id,))
            
            # If this application had company & role, also clean up shadow preview_edit_ / refine_ entries
            if row:
                u, comp, r_title = row
                effective_user = username or u
                if effective_user and comp:
                    cur.execute(
                        """
                        DELETE FROM job_history 
                        WHERE username = %s 
                          AND company = %s 
                          AND (run_id LIKE 'preview_edit_%%' OR run_id LIKE 'refine_%%')
                        """,
                        (effective_user, comp)
                    )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] delete_history_item error: {e}")
        return False
    finally:
        release_conn(conn)


def db_delete_all_history(username: str) -> int:
    """Delete all history rows for a user. Returns deleted count."""
    conn = get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM job_history WHERE username = %s", (username,))
            count = cur.rowcount
        conn.commit()
        return count
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] delete_all_history error: {e}")
        return 0
    finally:
        release_conn(conn)


# ── JD keyword cache ───────────────────────────────────────────────────────────

def db_get_jd_cache(cache_key: str) -> Optional[dict]:
    conn = get_conn()
    if not conn:
        return None
    is_bad = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM jd_keyword_cache WHERE cache_key = %s", (cache_key,))
            row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception as e:
        is_bad = True
        logger.debug(f"[DB] jd cache read note: {e}")
        return None
    finally:
        release_conn(conn, is_bad=is_bad)


def db_put_jd_cache(cache_key: str, payload: dict, replace: bool = False) -> bool:
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO jd_keyword_cache (cache_key, payload) VALUES (%s, %s) "
                + ("ON CONFLICT (cache_key) DO UPDATE SET payload = EXCLUDED.payload" if replace
                   else "ON CONFLICT (cache_key) DO NOTHING"),
                (cache_key, json.dumps(payload, ensure_ascii=False)),
            )
        conn.commit()
        return True
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.debug(f"[DB] jd cache write note: {e}")
        return False
    finally:
        release_conn(conn)


# ── Per-user memory documents ──────────────────────────────────────────────────

def db_get_user_memory(username: str, name: str) -> Optional[dict]:
    """The stored JSON document, {} when there is none, None when the DB failed."""
    conn = get_conn()
    if not conn:
        return None
    is_bad = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM user_memory WHERE username = %s AND name = %s", (username, name))
            row = cur.fetchone()
        return json.loads(row[0]) if row and row[0] else {}
    except Exception as e:
        is_bad = True
        logger.warning(f"[DB] get_user_memory error: {e}")
        return None
    finally:
        release_conn(conn, is_bad=is_bad)


def db_put_user_memory(username: str, name: str, data: dict) -> bool:
    conn = get_conn()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_memory (username, name, data, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (username, name) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW()
                """,
                (username, name, json.dumps(data, ensure_ascii=False)),
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logger.error(f"[DB] put_user_memory error: {e}")
        return False
    finally:
        release_conn(conn)


def db_recent_run_data(username: str, limit: int = 10) -> list:
    """The newest runs' saved data for a user (newest first), for learning."""
    conn = get_conn()
    if not conn:
        return []
    is_bad = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT run_data FROM job_history WHERE username = %s ORDER BY created_at DESC LIMIT %s",
                        (username, int(limit)))
            rows = cur.fetchall()
        out = []
        for (raw,) in rows:
            try:
                out.append(json.loads(raw) if raw else {})
            except Exception:
                continue
        return out
    except Exception as e:
        is_bad = True
        logger.warning(f"[DB] recent_run_data error: {e}")
        return []
    finally:
        release_conn(conn, is_bad=is_bad)
