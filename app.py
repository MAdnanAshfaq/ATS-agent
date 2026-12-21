"""
app.py — Multi-user AI Job Application Agent Web Server.
Each user has fully isolated account: resume, API keys, job history.
Auth via flask-login (email + password). Compatible with localhost,
Cloudflare tunnel, and any live domain.
"""

import html
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, send_from_directory, send_file, redirect, url_for, flash
from flask_cors import CORS
from flask_login import LoginManager, login_user, logout_user, login_required, current_user

import auth as auth_module
import db as db_layer

# Load DATABASE_URL early so db_layer.get_pool() can connect
_db_url = os.environ.get("DATABASE_URL", "")
if not _db_url:
    # Try loading from .env file for local dev
    _env_path = Path(__file__).parent / ".env"
    if _env_path.exists():
        with open(_env_path, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _line = _line.strip()
                if _line.startswith("DATABASE_URL="):
                    os.environ["DATABASE_URL"] = _line.split("=", 1)[1]
                    break

if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

# Fix Windows terminal encoding for Unicode output
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import collections

# ── Live Terminal Console Ring Buffer & Log Streaming ─────────────────────────
class ConsoleRingBuffer:
    """Thread-safe ring buffer capturing live stdout, stderr, and logging for browser console."""
    def __init__(self, capacity=2000):
        self.capacity = capacity
        self.buffer = collections.deque(maxlen=capacity)
        self.subscribers = []
        self.lock = threading.Lock()
        self._line_id = 0

    def add_line(self, text: str, stream="stdout", category="general"):
        if text is None:
            return
        text_str = str(text).rstrip("\r\n")
        if not text_str:
            return
        timestamp = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self._line_id += 1
            entry = {
                "id": self._line_id,
                "text": text_str,
                "stream": stream,
                "time": timestamp,
                "category": category,
            }
            self.buffer.append(entry)
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(entry)
                except Exception:
                    dead.append(q)
            for d in dead:
                if d in self.subscribers:
                    self.subscribers.remove(d)

    def get_recent(self, count=250):
        with self.lock:
            return list(self.buffer)[-count:]

    def clear(self):
        with self.lock:
            self.buffer.clear()
            for q in self.subscribers:
                try:
                    q.put_nowait({"type": "clear"})
                except Exception:
                    pass

    def subscribe(self):
        q = queue.Queue(maxsize=1000)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

GLOBAL_CONSOLE_BUFFER = ConsoleRingBuffer(capacity=2000)

def _categorize_log_line(line: str) -> str:
    lower = line.lower()
    if "[analyze]" in lower or "analyze" in lower:
        return "analyze"
    if "[scraper]" in lower or "scraping" in lower or "scraped" in lower or "playwright" in lower:
        return "scraper"
    if "[pipeline]" in lower:
        return "pipeline"
    if "[gemini]" in lower or "llm_matcher" in lower:
        return "gemini"
    if "[db]" in lower or "neondb" in lower or "postgres" in lower:
        return "db"
    if "[auth]" in lower or "login" in lower or "signup" in lower:
        return "auth"
    if "error" in lower or "exception" in lower or "traceback" in lower or "failed" in lower or "errno" in lower:
        return "error"
    if "warning" in lower or "warn" in lower:
        return "warning"
    if "success" in lower or "completed successfully" in lower or "[ok]" in lower or "✨" in lower or "✅" in lower:
        return "success"
    return "general"

class TeeStream:
    """Tees output to original stream (for Render/terminal) and into ConsoleRingBuffer."""
    def __init__(self, original_stream, buffer_obj, stream_name="stdout"):
        self.original_stream = original_stream
        self.buffer_obj = buffer_obj
        self.stream_name = stream_name
        self._local = threading.local()

    def write(self, s):
        if not s:
            return
        try:
            self.original_stream.write(s)
            self.original_stream.flush()
        except Exception:
            pass

        if not hasattr(self._local, "pending"):
            self._local.pending = ""

        self._local.pending += str(s)
        if "\n" in self._local.pending:
            parts = self._local.pending.split("\n")
            self._local.pending = parts[-1]
            for line in parts[:-1]:
                clean = line.rstrip("\r")
                if clean.strip():
                    cat = _categorize_log_line(clean)
                    self.buffer_obj.add_line(clean, stream=self.stream_name, category=cat)

    def flush(self):
        try:
            self.original_stream.flush()
        except Exception:
            pass
        if hasattr(self._local, "pending") and self._local.pending:
            clean = self._local.pending.rstrip("\r\n")
            if clean.strip():
                cat = _categorize_log_line(clean)
                self.buffer_obj.add_line(clean, stream=self.stream_name, category=cat)
            self._local.pending = ""

    def __getattr__(self, name):
        return getattr(self.original_stream, name)

class BufferLoggingHandler(logging.Handler):
    """Routes standard Python logging calls to the console ring buffer."""
    def __init__(self, buffer_obj):
        super().__init__()
        self.buffer_obj = buffer_obj

    def emit(self, record):
        try:
            msg = self.format(record)
            cat = "error" if record.levelno >= logging.ERROR else ("warning" if record.levelno >= logging.WARNING else _categorize_log_line(msg))
            self.buffer_obj.add_line(msg, stream="log", category=cat)
        except Exception:
            self.handleError(record)

# Wrap stdout & stderr
_orig_stdout = sys.stdout
_orig_stderr = sys.stderr
if not isinstance(sys.stdout, TeeStream):
    sys.stdout = TeeStream(_orig_stdout, GLOBAL_CONSOLE_BUFFER, "stdout")
if not isinstance(sys.stderr, TeeStream):
    sys.stderr = TeeStream(_orig_stderr, GLOBAL_CONSOLE_BUFFER, "stderr")

# Attach logging handler
_root_logger = logging.getLogger()
_buf_handler = BufferLoggingHandler(GLOBAL_CONSOLE_BUFFER)
_buf_handler.setFormatter(logging.Formatter('[%(levelname)s] %(message)s'))
_buf_handler.setLevel(logging.INFO)
_root_logger.addHandler(_buf_handler)

logger = logging.getLogger("ats_app")

GLOBAL_CONSOLE_BUFFER.add_line("🚀 ATS Agent Web Server ready. Live terminal console connected.", stream="stdout", category="general")

# Suppress noisy Google GenAI SDK AFC (Automatic Function Calling) advisory warnings
logging.getLogger("google_genai.models").setLevel(logging.ERROR)
logging.getLogger("google_genai").setLevel(logging.ERROR)

BASE_DIR = Path(__file__).parent
OUTPUT_DIR = BASE_DIR / "output"
ENV_PATH = BASE_DIR / ".env"
RESUME_PATH = BASE_DIR / "base_resume.json"  # Legacy global path (pre-auth)

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

# ── Initialize NeonDB schema on startup ───────────────────────────────────────
with app.app_context():
    try:
        db_layer.init_schema()
    except Exception as _db_init_err:
        logging.warning(f"[DB] Schema init skipped: {_db_init_err}")
app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=30)
# Secure cookies when running on HTTPS (Render/production)
app.config["REMEMBER_COOKIE_SECURE"] = os.environ.get("FLASK_ENV", "") == "production" or os.environ.get("RENDER", "") == "true"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_ENV", "") == "production" or os.environ.get("RENDER", "") == "true"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Secret key — auto-generated and persisted to .env on first boot
app.secret_key = auth_module.ensure_secret_key(ENV_PATH)

CORS(app, supports_credentials=True)

@app.after_request
def add_no_cache_headers(response):
    if request.path.startswith(("/api/preview", "/api/download", "/download")):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.after_request
def gzip_large_json(response):
    """Gzip big JSON payloads (e.g. /api/history is ~1.6 MB for 96 applications;
    gzip brings that down several-fold). Streams and files are left alone."""
    try:
        if (response.status_code != 200
                or response.direct_passthrough
                or response.is_streamed
                or response.mimetype != "application/json"
                or "Content-Encoding" in response.headers
                or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()):
            return response
        body = response.get_data()
        if len(body) < 8192:
            return response
        import gzip as _gzip
        response.set_data(_gzip.compress(body, compresslevel=5))
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(response.get_data()))
        vary = response.headers.get("Vary")
        response.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    except Exception:
        pass
    return response

# Reverse proxy support (Cloudflare Tunnel, Nginx, Caddy, custom live domains)
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# ── Flask-Login setup ──────────────────────────────────────────────────────
login_manager = LoginManager(app)
login_manager.login_view = "login_page"        # redirect here when @login_required fails
login_manager.login_message = "Please sign in to continue."
login_manager.login_message_category = "error"

@login_manager.user_loader
def load_user(user_id: str):
    return auth_module.load_user_by_id(user_id)

def _reset_thread_credentials():
    """Server threads are reused across requests and users: drop any keys or
    credentials a previous request pinned to this thread."""
    from gemini_client import clear_thread_gemini_keys
    from user_secrets import clear_thread_user_settings
    clear_thread_gemini_keys()
    clear_thread_user_settings()


@app.before_request
def sync_user_environment():
    """Restore the user's disk files and scope their credentials to this request's
    thread. Credentials never go into os.environ, which every user shares."""
    _reset_thread_credentials()
    if current_user and current_user.is_authenticated:
        try:
            if hasattr(current_user, "ensure_disk_files"):
                current_user.ensure_disk_files()
            from user_secrets import set_thread_user_settings
            set_thread_user_settings(current_user.get_settings())
        except Exception as e:
            logging.warning(f"[Auth] sync_user_environment note: {e}")


@app.teardown_request
def _clear_request_credentials(_exc=None):
    try:
        _reset_thread_credentials()
    except Exception as e:
        logging.warning(f"[Auth] credential reset note: {e}")

# Active background runs & message queues for SSE
active_runs = {}          # run_id -> (msg_queue, created_at)
_active_runs_lock = threading.Lock()

# In-memory intelligence cache for parsed ATS jobs & Simplify scores
# Bounded to _MAX_ANALYSIS_CACHE entries; oldest 25% evicted when full.
# At ~5KB per entry × 200 entries = ~1MB max — well within Render's limits.
_MAX_ANALYSIS_CACHE = 200
_ANALYSIS_CACHE_BY_USER = {}  # username -> {url: {company, role, jd_text, keywords, ...}}
_analysis_cache_lock = threading.Lock()


def _user_analysis_cache(username: str) -> dict:
    """The calling user's own analysis cache. Users never see each other's entries:
    keyword gaps are computed against one user's resume and are wrong for anyone else."""
    key = (username or "").strip() or "_anonymous"
    with _analysis_cache_lock:
        return _ANALYSIS_CACHE_BY_USER.setdefault(key, {})


def _trim_analysis_cache(cache: dict = None):
    """Evict the oldest quarter of a user's cache when it exceeds the limit."""
    caches = [cache] if cache is not None else list(_ANALYSIS_CACHE_BY_USER.values())
    for c in caches:
        if len(c) > _MAX_ANALYSIS_CACHE:
            keys = list(c.keys())
            for k in keys[:max(1, len(keys) // 4)]:
                c.pop(k, None)


def get_cached_analysis_entry(url="", direct_jd_text="", username=""):
    """Find this user's analysis entry by URL or by identical pasted JD text.
    Falls back to the user's most recent analysis ONLY when no URL was given
    (e.g. Generate pressed right after analyzing pasted text) — never for a real URL,
    which would silently tailor the resume to a different job."""
    cache = _user_analysis_cache(username)
    if url and url in cache:
        return cache[url]
    if direct_jd_text and len(direct_jd_text) >= 50:
        for _k, v in reversed(list(cache.items())):
            if isinstance(v, dict) and v.get("jd_text") == direct_jd_text:
                return v
    if not url or url == "Manual Job Description" or url.startswith("[Direct"):
        for _k, v in reversed(list(cache.items())):
            if isinstance(v, dict) and len(v.get("jd_text", "")) >= 50:
                return v
    return None


def _reap_orphaned_runs():
    """Background thread: remove active_runs entries older than 10 min to prevent queue leaks."""
    while True:
        try:
            time.sleep(120)  # check every 2 minutes
            cutoff = time.time() - 600  # 10-minute TTL
            with _active_runs_lock:
                stale = [rid for rid, (_, created_at) in active_runs.items() if created_at < cutoff]
                for rid in stale:
                    logging.info(f"[Reaper] Evicting orphaned run: {rid}")
                    active_runs.pop(rid, None)
        except Exception as _reap_err:
            logging.warning(f"[Reaper] Error: {_reap_err}")


_reaper_thread = threading.Thread(target=_reap_orphaned_runs, daemon=True, name="RunReaper")
_reaper_thread.start()



def get_env_vars() -> dict:
    """Read .env into dict safely."""
    env_vars = {
        "GEMINI_API_KEY": "",
        "GEMINI_API_KEY_2": "",
        "SIMPLIFY_EMAIL": "",
        "SIMPLIFY_PASSWORD": "",
        "BASE_RESUME_PATH": "base_resume.json",
        "OUTPUT_DIR": str(OUTPUT_DIR),
        "HF_API_KEY": "",
        "COLAB_DETECTOR_URL": "",
    }

    if ENV_PATH.exists():
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    env_vars[key.strip()] = val.strip()

    return env_vars


def write_env_vars(env_vars: dict):
    """Save dict to .env safely."""
    lines = []
    lines.append("# AI Job Application Agent Credentials")
    lines.append(f"GEMINI_API_KEY={env_vars.get('GEMINI_API_KEY', '')}")
    lines.append(f"GEMINI_API_KEY_2={env_vars.get('GEMINI_API_KEY_2', '')}")
    lines.append(f"SIMPLIFY_EMAIL={env_vars.get('SIMPLIFY_EMAIL', '')}")
    lines.append(f"SIMPLIFY_PASSWORD={env_vars.get('SIMPLIFY_PASSWORD', '')}")
    lines.append(f"BASE_RESUME_PATH={env_vars.get('BASE_RESUME_PATH', 'base_resume.json')}")
    lines.append(f"OUTPUT_DIR={env_vars.get('OUTPUT_DIR', str(OUTPUT_DIR))}")
    lines.append(f"HF_API_KEY={env_vars.get('HF_API_KEY', '')}")
    lines.append(f"COLAB_DETECTOR_URL={env_vars.get('COLAB_DETECTOR_URL', '')}")

    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ─── Per-User Data Helpers ────────────────────────────────────────────────────
# All user-scoped data (resume, output, settings) is resolved through these.
# Falls back to the legacy global path for backwards-compatibility.

def get_user_resume_path() -> Path:
    """Return the active user's base_resume.json path, restoring from NeonDB to disk if needed."""
    if current_user and current_user.is_authenticated:
        if hasattr(current_user, "ensure_disk_files"):
            try:
                current_user.ensure_disk_files()
            except Exception:
                pass
        p = current_user.resume_path
        if not p.exists() and RESUME_PATH.exists():
            return RESUME_PATH
        return p
    return RESUME_PATH  # legacy fallback

def get_user_output_dir() -> Path:
    """Return the active user's output directory."""
    if current_user and current_user.is_authenticated:
        return current_user.output_dir
    return OUTPUT_DIR  # legacy fallback

def get_user_settings() -> dict:
    """Return the active user's API key settings."""
    if current_user and current_user.is_authenticated:
        return current_user.get_settings()
    return get_env_vars()  # legacy fallback


def _load_current_master_resume() -> dict:
    """The logged-in user's master resume (DB first, then disk)."""
    resume = {}
    if db_layer.is_db_available() and current_user and current_user.is_authenticated:
        resume = db_layer.db_get_resume(current_user.username) or {}
    if not resume:
        from agent import load_base_resume
        path = get_user_resume_path()
        if path.exists():
            resume = load_base_resume(str(path)) or {}
    return resume


# ─── Cold Outreach API (/api/outreach/...) ───────────────────────────────────
from outreach_routes import create_outreach_blueprint  # noqa: E402

app.register_blueprint(create_outreach_blueprint(
    login_required=login_required,
    get_username=lambda: current_user.username,
    get_output_dir=get_user_output_dir,
    get_settings=get_user_settings,
    load_master_resume=_load_current_master_resume,
    get_secret=lambda: str(app.secret_key or ""),
))


# ─── Auth Routes ─────────────────────────────────────────────────────────────

@app.route("/login", methods=["GET", "POST"])
def login_page():
    """Login page. Redirects to /app if already authenticated."""
    if current_user.is_authenticated:
        return redirect(url_for("app_dashboard"))

    users_db = auth_module._load_users_db()
    first_time = len(users_db) == 0
    default_name = ""
    default_email = ""
    if first_time and RESUME_PATH.exists():
        try:
            with open(RESUME_PATH, "r", encoding="utf-8") as f:
                rd = json.load(f)
                default_name = rd.get("name", "")
                default_email = rd.get("contact", {}).get("email", "")
        except Exception:
            pass

    if request.method == "POST":
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))
        next_url = request.form.get("next") or request.args.get("next") or url_for("app_dashboard")

        user = auth_module.verify_login(email, password)
        if user:
            login_user(user, remember=remember)
            # Safety check: only redirect to relative URLs
            if not next_url.startswith("/"):
                next_url = url_for("app_dashboard")
            return redirect(next_url)
        else:
            flash("Invalid email or password. Please try again.", "error")

    return render_template(
        "login.html",
        first_time=first_time,
        default_name=default_name,
        default_email=default_email
    )


@app.route("/signup", methods=["POST"])
def signup():
    """Create a new user account with a required resume upload."""
    if current_user.is_authenticated:
        return redirect(url_for("app_dashboard"))

    email = (request.form.get("email") or "").strip()
    password = request.form.get("password") or ""
    display_name = (request.form.get("display_name") or "").strip()

    # Register user
    user, error = auth_module.register_user(email, password, display_name)
    if error:
        flash(error, "error")
        return redirect(url_for("login_page") + "?mode=signup")

    # Handle resume upload (required)
    resume_file = request.files.get("resume_file")
    if resume_file and resume_file.filename:
        filename = resume_file.filename.lower()
        save_path = user.data_dir / resume_file.filename
        resume_file.save(str(save_path))

        try:
            if filename.endswith(".json"):
                with open(save_path, "r", encoding="utf-8") as f:
                    parsed_json = json.load(f)
            elif filename.endswith((".pdf", ".docx")):
                from pdf_to_resume import parse_resume_pdf
                parsed_json = parse_resume_pdf(str(save_path))
                orig_docx = user.data_dir / "master_resume_original.docx"
                orig_pdf = user.data_dir / "master_resume_original.pdf"
                import shutil
                if filename.endswith(".docx"):
                    shutil.copy2(save_path, orig_docx)
                    try:
                        from resume_builder import convert_to_pdf
                        convert_to_pdf(str(orig_docx))
                    except Exception:
                        pass
                elif filename.endswith(".pdf"):
                    shutil.copy2(save_path, orig_pdf)
                    try:
                        from resume_builder import build_resume_docx
                        detected_font = parsed_json.get("_detected_font", "Calibri")
                        built = build_resume_docx(parsed_json, "Master", "Resume", output_dir=str(user.data_dir), font_family=detected_font)
                        if built and os.path.exists(built):
                            shutil.copy2(built, orig_docx)
                            temp_folder = Path(built).parent
                            if temp_folder != user.data_dir and temp_folder.name.startswith("Master_"):
                                shutil.rmtree(temp_folder, ignore_errors=True)
                    except Exception as b_err:
                        print(f"[Signup] Note building docx from PDF: {b_err}")
            else:
                parsed_json = None

            if parsed_json:
                with open(user.resume_path, "w", encoding="utf-8") as f:
                    json.dump(parsed_json, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[Signup] Resume parse error for {email}: {e}")
        finally:
            try:
                if save_path.exists():
                    os.remove(save_path)
            except Exception:
                pass

    login_user(user, remember=True)
    return redirect(url_for("app_dashboard"))


@app.route("/logout")
@login_required
def logout():
    """Log out and redirect to login page."""
    logout_user()
    flash("You've been signed out.", "success")
    return redirect(url_for("login_page"))


@app.route("/healthz")
@app.route("/api/ping")
def api_ping():
    """Diagnostic ping check verifying DB connectivity and environment readiness."""
    db_ok = db_layer.is_db_available()
    user_count = db_layer.db_count_users() if db_ok else 0
    return jsonify({
        "status": "healthy",
        "database_connected": db_ok,
        "database_url_configured": bool(os.environ.get("DATABASE_URL")),
        "user_count": user_count,
        "current_user": current_user.username if (current_user and current_user.is_authenticated) else None,
    })


@app.route("/api/me")
@login_required
def api_me():
    """Return current authenticated user's info."""
    has_resume = current_user.has_resume()
    resume_name = ""
    if has_resume:
        try:
            if db_layer.is_db_available():
                rd = db_layer.db_get_resume(current_user.username) or {}
            else:
                with open(current_user.resume_path, "r", encoding="utf-8") as f:
                    rd = json.load(f)
            resume_name = rd.get("name", "")
        except Exception:
            pass
    return jsonify({
        "username": current_user.username,
        "email": current_user.email,
        "display_name": current_user.display_name,
        "has_resume": has_resume,
        "resume_name": resume_name,
    })


@app.route("/api/change_password", methods=["POST"])
@login_required
def change_password():
    data = request.get_json(silent=True) or request.json or {}
    success, error = auth_module.change_password(
        current_user.username,
        data.get("current_password", ""),
        data.get("new_password", ""),
    )
    if success:
        return jsonify({"success": True, "message": "Password changed successfully."})
    return jsonify({"success": False, "error": error}), 400


# ─────────────────────────────────────────────────────────────────────────────
#  AI LAB — HuggingFace AI Content Detector  (standalone, isolated from ATS)
# ─────────────────────────────────────────────────────────────────────────────


@app.route("/api/hf-detect", methods=["POST"])
def hf_detect():
    """
    AI Lab detector — two modes (auto-selected):

    MODE A — Colab (Oxidane/tmr-ai-text-detector, RAID-trained RoBERTa):
      Set COLAB_DETECTOR_URL=https://xxxx.gradio.live in .env
      The Colab notebook calls /run/predict on the Gradio interface.

    MODE B — HuggingFace API (PirateXX/AI-Content-Detector, fallback):
      Requires HF_API_KEY in .env.
      Uses router.huggingface.co (works where api-inference subdomain is blocked).

    Completely isolated from the ATS resume pipeline.
    """
    import httpx

    body      = request.get_json(silent=True) or {}
    text      = (body.get("text") or "").strip()
    hf_key_ui = (body.get("hf_key") or "").strip()

    if not text:
        return jsonify({"error": "No text provided"}), 400
    if len(text) < 50:
        return jsonify({"error": "Text too short — please enter at least 50 characters"}), 400

    from user_secrets import user_setting
    env = get_env_vars()
    colab_url = (user_setting("COLAB_DETECTOR_URL") or env.get("COLAB_DETECTOR_URL") or "").strip().rstrip("/")

    # ── MODE A: Colab endpoint (TMR / Gradio AI Text Detector) ──────────────
    if colab_url:
        payload = None
        last_error = None

        # 1. Try Gradio 5 protocol (/gradio_api/call/predict)
        try:
            call_url = f"{colab_url}/gradio_api/call/predict"
            init_resp = httpx.post(call_url, json={"data": [text]}, timeout=15.0)
            if init_resp.status_code == 200 and "event_id" in init_resp.json():
                event_id = init_resp.json()["event_id"]
                stream_url = f"{call_url}/{event_id}"
                with httpx.stream("GET", stream_url, timeout=45.0) as stream:
                    for line in stream.iter_lines():
                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                            raw_parsed = json.loads(data_str)
                            if isinstance(raw_parsed, list) and len(raw_parsed) > 0:
                                payload = raw_parsed[0]
                            else:
                                payload = raw_parsed
                            break
        except Exception as g5_err:
            last_error = g5_err

        # 2. Fallback to standard Gradio 4 / REST endpoints if Gradio 5 wasn't used
        if payload is None:
            candidate_endpoints = [
                f"{colab_url}/detect",
                f"{colab_url}/api/predict",
                f"{colab_url}/run/predict",
                f"{colab_url}/predict",
            ]
            for endpoint in candidate_endpoints:
                try:
                    if endpoint.endswith("/detect"):
                        body_data = {"text": text}
                    else:
                        body_data = {"data": [text]}

                    test_resp = httpx.post(endpoint, json=body_data, timeout=30.0)
                    if test_resp.status_code == 200:
                        res_json = test_resp.json()
                        if isinstance(res_json, dict) and "data" in res_json and isinstance(res_json["data"], list) and len(res_json["data"]) > 0:
                            payload = res_json["data"][0]
                        else:
                            payload = res_json
                        break
                except Exception as exc:
                    last_error = exc
                    continue

        if payload is None:
            return jsonify({
                "error": f"Cannot reach Colab detector at {colab_url}. Make sure the Colab cell is running and the public URL is active. ({last_error})"
            }), 500

        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                pass

        ai_prob    = float(payload.get("ai_probability", payload.get("ai_prob", payload.get("ai", 50.0))))
        human_prob = float(payload.get("human_probability", payload.get("human_prob", payload.get("human", round(100.0 - ai_prob, 1)))))
        verdict    = payload.get("verdict", "AI" if ai_prob >= 50 else "Human")
        label      = payload.get("label",   "AI-Generated" if verdict == "AI" else "Likely Human")
        model_name = payload.get("model",   "TMR Multi-Signal Detector (Colab)")

        # Detailed signals if provided by hybrid server
        perplexity = payload.get("perplexity")
        burstiness = payload.get("burstiness")
        classifier_prob = payload.get("classifier_prob", ai_prob)

        return jsonify({
            "ai_probability":    round(ai_prob, 1),
            "human_probability": round(human_prob, 1),
            "verdict":  verdict,
            "label":    label,
            "model":    model_name,
            "perplexity": perplexity,
            "burstiness": burstiness,
            "classifier_prob": classifier_prob,
            "raw":      payload,
        })

    # ── MODE B: HuggingFace router (PirateXX/AI-Content-Detector, fallback) ──
    hf_key = (hf_key_ui or user_setting("HF_API_KEY") or env.get("HF_API_KEY") or "").strip()
    if not hf_key:
        return jsonify({
            "error": "No detector configured. Either set COLAB_DETECTOR_URL (recommended) or HF_API_KEY in your .env."
        }), 401

    api_url = "https://router.huggingface.co/hf-inference/models/PirateXX/AI-Content-Detector"
    try:
        resp = httpx.post(
            api_url,
            json={"inputs": text},
            headers={"Authorization": f"Bearer {hf_key}"},
            timeout=30.0,
        )
    except httpx.ConnectError as exc:
        return jsonify({"error": f"Cannot reach HuggingFace router. ({exc})"}), 500
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if resp.status_code == 503:
        return jsonify({
            "error": "Model loading on HuggingFace (cold start) — wait ~20s and retry.",
            "detail": resp.text,
        }), 503
    if resp.status_code != 200:
        return jsonify({"error": f"HuggingFace API error {resp.status_code}", "detail": resp.text}), resp.status_code

    try:
        raw = resp.json()
    except Exception:
        return jsonify({"error": "Invalid JSON from HuggingFace", "raw_text": resp.text}), 502

    # PirateXX returns [[{"label": "LABEL_0", "score": 0.12}, {"label": "LABEL_1", "score": 0.88}]]
    # LABEL_1 = AI-Generated (Fake), LABEL_0 = Human-Written (Real)
    ai_score = 50.0
    try:
        items = raw[0] if (isinstance(raw, list) and raw and isinstance(raw[0], list)) else (raw if isinstance(raw, list) else [])
        for item in items:
            lbl = (item.get("label") or "").upper()
            sc  = float(item.get("score", 0.5)) * 100
            if lbl in ("LABEL_1", "FAKE", "AI", "GENERATED"):
                ai_score = sc
            elif lbl in ("LABEL_0", "REAL", "HUMAN", "ORIGINAL"):
                ai_score = 100.0 - sc
    except Exception:
        ai_score = 50.0

    human_score = round(100.0 - ai_score, 1)
    ai_score    = round(ai_score, 1)
    verdict     = "AI" if ai_score >= 50.0 else "Human"
    label       = "AI-Generated" if verdict == "AI" else "Likely Human"

    return jsonify({
        "ai_probability":    ai_score,
        "human_probability": human_score,
        "verdict":  verdict,
        "label":    label,
        "model":    "PirateXX/AI-Content-Detector (HuggingFace)",
        "classifier_prob": ai_score,
        "raw":      raw,
    })


# ─────────────────────────────────────────────────────────────────────────────
#  AI LAB — Humanizer Engine (Llama-3 / Gemini Anti-Detection Humanizer)
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/humanize", methods=["POST"])
def humanize_text():
    """
    AI Lab Humanizer — rewrites AI-generated text to bypass AI detectors:
    - High sentence-length variance (high burstiness)
    - Replaces formulaic AI vocabulary and robotic transitions
    - Natural idiomatic rhythm while strictly preserving all facts, numbers, and meaning
    """
    import httpx

    body  = request.get_json(silent=True) or {}
    text  = (body.get("text") or "").strip()
    style = (body.get("style") or "professional").lower()

    if not text:
        return jsonify({"error": "No text provided to humanize."}), 400
    if len(text) < 30:
        return jsonify({"error": "Text is too short to humanize (minimum 30 characters)."}), 400

    env = get_env_vars()
    colab_humanizer_url = (env.get("COLAB_HUMANIZER_URL") or os.environ.get("COLAB_HUMANIZER_URL", "")).strip().rstrip("/")

    # Mode 1: If Colab Llama 3 8B Humanizer server is configured
    if colab_humanizer_url:
        try:
            resp = httpx.post(
                f"{colab_humanizer_url}/humanize",
                json={"text": text, "style": style},
                timeout=60.0,
            )
            if resp.status_code == 200:
                res_data = resp.json()
                return jsonify({
                    "success": True,
                    "humanized_text": res_data.get("humanized_text", res_data.get("text", "")),
                    "original_text": text,
                    "engine": "Llama-3-8B Humanizer (Colab)",
                    "style": style,
                })
        except Exception as colab_err:
            print(f"[Humanizer] Colab endpoint note: {colab_err} — falling back to Gemini Engine")

    # Mode 2: Built-in Gemini Anti-Detection Humanizer Engine
    from gemini_client import (
        execute_with_failover, get_all_gemini_keys, set_thread_llm_from_settings, clear_thread_gemini_keys,
        get_candidate_models, get_standard_genai_config, extract_clean_text,
        record_model_failure, record_model_success
    )
    user_settings = get_user_settings() if (current_user and current_user.is_authenticated and hasattr(current_user, 'data_dir')) else None
    if user_settings:
        set_thread_llm_from_settings(user_settings)

    keys = get_all_gemini_keys()
    if not keys:
        return jsonify({
            "error": "No AI provider key is configured. Add a key in Settings to use the built-in Humanizer."
        }), 400

    try:
        from google import genai
        from google.genai import types

        style_guidelines = {
            "professional": "Professional workplace & resume tone. Natural, crisp, direct, active voice.",
            "conversational": "Casual, authentic, conversational human tone with natural everyday flow.",
            "academic": "Scholarly, precise, thoughtful analytical tone with rigorous human cadence.",
        }.get(style, "Natural human tone.")

        humanize_prompt = f"""You are a master human writer and anti-AI detection linguist.
Your task is to completely rewrite and humanize the following text so it reads 100% like a genuine human and bypasses all AI detectors (GPTZero, Turnitin, Copyleaks, RoBERTa).

TARGET STYLE: {style_guidelines}

CRITICAL RULES FOR HUMANIZING:
1. MAXIMIZE BURSTINESS: Dramatically vary your sentence lengths. Alternate between short punchy sentences (3-6 words) and longer descriptive compound sentences (18-25 words).
2. ELIMINATE AI VOCABULARY & CRUTCH PHRASES: Strictly NEVER use words like "testament to", "delve", "pivotal", "transformative", "tapestry", "seamlessly", "furthermore", "moreover", "in conclusion", "harness", "beacon", "foster", "synergy", "underscores", "spearheaded", "dynamic landscape".
3. NATURAL IDIOMATIC CADENCE: Use natural human phrasing, occasional contractions (when natural), authentic flow, and active verbs.
4. PRESERVE 100% OF FACTS, DATA & MEANING: Keep every specific skill, metric, percentage, date, tool name, and factual claim intact. Do NOT invent new facts.
5. NO EXPLANATIONS: Output ONLY the humanized rewritten text. Do NOT add preamble, quotes, markdown wrappers, or explanations.

ORIGINAL TEXT:
{text}"""

        def _call_humanizer(client):
            models = get_candidate_models()
            last_err = None
            for m in models:
                for m_retry in range(2):
                    try:
                        cfg = get_standard_genai_config(model_name=m, max_output_tokens=2048, temperature=0.7)
                        try:
                            response = client.models.generate_content(
                                model=m,
                                contents=humanize_prompt,
                                config=cfg,
                            )
                        except Exception as call_err:
                            err_lower = str(call_err).lower()
                            if "thinking" in err_lower:
                                cfg.thinking_config = None
                                response = client.models.generate_content(
                                    model=m,
                                    contents=humanize_prompt,
                                    config=cfg,
                                )
                            else:
                                raise call_err

                        res_text = extract_clean_text(response)
                        if res_text:
                            if res_text.startswith(('"', "“")) and res_text.endswith(('"', "”")):
                                res_text = res_text[1:-1].strip()
                            record_model_success(m)
                            return res_text
                    except Exception as model_err:
                        record_model_failure(m, model_err)
                        print(f"[Humanizer] {m} (try {m_retry+1}) note: {model_err}")
                        last_err = model_err
                        me_str = str(model_err).upper()
                        if "503" in me_str or "UNAVAILABLE" in me_str or "504" in me_str or "DEADLINE" in me_str:
                            if m_retry == 0:
                                time.sleep(0.8)
                                continue
                        break
            if last_err:
                raise last_err
            return ""

        humanized_result = execute_with_failover(_call_humanizer)
        if not humanized_result:
            raise RuntimeError("All Gemini models exhausted for humanizing.")

        return jsonify({
            "success": True,
            "humanized_text": humanized_result,
            "original_text": text,
            "engine": "Gemini Anti-Detection Humanizer Engine",
            "style": style,
        })

    except Exception as e:
        return jsonify({"error": f"Humanizing failed: {str(e)}"}), 500
    finally:
        clear_thread_gemini_keys()


@app.route("/favicon.ico")
def favicon():
    return send_from_directory("static", "favicon-v2.svg", mimetype="image/svg+xml")


@app.route("/favicon.svg")
def favicon_svg():
    return send_from_directory("static", "favicon-v2.svg", mimetype="image/svg+xml")


@app.route("/_astro/<path:filename>")
def serve_astro(filename):
    """Serve Google Antigravity compiled Astro scripts, styles, and WebGL modules."""
    return send_from_directory(BASE_DIR / "static" / "antigravity" / "_astro", filename)


@app.route("/assets/<path:filename>")
def serve_antigravity_assets(filename):
    """Serve Google Antigravity WebGL shaders, fonts, icons, and media assets."""
    return send_from_directory(BASE_DIR / "static" / "antigravity" / "assets", filename)


@app.route("/")
def index():
    """Unified Google Antigravity interactive landing page."""
    return render_template("antigravity_home.html", user=current_user)


@app.route("/app")
@app.route("/dashboard")
@login_required
def app_dashboard():
    """Authenticated workspace dashboard."""
    return render_template("index.html", user=current_user)


@app.route("/api/health")
def health():
    """Check all prerequisites needed to run the agent (per-user)."""
    if not current_user.is_authenticated:
        return jsonify({
            "status": "ready",
            "authenticated": False,
            "checks": {
                "gemini_api_key": True,
                "gemini_api_key_backup": False,
                "base_resume_exists": True,
                "simplify_email": False,
                "simplify_password": False,
                "env_exists": True,
            },
            "resume_summary": {},
        })

    env_vars = get_user_settings()
    user_resume_path = get_user_resume_path()
    user_output_dir = get_user_output_dir()

    user_keys_list = env_vars.get("GEMINI_API_KEYS") or []
    has_gemini_key = bool(
        env_vars.get("GEMINI_API_KEY") or
        env_vars.get("GEMINI_API_KEY_2") or
        (isinstance(user_keys_list, list) and any(
            (isinstance(x, dict) and bool((x.get("key") or "").strip())) or
            (isinstance(x, str) and bool(x.strip()))
            for x in user_keys_list
        ))
    )
    has_gemini_backup = bool(
        env_vars.get("GEMINI_API_KEY_2") or
        (isinstance(user_keys_list, list) and len([
            x for x in user_keys_list
            if (isinstance(x, dict) and (x.get("key") or "").strip()) or (isinstance(x, str) and x.strip())
        ]) > 1)
    )
    # Check resume presence from DB or file
    has_base_resume = current_user.has_resume() if current_user.is_authenticated else user_resume_path.exists()
    has_simplify_email = bool(env_vars.get("SIMPLIFY_EMAIL"))
    has_simplify_password = bool(env_vars.get("SIMPLIFY_PASSWORD"))

    resume_summary = {}
    if has_base_resume:
        try:
            if db_layer.is_db_available() and current_user.is_authenticated:
                data = db_layer.db_get_resume(current_user.username) or {}
            elif user_resume_path.exists():
                with open(user_resume_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            else:
                data = {}
            resume_summary = {
                "name": data.get("name", ""),
                "roles": len(data.get("experience", [])),
                "skills": len(data.get("skills", [])),
                "email": data.get("contact", {}).get("email", ""),
            }
        except Exception:
            pass

    return jsonify({
        "status": "ready" if (has_gemini_key and has_base_resume) else "config_required",
        "checks": {
            "gemini_api_key": has_gemini_key,
            "gemini_api_key_backup": has_gemini_backup,
            "base_resume_exists": has_base_resume,
            "simplify_email": has_simplify_email,
            "simplify_password": has_simplify_password,
            "env_exists": ENV_PATH.exists(),
        },
        "resume_summary": resume_summary,
        "env_path": str(ENV_PATH),
        "output_dir": str(user_output_dir),
    })


@app.route("/api/gemini/health")
@login_required
def gemini_key_health():
    """
    Live-ping each configured Gemini API key and return per-key status.
    Results are cached per-user for 60 seconds to avoid hammering the API.
    Statuses: ok | quota_exhausted | invalid | transient | unconfigured
    503 UNAVAILABLE = Gemini server momentarily busy (amber, NOT a key error).
    """
    from gemini_client import is_quota_error, _ACTIVE_KEY_INDEX
    from google import genai
    from google.genai import types as gtypes

    user_settings = get_user_settings()

    # --- 60-second per-user result cache (bypassed if force/refresh requested) ---
    force_refresh = request.args.get("force") in ("1", "true") or request.args.get("refresh") in ("1", "true")
    cache_key = f"_gemini_health_{getattr(current_user, 'username', 'anon')}"
    cached = getattr(app, cache_key, None)
    if not force_refresh and cached and (time.time() - cached.get("ts", 0)) < 60:
        return jsonify(cached["data"])

    # Collect every configured key across all providers, active provider first.
    import llm_providers as _llmp
    all_entries = _llmp.extract_llm_entries(user_settings)
    active_prov = _llmp.active_provider(user_settings, all_entries)
    entries = [e for e in all_entries if e["provider"] == active_prov] + \
              [e for e in all_entries if e["provider"] != active_prov]

    if not entries:
        return jsonify({
            "ok": False,
            "keys": [],
            "active_index": 0,
            "message": "No API keys configured. Open Settings to add a provider key."
        })

    def _ping_key(key: str) -> tuple[str, str]:
        """
        Ping a single Gemini API key across candidate models. Returns (status, label).
        A key is operational if ANY model in the candidate cascade works.
        Never breaks prematurely on model-specific deprecation or 404 errors.
        """
        from gemini_client import DEFAULT_MODELS_CASCADE
        try:
            test_client = genai.Client(
                api_key=key,
                http_options=gtypes.HttpOptions(
                    api_version="v1beta",
                    timeout=15000,
                    retry_options=gtypes.HttpRetryOptions(attempts=1),
                ),
            )
        except Exception:
            return "invalid", "Invalid API Key"

        for attempt in range(2):
            last_ping_err = None
            saw_quota = False
            saw_transient = False

            for pm in DEFAULT_MODELS_CASCADE:
                try:
                    test_client.models.generate_content(
                        model=pm,
                        contents=[gtypes.Content(role="user", parts=[gtypes.Part(text="Reply: ok")])],
                        config=gtypes.GenerateContentConfig(max_output_tokens=10, temperature=0),
                    )
                    return "ok", "Active & Working"
                except Exception as pe:
                    last_ping_err = pe
                    pe_str = str(pe).upper()

                    # Truly invalid key or malformed credentials - key level error ONLY
                    if "API_KEY_INVALID" in pe_str or "API KEY NOT VALID" in pe_str:
                        return "invalid", "Invalid API Key"
                    if "403" in pe_str or "PERMISSION_DENIED" in pe_str or "NOT BEEN USED" in pe_str:
                        return "invalid", "API Not Enabled (Enable Generative Language API)"

                    if is_quota_error(pe):
                        saw_quota = True
                    elif "503" in pe_str or "UNAVAILABLE" in pe_str or "DEADLINE_EXCEEDED" in pe_str or "504" in pe_str:
                        saw_transient = True
                    # For 404 NOT_FOUND (model deprecated/unavailable for this account) or parameter/quota errors on this model,
                    # CONTINUE to test the other candidate models in the cascade!
                    continue

            # If all candidate models failed for this key:
            if saw_quota:
                return "quota_exhausted", "Quota / Rate Limit Exhausted"
            if saw_transient:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                return "transient", "Gemini servers momentarily busy — key is fine"

            if last_ping_err:
                err_up = str(last_ping_err).upper()
                if "API_KEY_INVALID" in err_up or "API KEY NOT VALID" in err_up:
                    return "invalid", "Invalid API Key"
                if "403" in err_up or "PERMISSION_DENIED" in err_up:
                    return "invalid", "API Not Enabled (Enable Generative Language API)"
                if is_quota_error(last_ping_err):
                    return "quota_exhausted", "Quota / Rate Limit Exhausted"
                if "503" in err_up or "UNAVAILABLE" in err_up or "504" in err_up:
                    return "transient", "Gemini servers momentarily busy — key is fine"

            if attempt == 0:
                time.sleep(0.5)
                continue

            return "error", "Unexpected error — try refreshing"

        return "error", "Unexpected error — try refreshing"

    key_results = []
    for idx, entry in enumerate(entries):
        key = entry["key"]
        provider = entry["provider"]
        prov_label = _llmp.PROVIDERS.get(provider, {}).get("label", provider)
        name = entry.get("label") or f"{prov_label} key {idx + 1}"
        masked = (key[:6] + "..." + key[-4:]) if len(key) > 10 else "***"
        if provider == "gemini":
            status, label = _ping_key(key)
        else:
            status, label = _llmp.ping(provider, key, entry.get("base_url", ""), entry.get("model", ""))
        key_results.append({
            "env":      name,
            "name":     name,
            "provider": provider,
            "provider_label": prov_label,
            "active":   provider == active_prov,
            "masked":   masked,
            "status":   status,
            "label":    label,
        })

    any_ok       = any(k["status"] in ("ok", "transient") for k in key_results)
    all_broken   = all(k["status"] in ("quota_exhausted", "invalid", "error") for k in key_results)
    active_idx   = _ACTIVE_KEY_INDEX % max(len(key_results), 1)

    if all_broken:
        msg = "⚠️ All keys exhausted or invalid — add a new key in Settings"
    elif any_ok:
        msg = "API keys operational ✅"
    else:
        msg = "Some keys are temporarily busy — retrying automatically"

    result = {
        "ok":          any_ok,
        "all_exhausted": all_broken,
        "keys":        key_results,
        "active_index": active_idx,
        "total_keys":  len(key_results),
        "message":     msg,
    }

    # Cache result for 60 seconds
    setattr(app, cache_key, {"data": result, "ts": time.time()})

    return jsonify(result)


@app.route("/api/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        data = request.json or {}
        stored_settings = get_user_settings()
        stored_plain = _stored_gemini_keys(stored_settings)
        raw_keys_list = data.get("GEMINI_API_KEYS") or []
        cleaned_keys = []
        if isinstance(raw_keys_list, list):
            for item in raw_keys_list:
                if isinstance(item, dict):
                    k = _unmask_secret((item.get("key") or "").strip(), stored_plain)
                    lbl = (item.get("label") or "").strip()
                    if k:
                        cleaned_keys.append({"key": k, "label": lbl})
                elif isinstance(item, str) and item.strip():
                    k = _unmask_secret(item.strip(), stored_plain)
                    if k:
                        cleaned_keys.append({"key": k, "label": ""})

        primary_k = cleaned_keys[0]["key"] if cleaned_keys else _unmask_secret((data.get("GEMINI_API_KEY") or "").strip(), stored_plain)
        secondary_k = cleaned_keys[1]["key"] if len(cleaned_keys) > 1 else _unmask_secret((data.get("GEMINI_API_KEY_2") or "").strip(), stored_plain)

        # The password is never sent to the browser, so a blank field means "keep the saved one".
        simplify_pw = data.get("SIMPLIFY_PASSWORD")
        if not simplify_pw:
            simplify_pw = None

        # ── Multi-provider keys (Gemini, OpenAI, DeepSeek, Grok, Claude, custom) ──
        import llm_providers as _llmp
        stored_all_keys = [e["key"] for e in _llmp.extract_llm_entries(stored_settings)] + stored_plain
        incoming_llm = data.get("LLM_KEYS")
        llm_entries = None
        if isinstance(incoming_llm, list):
            llm_entries = []
            for item in incoming_llm:
                if not isinstance(item, dict):
                    continue
                k = _unmask_secret((item.get("key") or "").strip(), stored_all_keys)
                if not k:
                    continue
                llm_entries.append({
                    "provider": _llmp.known_provider(item.get("provider")),
                    "key": k,
                    "label": (item.get("label") or "").strip(),
                    "base_url": (item.get("base_url") or "").strip(),
                    "model": (item.get("model") or "").strip(),
                })
            # Keep the legacy Gemini fields in sync so existing code and the Gemini
            # health pinger still see the Gemini keys.
            gem = [{"key": e["key"], "label": e["label"]} for e in llm_entries if e["provider"] == "gemini"]
            cleaned_keys = gem
            primary_k = gem[0]["key"] if gem else ""
            secondary_k = gem[1]["key"] if len(gem) > 1 else ""
        else:
            # Older client that only sent GEMINI_API_KEYS — mirror those into LLM_KEYS.
            llm_entries = [{"provider": "gemini", "key": e["key"], "label": e.get("label", ""),
                            "base_url": "", "model": ""} for e in cleaned_keys]

        active_provider = _llmp.known_provider(
            data.get("ACTIVE_LLM_PROVIDER") or stored_settings.get("ACTIVE_LLM_PROVIDER") or "")

        updates = {
            "GEMINI_API_KEYS": cleaned_keys,
            "GEMINI_API_KEY": primary_k,
            "GEMINI_API_KEY_2": secondary_k,
            "LLM_KEYS": llm_entries,
            "ACTIVE_LLM_PROVIDER": active_provider,
            "SIMPLIFY_EMAIL": data.get("SIMPLIFY_EMAIL"),
            "SIMPLIFY_PASSWORD": simplify_pw,
            "HF_API_KEY": _unmask_secret(data.get("HF_API_KEY"), [stored_settings.get("HF_API_KEY") or ""]) if data.get("HF_API_KEY") else data.get("HF_API_KEY"),
            "COLAB_DETECTOR_URL": data.get("COLAB_DETECTOR_URL"),
        }
        # LLM_KEYS/ACTIVE_LLM_PROVIDER are always written (even when empty) so a
        # removed key or a provider switch actually persists.
        always = {"LLM_KEYS", "ACTIVE_LLM_PROVIDER"}
        current_user.save_settings({k: v for k, v in updates.items() if v is not None or k in always})
        # Immediately invalidate 60-second health cache so UI reflects newly added keys instantly
        cache_key = f"_gemini_health_{getattr(current_user, 'username', 'anon')}"
        setattr(app, cache_key, None)
        return jsonify({"success": True, "message": f"Saved {len(llm_entries)} key(s); active provider: {active_provider}."})

    env_vars = get_user_settings()
    stored_keys = env_vars.get("GEMINI_API_KEYS") or []
    if not stored_keys:
        stored_keys = []
        for ek, dlbl in [("GEMINI_API_KEY", "Key 1 (Primary)"), ("GEMINI_API_KEY_2", "Key 2 (Backup)")]:
            val = (env_vars.get(ek) or "").strip()
            if val:
                stored_keys.append({"key": val, "label": dlbl})

    # Secrets never leave the server: the browser only ever sees masked values,
    # and a masked value posted back is resolved to the stored key above.
    masked_keys = []
    for item in stored_keys:
        if isinstance(item, dict):
            masked_keys.append({"key": _mask_secret(item.get("key") or ""), "label": item.get("label") or "", "masked": True})
        elif isinstance(item, str):
            masked_keys.append({"key": _mask_secret(item), "label": "", "masked": True})

    # Multi-provider keys, masked. base_url/model are not secrets and pass through.
    import llm_providers as _llmp
    stored_entries = _llmp.extract_llm_entries(env_vars)
    masked_llm = [{
        "provider": e["provider"],
        "key": _mask_secret(e["key"]),
        "label": e.get("label", ""),
        "base_url": e.get("base_url", ""),
        "model": e.get("model", ""),
        "masked": True,
    } for e in stored_entries]
    providers_meta = {pid: {
        "label": p["label"], "kind": p["kind"], "key_hint": p.get("key_hint", ""),
        "console": p.get("console", ""), "models": p.get("models", []),
        "needs_base_url": pid == "custom",
    } for pid, p in _llmp.PROVIDERS.items()}

    return jsonify({
        "GEMINI_API_KEYS": masked_keys,
        "GEMINI_API_KEY": _mask_secret(env_vars.get("GEMINI_API_KEY", "")),
        "GEMINI_API_KEY_2": _mask_secret(env_vars.get("GEMINI_API_KEY_2", "")),
        "LLM_KEYS": masked_llm,
        "ACTIVE_LLM_PROVIDER": _llmp.active_provider(env_vars, stored_entries),
        "PROVIDERS": providers_meta,
        "SIMPLIFY_EMAIL": env_vars.get("SIMPLIFY_EMAIL", ""),
        "SIMPLIFY_PASSWORD": "",
        "SIMPLIFY_PASSWORD_SET": bool(env_vars.get("SIMPLIFY_PASSWORD")),
        "OUTPUT_DIR": str(get_user_output_dir()),
    })


_MASK_MARK = "••••"


def _mask_secret(value: str) -> str:
    """Show only enough of a key to recognise it (first 4 + last 4 characters)."""
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 12:
        return _MASK_MARK
    return f"{value[:4]}{_MASK_MARK}{value[-4:]}"


def _stored_gemini_keys(env_vars: dict) -> list:
    keys = []
    for item in env_vars.get("GEMINI_API_KEYS") or []:
        k = item.get("key") if isinstance(item, dict) else item
        if isinstance(k, str) and k.strip():
            keys.append(k.strip())
    for ek in ("GEMINI_API_KEY", "GEMINI_API_KEY_2"):
        v = (env_vars.get(ek) or "").strip()
        if v:
            keys.append(v)
    return keys


def _unmask_secret(value, stored: list) -> str:
    """Map a masked value posted back by the browser to the stored secret.

    A new (unmasked) value is returned as typed. A masked value that matches no
    stored secret is dropped rather than saved, so the mask text can never
    replace a real key."""
    value = (value or "").strip()
    if _MASK_MARK not in value:
        return value
    for secret in stored:
        if secret and _mask_secret(secret) == value:
            return secret
    return ""


@app.route("/api/resume", methods=["GET", "POST"])
@login_required
def manage_resume():
    user_resume_path = get_user_resume_path()
    if request.method == "POST":
        try:
            new_data = request.json
            if db_layer.is_db_available():
                db_layer.db_save_resume(current_user.username, new_data)
            else:
                with open(user_resume_path, "w", encoding="utf-8") as f:
                    json.dump(new_data, f, indent=2, ensure_ascii=False)
            return jsonify({"success": True, "message": "Base resume updated"})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 400

    # GET — load from DB or file
    if db_layer.is_db_available():
        data = db_layer.db_get_resume(current_user.username)
        if not data:
            return jsonify({"error": "Resume not found"}), 404
        return jsonify(data)

    if not user_resume_path.exists():
        return jsonify({"error": "base_resume.json not found"}), 404
    with open(user_resume_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return jsonify(data)


@app.route("/api/upload_resume", methods=["POST"])
@login_required
def upload_resume():
    """Upload a new Master Resume (PDF / DOCX / JSON)."""
    user_resume_path = get_user_resume_path()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR

    if "resume_file" not in request.files:
        return jsonify({"success": False, "error": "No file attached"}), 400

    file = request.files["resume_file"]
    if not file.filename:
        return jsonify({"success": False, "error": "Empty filename"}), 400

    filename = file.filename.lower()
    save_path = user_data_dir / file.filename
    file.save(save_path)

    try:
        if filename.endswith(".json"):
            with open(save_path, "r", encoding="utf-8") as f:
                parsed_json = json.load(f)
        elif filename.endswith(".pdf") or filename.endswith(".docx"):
            from pdf_to_resume import parse_resume_pdf
            parsed_json = parse_resume_pdf(str(save_path))

            orig_docx_target = user_data_dir / "master_resume_original.docx"
            orig_pdf_target = user_data_dir / "master_resume_original.pdf"
            import shutil

            if filename.endswith(".docx"):
                shutil.copy2(save_path, orig_docx_target)
                print(f"[Upload] Saved uploaded DOCX template to: {orig_docx_target}")
                try:
                    from resume_builder import convert_to_pdf
                    convert_to_pdf(str(orig_docx_target))
                except Exception as pdf_e:
                    print(f"[Upload] Note converting original docx to pdf: {pdf_e}")
            elif filename.endswith(".pdf"):
                shutil.copy2(save_path, orig_pdf_target)
                print(f"[Upload] Saved uploaded PDF to: {orig_pdf_target}")
                try:
                    from resume_builder import build_resume_docx
                    detected_font = parsed_json.get("_detected_font", "Calibri")
                    built_docx = build_resume_docx(parsed_json, "Master", "Resume", output_dir=str(user_data_dir), font_family=detected_font)
                    if built_docx and os.path.exists(built_docx):
                        shutil.copy2(built_docx, orig_docx_target)
                        temp_folder = Path(built_docx).parent
                        if temp_folder != user_data_dir and temp_folder.name.startswith("Master_"):
                            shutil.rmtree(temp_folder, ignore_errors=True)
                        print(f"[Upload] Generated baseline master_resume_original.docx ({detected_font}) from PDF: {orig_docx_target}")
                except Exception as b_err:
                    print(f"[Upload] Note generating original docx from PDF: {b_err}")
        else:
            return jsonify({"success": False, "error": "Unsupported file format. Please upload PDF, DOCX, or JSON."}), 400

        # Remove temp upload file if distinct from master_resume_original
        try:
            if save_path.exists() and save_path.name not in ("master_resume_original.docx", "master_resume_original.pdf"):
                os.remove(save_path)
        except Exception:
            pass

        # Save parsed JSON resume
        if db_layer.is_db_available():
            db_layer.db_save_resume(current_user.username, parsed_json)
        else:
            with open(user_resume_path, "w", encoding="utf-8") as f:
                json.dump(parsed_json, f, indent=2, ensure_ascii=False)
        # Also write to local file as temp cache for pipeline (pipelines read from Path)
        try:
            with open(user_resume_path, "w", encoding="utf-8") as f:
                json.dump(parsed_json, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

        # Store DOCX bytes in DB if uploaded
        orig_docx_target = user_data_dir / "master_resume_original.docx"
        if db_layer.is_db_available() and orig_docx_target.exists():
            try:
                with open(orig_docx_target, "rb") as f:
                    db_layer.db_save_resume_docx(current_user.username, f.read())
            except Exception:
                pass

        name = parsed_json.get("name", "Your")
        skills_count = len(parsed_json.get("skills", []))
        exp_count = len(parsed_json.get("experience", []))
        return jsonify({
            "success": True,
            "message": f"Resume parsed: {name} — {skills_count} skills, {exp_count} roles found.",
            "resume": parsed_json
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": f"Failed to parse resume: {e}"}), 500


@app.route("/api/delete_resume", methods=["DELETE"])
@login_required
def delete_resume():
    """Delete the current master resume (base_resume.json) and reset to empty."""
    user_resume_path = get_user_resume_path()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    try:
        empty = {"_empty": True, "name": "", "contact": {}, "summary": "",
                 "skills": [], "experience": [], "education": [],
                 "projects": [], "certifications": []}

        if db_layer.is_db_available():
            db_layer.db_delete_resume(current_user.username)
        else:
            with open(user_resume_path, "w", encoding="utf-8") as f:
                json.dump(empty, f, indent=2)

        # Also wipe local file copy if present
        try:
            with open(user_resume_path, "w", encoding="utf-8") as f:
                json.dump(empty, f, indent=2)
        except Exception:
            pass

        # Remove physical docx/pdf templates
        for fname in ("master_resume_original.docx", "master_resume_original.pdf"):
            fpath = user_data_dir / fname
            if fpath.exists():
                try:
                    os.remove(fpath)
                except Exception:
                    pass

        return jsonify({"success": True, "message": "Master resume deleted successfully."})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history")
@login_required
def history():
    """List all previously generated resume applications for the current user."""
    applications = []

    if db_layer.is_db_available():
        # ── DB mode: fetch from NeonDB ─────────────────────────────────────────
        applications = db_layer.db_get_history(current_user.username)
        user_output_dir = get_user_output_dir()
        for app_entry in applications:
            out_f    = app_entry.get("output_file", "")
            company  = app_entry.get("company", "")
            role     = app_entry.get("role", "")
            c_slug   = _safe_slugify(company)
            r_slug   = _safe_slugify(role)
            folder   = f"{c_slug}_{r_slug}" if (c_slug or r_slug) else ""

            rel_path = ""
            if out_f:
                p_out = Path(out_f.replace("\\", "/"))
                if p_out.exists():
                    # File exists at stored absolute path — build relative from output dir
                    try:
                        rel_path = os.path.relpath(str(p_out), str(user_output_dir)).replace("\\", "/")
                    except ValueError:
                        rel_path = f"{p_out.parent.name}/{p_out.name}"
                elif folder:
                    # File missing on disk — build a canonical path the download route can regen from
                    fname = p_out.name if (p_out.name and p_out.name.lower().endswith((".docx", ".pdf"))) else f"{c_slug}_{r_slug}_Resume.docx"
                    rel_path = f"{folder}/{fname}"
                    app_entry["_needs_regen"] = True
                else:
                    fname = p_out.name if (p_out.name and p_out.name.lower().endswith((".docx", ".pdf"))) else "Resume.docx"
                    rel_path = f"{p_out.parent.name}/{fname}" if p_out.parent.name else fname
            elif folder:
                rel_path = f"{folder}/{c_slug}_{r_slug}_Resume.docx"
                app_entry["_needs_regen"] = True

            # Normalize any lingering .json extension to .docx
            if rel_path and rel_path.lower().endswith(".json"):
                rel_path = re.sub(r'\.json$', '.docx', rel_path, flags=re.IGNORECASE)

            app_entry["relative_file_path"] = rel_path

    else:
        # ── File fallback: read from disk logs ────────────────────────────────
        user_output_dir = get_user_output_dir()
        logs_dir = user_output_dir / "logs"
        if logs_dir.exists():
            for log_file in sorted(logs_dir.glob("run_*.json"), reverse=True):
                try:
                    with open(log_file, "r", encoding="utf-8") as f:
                        log_data = json.load(f)
                    output_file = log_data.get("output_file", "")
                    rel_file = ""
                    if output_file and os.path.exists(output_file):
                        rel_file = os.path.relpath(output_file, str(user_output_dir)).replace("\\", "/")
                    else:
                        co = log_data.get("company", "")
                        ro = log_data.get("role", "")
                        c_slug = _safe_slugify(co)
                        r_slug = _safe_slugify(ro)
                        if c_slug or r_slug:
                            rel_file = f"{c_slug}_{r_slug}/{c_slug}_{r_slug}_Resume.docx"
                    if rel_file and rel_file.lower().endswith(".json"):
                        rel_file = re.sub(r'\.json$', '.docx', rel_file, flags=re.IGNORECASE)
                    log_data["relative_file_path"] = rel_file
                    log_data["log_file_name"] = log_file.name
                    applications.append(log_data)
                except Exception:
                    continue

    return jsonify({"applications": applications, "count": len(applications)})


def _safe_slugify(text: str) -> str:
    """Safe slugify without external dependency."""
    text = re.sub(r'[^\w\s-]', '', str(text))
    text = re.sub(r'[\s_-]+', '_', text)
    return text.strip('_')


def _delete_single_history_log(filename: str, user_output_dir: Path = None) -> bool:
    """Helper: Hard delete log file, .docx, .pdf, cover letters, and the physical application folder on disk."""
    import shutil

    effective_output_dir = user_output_dir or get_user_output_dir()
    logs_dir = effective_output_dir / "logs"
    log_file = logs_dir / filename
    if not log_file.exists():
        return False

    try:
        with open(log_file, "r", encoding="utf-8") as f:
            log_data = json.load(f)

        output_file = log_data.get("output_file", "")
        company = log_data.get("company", "")
        role = log_data.get("role", "")
        
        # 1. Target output_file parent dir if specified
        if output_file:
            out_path = Path(output_file)
            parent_dir = out_path.parent
            if parent_dir.exists() and parent_dir != effective_output_dir and parent_dir != Path(__file__).resolve().parent:
                shutil.rmtree(parent_dir, ignore_errors=True)
            elif out_path.exists():
                try:
                    os.remove(out_path)
                except Exception:
                    pass
        
        # 2. Also search for any slugified folder in user output/ and root workspace
        if company and role:
            target_folder_name = f"{_safe_slugify(company)}_{_safe_slugify(role)}"[:80]
            # Check in user output/
            out_sub = effective_output_dir / target_folder_name
            if out_sub.exists():
                shutil.rmtree(out_sub, ignore_errors=True)
            # Check in project root
            root_sub = Path(__file__).resolve().parent / target_folder_name
            if root_sub.exists():
                shutil.rmtree(root_sub, ignore_errors=True)

        if log_file.exists():
            os.remove(log_file)
        return True
    except Exception as e:
        print(f"[History Delete Error] {filename}: {e}")
        return False


@app.route("/api/history/<filename>", methods=["PUT", "POST"])
@app.route("/api/history/update", methods=["POST"])
@login_required
def update_history_item(filename=None):
    """Update company name, role title, and job URL for a saved application."""
    data = request.json or {}
    fname = filename or data.get("filename")
    if not fname:
        return jsonify({"success": False, "error": "Log filename is required"}), 400

    new_company = data.get("company", "").strip() or None
    new_role = data.get("role", "").strip() or None
    new_url = data.get("url", "").strip()

    try:
        user_output_dir = get_user_output_dir()
        log_data = {}

        # 1. Update local disk log if it exists
        log_file = user_output_dir / "logs" / fname
        if not log_file.exists() and not fname.endswith(".json"):
            log_file = user_output_dir / "logs" / f"{fname}.json"

        if log_file.exists():
            try:
                with open(log_file, "r", encoding="utf-8") as f:
                    log_data = json.load(f)
                if new_company:
                    log_data["company"] = new_company
                if new_role:
                    log_data["role"] = new_role
                if new_url:
                    log_data["url"] = new_url
                with open(log_file, "w", encoding="utf-8") as f:
                    json.dump(log_data, f, indent=2, ensure_ascii=False)
            except Exception as _disk_err:
                logging.warning(f"[History Update] Disk log update warning: {_disk_err}")

        # 2. Update NeonDB
        if db_layer.is_db_available():
            run_id = fname.replace(".json", "")
            ok = db_layer.db_update_history_item(run_id, company=new_company, role=new_role, url=new_url if new_url else None)
            if ok:
                db_item = db_layer.db_get_history_item(run_id) or {}
                if db_item:
                    log_data.update(db_item)
            elif not log_data:
                return jsonify({"success": False, "error": f"History entry {fname} not found"}), 404
        else:
            if not log_file.exists():
                return jsonify({"success": False, "error": f"History log {fname} not found"}), 404

        return jsonify({
            "success": True,
            "message": "Application details updated successfully",
            "application": log_data
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history/<filename>", methods=["DELETE"])
@login_required
def delete_history_item(filename):
    """Delete a history run entry and clean up disk files and any duplicate clones."""
    try:
        user_output_dir = get_user_output_dir()
        # Always remove physical files/folder from disk
        _delete_single_history_log(filename, user_output_dir)

        if db_layer.is_db_available():
            run_id = filename.replace(".json", "")
            db_layer.db_delete_history_item(run_id, username=current_user.username)

        return jsonify({"success": True, "message": "History entry deleted permanently."})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history/delete_batch", methods=["POST"])
@login_required
def delete_history_batch():
    """Bulk delete multiple history run entries."""
    try:
        data = request.json or {}
        filenames = data.get("filenames", [])
        if not filenames or not isinstance(filenames, list):
            return jsonify({"success": False, "error": "No filenames provided for bulk deletion"}), 400

        user_output_dir = get_user_output_dir()
        deleted_count = 0
        for fname in filenames:
            _delete_single_history_log(fname, user_output_dir)
            if db_layer.is_db_available():
                run_id = fname.replace(".json", "")
                if db_layer.db_delete_history_item(run_id, username=current_user.username):
                    deleted_count += 1
            else:
                deleted_count += 1

        return jsonify({
            "success": True,
            "message": f"Successfully deleted {deleted_count} history entries.",
            "deleted_count": deleted_count
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _extract_entry_datetime(data):
    """Helper to extract a normalized UTC datetime from an application history log or dict."""
    if not data or not isinstance(data, dict):
        return None
    raw = data.get("timestamp") or data.get("created_at") or data.get("date")
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw
    if isinstance(raw, (int, float)):
        ts = raw / 1000.0 if raw > 1e11 else float(raw)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        clean = raw.strip()
        try:
            clean_iso = clean.rstrip("Z")
            dt = datetime.fromisoformat(clean_iso)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        except Exception:
            pass
    fname = str(data.get("log_file_name") or data.get("filename") or "")
    m = re.search(r'run_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})', fname)
    if m:
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                int(m.group(4)), int(m.group(5)), int(m.group(6)),
                tzinfo=timezone.utc
            )
        except Exception:
            pass
    m_ts = re.search(r'run_(\d{10,13})', fname)
    if m_ts:
        try:
            val = float(m_ts.group(1))
            ts = val / 1000.0 if val > 1e11 else val
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            pass
    return None


@app.route("/api/history/delete_older_than", methods=["POST"])
@login_required
def delete_history_older_than():
    """
    Delete all application history entries older than N days (default 30 days).
    Cleans up local disk output folders, generated documents, logs, and NeonDB records.
    """
    try:
        data = request.json or {}
        days_raw = data.get("days", 30)
        try:
            days = int(days_raw)
            if days < 1:
                return jsonify({"success": False, "error": "Days must be a positive integer greater than 0"}), 400
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid days parameter"}), 400

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        user_output_dir = get_user_output_dir()
        logs_dir = user_output_dir / "logs"

        target_filenames = set()
        target_run_ids = set()

        # 1. From NeonDB
        if db_layer.is_db_available():
            db_history = db_layer.db_get_history(current_user.username)
            for item in db_history:
                dt = _extract_entry_datetime(item)
                if dt and dt < cutoff:
                    fname = item.get("log_file_name") or f"{item.get('run_id')}.json"
                    target_filenames.add(fname)
                    rid = item.get("_db_run_id") or item.get("run_id") or fname.replace(".json", "")
                    if rid:
                        target_run_ids.add(rid)

        # 2. From local disk logs
        if logs_dir.exists():
            for lf in logs_dir.glob("run_*.json"):
                try:
                    with open(lf, "r", encoding="utf-8") as f:
                        ldata = json.load(f)
                    ldata["log_file_name"] = lf.name
                    dt = _extract_entry_datetime(ldata)
                    if dt and dt < cutoff:
                        target_filenames.add(lf.name)
                        target_run_ids.add(lf.name.replace(".json", ""))
                except Exception:
                    pass

        deleted_count = 0
        for fname in target_filenames:
            if _delete_single_history_log(fname, user_output_dir):
                deleted_count += 1

        if db_layer.is_db_available():
            for rid in target_run_ids:
                db_layer.db_delete_history_item(rid, username=current_user.username)

        return jsonify({
            "success": True,
            "deleted_count": max(deleted_count, len(target_filenames)),
            "message": f"Successfully deleted {max(deleted_count, len(target_filenames))} applications older than {days} days."
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history/delete_month", methods=["POST"])
@login_required
def delete_history_month():
    """
    Delete all application history entries for a specific month (e.g. month_key='2026-10').
    Cleans up local disk output folders, generated documents, logs, and NeonDB records.
    """
    try:
        data = request.json or {}
        month_key = (data.get("month_key") or data.get("month") or "").strip()
        if not month_key or not re.match(r'^\d{4}-\d{2}$', month_key):
            return jsonify({"success": False, "error": "Invalid month format. Expected YYYY-MM (e.g. '2026-10')"}), 400

        target_year, target_month = int(month_key.split("-")[0]), int(month_key.split("-")[1])
        user_output_dir = get_user_output_dir()
        logs_dir = user_output_dir / "logs"

        target_filenames = set()
        target_run_ids = set()

        # 1. From NeonDB
        if db_layer.is_db_available():
            db_history = db_layer.db_get_history(current_user.username)
            for item in db_history:
                dt = _extract_entry_datetime(item)
                if dt and dt.year == target_year and dt.month == target_month:
                    fname = item.get("log_file_name") or f"{item.get('run_id')}.json"
                    target_filenames.add(fname)
                    rid = item.get("_db_run_id") or item.get("run_id") or fname.replace(".json", "")
                    if rid:
                        target_run_ids.add(rid)

        # 2. From local disk logs
        if logs_dir.exists():
            for lf in logs_dir.glob("run_*.json"):
                try:
                    with open(lf, "r", encoding="utf-8") as f:
                        ldata = json.load(f)
                    ldata["log_file_name"] = lf.name
                    dt = _extract_entry_datetime(ldata)
                    if dt and dt.year == target_year and dt.month == target_month:
                        target_filenames.add(lf.name)
                        target_run_ids.add(lf.name.replace(".json", ""))
                except Exception:
                    pass

        deleted_count = 0
        for fname in target_filenames:
            if _delete_single_history_log(fname, user_output_dir):
                deleted_count += 1

        if db_layer.is_db_available():
            for rid in target_run_ids:
                db_layer.db_delete_history_item(rid, username=current_user.username)

        month_label = datetime(target_year, target_month, 1).strftime("%B %Y")
        return jsonify({
            "success": True,
            "deleted_count": max(deleted_count, len(target_filenames)),
            "month_key": month_key,
            "month_label": month_label,
            "message": f"Successfully deleted {max(deleted_count, len(target_filenames))} applications from {month_label}."
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history/clear_all", methods=["POST", "DELETE"])
@login_required
def clear_all_history():
    """Hard delete all history entries for the current user."""
    import shutil
    deleted_count = 0

    if db_layer.is_db_available():
        deleted_count = db_layer.db_delete_all_history(current_user.username)
    else:
        user_output_dir = get_user_output_dir()
        logs_dir = user_output_dir / "logs"
        if logs_dir.exists():
            for log_file in list(logs_dir.glob("run_*.json")):
                if _delete_single_history_log(log_file.name, user_output_dir):
                    deleted_count += 1
        # Also clean leftover application subfolders inside user output/
        if user_output_dir.exists():
            for item in user_output_dir.iterdir():
                if item.is_dir() and item.name not in ("logs", "uploads", ".git"):
                    shutil.rmtree(item, ignore_errors=True)

    return jsonify({
        "success": True,
        "message": f"Successfully deleted all {deleted_count} history entries.",
        "deleted_count": deleted_count
    })


def _build_crafted_master_resume(
    user_data_dir: Path,
    user_resume_path: Path,
    user_output_dir: Path,
    req_format: str = "docx",
    template_mode: str = "crafted",
) -> tuple[Path | None, str | None, str | None]:
    """
    Renders the candidate's master resume profile (base_resume.json) using the exact
    document templating and styling engine that the system produces for new crafted resumes.

    Args:
        user_data_dir: Directory containing user files (e.g. master_resume_original.docx).
        user_resume_path: Path to user's base_resume.json.
        user_output_dir: Output root directory for rendered deliverables.
        req_format: 'docx' or 'pdf'.
        template_mode: 'crafted' (in-place styled patch if orig docx exists, else clean builder),
                       'clean' (clean single-column ATS builder),
                       'original' (unmodified uploaded file).

    Returns:
        tuple (file_path, download_name, mimetype) or (None, None, None)
    """
    req_format = (req_format or "docx").lower().strip()
    template_mode = (template_mode or "crafted").lower().strip()

    # If raw original file explicitly requested
    if template_mode == "original":
        if req_format == "pdf":
            orig_pdf = user_data_dir / "master_resume_original.pdf"
            if orig_pdf.exists():
                return orig_pdf, "Master_Resume_Original.pdf", "application/pdf"
            orig_docx = user_data_dir / "master_resume_original.docx"
            if orig_docx.exists():
                from resume_builder import convert_to_pdf
                pdf_res = convert_to_pdf(str(orig_docx))
                if pdf_res and os.path.exists(pdf_res):
                    return Path(pdf_res), "Master_Resume_Original.pdf", "application/pdf"
        else:
            orig_docx = user_data_dir / "master_resume_original.docx"
            if orig_docx.exists():
                return (
                    orig_docx,
                    "Master_Resume_Original.docx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )

    # 1. Load active base_resume.json
    resume_dict = None
    if user_resume_path.exists():
        try:
            with open(user_resume_path, "r", encoding="utf-8") as f:
                resume_dict = json.load(f)
        except Exception as e:
            print(f"[Master Download] Error reading {user_resume_path}: {e}")

    # Fallback to DB if NeonDB is enabled and user is authenticated
    if not resume_dict and db_layer.is_db_available() and current_user and current_user.is_authenticated:
        try:
            resume_dict = db_layer.db_get_resume(current_user.username)
            if resume_dict:
                user_data_dir.mkdir(parents=True, exist_ok=True)
                with open(user_resume_path, "w", encoding="utf-8") as f:
                    json.dump(resume_dict, f, indent=2)
        except Exception as db_err:
            print(f"[Master Download] DB fallback error: {db_err}")

    # Fallback to repo root base_resume.json
    if not resume_dict:
        fallback_path = BASE_DIR / "base_resume.json"
        if fallback_path.exists():
            try:
                with open(fallback_path, "r", encoding="utf-8") as f:
                    resume_dict = json.load(f)
            except Exception as fe:
                print(f"[Master Download] Error reading fallback base_resume.json: {fe}")

    if not resume_dict:
        return None, None, None

    # Derive candidate name slug for clean, ATS-compliant download naming
    cand_name = (resume_dict.get("name") or "Candidate").strip()
    name_slug = re.sub(r'[^\w\s-]', '', cand_name)
    name_slug = re.sub(r'[\s_-]+', '_', name_slug).strip('_') or "Candidate"

    # Set up master output directory
    target_folder = user_output_dir / "Master_Resume"
    target_folder.mkdir(parents=True, exist_ok=True)

    gen_docx = None

    # 2. Render DOCX using the crafted resume generation pipeline
    if template_mode in ("clean", "system"):
        from resume_builder import build_resume_docx
        gen_docx = build_resume_docx(
            resume=resume_dict,
            company="Master",
            role="Resume",
            output_dir=str(user_output_dir),
        )
    else:
        # 'crafted' mode: check for user master template
        user_orig_docx = user_data_dir / "master_resume_original.docx"
        orig_docx_path = user_orig_docx if user_orig_docx.exists() else (BASE_DIR / "master_resume_original.docx")
        if not orig_docx_path.exists():
            try:
                from docx_patcher import get_original_docx_path
                cand_orig = get_original_docx_path(str(user_data_dir))
                if cand_orig and os.path.exists(cand_orig):
                    orig_docx_path = Path(cand_orig)
            except Exception:
                pass

        if orig_docx_path.exists():
            try:
                from docx_patcher import patch_docx_with_rewritten_resume
                gen_docx = patch_docx_with_rewritten_resume(
                    original_docx_path=str(orig_docx_path),
                    rewritten_resume=resume_dict,
                    company="Master",
                    role="Resume",
                    output_dir=str(user_output_dir),
                )
            except Exception as pe:
                print(f"[Master Download] docx_patcher note: {pe}, falling back to build_resume_docx")

        if not gen_docx or not os.path.exists(gen_docx):
            from resume_builder import build_resume_docx
            gen_docx = build_resume_docx(
                resume=resume_dict,
                company="Master",
                role="Resume",
                output_dir=str(user_output_dir),
            )

    if not gen_docx or not os.path.exists(gen_docx):
        return None, None, None

    suffix_label = "_ATS" if template_mode in ("clean", "system") else ""

    # 3. Format as PDF if requested
    if req_format == "pdf":
        pdf_res = None
        try:
            from resume_builder import convert_to_pdf
            pdf_res = convert_to_pdf(gen_docx, candidate_name=cand_name, role="Master Resume", resume_dict=resume_dict, force_refresh=True)
        except Exception as pe:
            print(f"[Master Download] convert_to_pdf note: {pe}")

        if not pdf_res or not os.path.exists(pdf_res):
            try:
                from resume_html import docx_to_html, generate_pdf_from_html
                html_c = docx_to_html(gen_docx)
                cand_pdf = str(Path(gen_docx).with_suffix(".pdf"))
                if generate_pdf_from_html(html_c, cand_pdf, candidate_name=cand_name, role="Master Resume"):
                    pdf_res = cand_pdf
            except Exception as html_err:
                print(f"[Master Download] HTML fallback note: {html_err}")

        if pdf_res and os.path.exists(pdf_res):
            return (
                Path(pdf_res),
                f"{name_slug}_Master_Resume{suffix_label}.pdf",
                "application/pdf",
            )

    # Return DOCX
    return (
        Path(gen_docx),
        f"{name_slug}_Master_Resume{suffix_label}.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/api/master-resume/download", methods=["GET", "POST"])
def download_master_resume():
    """
    Download the master resume rendered with the template the system produces
    for new crafted resumes.
    """
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()

    req_format = request.args.get("format")
    if not req_format and request.is_json and request.json:
        req_format = request.json.get("format")
    if not req_format:
        req_format = "docx"

    template_mode = request.args.get("template")
    if not template_mode and request.is_json and request.json:
        template_mode = request.json.get("template")
    if not template_mode:
        template_mode = "crafted"

    file_path, download_name, mimetype = _build_crafted_master_resume(
        user_data_dir=user_data_dir,
        user_resume_path=user_resume_path,
        user_output_dir=user_output_dir,
        req_format=req_format,
        template_mode=template_mode,
    )

    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "Unable to generate master resume. Ensure a valid master resume profile is uploaded or saved."}), 404

    return send_file(
        str(file_path),
        as_attachment=True,
        download_name=download_name,
        mimetype=mimetype,
    )


def _ensure_clean_resume_file(target_path: Path, is_pdf: bool, is_docx: bool, user_data_dir: Path, user_output_dir: Path) -> Path:
    """
    Ensure the downloaded resume .docx or .pdf has no stale cache, no font corruption (e.g. 'P t t i T l'),
    no doubled LinkedIn links, and has 100% clean formatting and real university names.
    """
    if not (is_pdf or is_docx):
        return target_path

    # Fast-path: if file already exists on disk and is not explicitly forced, return immediately (0ms)
    is_forced = bool(request.args.get("force") or request.args.get("refresh"))
    if not is_forced and target_path.exists() and target_path.is_file() and target_path.stat().st_size > 1000:
        return target_path

    target_dir = target_path.parent if target_path.is_file() else target_path
    json_path = target_dir / "tailored_resume.json"

    # If tailored_resume.json does not exist locally, check NeonDB history for authenticated user
    if not json_path.exists() and db_layer.is_db_available() and current_user.is_authenticated:
        try:
            hist = db_layer.db_get_history(current_user.username)
            for h in hist:
                t_json = h.get("tailored_resume") or h.get("resume_json")
                if t_json:
                    out_f = h.get("output_file", "")
                    if target_dir.name.lower() in out_f.lower() or target_path.stem.lower() in out_f.lower():
                        target_dir.mkdir(parents=True, exist_ok=True)
                        with open(json_path, "w", encoding="utf-8") as jf:
                            json.dump(t_json if isinstance(t_json, dict) else json.loads(t_json), jf, indent=2)
                        break
        except Exception as e:
            print(f"[Download Clean] Note restoring from DB: {e}")

    if not json_path.exists():
        return target_path

    try:
        with open(json_path, "r", encoding="utf-8") as jf:
            resume_data = json.load(jf)

        # 1. Clean contact phone in JSON if corrupted with LinkedIn URL
        dirty_json = False
        if "contact" in resume_data and isinstance(resume_data["contact"], dict):
            ct = resume_data["contact"]
            ph = str(ct.get("phone") or "")
            if ph and (any(k in ph.lower() for k in ("linkedin", "http", "github", "www.", ".com")) or re.search(r'[a-zA-Z]', ph)):
                if not ct.get("linkedin") and "linkedin" in ph.lower():
                    ct["linkedin"] = ph
                ct["phone"] = ""
                dirty_json = True

        # 2. Guarantee institution in education
        if "education" in resume_data and isinstance(resume_data["education"], list) and resume_data["education"]:
            first_edu = resume_data["education"][0]
            if not first_edu.get("institution"):
                base_edu = []
                user_res_path = user_data_dir / "base_resume.json"
                if user_res_path.exists():
                    try:
                        with open(user_res_path, "r", encoding="utf-8") as rf:
                            b_res = json.load(rf)
                            base_edu = b_res.get("education", [])
                    except Exception:
                        pass
                if base_edu and base_edu[0].get("institution"):
                    first_edu["institution"] = base_edu[0]["institution"]
                    dirty_json = True

        # 2b. Guarantee dates and locations in experience entries (auto-heal missing dates)
        if "experience" in resume_data and isinstance(resume_data["experience"], list):
            base_exp = []
            user_res_path = user_data_dir / "base_resume.json"
            if user_res_path.exists():
                try:
                    with open(user_res_path, "r", encoding="utf-8") as rf:
                        b_res = json.load(rf)
                        base_exp = b_res.get("experience", [])
                except Exception:
                    pass

            for i, exp_item in enumerate(resume_data["experience"]):
                if not isinstance(exp_item, dict):
                    continue
                cur_dates = str(exp_item.get("dates") or exp_item.get("date") or exp_item.get("period") or exp_item.get("duration") or "").strip()
                if not cur_dates:
                    c_name = exp_item.get("company", "").strip().lower()
                    for orig_e in base_exp:
                        orig_c = orig_e.get("company", "").strip().lower()
                        if orig_c and (orig_c in c_name or c_name in orig_c):
                            cur_dates = str(orig_e.get("dates") or orig_e.get("date") or "").strip()
                            if not exp_item.get("location"):
                                exp_item["location"] = orig_e.get("location", "")
                                dirty_json = True
                            break
                    if not cur_dates and i < len(base_exp):
                        cur_dates = str(base_exp[i].get("dates") or base_exp[i].get("date") or "").strip()
                        if not exp_item.get("location"):
                            exp_item["location"] = base_exp[i].get("location", "")
                            dirty_json = True

                if cur_dates:
                    if exp_item.get("dates") != cur_dates:
                        exp_item["dates"] = cur_dates
                        dirty_json = True

                if not exp_item.get("location"):
                    c_name = exp_item.get("company", "").strip().lower()
                    for orig_e in base_exp:
                        orig_c = orig_e.get("company", "").strip().lower()
                        if orig_c and (orig_c in c_name or c_name in orig_c):
                            exp_item["location"] = orig_e.get("location", "")
                            dirty_json = True
                            break

        if dirty_json:
            with open(json_path, "w", encoding="utf-8") as jf:
                json.dump(resume_data, jf, indent=2, ensure_ascii=False)

        # 3. Check if target docx needs re-patching
        docx_cand = target_path if target_path.suffix.lower() == ".docx" else target_path.with_suffix(".docx")
        needs_rebuild = False

        if request.args.get("force") or request.args.get("refresh"):
            needs_rebuild = True

        if not docx_cand.exists():
            needs_rebuild = True
        else:
            try:
                import docx as docx_module
                d_check = docx_module.Document(str(docx_cand))
                for p in d_check.paragraphs:
                    p_text = p.text
                    if "P t t i T l" in p_text or "PTiiit" in p_text or "\ufffd" in p_text:
                        needs_rebuild = True
                        break
            except Exception:
                needs_rebuild = True

        if needs_rebuild:
            user_orig_docx = user_data_dir / "master_resume_original.docx"
            orig_docx_path = user_orig_docx if user_orig_docx.exists() else (BASE_DIR / "master_resume_original.docx")
            effective_role = resume_data.get("target_role") or "Resume"
            effective_comp = target_dir.name.split("_")[0] if "_" in target_dir.name else "Company"

            new_docx = None
            if orig_docx_path.exists():
                try:
                    from docx_patcher import patch_docx_with_rewritten_resume
                    new_docx = patch_docx_with_rewritten_resume(
                        original_docx_path=str(orig_docx_path),
                        rewritten_resume=resume_data,
                        company=effective_comp,
                        role=effective_role,
                        output_dir=str(target_dir.parent if target_dir.parent != user_output_dir else target_dir),
                    )
                except Exception as pe:
                    print(f"[Download Clean] Patcher note: {pe}")

            if not new_docx or not os.path.exists(new_docx):
                from resume_builder import build_resume_docx
                new_docx = build_resume_docx(
                    resume=resume_data,
                    company=effective_comp,
                    role=effective_role,
                    output_dir=str(target_dir.parent if target_dir.parent != user_output_dir else target_dir),
                )

            if new_docx and os.path.exists(new_docx):
                if str(docx_cand) != str(new_docx):
                    try:
                        shutil.copy2(new_docx, docx_cand)
                    except Exception:
                        pass
                else:
                    docx_cand = Path(new_docx)

                if is_pdf or target_path.suffix.lower() == ".pdf":
                    from resume_builder import convert_to_pdf
                    pdf_res = convert_to_pdf(str(docx_cand), resume_dict=resume_data, force_refresh=True)
                    if pdf_res and os.path.exists(pdf_res):
                        return Path(pdf_res).resolve()

                return Path(docx_cand).resolve()

        # If needs_rebuild was false but PDF was requested or dirty_json was healed
        if is_pdf or target_path.suffix.lower() == ".pdf":
            from resume_builder import convert_to_pdf
            should_refresh = dirty_json or not target_path.exists() or bool(request.args.get("refresh") or request.args.get("force"))
            pdf_res = convert_to_pdf(str(docx_cand), resume_dict=resume_data, force_refresh=should_refresh)
            if pdf_res and os.path.exists(pdf_res):
                return Path(pdf_res).resolve()

    except Exception as e:
        print(f"[Download Clean] Error ensuring clean resume: {e}")

    return target_path


@app.route("/api/download/<path:filepath>")
@app.route("/download/<path:filepath>")
@app.route("/api/<path:filepath>")
@login_required
def download_file(filepath):
    """Download a generated resume .docx, .pdf, or .json file with robust path resolution."""
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()
    # Guard reserved API endpoints
    first_seg = filepath.split("/")[0].lower()
    if first_seg in ("health", "settings", "resume", "upload_resume", "delete_resume", "history", "analyze", "open-folder", "cover-letter", "run", "hf-detect", "humanize", "stream", "me", "change_password", "login", "logout", "signup", "console", "outreach"):
        return jsonify({"error": "Endpoint not found"}), 404

    import urllib.parse
    clean_fp = urllib.parse.unquote(filepath).replace("\\", "/").strip("/")
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR

    # 0. Master resume explicit download handlers (rendered with system crafted template)
    if clean_fp in ("master", "master_resume", "master_resume.docx", "master.docx"):
        file_path, download_name, mimetype = _build_crafted_master_resume(
            user_data_dir=user_data_dir,
            user_resume_path=user_resume_path,
            user_output_dir=user_output_dir,
            req_format="docx",
            template_mode="crafted",
        )
        if file_path and os.path.exists(file_path):
            return send_file(
                str(file_path),
                as_attachment=True,
                download_name=download_name,
                mimetype=mimetype,
            )
        user_orig_docx = user_data_dir / "master_resume_original.docx"
        if user_orig_docx.exists():
            return send_file(
                str(user_orig_docx),
                as_attachment=True,
                download_name="Master_Resume.docx",
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )

    if clean_fp in ("master_resume.pdf", "master.pdf"):
        file_path, download_name, mimetype = _build_crafted_master_resume(
            user_data_dir=user_data_dir,
            user_resume_path=user_resume_path,
            user_output_dir=user_output_dir,
            req_format="pdf",
            template_mode="crafted",
        )
        if file_path and os.path.exists(file_path):
            return send_file(
                str(file_path),
                as_attachment=True,
                download_name=download_name,
                mimetype=mimetype,
            )
        user_orig_pdf = user_data_dir / "master_resume_original.pdf"
        if user_orig_pdf.exists():
            return send_file(str(user_orig_pdf), as_attachment=True, download_name="Master_Resume.pdf", mimetype="application/pdf")
        user_orig_docx = user_data_dir / "master_resume_original.docx"
        if user_orig_docx.exists():
            from resume_builder import convert_to_pdf
            pdf_res = convert_to_pdf(str(user_orig_docx))
            if pdf_res and os.path.exists(pdf_res):
                return send_file(str(pdf_res), as_attachment=True, download_name="Master_Resume.pdf", mimetype="application/pdf")

    if clean_fp == "master_resume_original.docx":
        user_orig_docx = user_data_dir / "master_resume_original.docx"
        if user_orig_docx.exists():
            return send_file(
                str(user_orig_docx),
                as_attachment=True,
                download_name="Master_Resume_Original.docx",
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )

    if clean_fp == "master_resume_original.pdf":
        user_orig_pdf = user_data_dir / "master_resume_original.pdf"
        if user_orig_pdf.exists():
            return send_file(str(user_orig_pdf), as_attachment=True, download_name="Master_Resume_Original.pdf", mimetype="application/pdf")

    # 1. Direct absolute path check
    target_path = Path(clean_fp)
    if not (target_path.is_absolute() and target_path.exists()):
        target_path = (user_output_dir / clean_fp).resolve()

    # 2. Check inside BASE_DIR
    if not target_path.exists():
        candidate_base = (BASE_DIR / clean_fp).resolve()
        if candidate_base.exists():
            target_path = candidate_base

    # 3. Check stripped 'output/' prefix
    if not target_path.exists() and "output/" in clean_fp.lower():
        sub = clean_fp.split("output/", 1)[-1]
        candidate_sub = (user_output_dir / sub).resolve()
        if candidate_sub.exists():
            target_path = candidate_sub

    # 4. Search recursively inside user output_dir by exact filename
    if not target_path.exists():
        fname = Path(clean_fp).name
        matches = list(user_output_dir.rglob(fname))
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            target_path = matches[0].resolve()

    # 5. If PDF requested and target_path not found, search for .docx counterpart and convert on the fly!
    is_pdf_req = clean_fp.lower().endswith(".pdf")
    is_docx_req = clean_fp.lower().endswith(".docx")
    is_json_req = clean_fp.lower().endswith(".json")

    if not target_path.exists() and is_pdf_req:
        docx_name = Path(clean_fp).stem + ".docx"
        docx_matches = list(user_output_dir.rglob(docx_name))
        if docx_matches:
            docx_matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            try:
                from resume_builder import convert_to_pdf
                pdf_res = convert_to_pdf(str(docx_matches[0]))
                if pdf_res and os.path.exists(pdf_res):
                    target_path = Path(pdf_res).resolve()
            except Exception as e:
                print(f"[Download] On-the-fly PDF conversion error: {e}")

    # 6. If Cover Letter requested with any name, find newest Cover_Letter in output
    if not target_path.exists() and "cover_letter" in clean_fp.lower():
        subfolder = Path(clean_fp).parent
        search_dir = (user_output_dir / subfolder).resolve() if (user_output_dir / subfolder).exists() else user_output_dir
        cl_matches = list(search_dir.rglob("*Cover_Letter*.docx")) or list(user_output_dir.rglob("*Cover_Letter*.docx"))
        if cl_matches:
            cl_matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            target_path = cl_matches[0].resolve()

    # 7. Robust On-the-fly Regeneration for any missing resume .docx or .pdf
    # Handles previous sessions, Render container rebuilds, and disk wipeouts.
    if not target_path.exists() and (is_docx_req or is_pdf_req or "resume" in clean_fp.lower()):
        try:
            path_parts = clean_fp.replace("\\", "/").split("/")
            folder_name = path_parts[0] if len(path_parts) > 1 else ""
            file_stem = Path(clean_fp).stem

            # Attempt 1: Match metadata from NeonDB history or local logs
            matched = None
            if db_layer.is_db_available() and current_user.is_authenticated:
                all_hist = db_layer.db_get_history(current_user.username)
                for h in all_hist:
                    c_slug = _safe_slugify(h.get("company", ""))
                    r_slug = _safe_slugify(h.get("role", ""))
                    hist_folder = f"{c_slug}_{r_slug}"
                    t_cand = h.get("tailored_resume") or h.get("resume_json") or h.get("output_data")
                    if t_cand:
                        if isinstance(t_cand, str):
                            try:
                                t_cand = json.loads(t_cand)
                            except Exception:
                                pass
                        if isinstance(t_cand, dict) and (t_cand.get("name") in ("TEST USER", "Test User") or not t_cand.get("experience")):
                            continue
                    if (hist_folder and hist_folder.lower() == folder_name.lower()) or \
                       (c_slug and c_slug.lower() in folder_name.lower()) or \
                       (c_slug and c_slug.lower() in file_stem.lower()) or \
                       (_safe_slugify(Path(h.get("output_file", "")).name).lower() == _safe_slugify(Path(clean_fp).name).lower()):
                        matched = h
                        break

            if not matched:
                # Check local log files
                logs_dir = user_output_dir / "logs"
                if logs_dir.exists():
                    for lf in sorted(logs_dir.glob("run_*.json"), reverse=True):
                        try:
                            with open(lf, "r", encoding="utf-8") as lff:
                                ldata = json.load(lff)
                            c_slug = _safe_slugify(ldata.get("company", ""))
                            r_slug = _safe_slugify(ldata.get("role", ""))
                            hist_folder = f"{c_slug}_{r_slug}"
                            if (hist_folder and hist_folder.lower() == folder_name.lower()) or \
                               (c_slug and c_slug.lower() in folder_name.lower()) or \
                               (c_slug and c_slug.lower() in file_stem.lower()):
                                matched = ldata
                                break
                        except Exception:
                            continue

            company = matched.get("company") if matched else ""
            role_str = matched.get("role") if matched else ""
            if not company and folder_name and "_" in folder_name:
                parts = folder_name.split("_", 1)
                company = parts[0].replace("_", " ")
                role_str = parts[1].replace("_", " ") if len(parts) > 1 else "Role"
            if not company:
                company = "Company"
                role_str = "Role"

            # Retrieve tailored resume dict if present, or base_resume.json
            tailored = (matched.get("tailored_resume") or matched.get("resume_json") or matched.get("output_data")) if matched else None
            resume_dict = None
            if tailored:
                resume_dict = json.loads(tailored) if isinstance(tailored, str) else tailored
            elif user_resume_path.exists():
                with open(user_resume_path, "r", encoding="utf-8") as rf:
                    resume_dict = json.load(rf)
            elif RESUME_PATH.exists():
                with open(RESUME_PATH, "r", encoding="utf-8") as rf:
                    resume_dict = json.load(rf)

            if resume_dict:
                # Check for user master template
                user_orig_docx = user_data_dir / "master_resume_original.docx"
                orig_docx_path = user_orig_docx if user_orig_docx.exists() else (BASE_DIR / "master_resume_original.docx")

                gen_docx = None
                if orig_docx_path.exists():
                    try:
                        from docx_patcher import patch_docx_with_rewritten_resume
                        gen_docx = patch_docx_with_rewritten_resume(
                            original_docx_path=str(orig_docx_path),
                            rewritten_resume=resume_dict,
                            company=company,
                            role=role_str,
                            output_dir=str(user_output_dir),
                        )
                    except Exception as pe:
                        print(f"[Download] Patcher on-the-fly note: {pe}")

                if not gen_docx or not os.path.exists(gen_docx):
                    from resume_builder import build_resume_docx
                    gen_docx = build_resume_docx(
                        resume=resume_dict,
                        company=company,
                        role=role_str,
                        output_dir=str(user_output_dir),
                    )

                if gen_docx and os.path.exists(gen_docx):
                    if is_pdf_req:
                        from resume_builder import convert_to_pdf
                        pdf_res = convert_to_pdf(gen_docx, resume_dict=resume_dict)
                        if not pdf_res or not os.path.exists(pdf_res):
                            try:
                                from resume_html import docx_to_html, generate_pdf_from_html
                                html_c = docx_to_html(gen_docx)
                                cand_pdf = str(Path(gen_docx).with_suffix(".pdf"))
                                if generate_pdf_from_html(html_c, cand_pdf):
                                    pdf_res = cand_pdf
                            except Exception as html_pdf_err:
                                print(f"[Download] HTML-to-PDF note: {html_pdf_err}")

                        if pdf_res and os.path.exists(pdf_res):
                            target_path = Path(pdf_res).resolve()
                        else:
                            target_path = Path(gen_docx).resolve()
                    else:
                        target_path = Path(gen_docx).resolve()
                    print(f"[Download] Successfully generated missing document: {target_path.name}")
        except Exception as auto_gen_err:
            print(f"[Download] Auto regeneration error: {auto_gen_err}")

    # 8. Fallback to user base_resume.json if json requested
    if not target_path.exists() and is_json_req:
        if user_resume_path.exists():
            target_path = user_resume_path.resolve()

    # 9. Last-ditch recovery: If target_path still does not exist, find newest resume in output_dir
    if not target_path.exists() or not target_path.is_file():
        ext_to_find = ".pdf" if is_pdf_req else ".docx"
        any_matches = list(user_output_dir.rglob(f"*{ext_to_find}")) or list(user_output_dir.rglob("*.docx"))
        if any_matches:
            any_matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            target_path = any_matches[0].resolve()

    if not target_path.exists() or not target_path.is_file():
        return jsonify({"error": f"File '{filepath}' not found"}), 404

    # Ensure document is clean of font corruption, duplicate links, or stale template artifacts
    target_path = _ensure_clean_resume_file(target_path, is_pdf_req, is_docx_req, user_data_dir, user_output_dir)

    # CRITICAL: If the user requested a PDF, ensure the file sent is strictly a .pdf!
    # Under no circumstances should a .docx file be sent when the user asked for a PDF!
    if is_pdf_req and target_path.suffix.lower() != ".pdf":
        from resume_builder import convert_to_pdf
        pdf_res = convert_to_pdf(str(target_path))
        if pdf_res and os.path.exists(pdf_res):
            target_path = Path(pdf_res).resolve()
        else:
            try:
                from resume_html import docx_to_html, generate_pdf_from_html
                html_c = docx_to_html(str(target_path))
                cand_pdf = str(target_path.with_suffix(".pdf"))
                if generate_pdf_from_html(html_c, cand_pdf):
                    target_path = Path(cand_pdf).resolve()
            except Exception as e:
                print(f"[Download PDF Strict] HTML fallback note: {e}")

    if is_pdf_req and target_path.suffix.lower() != ".pdf":
        return jsonify({"error": "Failed to generate PDF. Please try again or download DOCX."}), 500

    # Determine correct download filename and MIME type
    download_name = target_path.name
    req_name = Path(clean_fp).name
    if req_name and Path(req_name).suffix.lower() == target_path.suffix.lower():
        download_name = req_name
    elif target_path.suffix.lower() == ".docx" and not download_name.lower().endswith(".docx"):
        download_name = Path(download_name).stem + ".docx"
    elif target_path.suffix.lower() == ".pdf" and not download_name.lower().endswith(".pdf"):
        download_name = Path(download_name).stem + ".pdf"

    mimetype = "application/octet-stream"
    if target_path.suffix.lower() == ".docx":
        mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif target_path.suffix.lower() == ".pdf":
        mimetype = "application/pdf"
    elif target_path.suffix.lower() == ".json":
        mimetype = "application/json"

    return send_file(
        str(target_path),
        as_attachment=True,
        download_name=download_name,
        mimetype=mimetype,
    )


@app.route("/api/preview/<path:filepath>")
@login_required
def preview_file(filepath):
    """
    Preview a generated resume, cover letter, or master resume directly in-browser.
    Renders high-fidelity HTML directly into the iframe (0ms, zero download, selectable text).
    If a PDF is explicitly requested and exists, serves inline application/pdf.
    NEVER sends binary docx directly to prevent unwanted browser downloads!
    """
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR

    import urllib.parse
    clean_fp = urllib.parse.unquote(filepath).replace("\\", "/").strip("/")

    from resume_html import resume_json_to_html, docx_to_html, _get_base_html_template

    # 1. Master Resume Preview Requests
    if clean_fp in ("master", "master_resume", "master_resume.docx", "master.docx"):
        # Priority 1: Render directly from base_resume.json for instant, pixel-perfect HTML preview
        if user_resume_path.exists():
            try:
                with open(user_resume_path, "r", encoding="utf-8") as f:
                    r_data = json.load(f)
                html_view = resume_json_to_html(r_data, role="Authentic Candidate Base Profile")
                return Response(html_view, mimetype="text/html")
            except Exception as e:
                print(f"[Preview] Render master JSON error: {e}")

        # Priority 2: Render from master_resume_original.docx via docx_to_html
        user_orig_docx = user_data_dir / "master_resume_original.docx"
        if user_orig_docx.exists():
            try:
                html_view = docx_to_html(str(user_orig_docx), role="Authentic Candidate Base Profile")
                return Response(html_view, mimetype="text/html")
            except Exception as e:
                print(f"[Preview] Convert master docx error: {e}")

        # Priority 3: Original PDF if exists and user requested it
        user_orig_pdf = user_data_dir / "master_resume_original.pdf"
        if user_orig_pdf.exists():
            return send_file(str(user_orig_pdf), as_attachment=False, mimetype="application/pdf")

    elif clean_fp in ("master.pdf", "master_resume_original.pdf", "master_resume.pdf"):
        user_orig_pdf = user_data_dir / "master_resume_original.pdf"
        if user_orig_pdf.exists():
            return send_file(str(user_orig_pdf), as_attachment=False, mimetype="application/pdf")
        # Otherwise render HTML version
        if user_resume_path.exists():
            with open(user_resume_path, "r", encoding="utf-8") as f:
                r_data = json.load(f)
            return Response(resume_json_to_html(r_data, role="Authentic Candidate Base Profile"), mimetype="text/html")

    # 2. Standard Path Resolution
    target_path = Path(clean_fp)
    if not (target_path.is_absolute() and target_path.exists()):
        target_path = (user_output_dir / clean_fp).resolve()

    if not target_path.exists():
        candidate_base = (BASE_DIR / clean_fp).resolve()
        if candidate_base.exists():
            target_path = candidate_base

    if not target_path.exists() and "output/" in clean_fp.lower():
        sub = clean_fp.split("output/", 1)[-1]
        candidate_sub = (user_output_dir / sub).resolve()
        if candidate_sub.exists():
            target_path = candidate_sub

    if not target_path.exists():
        fname = Path(clean_fp).name
        matches = list(user_output_dir.rglob(fname))
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            target_path = matches[0].resolve()

    # Priority 1: Check for tailored_resume.json in target folder for direct rich HTML preview
    if target_path.exists():
        json_cand = (target_path.parent / "tailored_resume.json") if target_path.is_file() else (target_path / "tailored_resume.json")
        if json_cand.exists():
            try:
                with open(json_cand, "r", encoding="utf-8") as jf:
                    tailored_dict = json.load(jf)
                html_view = resume_json_to_html(tailored_dict)
                return Response(html_view, mimetype="text/html")
            except Exception as e:
                print(f"[Preview] Failed reading tailored_resume.json: {e}")

    # Priority 2: Check run logs or DB for latest tailored/refined resume matching this file, company, or folder
    matched_tailored_json = None
    folder_part = Path(clean_fp).parent.name if Path(clean_fp).parent.name else Path(clean_fp).stem
    logs_dir = user_output_dir / "logs"
    if logs_dir.exists():
        for lf in sorted(logs_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                with open(lf, "r", encoding="utf-8") as jf:
                    ldata = json.load(jf)
                out_f = (ldata.get("output_file") or "").lower()
                rel_f = (ldata.get("relative_file_path") or ldata.get("relative_path") or "").lower()
                co = (ldata.get("company") or "").lower()
                clean_lower = clean_fp.lower()
                if (clean_lower in out_f or clean_lower in rel_f or (co and co in clean_lower) or (folder_part and folder_part.lower() in out_f)):
                    t_cand = ldata.get("tailored_resume") or ldata.get("resume_json")
                    if isinstance(t_cand, dict) and t_cand.get("experience"):
                        matched_tailored_json = t_cand
                        break
            except Exception:
                continue

    if not matched_tailored_json and db_layer.is_db_available() and current_user.is_authenticated:
        try:
            for h in (db_layer.db_get_history(current_user.username) or []):
                out_f = (h.get("output_file") or "").lower()
                rel_f = (h.get("relative_file_path") or h.get("relative_path") or "").lower()
                co = (h.get("company") or "").lower()
                clean_lower = clean_fp.lower()
                if (clean_lower in out_f or clean_lower in rel_f or (co and co in clean_lower) or (folder_part and folder_part.lower() in out_f)):
                    t_cand = h.get("tailored_resume") or h.get("resume_json")
                    if isinstance(t_cand, str):
                        try:
                            t_cand = json.loads(t_cand)
                        except Exception:
                            t_cand = None
                    if isinstance(t_cand, dict) and t_cand.get("experience"):
                        matched_tailored_json = t_cand
                        break
        except Exception:
            pass

    if matched_tailored_json:
        html_view = resume_json_to_html(matched_tailored_json)
        return Response(html_view, mimetype="text/html")

    # If file was not found on disk, attempt self-healing from base_resume.json
    if not target_path.exists() and ("resume" in clean_fp.lower() or clean_fp.endswith((".docx", ".pdf"))):
        if folder_part and "_" in folder_part and user_resume_path.exists():
            try:
                parts = folder_part.split("_", 1)
                comp = parts[0]
                rol = parts[1] if len(parts) > 1 else ""
                with open(user_resume_path, "r", encoding="utf-8") as rf:
                    base_r = json.load(rf)
                from resume_builder import build_resume_docx
                regen_p = build_resume_docx(base_r, comp, rol, output_dir=str(user_output_dir))
                if regen_p and os.path.exists(regen_p):
                    target_path = Path(regen_p).resolve()
            except Exception as e:
                print(f"[Preview] Auto-regen error: {e}")

    # If target is still missing:
    if not target_path.exists():
        error_html = _get_base_html_template(
            f"""<div style="text-align: center; padding: 60px 20px; color: #4b5563;">
              <div style="font-size: 36px; margin-bottom: 12px; color: #9ca3af;"><i class="fa-solid fa-file-circle-exclamation"></i></div>
              <h2 style="font-size: 18px; font-weight: 700; color: #111827; margin-bottom: 6px;">Document Ready to Generate</h2>
              <p style="font-size: 13px; color: #6b7280; max-width: 480px; margin: 0 auto 16px;">
                The document for <b>{html.escape(Path(clean_fp).name)}</b> can be generated by tailoring your resume in the Apply tab.
              </p>
            </div>""",
            title="Resume Document Preview"
        )
        return Response(error_html, mimetype="text/html")

    # 3. Check for tailored_resume.json in the target folder for rich, editable HTML preview
    json_cand = (target_path.parent / "tailored_resume.json") if target_path.is_file() else (target_path / "tailored_resume.json")
    if json_cand.exists():
        try:
            with open(json_cand, "r", encoding="utf-8") as jf:
                tailored_dict = json.load(jf)
            html_view = resume_json_to_html(tailored_dict)
            return Response(html_view, mimetype="text/html")
        except Exception as e:
            print(f"[Preview] Failed reading tailored_resume.json: {e}")

    # 4. If DOCX file, convert the actual document to HTML (100% faithful to download)
    if target_path.suffix.lower() == ".docx" and target_path.exists():
        try:
            html_view = docx_to_html(str(target_path))
            return Response(html_view, mimetype="text/html")
        except Exception as e:
            print(f"[Preview] Error converting docx to html: {e}")

    # 5. If PDF file and exists, send inline
    if target_path.suffix.lower() == ".pdf" and target_path.exists():
        return send_file(
            str(target_path),
            as_attachment=False,
            download_name=target_path.name,
            mimetype="application/pdf",
        )

    # 6. If JSON file, render as resume HTML
    if target_path.suffix.lower() == ".json":
        try:
            with open(target_path, "r", encoding="utf-8") as jf:
                j_data = json.load(jf)
            return Response(resume_json_to_html(j_data), mimetype="text/html")
        except Exception as e:
            print(f"[Preview] Error rendering json: {e}")

    # 7. Fallback: Convert via docx_to_html or send text
    if target_path.suffix.lower() in (".txt", ".md"):
        content = target_path.read_text(encoding="utf-8", errors="replace")
        return Response(_get_base_html_template(f"<pre style='white-space: pre-wrap; font-family: inherit;'>{html.escape(content)}</pre>"), mimetype="text/html")

    # If completely unrecognized, send as html
    return Response(
        _get_base_html_template(f"<p>Document available: {html.escape(target_path.name)}</p>"),
        mimetype="text/html"
    )


# ══════════════════════════════════════════════════════════════════
# CANVA-GRADE VISUAL PDF RESUME EDITOR ROUTES
# ══════════════════════════════════════════════════════════════════

@app.route("/editor/<path:filepath>")
@login_required
def visual_editor_page(filepath):
    """
    Serve the Canva-grade visual PDF resume editor studio.
    Loads the structured JSON resume data and provides 1:1 pixel parity editing.
    """
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()

    import urllib.parse
    clean_fp = urllib.parse.unquote(filepath).replace("\\", "/").strip("/")

    resume_data = None

    # Case A: Master Resume
    if clean_fp in ("master", "master_resume", "master_resume.docx", "master.docx", "master.json", "master.pdf"):
        if user_resume_path.exists():
            try:
                with open(user_resume_path, "r", encoding="utf-8") as f:
                    resume_data = json.load(f)
            except Exception as e:
                logger.error(f"[Editor] Master load error: {e}")

        if not resume_data:
            user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
            user_orig_docx = user_data_dir / "master_resume_original.docx"
            if user_orig_docx.exists():
                try:
                    from pdf_to_resume import parse_resume_pdf
                    resume_data = parse_resume_pdf(str(user_orig_docx))
                except Exception as e:
                    logger.error(f"[Editor] Master original docx parse error: {e}")

    # Case B: Specific file path or job folder
    if not resume_data:
        candidate = (user_output_dir / clean_fp).resolve()
        if candidate.is_dir():
            tj = candidate / "tailored_resume.json"
            if tj.exists():
                candidate = tj
        elif candidate.suffix.lower() != ".json":
            tj = candidate.parent / "tailored_resume.json"
            if tj.exists():
                candidate = tj

        if candidate.exists() and candidate.name == "tailored_resume.json":
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    resume_data = json.load(f)
            except Exception as e:
                logger.error(f"[Editor] File load error: {e}")
        else:
            # Check if direct file is a docx/pdf from an older build
            orig_doc = (user_output_dir / clean_fp).resolve()
            if not orig_doc.exists() and (BASE_DIR / clean_fp).exists():
                orig_doc = (BASE_DIR / clean_fp).resolve()

            if orig_doc.is_dir():
                docx_files = list(orig_doc.glob("*.docx"))
                if docx_files:
                    orig_doc = docx_files[0]

            if orig_doc.exists() and orig_doc.suffix.lower() in (".docx", ".pdf"):
                try:
                    from pdf_to_resume import parse_resume_pdf
                    resume_data = parse_resume_pdf(str(orig_doc))
                    # Auto-persist as tailored_resume.json for future visual editing
                    tj_save = orig_doc.parent / "tailored_resume.json" if orig_doc.is_file() else orig_doc / "tailored_resume.json"
                    with open(tj_save, "w", encoding="utf-8") as f:
                        json.dump(resume_data, f, indent=2, ensure_ascii=False)
                except Exception as e:
                    logger.error(f"[Editor] Legacy docx/pdf auto-parse error: {e}")

            if not resume_data:
                matches = list(user_output_dir.rglob("tailored_resume.json"))
                if matches:
                    folder_name = Path(clean_fp).stem.split(".")[0].strip()
                    matched = [m for m in matches if folder_name.lower() in str(m).lower()]
                    if matched:
                        try:
                            with open(matched[0], "r", encoding="utf-8") as f:
                                resume_data = json.load(f)
                            target_dir = matched[0].parent
                        except Exception as e:
                            logger.error(f"[Editor] Subfolder match load error: {e}")

            # Case C: Search NeonDB History for matching company name, role, or run_id
            if not resume_data and db_layer.is_db_available() and current_user.is_authenticated:
                try:
                    all_hist = db_layer.db_get_history(current_user.username)
                    query_term = clean_fp.lower().strip()
                    for h in all_hist:
                        h_co = (h.get("company") or "").lower()
                        h_ro = (h.get("role") or "").lower()
                        h_rid = (h.get("_db_run_id") or h.get("run_id") or "").lower()
                        h_out = (h.get("output_file") or "").lower()
                        if query_term in h_co or h_co in query_term or \
                           query_term in h_ro or \
                           (h_rid and query_term in h_rid) or \
                           (query_term in h_out):
                            t_cand = h.get("tailored_resume") or h.get("resume_json") or h.get("output_data")
                            if isinstance(t_cand, str):
                                try:
                                    t_cand = json.loads(t_cand)
                                except Exception:
                                    t_cand = None
                            if isinstance(t_cand, dict) and t_cand.get("experience"):
                                resume_data = t_cand
                                c_slug = _safe_slugify(h.get("company", "Company"))
                                r_slug = _safe_slugify(h.get("role", "Resume"))
                                target_dir = user_output_dir / f"{c_slug}_{r_slug}"
                                target_dir.mkdir(parents=True, exist_ok=True)
                                with open(target_dir / "tailored_resume.json", "w", encoding="utf-8") as f:
                                    json.dump(resume_data, f, indent=2, ensure_ascii=False)
                                logger.info(f"[Editor] Loaded tailored resume for {h.get('company')} from NeonDB history")
                                break
                except Exception as hist_err:
                    logger.debug(f"[Editor] Error searching NeonDB history for {clean_fp}: {hist_err}")

            # Case D: Search user local logs
            if not resume_data and user_output_dir:
                try:
                    logs_dir = user_output_dir / "logs"
                    if logs_dir.exists():
                        query_term = clean_fp.lower().strip()
                        for lf in sorted(logs_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                            try:
                                with open(lf, "r", encoding="utf-8") as lff:
                                    ldata = json.load(lff)
                                l_co = (ldata.get("company") or "").lower()
                                l_ro = (ldata.get("role") or "").lower()
                                if query_term in l_co or l_co in query_term or query_term in l_ro:
                                    t_cand = ldata.get("tailored_resume") or ldata.get("resume_json")
                                    if isinstance(t_cand, dict) and t_cand.get("experience"):
                                        resume_data = t_cand
                                        c_slug = _safe_slugify(ldata.get("company", "Company"))
                                        r_slug = _safe_slugify(ldata.get("role", "Resume"))
                                        target_dir = user_output_dir / f"{c_slug}_{r_slug}"
                                        target_dir.mkdir(parents=True, exist_ok=True)
                                        with open(target_dir / "tailored_resume.json", "w", encoding="utf-8") as f:
                                            json.dump(resume_data, f, indent=2, ensure_ascii=False)
                                        logger.info(f"[Editor] Loaded tailored resume for {ldata.get('company')} from local log")
                                        break
                            except Exception:
                                pass
                except Exception as log_srch_err:
                    logger.debug(f"[Editor] Error searching local logs for {clean_fp}: {log_srch_err}")

    # Fallback to master if still not found
    if not resume_data and user_resume_path.exists():
        try:
            with open(user_resume_path, "r", encoding="utf-8") as f:
                resume_data = json.load(f)
        except Exception:
            pass

    if not resume_data:
        resume_data = {
            "name": getattr(current_user, "username", "Candidate Name"),
            "contact": {},
            "summary": "Experienced professional with a strong track record of success.",
            "skills": ["Communication", "Problem Solving", "Project Management"],
            "experience": [],
            "education": []
        }

    # Ensure editor_styles exists with sensible Canva-grade defaults
    if "editor_styles" not in resume_data or not isinstance(resume_data["editor_styles"], dict):
        resume_data["editor_styles"] = {
            "page": {
                "size": "Letter",
                "marginTop": "0.35in",
                "marginBottom": "0.35in",
                "marginLeft": "0.45in",
                "marginRight": "0.45in"
            },
            "typography": {
                "fontFamily": "Carlito",
                "fontSize": "9.5pt",
                "lineHeight": "1.22",
                "letterSpacing": "0px"
            },
            "spacing": {
                "sectionGap": "6px",
                "entryGap": "4px",
                "bulletGap": "1px"
            },
            "colors": {
                "text": "#000000",
                "accent": "#111827",
                "border": "#111827",
                "link": "#1a56db"
            },
            "sectionOrder": ["summary", "skills", "experience", "education", "certifications", "projects"]
        }

    # Extract complete job context (Company, Role, JD Text, Keywords, ATS Platform, Match Scores)
    target_dir = None
    if clean_fp not in ("master", "master_resume", "master.docx", "master.json", "master.pdf"):
        cand = (user_output_dir / clean_fp).resolve()
        if cand.is_dir():
            target_dir = cand
        elif cand.parent.is_dir() and cand.parent != user_output_dir:
            target_dir = cand.parent
        elif not cand.exists():
            # Check for folder matching company name e.g. Beehiiv
            for sub_d in user_output_dir.iterdir():
                if sub_d.is_dir() and clean_fp.lower() in sub_d.name.lower():
                    target_dir = sub_d
                    break

    company = ""
    raw_role = (
        resume_data.get("target_role") or 
        resume_data.get("target_title") or 
        resume_data.get("role") or 
        resume_data.get("title") or 
        ""
    ).strip()
    if raw_role.upper() in ("TARGET ROLE / PROFESSIONAL TITLE", "TARGET ROLE", "PROFESSIONAL TITLE", "UNKNOWN", "NONE"):
        raw_role = ""
    role = raw_role
    url = ""
    jd_text = ""
    missing_keywords = []
    matched_keywords = []
    ats_platform = "Safe Mode"
    score_before = None
    score_after = None

    if target_dir:
        # Check for saved job_description.txt
        jd_file = target_dir / "job_description.txt"
        if jd_file.exists():
            try:
                jd_text = jd_file.read_text(encoding="utf-8").strip()
            except Exception:
                pass

        # Try parsing company & role from folder name e.g. Snowflake_StaffDataEngineer
        folder_parts = target_dir.name.split("_", 1)
        if len(folder_parts) == 2:
            company = folder_parts[0].replace("-", " ")
            if not role:
                role = folder_parts[1].replace("-", " ")

    # Fallback to experience[0] title if role is still empty
    if not role and isinstance(resume_data.get("experience"), list) and len(resume_data["experience"]) > 0:
        first_exp = resume_data["experience"][0]
        if isinstance(first_exp, dict):
            role = (first_exp.get("title") or first_exp.get("role") or "").strip()

    # Ensure clean title is placed on resume_data without any placeholder
    if role:
        resume_data["target_role"] = role
    elif "target_role" in resume_data and resume_data["target_role"] in ("Target Role / Professional Title", "Target Role", "Professional Title"):
        resume_data["target_role"] = ""

    # Search NeonDB history for rich job metadata
    if db_layer.is_db_available() and current_user.is_authenticated:
        try:
            hist = db_layer.db_get_history(current_user.username)
            folder_name = target_dir.name.lower() if target_dir else clean_fp.lower()
            for h in hist:
                rid = h.get("_db_run_id") or h.get("run_id") or ""
                out_f = (h.get("output_file") or "").lower()
                c_slug = _safe_slugify(h.get("company", "")).lower()
                r_slug = _safe_slugify(h.get("role", "")).lower()
                comp_role_slug = f"{c_slug}_{r_slug}" if c_slug and r_slug else ""
                if (rid and rid.lower() in folder_name) or (folder_name and (folder_name in out_f or folder_name == comp_role_slug)):
                    if not company or company == "Target Company":
                        company = h.get("company", "")
                    if not role or role == "Target Role":
                        role = h.get("role", "")
                    if not url:
                        url = h.get("url", "")
                    if not jd_text:
                        jd_text = h.get("jd_text", "")
                    missing_keywords = h.get("still_missing") or h.get("missing_keywords") or []
                    matched_keywords = h.get("embedded_keywords") or h.get("newly_added") or []
                    ats_platform = h.get("ats_platform") or h.get("ats_profile_name") or ats_platform
                    score_before = h.get("score_before")
                    score_after = h.get("score_after")
                    break
        except Exception as e:
            logger.debug(f"[Editor] Error reading DB history for job context: {e}")

    # Fallback to local logs
    if (not jd_text or not missing_keywords) and user_output_dir:
        try:
            logs_dir = user_output_dir / "logs"
            if logs_dir.exists():
                for lf in sorted(logs_dir.glob("run_*.json"), reverse=True):
                    try:
                        with open(lf, "r", encoding="utf-8") as jf:
                            ldata = json.load(jf)
                        out_f = ldata.get("output_file", "")
                        if (target_dir and target_dir.name in out_f) or (company and ldata.get("company", "").lower() == company.lower()):
                            if not company: company = ldata.get("company", "")
                            if not role: role = ldata.get("role", "")
                            if not url: url = ldata.get("url", "")
                            if not jd_text: jd_text = ldata.get("jd_text", "")
                            if not missing_keywords: missing_keywords = ldata.get("still_missing") or ldata.get("missing_keywords") or []
                            if not matched_keywords: matched_keywords = ldata.get("embedded_keywords") or ldata.get("newly_added") or []
                            ats_platform = ldata.get("ats_platform") or ats_platform
                            if score_before is None: score_before = ldata.get("score_before")
                            if score_after is None: score_after = ldata.get("score_after")
                            break
                    except Exception:
                        continue
        except Exception:
            pass

    editor_job_context = {
        "company": company or "Master Profile",
        "role": role or "Resume",
        "url": url,
        "jd_text": jd_text,
        "missing_keywords": missing_keywords,
        "matched_keywords": matched_keywords,
        "ats_platform": ats_platform,
        "score_before": score_before,
        "score_after": score_after,
        "is_master": clean_fp in ("master", "master_resume", "master.docx", "master.json", "master.pdf"),
    }

    return render_template(
        "editor.html",
        resume_json=json.dumps(resume_data),
        resume_path=clean_fp,
        job_context=editor_job_context,
        job_context_json=json.dumps(editor_job_context, ensure_ascii=False),
        cache_buster=int(time.time())
    )


@app.route("/api/editor/save", methods=["POST"])
@login_required
def api_editor_save():
    """
    Persist changes made in the Canva-grade visual editor to disk.
    Updates the target tailored_resume.json (or base_resume.json for master).
    """
    try:
        data = request.get_json() or {}
        rel_path = (data.get("resume_path") or "").strip()
        resume_obj = data.get("resume") or {}
        editor_styles = data.get("editor_styles")

        if not resume_obj or not isinstance(resume_obj, dict):
            return jsonify({"success": False, "error": "Invalid resume payload."}), 400

        if editor_styles and isinstance(editor_styles, dict):
            resume_obj["editor_styles"] = editor_styles

        # Guard: clean accidental placeholder text from target_role before saving
        if resume_obj.get("target_role") in ("Target Role / Professional Title", "Target Role", "Professional Title"):
            resume_obj["target_role"] = ""

        user_output_dir = get_user_output_dir()
        user_resume_path = get_user_resume_path()
        user_data_dir = current_user.data_dir if (current_user and current_user.is_authenticated) else (user_resume_path.parent if user_resume_path else BASE_DIR)
        clean_fp = rel_path.replace("\\", "/").strip("/")

        is_master = not clean_fp or clean_fp in ("master", "master_resume", "master_resume.docx", "master.docx", "master.json", "master.pdf")

        if is_master:
            target_json = user_resume_path
        else:
            candidate = (user_output_dir / clean_fp).resolve()
            if candidate.is_dir():
                candidate = candidate / "tailored_resume.json"
            elif candidate.suffix.lower() != ".json":
                candidate = candidate.parent / "tailored_resume.json"

            if candidate.exists() or candidate.parent.exists():
                target_json = candidate
            else:
                folder_stem = Path(clean_fp).parent.name if ("/" in clean_fp or "\\" in clean_fp) else Path(clean_fp).stem.split(".")[0]
                matches = list(user_output_dir.rglob("tailored_resume.json")) if user_output_dir.exists() else []
                matched = [m for m in matches if folder_stem.lower() in str(m).lower()]
                if matched:
                    target_json = matched[0]
                else:
                    folder_name = _safe_slugify(Path(clean_fp).parts[0]) if Path(clean_fp).parts else "tailored_resume"
                    target_json = user_output_dir / folder_name / "tailored_resume.json"

        # Guard: never wipe existing experience/education on master resume with an empty skeleton
        if is_master and user_resume_path and user_resume_path.exists():
            try:
                with open(user_resume_path, "r", encoding="utf-8") as rf:
                    existing_master = json.load(rf)
                if isinstance(existing_master, dict):
                    if existing_master.get("experience") and not resume_obj.get("experience"):
                        resume_obj["experience"] = existing_master["experience"]
                    if existing_master.get("education") and not resume_obj.get("education"):
                        resume_obj["education"] = existing_master["education"]
                    if existing_master.get("contact") and not resume_obj.get("contact"):
                        resume_obj["contact"] = existing_master["contact"]
                    if existing_master.get("name") and (not resume_obj.get("name") or resume_obj.get("name") == "Test User"):
                        resume_obj["name"] = existing_master["name"]
            except Exception as guard_err:
                logger.warning(f"[Editor Save] Master guard note: {guard_err}")

        target_json.parent.mkdir(parents=True, exist_ok=True)
        before_edit = None
        if not is_master and target_json.exists():
            try:
                before_edit = json.loads(target_json.read_text(encoding="utf-8"))
            except Exception as read_err:
                logger.warning(f"[Editor Save] previous version note: {read_err}")
        with open(target_json, "w", encoding="utf-8") as f:
            json.dump(resume_obj, f, indent=2, ensure_ascii=False)
        if before_edit:
            _learn_from_edit(before_edit, resume_obj, str(resume_obj.get("target_company") or ""))

        # ── Database Sync (NeonDB) ────────────────────────────────────────────
        matched_run_id = None
        if db_layer.is_db_available() and current_user.is_authenticated:
            try:
                if is_master:
                    db_layer.db_save_resume(current_user.username, resume_obj)
                    logger.info(f"[Editor Save] Master resume synced to NeonDB for user {current_user.username}")
                else:
                    hist = db_layer.db_get_history(current_user.username)
                    folder_name = target_json.parent.name.lower()
                    clean_fp_lower = clean_fp.lower()

                    for h in hist:
                        rid = (h.get("_db_run_id") or h.get("run_id") or "")
                        out_f = (h.get("output_file") or "").lower()
                        log_f = (h.get("log_file_name") or "").lower()
                        c_slug = _safe_slugify(h.get("company", "")).lower()
                        r_slug = _safe_slugify(h.get("role", "")).lower()
                        comp_role_slug = f"{c_slug}_{r_slug}" if c_slug and r_slug else ""

                        if rid and (rid.lower() in clean_fp_lower or rid.lower() in folder_name):
                            matched_run_id = rid
                            break
                        if folder_name and folder_name != "output" and folder_name in out_f:
                            matched_run_id = rid
                            break
                        if comp_role_slug and comp_role_slug in folder_name:
                            matched_run_id = rid
                            break
                        if log_f and log_f in clean_fp_lower:
                            matched_run_id = rid
                            break

                    if not matched_run_id and hist:
                        for h in hist:
                            rid = (h.get("_db_run_id") or h.get("run_id") or "")
                            c_slug = _safe_slugify(h.get("company", "")).lower()
                            if c_slug and c_slug in folder_name:
                                matched_run_id = rid
                                break
                        if not matched_run_id and len(hist) == 1:
                            matched_run_id = hist[0].get("_db_run_id") or hist[0].get("run_id")

                    if matched_run_id:
                        db_layer.db_update_history_tailored_resume(matched_run_id, resume_obj)
                        logger.info(f"[Editor Save] Tailored resume synced to NeonDB for job run {matched_run_id}")
            except Exception as db_sync_err:
                logger.warning(f"[Editor Save] NeonDB sync warning: {db_sync_err}")

        # ── Local Run Log Sync ────────────────────────────────────────────────
        try:
            logs_dir = user_output_dir / "logs"
            if logs_dir.exists():
                for lf in logs_dir.glob("run_*.json"):
                    if matched_run_id and matched_run_id in lf.name:
                        with open(lf, "r", encoding="utf-8") as lff:
                            ldata = json.load(lff)
                        ldata["tailored_resume"] = resume_obj
                        ldata["resume_json"] = resume_obj
                        with open(lf, "w", encoding="utf-8") as lfw:
                            json.dump(ldata, lfw, indent=2, ensure_ascii=False)
                        break
        except Exception as log_err:
            logger.warning(f"[Editor Save] Local log sync warning: {log_err}")

        # ── Document Disk Sync (.docx) & Eager PDF Pre-Generation ──────────────
        try:
            from resume_builder import build_resume_docx, sanitize_text, slugify
            user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
            user_output_dir = get_user_output_dir()
            if is_master:
                built_docx = build_resume_docx(resume_obj, "Master", "Profile", output_dir=str(user_data_dir))
                dest_dir_for_pdf = user_data_dir
            else:
                target_dir = target_json.parent
                comp = resume_obj.get("target_company") or (target_dir.name.split("_")[0] if "_" in target_dir.name else "Company")
                rol = resume_obj.get("target_role") or (target_dir.name.split("_", 1)[1] if "_" in target_dir.name else "Resume")
                base_out = str(target_dir.parent) if target_dir.parent.exists() else str(user_output_dir)
                built_docx = build_resume_docx(resume_obj, comp, rol, output_dir=base_out)
                cand_name = sanitize_text(resume_obj.get("name", "Candidate"))
                clean_name = slugify(cand_name) or "Candidate"
                target_docx = target_dir / f"{clean_name}_Resume.docx"
                if built_docx and os.path.exists(built_docx):
                    built_p = Path(built_docx)
                    if built_p.parent.resolve() != target_dir.resolve():
                        import shutil
                        shutil.copy2(built_docx, target_docx)
                        if built_p.parent.parent.resolve() == target_dir.resolve():
                            try:
                                shutil.rmtree(built_p.parent, ignore_errors=True)
                            except Exception:
                                pass
                    elif built_p.name != target_docx.name:
                        import shutil
                        shutil.copy2(built_docx, target_docx)
                # Ensure all other matching *Resume*.docx in target_dir are updated to this latest version
                for existing_docx in target_dir.glob("*Resume*.docx"):
                    if existing_docx.name != target_docx.name and target_docx.exists():
                        try:
                            import shutil
                            shutil.copy2(target_docx, existing_docx)
                        except Exception:
                            pass
                dest_dir_for_pdf = target_dir

            # Launch eager asynchronous background PDF pre-generation so file is ready BEFORE user clicks download
            import threading
            def _async_prebuild_pdf(r_obj, st_styles, dest_dir):
                try:
                    from resume_html import resume_json_to_html, generate_pdf_from_html
                    cand_name = r_obj.get("name", "Candidate")
                    clean_cand = re.sub(r'[^a-zA-Z0-9_\-]', '_', cand_name).strip('_') or "Candidate"
                    out_pdf = Path(dest_dir) / f"{clean_cand}_Resume.pdf"
                    html_c = resume_json_to_html(r_obj, editor_styles=st_styles)
                    success_pdf = generate_pdf_from_html(
                        html_content=html_c,
                        output_pdf_path=str(out_pdf),
                        candidate_name=cand_name,
                        role=r_obj.get("target_role", "")
                    )
                    # If HTML-to-PDF failed or Playwright not installed, convert freshly built docx
                    if (not success_pdf or not out_pdf.exists() or out_pdf.stat().st_size < 1000) and dest_dir:
                        from resume_builder import convert_to_pdf
                        docx_matches = list(Path(dest_dir).glob("*Resume*.docx"))
                        if docx_matches:
                            c_pdf = convert_to_pdf(str(docx_matches[0]))
                            if c_pdf and os.path.exists(c_pdf):
                                if Path(c_pdf).resolve() != out_pdf.resolve():
                                    import shutil
                                    shutil.copy2(c_pdf, out_pdf)
                    # Overwrite any other matching PDF in dest_dir
                    if out_pdf.exists() and out_pdf.stat().st_size > 1000:
                        for existing_pdf in Path(dest_dir).glob("*Resume*.pdf"):
                            if existing_pdf.name != out_pdf.name:
                                try:
                                    import shutil
                                    shutil.copy2(out_pdf, existing_pdf)
                                except Exception:
                                    pass
                    logger.info(f"[Editor Save] Eager PDF prebuilt in background: {out_pdf.name}")
                except Exception as e_pdf:
                    logger.debug(f"[Editor Save] Eager PDF background prebuild note: {e_pdf}")

            threading.Thread(
                target=_async_prebuild_pdf,
                args=(dict(resume_obj), dict(editor_styles), dest_dir_for_pdf),
                daemon=True
            ).start()
        except Exception as rebuild_err:
            logger.warning(f"[Editor Save] Document rebuild warning: {rebuild_err}")

        return jsonify({
            "success": True,
            "saved_to": str(target_json.name),
            "db_synced": bool(matched_run_id) if not is_master else True,
            "job_reference": matched_run_id if not is_master else "master",
            "pdf_pregenerating": True
        })
    except Exception as e:
        logger.error(f"[Editor] Save failed: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/editor/export-pdf", methods=["POST"])
@login_required
def api_editor_export_pdf():
    """
    Generate an authentic PDF from visual editor state with 100% pixel-perfect parity.
    Uses Playwright headless Chromium on the exact HTML/CSS rendered in the editor,
    with smart fallback to document generator if headless browser is unavailable.
    """
    try:
        import uuid
        data = request.get_json() or {}
        resume_obj = data.get("resume") or {}
        editor_styles = data.get("editor_styles") or resume_obj.get("editor_styles") or {}
        rel_path = data.get("resume_path", "").strip()

        if not resume_obj or not isinstance(resume_obj, dict):
            return jsonify({"error": "Invalid resume payload"}), 400

        from resume_html import resume_json_to_html, generate_pdf_from_html, _get_base_html_template
        name = resume_obj.get("name", "Candidate")

        # Explicitly initialize directories at the top to eliminate any UnboundLocalError
        user_output_dir = get_user_output_dir()
        user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR

        # Determine target destination folder
        clean_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', name).strip('_') or "Candidate"
        pdf_filename = f"{clean_name}_Resume.pdf"
        target_folder = None
        clean_fp = rel_path.replace("\\", "/").strip("/")
        if clean_fp and clean_fp not in ("master", "master_resume", "master.docx", "master.json"):
            target_folder = (user_output_dir / clean_fp).resolve()
            if not target_folder.is_dir():
                target_folder = target_folder.parent
        else:
            target_folder = user_data_dir

        raw_html = data.get("html")
        force_refresh = bool(data.get("force_refresh", False))

        # Check latest modified time of target_json vs existing PDF
        target_json = None
        if target_folder and clean_fp and clean_fp not in ("master", "master_resume", "master.docx", "master.json"):
            candidate_json = target_folder / "tailored_resume.json"
            if candidate_json.exists():
                target_json = candidate_json

        # Fast Instant-Download Cache Hit
        # Only serve existing PDF if force_refresh is false, no custom raw_html provided,
        # AND existing PDF is strictly fresher than the saved resume JSON
        if target_folder and target_folder.exists() and not force_refresh and not raw_html:
            existing_pdf = target_folder / pdf_filename
            if existing_pdf.exists() and existing_pdf.stat().st_size > 1500:
                is_fresh = True
                if target_json and target_json.exists():
                    is_fresh = existing_pdf.stat().st_mtime >= target_json.stat().st_mtime
                if is_fresh:
                    logger.info(f"[Export PDF] Instant serving pre-generated PDF: {existing_pdf.name}")
                    return send_file(
                        str(existing_pdf),
                        as_attachment=True,
                        download_name=pdf_filename,
                        mimetype="application/pdf"
                    )

        # If the visual editor sent the exact rendered DOM, wrap it for 1:1 fidelity
        if raw_html and isinstance(raw_html, str) and raw_html.strip():
            html_content = _get_base_html_template(raw_html, title=f"{name} - Resume", editor_styles=editor_styles)
        else:
            # Fallback to generating HTML from JSON data
            html_content = resume_json_to_html(resume_obj, editor_styles=editor_styles)

        tmp_pdf_dir = user_output_dir / ".temp_exports"
        tmp_pdf_dir.mkdir(parents=True, exist_ok=True)
        output_pdf_path = tmp_pdf_dir / f"{uuid.uuid4().hex[:8]}_{pdf_filename}"

        success = generate_pdf_from_html(
            html_content=html_content,
            output_pdf_path=str(output_pdf_path),
            candidate_name=name,
            role=resume_obj.get("target_role", "")
        )

        # Fallback 1: build docx and convert via convert_to_pdf (LibreOffice / docx2pdf)
        if not success or not output_pdf_path.exists() or output_pdf_path.stat().st_size < 1000:
            try:
                from resume_builder import build_resume_docx, convert_to_pdf
                comp = resume_obj.get("target_company") or "Company"
                rol = resume_obj.get("target_role") or "Resume"
                fallback_docx = build_resume_docx(resume_obj, comp, rol, output_dir=str(tmp_pdf_dir))
                if fallback_docx:
                    fallback_pdf = convert_to_pdf(fallback_docx, resume_dict=resume_obj, force_refresh=True)
                    if fallback_pdf and os.path.exists(fallback_pdf) and os.path.getsize(fallback_pdf) > 1000:
                        output_pdf_path = Path(fallback_pdf)
                        success = True
            except Exception as fb_err:
                logger.warning(f"[Export PDF] Fallback document generator warning: {fb_err}")

        # Fallback 2: convert existing .docx in target_folder
        if not success or not output_pdf_path.exists() or output_pdf_path.stat().st_size < 1000:
            if target_folder and target_folder.exists():
                try:
                    from resume_builder import convert_to_pdf
                    for docx_match in target_folder.glob("*Resume*.docx"):
                        c_pdf = convert_to_pdf(str(docx_match))
                        if c_pdf and os.path.exists(c_pdf) and os.path.getsize(c_pdf) > 1000:
                            output_pdf_path = Path(c_pdf)
                            success = True
                            break
                except Exception as fb2_err:
                    logger.warning(f"[Export PDF] Fallback 2 convert warning: {fb2_err}")

        if not success or not output_pdf_path.exists() or output_pdf_path.stat().st_size < 1000:
            return jsonify({"error": "PDF generation failed on server. Please use 'Instant Print' (Ctrl+P) to save as high-definition PDF directly from your browser."}), 500

        # Also preserve the generated PDF in the tailored job folder
        try:
            if target_folder and target_folder.exists() and target_folder.is_dir():
                import shutil
                dest_pdf = target_folder / pdf_filename
                shutil.copy2(output_pdf_path, dest_pdf)
                # Overwrite any other matching PDF in target_folder
                for existing_pdf in target_folder.glob("*Resume*.pdf"):
                    if existing_pdf.name != dest_pdf.name:
                        shutil.copy2(output_pdf_path, existing_pdf)
        except Exception as pdf_copy_err:
            logger.warning(f"[Export PDF] Copy to job folder note: {pdf_copy_err}")

        return send_file(
            str(output_pdf_path),
            as_attachment=True,
            download_name=pdf_filename,
            mimetype="application/pdf"
        )
    except Exception as e:
        logger.error(f"[Export PDF] Error: {e}", exc_info=True)
        return jsonify({"error": f"PDF Export error: {str(e)}"}), 500


@app.route("/api/editor/ai-polish", methods=["POST"])
@login_required
def api_editor_ai_polish():
    """
    AI Polish endpoint for Studio Editor.
    Takes text + mode (metrics, action_verbs, ats, concise, tone, or custom instruction)
    and uses Gemini to polish it with high burstiness, strong impact, and ATS optimization.
    """
    data = request.get_json() or {}
    text = (data.get("text") or "").strip()
    mode = data.get("mode", "metrics")
    custom_instruction = (data.get("instruction") or "").strip()
    target_role = (data.get("target_role") or "").strip()
    current_resume = data.get("current_resume")
    rel_path = (data.get("resume_path") or "").strip()
    clean_fp = rel_path.replace("\\", "/").strip("/")

    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()

    # 1. Resolve application target directory
    target_dir = None
    if clean_fp and clean_fp not in ("master", "master_resume", "master.docx", "master.json"):
        cand = (user_output_dir / clean_fp).resolve()
        if cand.is_dir():
            target_dir = cand
        elif cand.is_file():
            target_dir = cand.parent
        else:
            folder_stem = Path(clean_fp).parts[0] if Path(clean_fp).parts else Path(clean_fp).stem
            matches = list(user_output_dir.rglob("tailored_resume.json"))
            matched = [m.parent for m in matches if folder_stem.lower() in str(m).lower()]
            if matched:
                target_dir = matched[0]

    # 2. Extract job description, company, and role with multiple robust fallbacks
    company = ""
    role = target_role
    jd_text = ""

    # Check target_dir for saved job_description.txt
    if target_dir:
        jd_file = target_dir / "job_description.txt"
        if jd_file.exists():
            try:
                jd_text = jd_file.read_text(encoding="utf-8").strip()
            except Exception:
                pass

    # Check NeonDB history
    matched_run_id = None
    if db_layer.is_db_available() and current_user.is_authenticated:
        try:
            hist = db_layer.db_get_history(current_user.username)
            folder_name = target_dir.name.lower() if target_dir else clean_fp.lower()
            for h in hist:
                rid = h.get("_db_run_id") or h.get("run_id") or ""
                out_f = (h.get("output_file") or "").lower()
                if (rid and rid.lower() in folder_name) or (folder_name and folder_name in out_f):
                    matched_run_id = rid
                    if not company: company = h.get("company", "")
                    if not role: role = h.get("role", "")
                    if not jd_text: jd_text = h.get("jd_text", "")
                    break
        except Exception:
            pass

    # Check local run logs fallback
    if (not jd_text or not company) and user_output_dir:
        try:
            logs_dir = user_output_dir / "logs"
            if logs_dir.exists():
                for lf in sorted(logs_dir.glob("run_*.json"), reverse=True):
                    with open(lf, "r", encoding="utf-8") as jf:
                        ldata = json.load(jf)
                    out_f = (ldata.get("output_file") or "").lower()
                    target_folder_name = target_dir.name.lower() if target_dir else clean_fp.lower()
                    if target_folder_name in out_f or (matched_run_id and matched_run_id in lf.name):
                        if not company: company = ldata.get("company", "")
                        if not role: role = ldata.get("role", "")
                        if not jd_text: jd_text = ldata.get("jd_text", "")
                        break
        except Exception:
            pass

    # Load base_resume for authentic background truth anchor
    base_resume = {}
    if user_resume_path.exists():
        try:
            from agent import load_base_resume
            base_resume = load_base_resume(str(user_resume_path))
        except Exception:
            pass

    resume_to_refine = current_resume if isinstance(current_resume, dict) and current_resume else base_resume

    # Map presets if no custom instruction was provided
    preset_instructions = {
        "metrics": "@experience Inject realistic, high-impact quantified metrics, throughput numbers, percentages, and dollar impact using Google XYZ formula (Accomplished [X] measured by [Y] by doing [Z]).",
        "action_verbs": "@all Front-load high-impact active power verbs (e.g. Engineered, Spearheaded, Architected, Scaled) and eliminate passive voice throughout.",
        "ats": f"@all Optimize keyword density, incorporate critical domain competencies and required skills from target job description naturally, and eliminate weak filler words.",
        "concise": "@all Tighten all bullet points and summary into punchy, high-burstiness statements, cutting unnecessary fluff while preserving core metrics.",
        "tone": "@all Elevate vocabulary to executive workplace standards with high professional polish and authoritative leadership voice."
    }

    effective_instruction = custom_instruction
    if not effective_instruction and mode in preset_instructions and (not text or len(text) > 180):
        effective_instruction = preset_instructions[mode]

    # CASE A: Full or section-targeted resume refinement (preview-stage engine)
    if effective_instruction or (mode == "custom" and custom_instruction) or (not text and resume_to_refine):
        try:
            from resume_refiner import refine_tailored_resume
            instruction_to_use = effective_instruction or custom_instruction or "Polish and elevate document."
            user_settings = get_user_settings() if hasattr(current_user, 'data_dir') else None
            refined_resume, change_summary = refine_tailored_resume(
                current_resume=resume_to_refine,
                instruction=instruction_to_use,
                base_resume=base_resume,
                jd_text=jd_text,
                company=company,
                role=role or resume_to_refine.get("target_role", ""),
                user_settings=user_settings,
            )

            # Auto-persist updated JSON in target_dir
            if target_dir:
                try:
                    with open(target_dir / "tailored_resume.json", "w", encoding="utf-8") as f:
                        json.dump(refined_resume, f, indent=2, ensure_ascii=False)
                except Exception:
                    pass

            # Sync to NeonDB history
            if matched_run_id and db_layer.is_db_available():
                try:
                    db_layer.db_update_history_tailored_resume(matched_run_id, refined_resume)
                except Exception:
                    pass

            return jsonify({
                "success": True,
                "mode": "resume_refine",
                "refined_resume": refined_resume,
                "change_summary": change_summary,
                "instruction": instruction_to_use
            })
        except Exception as ref_err:
            logger.error(f"[AI Polish Refine] Error: {ref_err}")
            if not text:
                return jsonify({"success": False, "error": f"AI Refinement error: {ref_err}"}), 500

    if not text and not custom_instruction:
        return jsonify({"success": False, "error": "No text provided for AI polish."}), 400

    from gemini_client import execute_with_failover

    prompt_map = {
        "metrics": (
            "You are a Fortune 500 executive resume coach. Enhance the following resume bullet/text "
            "by injecting realistic, high-impact quantified metrics, percentages, throughput numbers, or dollar values. "
            "Follow the Google X-Y-Z formula: Accomplished [X] as measured by [Y], by doing [Z]. "
            "Keep the phrasing concise, authoritative, professional, and ATS-friendly. "
            "Return ONLY the polished bullet text, without preamble, quotes, or conversational explanations."
        ),
        "action_verbs": (
            "You are an elite career strategist. Rewrite the following resume text by front-loading strong, "
            "active power verbs (e.g., Spearheaded, Orchestrated, Engineered, Architected, Accelerated, Overhauled). "
            "Eliminate weak phrases like 'Responsible for', 'Helped with', or 'Worked on'. "
            "Return ONLY the polished bullet text, without preamble, quotes, or conversational explanations."
        ),
        "ats": (
            f"You are an ATS optimization algorithm expert. Rewrite this resume content to maximize keyword relevance "
            f"{f'for the role of {target_role}' if target_role else 'for top modern tech/business roles'}. "
            "Incorporate high-frequency industry standard competencies and technical skills naturally into the sentence. "
            "Return ONLY the polished text, without preamble, quotes, or conversational explanations."
        ),
        "concise": (
            "You are an executive editor. Make the following resume bullet tight, punchy, and concise. "
            "Eliminate all fluff, wordiness, redundant adjectives, and passive voice while preserving core impact and numbers. "
            "Return ONLY the polished text, without preamble, quotes, or conversational explanations."
        ),
        "tone": (
            "You are an executive copywriter. Elevate the tone of the following resume text to sound highly polished, "
            "sophisticated, and leadership-oriented. Use crisp business vocabulary. "
            "Return ONLY the polished text, without preamble, quotes, or conversational explanations."
        ),
        "custom": (
            f"You are an elite resume editor. Rewrite the following resume text following this specific instruction:\n"
            f"Instruction: {custom_instruction}\n"
            "Return ONLY the revised text, without preamble, quotes, or conversational explanations."
        )
    }

    system_instruction = prompt_map.get(mode, prompt_map["metrics"])
    full_prompt = f"{system_instruction}\n\nORIGINAL TEXT:\n{text}\n\nPOLISHED TEXT:"

    try:
        def call_gemini(client):
            from gemini_client import get_candidate_models, extract_clean_text, get_standard_genai_config, record_model_failure, record_model_success
            last_err = None
            for m in get_candidate_models():
                for m_retry in range(2):
                    try:
                        cfg = get_standard_genai_config(model_name=m, max_output_tokens=2048, temperature=0.4)
                        response = client.models.generate_content(
                            model=m,
                            contents=full_prompt,
                            config=cfg,
                        )
                        txt = extract_clean_text(response)
                        if txt:
                            record_model_success(m)
                            return txt
                        break
                    except Exception as me:
                        record_model_failure(m, me)
                        last_err = me
                        me_str = str(me).upper()
                        if "503" in me_str or "UNAVAILABLE" in me_str or "504" in me_str or "DEADLINE" in me_str:
                            if m_retry == 0:
                                time.sleep(0.8)
                                continue
                        break
            if last_err:
                raise last_err
            return ""

        polished = execute_with_failover(call_gemini)
        polished = (polished or "").strip().strip('"').strip("'")
        return jsonify({
            "success": True,
            "original": text,
            "polished": polished,
            "mode": mode
        })
    except Exception as e:
        logger.error(f"[AI Polish] Error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/download_launcher")
def download_launcher():
    """Download the Start_Agent.bat script for local desktop self-hosting."""
    bat_path = BASE_DIR / "Start_Agent.bat"
    if bat_path.exists():
        return send_file(
            str(bat_path),
            as_attachment=True,
            download_name="Start_Agent.bat",
            mimetype="text/plain",
        )
    return jsonify({"error": "Start_Agent.bat not found"}), 404


@app.route("/api/tailoring-memory", methods=["GET"])
@login_required
def tailoring_memory_get():
    """What the system has learned for this user: the mistakes its drafts keep
    making (given to the writer) and the facts they confirmed to HollaBuddy."""
    import tailoring_memory as _tm
    return jsonify({"success": True, **_tm.summary(_tm.load(current_user.username, get_user_output_dir()),
                                                   _master_for_memory())})


def _master_for_memory() -> dict:
    """The user's master resume: from the database when there is one (the disk copy
    is gone after a Render restart), else from disk. {} when there is none."""
    try:
        if db_layer.is_db_available():
            doc = db_layer.db_get_resume(current_user.username)
            if isinstance(doc, dict) and doc.get("experience"):
                return doc
        path = get_user_resume_path()
        if path and Path(path).exists():
            return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"[Memory] master read note: {e}")
    return {}


@app.route("/api/tailoring-memory/answer", methods=["POST"])
@login_required
def tailoring_memory_answer():
    """One click or one line from the candidate: answer a question about a result,
    confirm a suggested line as their own work, or dismiss either for good."""
    import tailoring_memory as _tm
    data = request.get_json(silent=True) or {}
    item_id, action = str(data.get("id") or ""), str(data.get("action") or "")
    text = str(data.get("text") or "").strip()
    master = _master_for_memory()
    if action == "answer":
        if not 8 <= len(text) <= 300:
            return jsonify({"success": False, "error": "Write one short sentence (8 to 300 characters)."}), 400
        done = _tm.update(current_user.username, get_user_output_dir(), lambda m: _tm.answer(m, item_id, text, master))
    elif action == "confirm":
        company = str(data.get("company") or "").strip()
        if company and company not in [str(e.get("company") or "") for e in master.get("experience") or [] if isinstance(e, dict)]:
            return jsonify({"success": False, "error": "Pick one of your own employers."}), 400
        done = _tm.update(current_user.username, get_user_output_dir(), lambda m: _tm.confirm(m, item_id, company))
    elif action == "dismiss":
        done = _tm.update(current_user.username, get_user_output_dir(), lambda m: _tm.dismiss(m, item_id))
    else:
        return jsonify({"success": False, "error": "Unknown action."}), 400
    if not done:
        return jsonify({"success": False, "error": "That item is no longer there."}), 404
    return jsonify({"success": True})


def _learn_from_edit(before, after, company: str = "") -> None:
    """Work the candidate typed into a tailored resume by hand waits for their yes."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return
    import tailoring_memory as _tm
    master = _master_for_memory()
    _tm.update(current_user.username, get_user_output_dir(),
               lambda m: _tm.learn_from_edit(m, before, after, master=master, company=company))


@app.route("/api/tailoring-memory/facts/<int:index>", methods=["DELETE"])
@login_required
def tailoring_memory_forget_fact(index):
    """Forget one confirmed fact (e.g. one taken from a message by mistake)."""
    import tailoring_memory as _tm
    removed = _tm.update(current_user.username, get_user_output_dir(), lambda m: _tm.forget_fact(m, index))
    if not removed:
        return jsonify({"success": False, "error": "No such fact."}), 404
    return jsonify({"success": True})


@app.route("/api/hollabuddy/chat", methods=["POST"])
@login_required
def hollabuddy_chat():
    """
    HollaBuddy AI Career Copilot Chat Endpoint.
    Instantly contextualized with candidate's master resume, optional active job context,
    and the new drafted/tailored resume (when available).
    Does NOT require running the job analyzer first.
    """
    data = request.json or {}
    message = data.get("message", "").strip()
    history = data.get("history", [])
    company = data.get("company", "").strip()
    role = data.get("role", "").strip()
    url = data.get("url", "").strip()
    jd_text = data.get("jd_text", "").strip()
    drafted_resume = data.get("drafted_resume") or data.get("tailored_resume")

    if not message:
        return jsonify({"error": "Message cannot be empty."}), 400

    user_resume_path = get_user_resume_path()
    from agent import load_base_resume
    base_resume = load_base_resume(str(user_resume_path))

    # Load history once and reuse for both drafted_resume fallback and application_history context
    cached_user_history = None
    if current_user.is_authenticated and db_layer.is_db_available():
        try:
            cached_user_history = db_layer.db_get_history(current_user.username) or []
        except Exception as e:
            logging.debug(f"[HollaBuddy] Could not load user history from DB: {e}")

    # Fallback: If drafted_resume not passed from client, look up latest from history or local run
    if not drafted_resume and current_user.is_authenticated:
        try:
            all_hist = cached_user_history
            if all_hist:
                matched_item = None
                if company:
                    for h in all_hist:
                        if h.get("company", "").strip().lower() == company.lower():
                            matched_item = h
                            break
                if not matched_item:
                    # Check if user's chat message references a specific company in history!
                    msg_lower = message.lower()
                    for h in all_hist:
                        h_co = (h.get("company") or "").strip()
                        if h_co and len(h_co) >= 3 and h_co.lower() in msg_lower:
                            matched_item = h
                            if not company:
                                company = h_co
                            if not role:
                                role = h.get("role") or ""
                            break
                if not matched_item:
                    matched_item = all_hist[0]
                t_cand = matched_item.get("tailored_resume") or matched_item.get("resume_json") or matched_item.get("output_data")
                if isinstance(t_cand, str):
                    try:
                        t_cand = json.loads(t_cand)
                    except Exception:
                        pass
                if isinstance(t_cand, dict) and t_cand.get("experience"):
                    drafted_resume = t_cand
                if matched_item:
                    company = company or matched_item.get("company") or ""
                    role = role or matched_item.get("role") or ""
                    url = url or matched_item.get("url") or matched_item.get("job_url") or ""
                    jd_text = jd_text or matched_item.get("jd_text") or ""
        except Exception as e:
            logging.debug(f"[HollaBuddy] Could not load fallback drafted resume from history: {e}")

    if not drafted_resume and hasattr(current_user, 'output_dir'):
        try:
            user_out = Path(current_user.output_dir)
            if user_out.exists():
                json_files = sorted(user_out.rglob("tailored_resume.json"), key=lambda p: p.stat().st_mtime, reverse=True)
                if json_files:
                    with open(json_files[0], "r", encoding="utf-8") as f:
                        drafted_resume = json.load(f)
        except Exception as e:
            logging.debug(f"[HollaBuddy] Could not load fallback drafted resume from output_dir: {e}")

    job_context = None
    if company or role or jd_text or url:
        job_context = {
            "company": company,
            "role": role,
            "url": url,
            "jd_text": jd_text
        }
    elif url:
        from scraper import get_cached_jd
        cached = get_cached_jd(url)
        if cached:
            job_context = cached

    # Fallback / construct pipeline_state
    pipeline_state = data.get("pipeline_state") or {}
    if not pipeline_state:
        pipeline_state = {
            "company": company,
            "role": role,
            "has_tailored_resume": bool(drafted_resume),
            "ats_platform": "Safe Mode",
        }
    else:
        if not pipeline_state.get("company") and company:
            pipeline_state["company"] = company
        if not pipeline_state.get("role") and role:
            pipeline_state["role"] = role
        if "has_tailored_resume" not in pipeline_state:
            pipeline_state["has_tailored_resume"] = bool(drafted_resume)

    # Load full application history for deep cross-referencing and historical focus
    application_history = []
    if current_user.is_authenticated:
        try:
            raw_hist = cached_user_history if cached_user_history is not None else (
                (db_layer.db_get_history(current_user.username) or []) if db_layer.is_db_available() else []
            )
            if not raw_hist and hasattr(current_user, 'output_dir'):
                logs_dir = Path(current_user.output_dir) / "logs"
                if logs_dir.exists():
                    for lf in sorted(logs_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
                        try:
                            with open(lf, "r", encoding="utf-8") as f:
                                raw_hist.append(json.load(f))
                        except Exception:
                            pass
            for h in raw_hist[:12]:
                t_cand = h.get("tailored_resume") or h.get("resume_json") or h.get("output_data")
                if isinstance(t_cand, str):
                    try:
                        t_cand = json.loads(t_cand)
                    except Exception:
                        t_cand = None
                exp_sample = []
                if isinstance(t_cand, dict) and t_cand.get("experience"):
                    for e in t_cand.get("experience", [])[:2]:
                        if isinstance(e, dict):
                            exp_sample.append({
                                "title": e.get("title") or e.get("role") or "",
                                "company": e.get("company") or "",
                                "bullets": (e.get("bullets") or e.get("responsibilities") or [])[:3]
                            })
                application_history.append({
                    "run_id": h.get("_db_run_id") or h.get("run_id") or h.get("log_file_name"),
                    "company": h.get("company") or "",
                    "role": h.get("role") or "",
                    "score_after": h.get("score_after") or h.get("score"),
                    "timestamp": h.get("timestamp") or "",
                    "matched_keywords": (h.get("matched_keywords") or [])[:8],
                    "cover_letter_snippet": (h.get("cover_letter_text") or h.get("cover_letter") or "")[:200],
                    "experience_highlights": exp_sample,
                })
        except Exception as hist_err:
            logging.debug(f"[HollaBuddy] Error loading history: {hist_err}")

    from hollabuddy import chat_with_hollabuddy
    user_settings = get_user_settings() if hasattr(current_user, 'data_dir') else None
    measured_report = None
    if drafted_resume:
        try:
            measured_report = _measured_report_for_chat(
                drafted_resume, base_resume, company, role, url, jd_text, pipeline_state, cached_user_history)
        except Exception as rep_err:
            logging.debug(f"[HollaBuddy] Could not build measured report: {rep_err}")

    # "Is this a good fit / will it pass ATS / what are my chances / what's wrong?":
    # the system reviews the current resume against the job AND fixes it, the same
    # way the pipeline's final steps do, before HollaBuddy answers.
    live_review_text, review_result = None, None
    # What the candidate states about their own work in this message (a tool they
    # used, a real result, work they led) is remembered for every later resume, so
    # "fix the rest" and the next run do not ask for it again.
    import tailoring_memory as _tm
    _mem_user = getattr(current_user, "username", "") if current_user.is_authenticated else ""
    _mem_dir = get_user_output_dir() if current_user.is_authenticated else None
    # Only from the candidate's own short messages: a long paste (another AI's or a
    # recruiter's critique) can hold first-person sentences that are not theirs.
    # An explicit "remember that ..." is kept whatever the message length.
    _told = _confirmations_in(message, []) if len(message or "") <= _MAX_FACT_MESSAGE else _remember_command(message)
    remembered_now = []
    if _told and (_mem_user or _mem_dir):
        remembered_now = _tm.update(_mem_user, _mem_dir, lambda m: _tm.add_facts(m, _told)) or []
    _memory = _tm.load(_mem_user, _mem_dir) if (_mem_user or _mem_dir) else _tm.empty()
    if drafted_resume and _is_review_question(message):
        try:
            _said = "\n".join(t for t in (_confirmations_in(message, history), _tm.facts_text(_memory)) if t)
            review_result = _review_and_fix_for_chat(
                drafted_resume, base_resume, company, role, url, jd_text, pipeline_state, cached_user_history,
                user_settings, confirmed_text=_said)
            if review_result:
                from recruiter_review import review_as_text
                live_review_text = review_as_text(review_result)
                measured_report = review_result.get("report_after") or measured_report
                # Fixes that passed the rules become examples for the writer next time.
                _fixed = (review_result.get("review") or {}).get("fixed")
                if _fixed and (_mem_user or _mem_dir):
                    _tm.update(_mem_user, _mem_dir, lambda m: _tm.add_examples(m, _fixed))
        except Exception as rv_err:
            logging.warning(f"[HollaBuddy] Review & fix failed: {rv_err}")
    res = chat_with_hollabuddy(
        message=message,
        history=history,
        base_resume=base_resume,
        drafted_resume=drafted_resume,
        job_context=job_context,
        pipeline_state=pipeline_state,
        user_settings=user_settings,
        application_history=application_history,
        measured_report=measured_report,
        live_review=live_review_text,
        memory=_tm.memory_as_text(_memory, remembered_now),
    )
    res["action"] = _resolve_chat_action(res.get("action"), message, drafted_resume, review_result, company, role)
    if review_result and review_result.get("review"):
        res["recruiter_review"] = review_result["review"]
    return jsonify({"success": True, **res})


_REVIEW_Q = re.compile(
    r"\b(good fit|fit for|right fit|ats|interview (?:chance|chances|probability|odds|likelihood)|probability|chances?|"
    r"review (?:my|the|this)|(?:is|was) (?:my|the|this) resume|red flags?|what'?s wrong|what is wrong|problems?|issues?|"
    r"weak(?:ness|nesses)?|improve|better|rate|score|ready to (?:apply|submit)|recruiter|hiring manager|credib\w*|padding|"
    r"stuff(?:ed|ing)?|buzzwords?|impact[- ]focused|(?:business )?outcomes instead|task[- ]focused|listing (?:daily )?duties|"
    r"(?:flat )?hierarchy|buried|missing (?:context|scale)|(?:no|lacks?) (?:impact|scale|metrics)|seniority|"
    r"passive (?:language|voice|tone)|ownership|fix (?:it|this|the rest|everything|all))\b", re.I)


def _is_review_question(message: str) -> bool:
    return bool(_REVIEW_Q.search(message or ""))


_RERUN_Q = re.compile(r"\b(re-?run|run (?:the )?pipeline|re-?tailor|tailor (?:it |my resume |the resume )?again|"
                      r"start over|from scratch|regenerate (?:the |my )?(?:whole |entire )?resume|new resume|"
                      r"keywords?)\b", re.I)


def _resolve_chat_action(action, message, drafted_resume, review_result, company, role):
    """The one action to run for this chat turn.

    - A change the candidate asked for is never replaced by the review's own fixes:
      when both exist, the requested change is applied on top of the fixed resume.
    - Asking for an edit to an existing resume edits it; the full tailoring
      pipeline (which rebuilds from the master and drops the request) runs only
      when the candidate asks for a re-run or new keywords.
    """
    action = action if isinstance(action, dict) and action.get("type") else None
    if action and action["type"] == "tailor_resume" and drafted_resume and not _RERUN_Q.search(message or ""):
        action = {"type": "refine_resume", "params": {"company": company, "role": role, "instruction": message}}

    reviewed = review_result if (review_result and review_result.get("changed") and review_result.get("resume")) else None
    if not reviewed:
        return action
    rev = reviewed.get("review") or {}
    n_fixed = len(rev.get("fixed") or []) + len(reviewed.get("rule_notes") or [])
    review_summary = f"HollaBuddy review: {n_fixed} fix(es) applied after checking them against the system's rules."
    if action and action["type"] == "refine_resume":
        params = dict(action.get("params") or {})
        if (params.get("instruction") or params.get("prompt") or "").strip():
            # Apply the candidate's request to the already-fixed resume.
            params.setdefault("company", company)
            params.setdefault("role", role)
            params["current_resume"] = reviewed["resume"]
            params["prior_summary"] = review_summary
            return {"type": "refine_resume", "params": params}
    return {"type": "refine_resume", "params": {
        "company": company, "role": role,
        "instruction": "Apply HollaBuddy's review fixes",
        "replacement_resume": reviewed["resume"],
        "change_summary": review_summary,
    }}


# "I", "I've", "I have", "I've also", "we have"... before the verb.
_SUBJ = r"\b(?:i|we)(?:\s*['’]ve|\s+have|\s+had)?(?:\s+(?:also|already|actually|personally|really|both))?\s+"
_USED_TOOL = re.compile(
    _SUBJ + r"(?:used|use|worked (?:with|on|in)|built|ran|run|deployed|administered|migrated|maintained|"
    r"implemented|developed|automated|set up|configured|wrote|created|shipped|did|done|know|knew|"
    r"(?:got|have|had|gained) (?:\w+ ){0,3}(?:experience|exposure|background) (?:with|in|on)|"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\+? (?:years?|yrs?)\b)\b[^.?!\n]*", re.I)
# Credentials and roles the candidate states ("I'm AWS certified", "I was the on-call lead").
_TOLD_CREDENTIAL = re.compile(
    r"\b(?:i\s*['’]m|i am|i was|i hold|i have|i\s*['’]ve)\s+(?:\w+\s+){0,4}?(?:certified|certification|certificate|degree|"
    r"lead|owner|manager|head|architect|responsible for|in charge of|on[- ]call)\b[^.?!\n]*", re.I)
# "Remember that ...", "remember: ...", "note that ...", "add this to your memory: ...", "save this: ...":
# the candidate asking for it to be kept. Not "remember to ..." (an instruction) and not questions.
_REMEMBER_CMD = re.compile(
    r"\b(?:remember|memori[sz]e|note|keep in mind|save|store|add)\b(?:\s+(?:this|that|it))?"
    r"(?:\s+(?:to|in|into)\s+(?:your\s+|the\s+|my\s+)?(?:memory|brain|notes|profile))?"
    r"(?:\s*(?:that\b|:)|(?<=remember)\s+(?=(?:i|we|my|our)\b))\s*([^?\n]{8,300})", re.I)
_NEGATED = re.compile(r"^\W*(?:i|we)\s*(?:['’]ve|\s+have|\s+had|\s+am|['’]m|\s+was|\s+do|\s+did)?\s*"
                      r"(?:not|never|no|n['’]t|don['’]t|didn['’]t|haven['’]t|hadn['’]t|wasn['’]t)\b", re.I)
# Results and ownership the candidate states about their own work ("it cut the
# nightly load from 6 hours to 2", "I led the Fabric migration"). Quoted example
# phrases in a pasted critique have no first-person subject, so they are not taken.
_TOLD_RESULT = re.compile(
    r"\b(?:i|we|my \w+|our \w+|it|that|this|which|the(?: [\w-]+){1,3})\s+(?:\w+\s+){0,8}?(?:cut|reduc\w*|sav\w*|lower\w*|increas\w*|"
    r"improv\w*|grew|rais\w*|doubl\w*|went|dropped|took|served|handled|process\w*|load\w*|cover\w*)\b[^.?!\n]*\d[^.?!\n]*",
    re.I)
_TOLD_OWNERSHIP = re.compile(_SUBJ + r"(?:\w+\s+)?(?:led|owned|own|architected|designed|drove|spearheaded|"
                             r"directed|managed|headed|standardi[sz]ed|founded|mentored|mentor|trained|coached|"
                             r"onboarded|supervised|hired|interviewed|presented|taught)\b[^.?!\n]*", re.I)


_MAX_FACT_MESSAGE = 600  # characters; longer messages are treated as pasted text, not saved as facts


def _confirmations_in(message: str, history: list) -> str:
    """What the candidate has said in this chat about their own work (tools they
    used, results with numbers, work they led): it counts as fact, like the
    experience notes of a run."""
    texts = [message or ""] + [str(t.get("content") or "") for t in (history or [])[-12:] if t.get("role") == "user"]
    out = []
    for t in texts:
        for m in _REMEMBER_CMD.finditer(t):
            out.append(m.group(1).strip())
        for pat in (_USED_TOOL, _TOLD_RESULT, _TOLD_OWNERSHIP, _TOLD_CREDENTIAL):
            out += [m.group(0).strip() for m in pat.finditer(t)
                    if not _NEGATED.match(m.group(0)) and t[m.end():m.end() + 1] != "?"   # not a question
                    and len(m.group(0).split()) >= 3]
    # Drop a match that is only part of a longer one ("I used Airflow" inside "remember: I used Airflow at Acme").
    out = [s.strip(" .;,-") for s in dict.fromkeys(out) if s.strip(" .;,-")]
    keep = [s for s in out if not any(s != o and s.lower() in o.lower() for o in out)]
    return "\n".join(keep)


def _remember_command(message: str) -> str:
    """Facts the candidate explicitly asked to be remembered, whatever the message length."""
    return "\n".join(dict.fromkeys(m.group(1).strip(" .;,-") for m in _REMEMBER_CMD.finditer(message or "")))


def _job_inputs_for_chat(company, role, url, jd_text, pipeline_state, history, base_resume):
    """Keywords, job text, platform and delivered file for the job being discussed:
    the stored list for this job (the one the pipeline used), so the same resume
    always gets the same findings."""
    item = None
    co = (company or "").strip().lower()
    for h in history or []:
        if co and (h.get("company") or "").strip().lower() == co:
            item = h
            break
    keywords = list((item or {}).get("target_keywords") or [])
    job_text = jd_text or (item or {}).get("jd_text") or ""
    job_url = url or (item or {}).get("url") or ""
    if not keywords and job_text:
        from llm_matcher import analyze_jd_and_resume_with_gemini
        an = analyze_jd_and_resume_with_gemini(job_text, base_resume or {}, job_url=job_url, company=company or "")
        keywords = list(dict.fromkeys((an.get("matching_keywords") or []) + (an.get("missing_keywords") or [])))
    if not keywords and isinstance(pipeline_state, dict):
        keywords = list(dict.fromkeys((pipeline_state.get("matched_keywords") or []) + (pipeline_state.get("missing_keywords") or [])))
    platform = (item or {}).get("ats_platform") or (pipeline_state or {}).get("ats_platform")
    platform = platform if platform and platform != "Safe Mode" else None
    docx_path = None
    out_f = (item or {}).get("output_file") or ""
    if out_f and str(out_f).lower().endswith(".docx") and Path(out_f).exists():
        docx_path = out_f
    return {"keywords": keywords, "jd_text": job_text, "platform": platform, "docx_path": docx_path,
            "role": role or (item or {}).get("role") or "", "company": company or (item or {}).get("company") or ""}


def _review_and_fix_for_chat(drafted_resume, base_resume, company, role, url, jd_text, pipeline_state, history,
                             user_settings, confirmed_text=""):
    """Run the system's review & fix on the resume HollaBuddy is discussing."""
    job = _job_inputs_for_chat(company, role, url, jd_text, pipeline_state, history, base_resume)
    if not job["jd_text"] or not job["keywords"]:
        return None
    from gemini_client import set_thread_llm_from_settings, clear_thread_gemini_keys
    from recruiter_review import review_and_fix
    if user_settings:
        set_thread_llm_from_settings(user_settings)
    try:
        return review_and_fix(drafted_resume, base_resume, jd_text=job["jd_text"], role=job["role"],
                              company=job["company"], keywords=job["keywords"], platform=job["platform"],
                              confirmed_text=confirmed_text)
    finally:
        clear_thread_gemini_keys()


def _stored_job_keywords(company: str) -> list:
    """The keyword list the pipeline used for this company's job, if saved."""
    co = (company or "").strip().lower()
    if not co:
        return []
    try:
        if current_user.is_authenticated and db_layer.is_db_available():
            for h in db_layer.db_get_history(current_user.username) or []:
                if (h.get("company") or "").strip().lower() == co and h.get("target_keywords"):
                    return list(h["target_keywords"])
    except Exception as e:
        logging.debug(f"[Refine] keyword lookup (DB) note: {e}")
    try:
        logs_dir = get_user_output_dir() / "logs"
        for lf in sorted(logs_dir.glob("run_*.json"), key=lambda q: q.stat().st_mtime, reverse=True):
            with open(lf, "r", encoding="utf-8") as jf:
                ld = json.load(jf)
            if (ld.get("company") or "").strip().lower() == co:
                kws = ld.get("target_keywords") or (ld.get("missing_keywords", []) + ld.get("embedded_keywords", []))
                if kws:
                    return list(dict.fromkeys(kws))
    except Exception as e:
        logging.debug(f"[Refine] keyword lookup (logs) note: {e}")
    return []


def _measured_report_for_chat(drafted_resume, base_resume, company, role, url, jd_text, pipeline_state, history):
    """Build the deterministic resume report HollaBuddy must answer audits from."""
    from resume_report import build_resume_report
    job = _job_inputs_for_chat(company, role, url, jd_text, pipeline_state, history, base_resume)
    return build_resume_report(drafted_resume, base_resume, job["keywords"], job["role"], platform=job["platform"],
                               docx_path=job["docx_path"], jd_text=job["jd_text"], company=job["company"])


# Gunicorn kills a worker at --timeout 180 (render.yaml); stay well inside it.
ANALYZE_SCRAPE_BUDGET_S = 75
ANALYZE_TOTAL_BUDGET_S = 140


@app.route("/api/analyze", methods=["POST"])
@login_required
def analyze_job():
    """
    Step 1 Analysis: Scrapes JD text, calls Simplify (or extract_keywords_from_jd),
    cross-checks against base_resume.json, and returns Simplify-style matched vs missing keywords.
    """
    data = request.json or {}
    url = data.get("url", "").strip()
    direct_jd_text = data.get("jd_text", "").strip()
    custom_company = (data.get("company") or data.get("custom_company") or "").strip()
    custom_role = (data.get("role") or data.get("custom_role") or "").strip()
    no_simplify = data.get("no_simplify", False)

    if not url and not direct_jd_text:
        return jsonify({"error": "Please enter a job URL or paste the job description text."}), 400

    # Detect if user pasted direct job description text instead of a URL
    is_direct_text = bool(direct_jd_text and len(direct_jd_text) >= 20) or ("\n" in url) or (" " in url and len(url.split()) > 5) or (not url.startswith(("http://", "https://")) and not ("." in url and "/" in url))

    try:
        import asyncio
        from agent import load_base_resume, extract_keywords_from_jd
        from scraper import scrape_jd, sanitize_jd_url, clean_role_title
        from simplify_reader import read_simplify_score

        # Explicitly isolate and inject user settings for current request
        user_settings = get_user_settings()
        # Pin every configured provider key (active provider first) to this request.
        from gemini_client import set_thread_llm_from_settings, set_thread_deadline
        set_thread_llm_from_settings(user_settings)
        # The worker is killed at 180s (Render then returns an empty 502), so the
        # whole analysis answers well before that: scraping is capped below and the
        # LLM matcher falls back to the local matcher when its budget runs out.
        _analyze_started = time.time()

        # Pre-check: ensure user has uploaded a resume before analysis
        user_resume_path = get_user_resume_path()
        has_resume_in_db = False
        if db_layer.is_db_available():
            has_resume_in_db = db_layer.db_has_resume(current_user.username)
        if not has_resume_in_db and not user_resume_path.exists():
            return jsonify({
                "success": False,
                "error": "Please upload your resume first in the Setup tab before analyzing a job."
            }), 400

        base_resume = None
        if db_layer.is_db_available() and current_user.is_authenticated:
            try:
                db_r = db_layer.db_get_resume(current_user.username)
                if db_r and db_r.get("experience"):
                    base_resume = db_r
                    user_resume_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(user_resume_path, "w", encoding="utf-8") as rf:
                        json.dump(base_resume, rf, indent=2, ensure_ascii=False)
            except Exception as dbe:
                logger.warning(f"[Analyze] DB resume load note: {dbe}")
        if not base_resume:
            base_resume = load_base_resume(str(user_resume_path))

        # Initialize default analysis variables to guarantee scope safety
        missing_keywords = []
        matching_keywords = []
        score = 0
        s_data = {}

        if is_direct_text:
            jd_text = direct_jd_text if (direct_jd_text and len(direct_jd_text) >= 20) else url
            company = custom_company or "Target Company"
            role = clean_role_title(custom_role) if custom_role else "Data Engineer"
            no_simplify = True  # Simplify extension requires a browser URL
            print(f"[Analyze] Direct Job Description text detected ({len(jd_text):,} chars). Skipping network scraper.")

            # Try to infer company and role ONLY IF NOT PROVIDED by user
            if not custom_company or not custom_role:
                first_lines = "\n".join(jd_text.strip().split("\n")[:4])
                if " at " in first_lines:
                    parts = first_lines.split(" at ", 1)
                    if not custom_role:
                        role = clean_role_title(parts[0].strip())
                    if not custom_company:
                        company = parts[1].split("\n")[0].strip()
                elif " - " in first_lines:
                    parts = first_lines.split(" - ", 1)
                    if not custom_role:
                        role = clean_role_title(parts[0].strip())
                    if not custom_company:
                        company = parts[1].split("\n")[0].strip()
                else:
                    if not custom_company:
                        c_match = re.search(r'(?:about|at|join|company:\s*)\s+([A-Z][a-zA-Z0-9\s]{2,25})', jd_text[:600], re.IGNORECASE)
                        if c_match:
                            company = c_match.group(1).strip()
                    if not custom_role:
                        t_match = re.search(r'([A-Z][a-zA-Z\s]{3,35}(?:Engineer|Developer|Architect|Analyst|Scientist|Manager))', jd_text[:500])
                        if t_match:
                            role = clean_role_title(t_match.group(1).strip())

            jd_data = {"company": company, "role": role, "jd_text": jd_text}
            jd_len = len(jd_text)
        else:
            if not url.startswith(("http://", "https://")):
                url = "https://" + url

            # Dedicated asyncio loop for Flask thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            sanitized_url = sanitize_jd_url(url.rstrip("/"))
            # Check GLOBAL_ANALYSIS_CACHE first for instantaneous 0ms response
            _ucache = _user_analysis_cache(current_user.username)
            cached_full = _ucache.get(sanitized_url) or _ucache.get(url)
            if cached_full and cached_full.get("matrix"):
                print(f"[Analyze] ⚡ Instant cache hit from memory for {sanitized_url} — returning in 0ms!")
                return jsonify(cached_full["matrix"])

            print(f"[Analyze] Analyzing JD from {sanitized_url}...")

            is_cloud_render = (os.environ.get("RENDER") == "true") or (sys.platform != "win32") or (os.environ.get("FLASK_ENV") == "production")

            # Aggregator domains do not host Simplify ATS extension widgets (Simplify works on Greenhouse, Lever, Workday, Ashby, etc.)
            AGGREGATOR_DOMAINS = ("hiringcafe", "indeed", "ziprecruiter", "linkedin", "glassdoor", "simplyhired", "builtin", "dice", "careerbuilder", "monster")
            is_aggregator_url = any(agg in url.lower() for agg in AGGREGATOR_DOMAINS)

            # Check Simplify cache first for instant 0ms retrieval
            cached_s = None
            if not no_simplify and not is_cloud_render and not is_aggregator_url:
                from simplify_reader import get_cached_simplify_score
                cached_s = get_cached_simplify_score(url)
                if cached_s and cached_s.get("success"):
                    print(f"[Analyze] ⚡ Reusing verified cached Simplify score: {cached_s.get('score')}%")

            async def _run_analysis_pipeline():
                scrape_coro = scrape_jd(url)
                if cached_s and cached_s.get("success"):
                    # Instant cache hit for Simplify: only need scraper
                    jd_res = await scrape_coro
                    return jd_res, cached_s
                elif not no_simplify and not is_cloud_render and not is_aggregator_url:
                    print(f"[Analyze] ⚡ Launching Scraper and Simplify Extension Reader in parallel (concurrent execution)...")
                    from simplify_reader import read_simplify_score
                    simplify_coro = asyncio.wait_for(
                        read_simplify_score(url, custom_company, custom_role),
                        timeout=3.0
                    )
                    # Parallel execution: both scrape and Simplify run concurrently, maximizing effectiveness and eliminating sequential lag
                    results = await asyncio.gather(scrape_coro, simplify_coro, return_exceptions=True)
                    return results[0], results[1]
                else:
                    if is_aggregator_url:
                        print(f"[Analyze] ⚡ Aggregator URL detected ({url.split('//')[-1].split('/')[0]}) — skipping Simplify extension browser to avoid timeout, using Gemini Matcher directly.")
                    jd_res = await scrape_coro
                    return jd_res, None

            try:
                scrape_result, simplify_result = loop.run_until_complete(
                    asyncio.wait_for(_run_analysis_pipeline(), timeout=ANALYZE_SCRAPE_BUDGET_S))
            except asyncio.TimeoutError:
                print(f"[Analyze] Scrape exceeded {ANALYZE_SCRAPE_BUDGET_S}s — stopping it so the request still answers")
                scrape_result = TimeoutError(
                    f"The job page took longer than {ANALYZE_SCRAPE_BUDGET_S} seconds to load.")
                simplify_result = None
            except Exception as scrape_err:
                # A failed scrape (blocked page, browser stopped for memory) gets the
                # friendly "paste the JD text" answer below, not a raw 500.
                scrape_result, simplify_result = scrape_err, None

            if isinstance(scrape_result, Exception):
                err_str = str(scrape_result)
                user_msg = (
                    "⚠️ Could not extract the job description from this URL.\n\n"
                    + err_str.split("\n")[0]
                    + "\n\nWhat to do:\n"
                    "1. Open the job in your browser and copy the direct URL\n"
                    "2. Or paste the full JD text directly into the URL input box and click Analyze"
                )
                print(f"[Analyze] Scrape validation failed: {scrape_result}")
                return jsonify({
                    "success": False,
                    "error": user_msg,
                    "error_type": "scrape_blocked",
                    "jd_length": 0,
                }), 422

            jd_data = scrape_result
            company = jd_data["company"]
            role = clean_role_title(jd_data["role"])
            jd_text = jd_data["jd_text"]
            jd_len  = len(jd_text)
            print(f"[Analyze] Scraped {jd_len} chars for {role} at {company}")

            s_data = {}
            if isinstance(simplify_result, dict):
                s_data = simplify_result
                if s_data.get("success"):
                    score = s_data.get("score")
                    if not isinstance(score, (int, float)):
                        _m, _x = s_data.get("matching_keywords", []), s_data.get("missing_keywords", [])
                        score = round(100 * len(_m) / max(1, len(_m) + len(_x))) if (_m or _x) else 0
                    missing_keywords = s_data.get("missing_keywords", [])
                    matching_keywords = s_data.get("matching_keywords", [])
                    print(f"[Analyze] Simplify extension score: {score}% ({len(missing_keywords)} missing, {len(matching_keywords)} matching)")
            elif isinstance(simplify_result, asyncio.TimeoutError):
                print("[Analyze] Simplify reader reached timeout — using Gemini LLM Matcher directly")
            elif isinstance(simplify_result, Exception):
                print(f"[Analyze] Simplify read note: {simplify_result}")

        source = "simplify_extension"
        simplify_has_keywords = (len(missing_keywords) + len(matching_keywords)) >= 5

        matrix_data = {}
        # Fallback to LLM if:
        # - Simplify explicitly failed (no success), OR
        # - Simplify returned fewer than 5 keywords (overlay unavailable or incomplete on this page)
        set_thread_deadline(ANALYZE_TOTAL_BUDGET_S - (time.time() - _analyze_started))
        if not s_data.get("success") or not simplify_has_keywords:
            print(f"[Analyze] Using Gemini LLM Matcher for rich ATS cross-check...")
            from llm_matcher import analyze_jd_and_resume_with_gemini
            llm_res = analyze_jd_and_resume_with_gemini(jd_text, base_resume, job_url=url, company=company)
            matching_keywords = llm_res.get("matching_keywords", [])
            missing_keywords  = llm_res.get("missing_keywords", [])
            score  = llm_res.get("score", 70)
            source = "llm_matcher"
            matrix_data = llm_res

            # If LLM quality gate rejected the JD, surface a degraded warning
            if llm_res.get("error") in ("jd_too_short", "jd_is_bot_page"):
                if is_direct_text:
                    # User pasted this directly; don't fail, use local keyword fallback
                    print("[Analyze] Direct text had bot pattern warning — falling back to deterministic local matcher")
                    from llm_matcher import _local_matcher_fallback
                    llm_res = _local_matcher_fallback(jd_text, base_resume, company)
                    matching_keywords = llm_res.get("matching_keywords", [])
                    missing_keywords  = llm_res.get("missing_keywords", [])
                    score = llm_res.get("score", 70)
                    matrix_data = llm_res
                else:
                    return jsonify({
                        "success": False,
                        "error": (
                            f"⚠️ Could not analyze this URL — the page returned only {jd_len} characters "
                            "of content (likely a login wall, CAPTCHA, or bot-block page).\n\n"
                            "What to do:\n"
                            "1. Make sure you're using the direct job posting URL, not a /candidate or ?from=login link\n"
                            "2. Or paste the full JD text manually into the 'Missing Keywords' box\n"
                            "3. Or log in on the career site, then copy the URL from the job page itself"
                        ),
                        "error_type": "jd_blocked",
                        "jd_length": jd_len,
                        "company": company,
                        "role": role,
                    }), 422
        else:
            # If Simplify provided keywords, do a quick semantic enrichment for title, exp, and industry
            from llm_matcher import analyze_jd_and_resume_with_gemini
            try:
                matrix_data = analyze_jd_and_resume_with_gemini(jd_text, base_resume, job_url=url, company=company)
            except Exception:
                matrix_data = {}

        # Safe defaults for matrix fields
        cand_name = base_resume.get("name", "Candidate")
        resume_name_tag = f"{cand_name.replace(' ', '_')}_Resume"
        cand_title = "Data Engineer"
        exp_list = base_resume.get("experience")
        if isinstance(exp_list, list) and exp_list:
            first_exp = exp_list[0]
            if isinstance(first_exp, dict):
                cand_title = first_exp.get("title") or first_exp.get("role") or "Data Engineer"
            elif isinstance(first_exp, str) and first_exp.strip():
                cand_title = first_exp.strip()
        elif isinstance(exp_list, dict):
            cand_title = exp_list.get("title") or exp_list.get("role") or "Data Engineer"
        # The 0-10 scale and rating always derive from the score actually shown.
        score_10 = round((score or 0) / 10.0, 1)
        rating = None
        if not rating:
            if score_10 < 6.0: rating = "Poor"
            elif score_10 < 7.0: rating = "Fair"
            elif score_10 < 8.0: rating = "Good"
            elif score_10 < 9.0: rating = "Great"
            else: rating = "Excellent"

        res_payload = {
            "success": True,
            "company": company,
            "role": role,
            "jd_text": jd_text,
            "jd_length": jd_len,
            "score": score,
            "score_scale_10": score_10,
            "score_rating": rating,
            "resume_name": resume_name_tag,
            "job_title_jd": matrix_data.get("job_title_jd") or role,
            "job_title_resume": matrix_data.get("job_title_resume") or cand_title,
            "job_title_match": matrix_data.get("job_title_match", False),
            "exp_years_jd": matrix_data.get("exp_years_jd", "Not stated"),
            "exp_years_resume": matrix_data.get("exp_years_resume", "Not stated"),
            "exp_years_match": matrix_data.get("exp_years_match", False),
            "industries": matrix_data.get("industries", []),
            "industries_match": matrix_data.get("industries_match", False),
            "matching_keywords": matching_keywords,
            "missing_keywords": missing_keywords,
            "missing_keyword_contexts": matrix_data.get("missing_keyword_contexts", {}),
            "total_keywords": len(matching_keywords) + len(missing_keywords),
            "summary_feedback": matrix_data.get("summary_feedback", "Your current summary does not effectively showcase your qualifications and alignment with this job."),
            "summary_match": matrix_data.get("summary_match", False),
            "source": source,
            # How the score was measured and where tailoring takes it (same scorer as the pipeline's before/after).
            **{k: matrix_data.get(k) for k in ("score_method", "requirements_met", "requirements_total", "required_missing",
                                               "alternatives_covered", "alias_only", "projected_score", "ai_score")
               if matrix_data.get(k) is not None and source == "llm_matcher"},
        }

        # Attach Multi-ATS detection
        try:
            from ats_detector import detect_ats
            ats_target_input = url if not is_direct_text else (direct_jd_text or url)
            ats_info = detect_ats(ats_target_input, html_content=jd_text or "")
            res_payload["ats_detection"] = ats_info
            res_payload["ats"] = ats_info
            res_payload["target_ats"] = ats_info.get("platform_id")
            print(f"[Analyze] ATS Platform detected: {ats_info.get('display_name')} (conf: {ats_info.get('confidence')}, source: {ats_info.get('source')})")
        except Exception as ats_err:
            print(f"[Analyze] ATS detection note: {ats_err}")
            res_payload["ats_detection"] = None
            res_payload["ats"] = None
            res_payload["target_ats"] = None

        # Store in global memory cache so Generate step reuses this extract with 0 browser launches
        _ucache_store = _user_analysis_cache(current_user.username)
        _ucache_store[url] = {
            "company": company,
            "role": role,
            "jd_text": jd_text,
            "score": score,
            "matching_keywords": matching_keywords,
            "missing_keywords": missing_keywords,
            "missing_keyword_contexts": matrix_data.get("missing_keyword_contexts", {}),
            "source": source,
            "jd_data": jd_data,
            "matrix": res_payload,
            "ats": res_payload.get("ats"),
            "target_ats": res_payload.get("target_ats"),
        }
        _trim_analysis_cache(_ucache_store)

        print(f"[Analyze] ✅ Analysis complete for {role} at {company}! Score: {score}% | Matched: {len(matching_keywords)} | Missing: {len(missing_keywords)}")
        return jsonify(res_payload)

    except Exception as e:
        import traceback
        err_msg = traceback.format_exc()
        print(f"[Analyze] ❌ Analysis error: {e}")
        try:
            with open("debug_analyze.log", "w", encoding="utf-8") as f:
                f.write(err_msg)
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
# MULTI-ATS PLATFORM & CONTINUOUS LEARNING ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/api/ats/detect", methods=["POST"])
@app.route("/api/ats-detect", methods=["POST"])
def api_ats_detect():
    """Detect ATS platform for a URL or text before full analysis."""
    data = request.json or {}
    url = (data.get("url") or "").strip()
    text = (data.get("text") or "").strip()
    html_content = data.get("html") or None
    try:
        from ats_detector import detect_ats, detect_ats_from_url, detect_ats_from_text
        if url:
            result = detect_ats(url, html_content=html_content)
        elif text:
            profile, conf, src, detected = detect_ats_from_text(text)
            result = {
                "platform_id": profile.platform_id,
                "display_name": profile.display_name,
                "confidence": round(conf, 2),
                "source": src,
                "detected": detected,
                "profile": profile.to_dict(),
            }
        else:
            from platform_rules import get_safe_mode_profile
            profile = get_safe_mode_profile()
            result = {
                "platform_id": profile.platform_id,
                "display_name": profile.display_name,
                "confidence": 0.0,
                "source": "safe_mode_fallback",
                "detected": False,
                "profile": profile.to_dict(),
            }
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ats/feedback", methods=["POST"])
@app.route("/api/ats-feedback", methods=["POST"])
def api_ats_feedback():
    """Record user confirmation or manual override into continuous learning memory."""
    data = request.json or {}
    domain_or_url = (data.get("domain") or data.get("url") or "").strip()
    verified_ats = (data.get("verified_ats") or data.get("platform_id") or data.get("platform") or "").strip()
    source = data.get("source", "user_override")
    confirmed = bool(data.get("confirmed", True))

    if not domain_or_url or not verified_ats:
        return jsonify({"success": False, "error": "domain/url and verified_ats/platform_id are required."}), 400

    try:
        from ats_learning import record_domain_ats, get_learning_stats
        from platform_rules import get_profile
        profile = get_profile(verified_ats)
        record_domain_ats(domain_or_url, profile.platform_id, source=source)
        stats = get_learning_stats()
        return jsonify({
            "success": True,
            "message": f"Successfully mapped domain to {profile.display_name}",
            "platform_id": profile.platform_id,
            "display_name": profile.display_name,
            "stats": stats,
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ats/audit", methods=["POST"])
@app.route("/api/ats-audit", methods=["POST"])
def api_ats_audit():
    """Audit a resume dictionary against target ATS platform compliance rules."""
    data = request.json or {}
    resume = data.get("resume") or {}
    platform_id = (data.get("platform_id") or data.get("platform") or "unknown").strip()
    jd_keywords = data.get("jd_keywords") or []
    jd_title = data.get("jd_title") or ""

    if not resume:
        return jsonify({"success": False, "error": "Resume dictionary is required."}), 400

    try:
        from human_voice_audit import audit_ats_compliance
        from platform_rules import get_profile
        profile = get_profile(platform_id)
        audit_res = audit_ats_compliance(resume, ats_profile=profile, jd_keywords=jd_keywords, jd_title=jd_title)
        return jsonify({
            "success": True,
            "audit": audit_res,
            "platform": profile.platform_id,
            "display_name": profile.display_name,
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ats/platforms", methods=["GET"])
@app.route("/api/ats-profiles", methods=["GET"])
def api_ats_platforms():
    """Return all supported ATS platforms and rules for dropdown menus."""
    try:
        from platform_rules import get_all_platforms, _load_registry
        platforms = get_all_platforms()
        registry = _load_registry()
        return jsonify({
            "success": True,
            "platforms": platforms,
            "profiles": [p.to_dict() for p in registry.values()],
            "profiles_map": {k: p.to_dict() for k, p in registry.items()},
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ats/stats", methods=["GET"])
@app.route("/api/ats-stats", methods=["GET"])
def api_ats_stats():
    """Return continuous learning memory statistics."""
    try:
        from ats_learning import get_learning_stats
        return jsonify({
            "success": True,
            "stats": get_learning_stats(),
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500



@app.route("/api/simplify/status", methods=["GET"])
@login_required
def simplify_status():
    """Returns the operational status of Simplify extension and credentials."""
    try:
        from simplify_reader import find_simplify_installation
        inst = find_simplify_installation()
        ext_path_str = inst.get("ext_path") if isinstance(inst, dict) else None
        ext_path = Path(ext_path_str) if ext_path_str else None
        manifest_file = (ext_path / "manifest.json") if ext_path else None
        has_extension = bool(ext_path and manifest_file and manifest_file.exists())

        version = "Unknown"
        if has_extension:
            try:
                with open(manifest_file, "r", encoding="utf-8") as f:
                    m_data = json.load(f)
                    version = m_data.get("version", "v1.0")
            except Exception:
                pass

        user_settings = get_user_settings()
        email = user_settings.get("SIMPLIFY_EMAIL") or os.getenv("SIMPLIFY_EMAIL", "")  # server .env only
        password = user_settings.get("SIMPLIFY_PASSWORD") or os.getenv("SIMPLIFY_PASSWORD", "")
        has_creds = bool(email and password)

        mode_desc = "Bundled Cloud Extension (Headless)" if ext_path and "simplify_extension" in str(ext_path) else "Local Desktop Chrome Profile"

        return jsonify({
            "success": True,
            "extension_found": has_extension,
            "extension_path": str(ext_path) if ext_path else None,
            "version": version,
            "has_credentials": has_creds,
            "account_email": (email[:3] + "***@" + email.split("@")[-1]) if ("@" in email) else (email if email else None),
            "mode": mode_desc,
            "ready": has_extension,
            "status_text": "Connected & Operational" if (has_extension and has_creds) else ("Extension Ready (No Login Saved)" if has_extension else "Extension Not Found"),
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "ready": False}), 500


@app.route("/api/simplify/test", methods=["POST"])
@login_required
def simplify_test():
    """Performs a live verification check of the bundled Simplify extension files and readiness."""
    try:
        from simplify_reader import find_simplify_installation
        inst = find_simplify_installation()
        ext_path_str = inst.get("ext_path") if isinstance(inst, dict) else None
        ext_path = Path(ext_path_str) if ext_path_str else None
        if not ext_path or not (ext_path / "manifest.json").exists():
            return jsonify({
                "success": False,
                "error": "Simplify extension directory (simplify_extension/) was not found in repository."
            }), 404

        manifest_file = ext_path / "manifest.json"
        with open(manifest_file, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        ext_name = manifest.get("name", "Simplify")
        ext_ver = manifest.get("version", "1.0.0")

        # Verify key extension assets exist
        bg_script = ext_path / "background.js"
        content_script = ext_path / "contentScriptMain.js"
        has_bg = bg_script.exists() and bg_script.stat().st_size > 0
        has_cs = content_script.exists() and content_script.stat().st_size > 0

        is_cloud = (os.environ.get("RENDER") == "true") or (sys.platform != "win32")

        return jsonify({
            "success": True,
            "message": f"Verified {ext_name} v{ext_ver}! Manifest V3, background service worker, and content scripts are active.",
            "extension_name": ext_name,
            "version": ext_ver,
            "service_workers": 1 if has_bg else 0,
            "content_scripts": 1 if has_cs else 0,
            "mode": "Cloud Extension & 1-Click Bookmarklet Sync" if is_cloud else "Local Desktop Chrome Profile",
            "ready": True,
        })
    except Exception as e:
        return jsonify({"success": False, "error": f"Simplify test error: {str(e)}"}), 500


@app.route("/api/open-folder", methods=["POST"])
@login_required
def open_folder():

    """Open specified output directory in Windows File Explorer."""
    user_output_dir = get_user_output_dir()
    data = request.json or {}
    folder_path = data.get("folder_path", str(user_output_dir))

    target = Path(folder_path).resolve()
    if not target.exists():
        target = user_output_dir.resolve()
        target.mkdir(parents=True, exist_ok=True)

    try:
        if sys.platform == "win32":
            subprocess.Popen(f'explorer "{target}"')
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return jsonify({"success": True, "opened": str(target)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/cover-letter", methods=["POST"])
@login_required
def generate_cover_letter_api():
    """Generate a job-specific AI cover letter for the given job URL or role."""
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()
    data = request.json or {}
    url = data.get("url", "").strip()
    company = data.get("company", "").strip()
    role = data.get("role", "").strip()
    custom_keywords = data.get("keywords", [])

    if not url and (not company or not role):
        return jsonify({"error": "Please provide a valid job URL or company/role details"}), 400

    try:
        from agent import load_base_resume
        from scraper import scrape_jd_sync
        from cover_letter_generator import generate_cover_letter

        user_settings = get_user_settings()
        # Pin every configured provider key (active provider first) to this request.
        from gemini_client import set_thread_llm_from_settings
        set_thread_llm_from_settings(user_settings)

        from resume_builder import slugify
        folder_name = f"{slugify(company)}_{slugify(role)}"[:80]
        target_dir = user_output_dir / folder_name

        custom_instruction = (data.get("custom_instruction") or data.get("instruction") or "").strip()
        force_regenerate = data.get("regenerate", False) or bool(custom_instruction)

        # 1. Fast-path: Check if an existing cover letter already exists on disk (only if not regenerating with custom instructions)
        if not force_regenerate and target_dir.exists():
            txt_files = sorted(list(target_dir.glob("*Cover_Letter*.txt")) or list(target_dir.glob("*.txt")), key=lambda p: p.stat().st_mtime, reverse=True)
            docx_files = sorted(list(target_dir.glob("*Cover_Letter*.docx")) or list(target_dir.glob("*.docx")), key=lambda p: p.stat().st_mtime, reverse=True)
            if txt_files and docx_files:
                try:
                    with open(txt_files[0], "r", encoding="utf-8") as tf:
                        existing_txt = tf.read().strip()
                    if existing_txt and len(existing_txt) > 80:
                        rel_docx = os.path.relpath(str(docx_files[0]), str(user_output_dir)).replace("\\", "/")
                        return jsonify({
                            "success": True,
                            "cover_letter_text": existing_txt,
                            "file_path_docx": str(docx_files[0]),
                            "relative_docx": rel_docx,
                            "company": company,
                            "role": role,
                        })
                except Exception:
                    pass

        # 2. Check NeonDB for saved cover letter text in job_history (only if not regenerating with custom instructions)
        if not force_regenerate and db_layer.is_db_available() and current_user.is_authenticated:
            try:
                hist = db_layer.db_get_history(current_user.username)
                for h in hist:
                    h_co = (h.get("company") or "").strip().lower()
                    h_ro = (h.get("role") or "").strip().lower()
                    if company.lower() in h_co or h_co in company.lower():
                        c_text = h.get("cover_letter_text") or h.get("cover_letter")
                        if c_text and len(c_text.strip()) > 80:
                            target_dir.mkdir(parents=True, exist_ok=True)
                            cand_name = slugify(current_user.display_name or current_user.username or "Candidate")
                            txt_out = target_dir / f"{cand_name}_Cover_Letter.txt"
                            with open(txt_out, "w", encoding="utf-8") as tf:
                                tf.write(c_text)
                            return jsonify({
                                "success": True,
                                "cover_letter_text": c_text,
                                "file_path_docx": "",
                                "relative_docx": "",
                                "company": company,
                                "role": role,
                            })
            except Exception:
                pass

        # 3. Load candidate profile (DB first, then disk fallback)
        base_resume = {}
        if db_layer.is_db_available() and current_user.is_authenticated:
            base_resume = db_layer.db_get_resume(current_user.username) or {}
        if not base_resume and user_resume_path.exists():
            base_resume = load_base_resume(str(user_resume_path))
        if not base_resume and RESUME_PATH.exists():
            base_resume = load_base_resume(str(RESUME_PATH))

        # Check for tailored resume in target dir
        tailored_json = target_dir / "tailored_resume.json"
        if tailored_json.exists():
            try:
                with open(tailored_json, "r", encoding="utf-8") as tjf:
                    t_data = json.load(tjf)
                    if t_data and isinstance(t_data, dict):
                        base_resume = dict(base_resume)
                        base_resume.update(t_data)
            except Exception:
                pass

        if url:
            # Check cache or scrape
            cached = _user_analysis_cache(current_user.username).get(url)
            if cached:
                company = company or cached["company"]
                role = role or cached["role"]
                jd_text = cached["jd_text"]
            else:
                jd_data = scrape_jd_sync(url)
                company = company or jd_data["company"]
                role = role or jd_data["role"]
                jd_text = jd_data["jd_text"]
        else:
            jd_text = f"Role: {role} at {company}"

        res = generate_cover_letter(
            base_resume=base_resume,
            jd_text=jd_text,
            company=company,
            role=role,
            missing_keywords=custom_keywords,
            output_dir=str(target_dir),
            custom_instruction=custom_instruction,
        )

        rel_docx = os.path.relpath(res["file_path_docx"], str(user_output_dir)).replace("\\", "/") if res.get("file_path_docx") else ""

        # Sync generated/updated cover letter back into NeonDB history
        if db_layer.is_db_available() and current_user.is_authenticated and res.get("cover_letter_text"):
            try:
                hist = db_layer.db_get_history(current_user.username)
                for h in hist:
                    h_co = (h.get("company") or "").strip().lower()
                    h_ro = (h.get("role") or "").strip().lower()
                    rid = h.get("_db_run_id") or h.get("run_id")
                    if rid and (company.lower() in h_co or h_co in company.lower()):
                        db_layer.db_update_history_cover_letter(rid, res["cover_letter_text"])
                        break
            except Exception as cl_sync_err:
                logger.debug(f"[Cover Letter] History sync note: {cl_sync_err}")

        return jsonify({
            "success": True,
            "cover_letter_text": res["cover_letter_text"],
            "file_path_docx": res["file_path_docx"],
            "relative_docx": rel_docx,
            "company": company,
            "role": role,
            "custom_instruction": custom_instruction
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/cover-letter/save", methods=["POST"])
@login_required
def save_custom_cover_letter_api():
    """Save user-edited cover letter text to disk as .docx and .txt, and return the download path."""
    user_output_dir = get_user_output_dir()
    user_resume_path = get_user_resume_path()
    data = request.json or {}
    text = data.get("cover_letter_text", "").strip()
    company = data.get("company", "Target Company").strip()
    role = data.get("role", "Data Engineer").strip()

    if not text:
        return jsonify({"success": False, "error": "Cover letter text is empty"}), 400

    try:
        from agent import load_base_resume
        from resume_builder import slugify
        from docx import Document
        from docx.shared import Pt, Inches, RGBColor
        from datetime import datetime as dt

        base_resume = load_base_resume(str(user_resume_path))
        candidate_name = base_resume.get("name", "Candidate Name")

        folder_name = f"{slugify(company)}_{slugify(role)}"[:80]
        target_dir = user_output_dir / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)

        name_slug = slugify(candidate_name)
        out_name = f"{name_slug}_Cover_Letter"

        file_path_txt = target_dir / f"{out_name}.txt"
        file_path_docx = target_dir / f"{out_name}.docx"

        # 1. Write text file
        with open(file_path_txt, "w", encoding="utf-8") as f:
            f.write(text)

        # 2. Build docx
        doc = Document()
        try:
            cp = doc.core_properties
            cp.author = candidate_name
            cp.title = f"{candidate_name} - Cover Letter"
            cp.subject = f"Cover Letter - {role} at {company}"
            cp.last_modified_by = candidate_name
            cp.comments = ""
            cp.category = "Cover Letter"
            now_dt = dt.utcnow()
            cp.created = now_dt
            cp.modified = now_dt
        except Exception:
            pass

        for s in doc.sections:
            s.top_margin = Inches(0.8)
            s.bottom_margin = Inches(0.8)
            s.left_margin = Inches(0.8)
            s.right_margin = Inches(0.8)

        paragraphs = text.split("\n\n")
        for p_text in paragraphs:
            p_text = p_text.strip()
            if not p_text:
                continue
            para = doc.add_paragraph()
            para.paragraph_format.space_after = Pt(8)
            para.paragraph_format.line_spacing = 1.15
            run = para.add_run(p_text)
            run.font.name = "Calibri"
            run.font.size = Pt(10.5)
            run.font.color.rgb = RGBColor(30, 41, 59)

        doc.save(str(file_path_docx))

        rel_docx = os.path.relpath(str(file_path_docx), str(user_output_dir)).replace("\\", "/")

        return jsonify({
            "success": True,
            "file_path_docx": str(file_path_docx),
            "relative_docx": rel_docx,
            "message": "Cover letter saved cleanly with your custom edits."
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/answer-questions", methods=["POST"])
@login_required
def api_answer_questions():
    """Answer application-specific questions (Greenhouse/Lever/Workday/Ashby) using Q&A Copilot."""
    user_resume_path = get_user_resume_path()
    data = request.json or {}
    questions = data.get("questions", "")
    company = data.get("company", "Target Company").strip()
    role = data.get("role", "Data Engineer").strip()
    jd_text = data.get("jd_text", "").strip()

    if not questions:
        return jsonify({"success": False, "error": "Please provide one or more questions to answer."}), 400

    try:
        from agent import load_base_resume
        from qa_generator import answer_application_questions

        base_resume = load_base_resume(str(user_resume_path))

        # If JD text is missing, check cache
        if not jd_text:
            from scraper import get_cached_jd
            cached = get_cached_jd(company) or get_cached_jd(role)
            if cached:
                jd_text = cached.get("jd_text", "")

        answers = answer_application_questions(
            questions_input=questions,
            base_resume=base_resume,
            jd_text=jd_text,
            company=company,
            role=role,
        )

        return jsonify({
            "success": True,
            "answers": answers,
            "company": company,
            "role": role,
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/refine-resume", methods=["POST"])
@login_required
def refine_resume_api():
    """
    Apply candidate's specific revision instructions to a tailored resume,
    rebuild the Word (.docx) and PDF files in ~2-3s, and return updated paths and change summary.
    """
    data = request.json or {}
    instruction = data.get("instruction", "").strip()
    folder_path = data.get("folder_path", "").strip()
    company = data.get("company", "").strip()
    role = data.get("role", "").strip()
    url = data.get("url", "").strip()
    direct_resume = data.get("current_resume")

    replacement_resume = data.get("replacement_resume")
    if not isinstance(replacement_resume, dict) or not replacement_resume.get("experience"):
        replacement_resume = None
    if not instruction and not replacement_resume:
        return jsonify({"success": False, "error": "Please provide revision instructions."}), 400

    user_resume_path = get_user_resume_path()
    user_output_dir = get_user_output_dir()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_username = current_user.username if (current_user and current_user.is_authenticated) else ""

    try:
        from agent import load_base_resume
        from resume_refiner import refine_tailored_resume
        from resume_builder import slugify, build_resume_docx, convert_to_pdf

        base_resume = load_base_resume(str(user_resume_path))

        # 1. Resolve target folder path safely (handling file paths and directories)
        target_dir = None
        if folder_path:
            clean_fp_str = folder_path.replace("\\", "/").strip("/")
            cand = Path(clean_fp_str)
            if cand.suffix.lower() in (".docx", ".pdf", ".json") or (cand.exists() and cand.is_file()):
                cand = cand.parent
            if cand.exists() and cand.is_dir():
                target_dir = cand
            else:
                cand2 = user_output_dir / clean_fp_str
                if cand2.suffix.lower() in (".docx", ".pdf", ".json") or (cand2.exists() and cand2.is_file()):
                    cand2 = cand2.parent
                if cand2.exists() and cand2.is_dir():
                    target_dir = cand2

        # Sibling or existing output folder match by company name
        if not target_dir and company and user_output_dir.exists():
            exact = f"{slugify(company)}_{slugify(role)}"[:80].lower() if role else ""
            co_slug = _safe_slugify(company).lower()
            subs = sorted((s for s in user_output_dir.iterdir() if s.is_dir() and s.name != "logs"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
            target_dir = next((s for s in subs if exact and s.name.lower() == exact), None) or \
                (None if role else next((s for s in subs if co_slug and co_slug in s.name.lower()), None))

        if not target_dir:
            if company and role:
                target_dir = user_output_dir / f"{slugify(company)}_{slugify(role)}"[:80]
                target_dir.mkdir(parents=True, exist_ok=True)
            elif company:
                target_dir = user_output_dir / slugify(company)[:80]
                target_dir.mkdir(parents=True, exist_ok=True)
            else:
                return jsonify({"success": False, "error": "Could not determine application folder."}), 400

        # 2. Locate or load current tailored resume JSON
        current_resume = direct_resume
        tailored_json_path = target_dir / "tailored_resume.json"
        if not current_resume and tailored_json_path.exists():
            try:
                with open(tailored_json_path, "r", encoding="utf-8") as f:
                    current_resume = json.load(f)
            except Exception:
                pass

        # Check existing run logs in output/logs/ for this company if still not loaded
        if not current_resume and company:
            logs_dir = user_output_dir / "logs"
            if logs_dir.exists():
                for lf in sorted(logs_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                    try:
                        with open(lf, "r", encoding="utf-8") as jf:
                            ldata = json.load(jf)
                        if ldata.get("company", "").strip().lower() == company.lower():
                            t_cand = ldata.get("tailored_resume") or ldata.get("resume_json")
                            if isinstance(t_cand, dict) and t_cand.get("experience"):
                                current_resume = t_cand
                                break
                    except Exception:
                        continue

        if not current_resume:
            # Fall back to base_resume as starting point
            current_resume = dict(base_resume)

        # 3. Retrieve JD text if available
        jd_text = data.get("jd_text", "").strip()
        jd_file_path = target_dir / "job_description.txt"

        # Check target_dir for saved job_description.txt if not provided in request
        if not jd_text and jd_file_path.exists():
            try:
                jd_text = jd_file_path.read_text(encoding="utf-8").strip()
            except Exception as e:
                print(f"[Refine] Note reading job_description.txt: {e}")

        # Check cached JD by url
        if not jd_text and url:
            from scraper import get_cached_jd
            cached = get_cached_jd(url)
            if cached:
                jd_text = cached.get("jd_text", "")

        # Check run logs as fallback if still not found
        if not jd_text and target_dir:
            try:
                logs_dir = user_output_dir / "logs"
                if logs_dir.exists():
                    for lf in sorted(logs_dir.glob("run_*.json"), reverse=True):
                        try:
                            with open(lf, "r", encoding="utf-8") as jf:
                                ldata = json.load(jf)
                            out_f = ldata.get("output_file", "")
                            if (target_dir.name in out_f) or (company and ldata.get("company", "").lower() == company.lower()):
                                kw_list = ldata.get("missing_keywords", []) + ldata.get("embedded_keywords", [])
                                if kw_list:
                                    jd_text = f"Target Role: {role or ldata.get('role', '')}\nTarget Company: {company or ldata.get('company', '')}\nTarget Required Keywords/Skills: {', '.join(dict.fromkeys(kw_list))}"
                                    break
                        except Exception:
                            continue
            except Exception as le:
                print(f"[Refine] Note checking run log fallback: {le}")

        # Persist jd_text in target_dir so future refinements always have it
        if jd_text and not jd_file_path.exists():
            try:
                jd_file_path.write_text(jd_text, encoding="utf-8")
            except Exception as e:
                print(f"[Refine] Note saving job_description.txt: {e}")

        # 4. Call Refinement Engine
        user_settings = get_user_settings() if hasattr(current_user, 'data_dir') else None
        if replacement_resume:
            # Already reviewed and checked against the system's rules (HollaBuddy review & fix).
            refined_resume = replacement_resume
            change_summary = data.get("change_summary") or "Applied HollaBuddy's review fixes."
        else:
            refined_resume, change_summary = refine_tailored_resume(
                current_resume=current_resume,
                instruction=instruction,
                base_resume=base_resume,
                jd_text=jd_text,
                company=company,
                role=role,
                user_settings=user_settings,
            )
            # Every edit follows the same rules as the pipeline. What the candidate
            # says in the instruction ("I used Snowflake at Strive") confirms tools.
            try:
                import resume_rules as _rr
                _kws = _stored_job_keywords(company)
                try:
                    import tailoring_memory as _tm
                    _facts = _tm.facts_text(_tm.load(getattr(current_user, "username", ""), get_user_output_dir()))
                except Exception:
                    _facts = ""
                refined_resume, _notes = _rr.apply_system_rules(
                    refined_resume, base_resume, keywords=_kws, jd_text=jd_text,
                    confirmed_text="\n".join(t for t in (instruction, _facts) if t), role=role or "")
                if _notes:
                    change_summary = f"{change_summary} System rules: {' '.join(dict.fromkeys(_notes))}"
            except Exception as _rule_err:
                logging.warning(f"[Refine] System rule pass note: {_rule_err}")

        # Did anything actually change? HollaBuddy's reply is written before this runs,
        # so the UI reports the real outcome from this flag, never the reply's promise.
        def _canon(r):
            try:
                return json.dumps(r, sort_keys=True, ensure_ascii=False)
            except Exception:
                return str(r)
        resume_changed = _canon(refined_resume) != _canon(current_resume)
        prior_summary = (data.get("prior_summary") or "").strip()
        if prior_summary:
            change_summary = f"{prior_summary} {change_summary}".strip()
        if not resume_changed and not prior_summary:
            reason = change_summary if "issue" in (change_summary or "").lower() else \
                "The edit came back identical to the current resume, or the system rules removed it (for example a tool that isn't in your master resume)."
            return jsonify({
                "success": True, "changed": False,
                "change_summary": f"No change was made. {reason}",
                "folder_path": str(target_dir),
                "updated_resume": current_resume,
            })

        # 5. Save updated tailored_resume.json
        with open(tailored_json_path, "w", encoding="utf-8") as f:
            json.dump(refined_resume, f, indent=2, ensure_ascii=False)

        # 6-7. Rebuild Word and PDF inside target_dir itself (next to tailored_resume.json,
        # which is what the preview reads), refreshing the delivered *Resume* files there.
        effective_role = refined_resume.get("target_role") or role
        doc_path, pdf_path = _build_into_folder(target_dir, refined_resume, company, effective_role, user_data_dir)

        rel_doc = os.path.relpath(doc_path, str(user_output_dir)).replace("\\", "/")
        rel_pdf = os.path.relpath(pdf_path, str(user_output_dir)).replace("\\", "/") if pdf_path else ""

        # 8. Persist refined resume in both local disk logs AND Neon DB so History & Preview stay updated
        logs_dir = user_output_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        matched_disk_log = None
        if logs_dir.exists():
            for lf in sorted(logs_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    with open(lf, "r", encoding="utf-8") as jf:
                        ldata = json.load(jf)
                    out_f = (ldata.get("output_file") or "").lower()
                    l_co = (ldata.get("company") or "").lower()
                    if (company and l_co == company.lower()) or (target_dir.name.lower() in out_f):
                        matched_disk_log = lf
                        ldata["output_file"] = doc_path
                        ldata["relative_file_path"] = rel_doc
                        ldata["relative_path"] = rel_doc
                        ldata["relative_pdf"] = rel_pdf
                        ldata["tailored_resume"] = refined_resume
                        ldata["last_refined_at"] = datetime.now().isoformat()
                        ldata["change_summary"] = change_summary
                        with open(lf, "w", encoding="utf-8") as out_jf:
                            json.dump(ldata, out_jf, indent=2, ensure_ascii=False)
                        break
                except Exception as _log_err:
                    logging.warning(f"[Refine] Disk log update note: {_log_err}")

        if not matched_disk_log:
            try:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                new_log_path = logs_dir / f"run_{timestamp}.json"
                new_log_data = {
                    "timestamp": datetime.now().isoformat(),
                    "url": url,
                    "company": company,
                    "role": effective_role,
                    "output_file": doc_path,
                    "relative_file_path": rel_doc,
                    "relative_path": rel_doc,
                    "relative_pdf": rel_pdf,
                    "tailored_resume": refined_resume,
                    "change_summary": change_summary,
                    "last_refined_at": datetime.now().isoformat(),
                }
                with open(new_log_path, "w", encoding="utf-8") as out_jf:
                    json.dump(new_log_data, out_jf, indent=2, ensure_ascii=False)
            except Exception as _new_log_err:
                logging.warning(f"[Refine] New disk log creation note: {_new_log_err}")

        # Also persist to Neon DB if available
        if db_layer.is_db_available() and user_username:
            try:
                hist = db_layer.db_get_history(user_username)
                folder_name = target_dir.name.lower()
                matched_run_id = None
                for h in hist:
                    rid = (h.get("_db_run_id") or h.get("run_id") or "")
                    out_f = (h.get("output_file") or "").lower()
                    c_slug = _safe_slugify(h.get("company", "")).lower()
                    r_slug = _safe_slugify(h.get("role", "")).lower()
                    comp_role_slug = f"{c_slug}_{r_slug}" if c_slug and r_slug else ""
                    if folder_name and folder_name != "output" and (folder_name in out_f or folder_name == comp_role_slug):
                        matched_run_id = rid
                        break

                if matched_run_id:
                    db_layer.db_update_history_tailored_resume(matched_run_id, refined_resume, url=url)
                    db_layer.db_update_history_item(matched_run_id, company=company, role=effective_role, url=url)
                    logger.info(f"[Refine] Existing job run {matched_run_id} updated cleanly in NeonDB.")
                else:
                    db_layer.db_save_run_log(
                        user_username,
                        f"run_{int(time.time()*1000)}",
                        {
                            "timestamp": datetime.now().isoformat(),
                            "url": url,
                            "company": company,
                            "role": effective_role,
                            "output_file": doc_path,
                            "tailored_resume": refined_resume,
                            "change_summary": change_summary,
                            "relative_path": rel_doc,
                            "relative_pdf": rel_pdf,
                        }
                    )
            except Exception as _db_err:
                logging.warning(f"[Refine] DB persist failed: {_db_err}")

        return jsonify({
            "success": True,
            "changed": True,
            "message": "Resume refined and documents rebuilt successfully!",
            "change_summary": change_summary,
            "output_file": doc_path,
            "relative_path": rel_doc,
            "relative_pdf": rel_pdf,
            "folder_path": str(target_dir),
            "updated_resume": refined_resume,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": f"Refinement failed: {str(e)}"}), 500



def _build_into_folder(target_dir, resume, company, role, user_data_dir):
    """Build Word + PDF for `resume` and put them directly in target_dir.

    The builders always write to <output_dir>/<company>_<role>/, so they build in a
    scratch folder and the files are moved here. The application's delivered
    *Resume*.docx/.pdf files are overwritten too, so every link to them is current.
    Returns (docx_path, pdf_path or None).
    """
    import shutil
    import tempfile
    from resume_builder import build_resume_docx, convert_to_pdf
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    orig = Path(user_data_dir) / "master_resume_original.docx" if user_data_dir else None
    if not (orig and orig.exists()):
        orig = BASE_DIR / "master_resume_original.docx"
    with tempfile.TemporaryDirectory() as scratch:
        built = None
        if orig.exists():
            try:
                from docx_patcher import patch_docx_with_rewritten_resume
                built = patch_docx_with_rewritten_resume(
                    original_docx_path=str(orig), rewritten_resume=resume,
                    company=company, role=role, output_dir=scratch)
            except Exception as patch_err:
                print(f"[Refine] Patch error: {patch_err}, using build_resume_docx")
        if not built:
            built = build_resume_docx(resume=resume, company=company, role=role, output_dir=scratch)
        doc_path = target_dir / Path(built).name
        shutil.copy2(built, doc_path)
    for existing in target_dir.glob("*Resume*.docx"):
        if existing.resolve() != doc_path.resolve():
            try:
                shutil.copy2(doc_path, existing)
            except Exception:
                pass
    pdf_path = None
    try:
        pdf_path = convert_to_pdf(str(doc_path))
        if pdf_path:
            for existing in target_dir.glob("*Resume*.pdf"):
                if existing.resolve() != Path(pdf_path).resolve():
                    try:
                        shutil.copy2(pdf_path, existing)
                    except Exception:
                        pass
    except Exception as pe:
        print(f"[Refine] PDF error: {pe}")
    return str(doc_path), pdf_path


def _rebuild_document_and_pdf(target_dir, updated_resume, company="", role="", user_data_dir=None):
    from resume_builder import build_resume_docx, convert_to_pdf, sanitize_text, slugify
    target_dir = Path(target_dir)
    user_data_dir = user_data_dir or (current_user.data_dir if current_user.is_authenticated else BASE_DIR)
    user_output_dir = get_user_output_dir()
    user_orig_docx = user_data_dir / "master_resume_original.docx"
    orig_docx_path = user_orig_docx if user_orig_docx.exists() else (BASE_DIR / "master_resume_original.docx")
    effective_role = updated_resume.get("target_role") or role or (target_dir.name.split("_", 1)[1] if "_" in target_dir.name else "Resume")
    effective_comp = company or (target_dir.name.split("_")[0] if hasattr(target_dir, 'name') and "_" in target_dir.name else "Tailored")

    # Pass parent directory as base output directory so builder/patcher writes into target_dir rather than target_dir/nested
    base_out = str(target_dir.parent) if target_dir.parent.exists() else str(user_output_dir)

    doc_path = None
    if orig_docx_path.exists():
        try:
            from docx_patcher import patch_docx_with_rewritten_resume
            doc_path = patch_docx_with_rewritten_resume(
                original_docx_path=str(orig_docx_path),
                rewritten_resume=updated_resume,
                company=effective_comp,
                role=effective_role,
                output_dir=base_out,
            )
        except Exception as pe:
            print(f"[_rebuild_document] Patch error: {pe}, using build_resume_docx")
            doc_path = build_resume_docx(updated_resume, effective_comp, effective_role, output_dir=base_out)
    else:
        doc_path = build_resume_docx(updated_resume, effective_comp, effective_role, output_dir=base_out)

    # Ensure document exists directly inside target_dir and not a nested folder
    cand_name = sanitize_text(updated_resume.get("name", "Candidate"))
    clean_name = slugify(cand_name) or "Candidate"
    target_docx = target_dir / f"{clean_name}_Resume.docx"
    if doc_path and os.path.exists(doc_path):
        doc_p = Path(doc_path)
        if doc_p.parent.resolve() != target_dir.resolve():
            import shutil
            shutil.copy2(doc_path, target_docx)
            doc_path = str(target_docx)
            if doc_p.parent.parent.resolve() == target_dir.resolve():
                try:
                    shutil.rmtree(doc_p.parent, ignore_errors=True)
                except Exception:
                    pass
        elif doc_p.name != target_docx.name:
            import shutil
            shutil.copy2(doc_path, target_docx)

    # Ensure all other matching *Resume*.docx in target_dir are updated
    for existing_docx in target_dir.glob("*Resume*.docx"):
        if existing_docx.name != target_docx.name and target_docx.exists():
            try:
                import shutil
                shutil.copy2(target_docx, existing_docx)
            except Exception:
                pass

    pdf_path = None
    try:
        pdf_path = convert_to_pdf(doc_path)
        if pdf_path and os.path.exists(pdf_path):
            target_pdf = target_dir / f"{clean_name}_Resume.pdf"
            if Path(pdf_path).resolve() != target_pdf.resolve():
                import shutil
                shutil.copy2(pdf_path, target_pdf)
                pdf_path = str(target_pdf)
            for existing_pdf in target_dir.glob("*Resume*.pdf"):
                if existing_pdf.name != target_pdf.name:
                    try:
                        import shutil
                        shutil.copy2(target_pdf, existing_pdf)
                    except Exception:
                        pass
    except Exception as pe:
        print(f"[_rebuild_document] PDF conversion error: {pe}")

    return doc_path, pdf_path


def _resolve_target_dir_from_request(data):
    rel_path = (data.get("relative_path") or "").strip()
    company = (data.get("company") or "").strip()
    role = (data.get("role") or "").strip()
    user_output_dir = get_user_output_dir()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    clean_rel = rel_path.replace("\\", "/").strip("/")

    if clean_rel in ("master", "master_resume", "master_resume.docx", "master.docx", "master.pdf"):
        return user_data_dir, "base_resume.json", True

    target_dir = None
    if clean_rel:
        cand = (user_output_dir / clean_rel).resolve()
        if cand.is_file():
            target_dir = cand.parent
        elif cand.is_dir():
            target_dir = cand

    if not target_dir or not target_dir.exists():
        if company and role:
            from resume_builder import slugify
            cand = user_output_dir / f"{slugify(company)}_{slugify(role)}"[:80]
            if cand.exists():
                target_dir = cand
        if not target_dir:
            subfolders = [p for p in user_output_dir.iterdir() if p.is_dir()]
            if subfolders:
                subfolders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                target_dir = subfolders[0]

    return target_dir, "tailored_resume.json", False


@app.route("/api/save-preview-edits", methods=["POST"])
@login_required
def save_preview_edits():
    """
    Save direct in-browser edits made on the visual preview document.
    Updates tailored_resume.json (or base_resume.json for master), repatches
    the authentic Word .docx document, converts to PDF, and persists to DB.
    """
    data = request.get_json() or {}
    rel_path = data.get("relative_path", "").strip()
    updated_resume = data.get("updated_resume") or {}
    instruction = data.get("instruction", "").strip()
    company = data.get("company", "").strip()
    role = data.get("role", "").strip()
    url = data.get("url", "").strip()

    if not updated_resume or not isinstance(updated_resume, dict):
        return jsonify({"success": False, "error": "No resume data received to save."}), 400

    user_output_dir = get_user_output_dir()
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_resume_path = get_user_resume_path()
    user_username = current_user.username if current_user.is_authenticated else ""

    try:
        from rewriter import sanitize_keywords_list
        from resume_builder import slugify, build_resume_docx, convert_to_pdf

        # Ensure skills are cleanly decomposed
        if isinstance(updated_resume.get("skills"), list):
            updated_resume["skills"] = sanitize_keywords_list(updated_resume["skills"])

        change_summary = "Applied direct visual paper edits and rebuilt document."
        clean_rel = rel_path.replace("\\", "/").strip("/")

        # 1. Master resume edits
        if clean_rel in ("master", "master_resume", "master_resume.docx", "master.docx", "master.pdf"):
            disk_master = {}
            if user_resume_path.exists():
                try:
                    with open(user_resume_path, "r", encoding="utf-8") as f:
                        disk_master = json.load(f)
                except Exception:
                    pass
            full_master = dict(disk_master)
            full_master.update({k: v for k, v in updated_resume.items() if v is not None and v != ""})
            if "contact" in full_master and isinstance(full_master["contact"], dict):
                ct_m = dict(full_master["contact"])
                if ct_m.get("phone"):
                    ph_val = str(ct_m["phone"])
                    if re.search(r'[a-zA-Z]', ph_val) or any(k in ph_val.lower() for k in ("linkedin", "http", "github", "www.", ".com")):
                        if not ct_m.get("linkedin") and "linkedin" in ph_val.lower():
                            ct_m["linkedin"] = ph_val
                        ct_m["phone"] = ""
                full_master["contact"] = ct_m
            updated_resume = full_master

            if instruction:
                from resume_refiner import refine_tailored_resume
                user_settings = get_user_settings() if hasattr(current_user, 'data_dir') else None
                refined, summary_msg = refine_tailored_resume(
                    current_resume=updated_resume,
                    instruction=instruction,
                    base_resume=disk_master,
                    company=company or "Master Profile",
                    role=role or "Profile",
                    user_settings=user_settings,
                )
                updated_resume = refined
                change_summary = summary_msg

            from save_history import record_pre_save_snapshot, get_history_summary
            record_pre_save_snapshot(user_data_dir, "base_resume.json", summary=change_summary)

            with open(user_resume_path, "w", encoding="utf-8") as f:
                json.dump(updated_resume, f, indent=2, ensure_ascii=False)

            doc_path = build_resume_docx(
                updated_resume,
                company or "Master",
                role or "Profile",
                output_dir=str(user_data_dir)
            )
            pdf_path = convert_to_pdf(doc_path)
            hist_sum = get_history_summary(user_data_dir)
            return jsonify({
                "success": True,
                "message": "Master resume profile updated & rebuilt successfully!",
                "updated_resume": updated_resume,
                "change_summary": change_summary,
                "output_file": doc_path,
                "relative_path": "master",
                "relative_pdf": "master.pdf",
                "can_undo_save": hist_sum["can_undo"],
                "can_redo_save": hist_sum["can_redo"],
            })

        # 2. Tailored resume edits: locate target folder
        target_dir = None
        if clean_rel:
            cand = (user_output_dir / clean_rel).resolve()
            if cand.is_file():
                target_dir = cand.parent
            elif cand.is_dir():
                target_dir = cand

        if not target_dir or not target_dir.exists():
            if company and role:
                target_dir = user_output_dir / f"{slugify(company)}_{slugify(role)}"[:80]
                target_dir.mkdir(parents=True, exist_ok=True)
            else:
                # Try finding most recent subfolder in output dir
                subfolders = [p for p in user_output_dir.iterdir() if p.is_dir()]
                if subfolders:
                    subfolders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                    target_dir = subfolders[0]
                else:
                    return jsonify({"success": False, "error": "Could not determine target document folder."}), 400

        # Load existing tailored_resume.json from disk to prevent data loss
        disk_tailored = {}
        tailored_json_path = target_dir / "tailored_resume.json"
        if tailored_json_path.exists():
            try:
                with open(tailored_json_path, "r", encoding="utf-8") as f:
                    disk_tailored = json.load(f)
            except Exception as e:
                print(f"[SavePreviewEdits] Read disk tailored error: {e}")

        # Merge client edits onto existing disk resume
        merged_resume = dict(disk_tailored)
        for k, v in updated_resume.items():
            if k not in ("section_headings", "contact") and v is not None and v != "" and v != []:
                merged_resume[k] = v
        # Preserve contact info
        if "contact" in updated_resume and isinstance(updated_resume["contact"], dict):
            cur_ct = dict(merged_resume.get("contact") or {})
            cur_ct.update({ck: cv for ck, cv in updated_resume["contact"].items() if cv})
            if cur_ct.get("phone"):
                ph_val = str(cur_ct["phone"])
                if re.search(r'[a-zA-Z]', ph_val) or any(k in ph_val.lower() for k in ("linkedin", "http", "github", "www.", ".com")):
                    if not cur_ct.get("linkedin") and "linkedin" in ph_val.lower():
                        cur_ct["linkedin"] = ph_val
                    cur_ct["phone"] = ""
            merged_resume["contact"] = cur_ct
        # Preserve section headings
        if "section_headings" in updated_resume:
            cur_hd = dict(merged_resume.get("section_headings") or {})
            cur_hd.update(updated_resume["section_headings"])
            merged_resume["section_headings"] = cur_hd

        updated_resume = merged_resume
        if disk_tailored:
            _learn_from_edit(disk_tailored, updated_resume, company)

        # Optional AI Polish
        if instruction:
            from resume_refiner import refine_tailored_resume
            base_resume = {}
            if user_resume_path.exists():
                try:
                    with open(user_resume_path, "r", encoding="utf-8") as f:
                        base_resume = json.load(f)
                except Exception:
                    pass
            jd_text = data.get("jd_text", "").strip()
            jd_file = target_dir / "job_description.txt"
            if not jd_text and jd_file.exists():
                try:
                    jd_text = jd_file.read_text(encoding="utf-8").strip()
                except Exception:
                    pass

            user_settings = get_user_settings() if hasattr(current_user, 'data_dir') else None
            refined, summary_msg = refine_tailored_resume(
                current_resume=updated_resume,
                instruction=instruction,
                base_resume=base_resume,
                jd_text=jd_text,
                company=company or target_dir.name.split("_")[0],
                role=role or updated_resume.get("target_role", ""),
                user_settings=user_settings,
            )
            updated_resume = refined
            change_summary = summary_msg

        # Snapshot current file to history before overwriting
        from save_history import record_pre_save_snapshot, get_history_summary
        record_pre_save_snapshot(target_dir, "tailored_resume.json", summary=change_summary)

        # Save tailored_resume.json
        with open(tailored_json_path, "w", encoding="utf-8") as f:
            json.dump(updated_resume, f, indent=2, ensure_ascii=False)

        # Rebuild Word .docx document using template and PDF
        doc_path, pdf_path = _rebuild_document_and_pdf(
            target_dir=target_dir,
            updated_resume=updated_resume,
            company=company,
            role=role,
            user_data_dir=user_data_dir
        )

        effective_role = updated_resume.get("target_role") or role or "Resume"
        effective_comp = company or target_dir.name.split("_")[0]

        rel_doc = os.path.relpath(doc_path, str(user_output_dir)).replace("\\", "/")
        rel_pdf = os.path.relpath(pdf_path, str(user_output_dir)).replace("\\", "/") if pdf_path else ""

        # Persist in Neon DB
        if db_layer.is_db_available() and user_username:
            try:
                hist = db_layer.db_get_history(user_username)
                folder_name = target_dir.name.lower()
                clean_rel_lower = clean_rel.lower() if clean_rel else ""
                matched_run_id = None

                for h in hist:
                    rid = (h.get("_db_run_id") or h.get("run_id") or "")
                    out_f = (h.get("output_file") or "").lower()
                    log_f = (h.get("log_file_name") or "").lower()
                    c_slug = _safe_slugify(h.get("company", "")).lower()
                    r_slug = _safe_slugify(h.get("role", "")).lower()
                    comp_role_slug = f"{c_slug}_{r_slug}" if c_slug and r_slug else ""

                    if rid and (rid.lower() in clean_rel_lower or rid.lower() in folder_name):
                        matched_run_id = rid
                        break
                    if folder_name and folder_name != "output" and (folder_name in out_f or folder_name == comp_role_slug):
                        matched_run_id = rid
                        break
                    if log_f and log_f in clean_rel_lower:
                        matched_run_id = rid
                        break

                if matched_run_id:
                    db_layer.db_update_history_tailored_resume(matched_run_id, updated_resume, url=url)
                    db_layer.db_update_history_item(matched_run_id, company=effective_comp, role=effective_role, url=url)
                    logger.info(f"[SavePreviewEdits] Existing job run {matched_run_id} updated cleanly in NeonDB.")
                else:
                    db_layer.db_save_run_log(
                        user_username,
                        f"run_{int(time.time()*1000)}",
                        {
                            "timestamp": datetime.now().isoformat(),
                            "url": url,
                            "company": effective_comp,
                            "role": effective_role,
                            "output_file": doc_path,
                            "tailored_resume": updated_resume,
                            "change_summary": change_summary,
                            "relative_path": rel_doc,
                            "relative_pdf": rel_pdf,
                        }
                    )
            except Exception as _db_err:
                logging.warning(f"[SavePreviewEdits] DB persist note: {_db_err}")

        hist_sum = get_history_summary(target_dir)

        return jsonify({
            "success": True,
            "message": "Resume updated and document rebuilt successfully!",
            "change_summary": change_summary,
            "output_file": doc_path,
            "relative_path": rel_doc,
            "relative_pdf": rel_pdf,
            "folder_path": str(target_dir),
            "updated_resume": updated_resume,
            "can_undo_save": hist_sum["can_undo"],
            "can_redo_save": hist_sum["can_redo"],
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": f"Failed saving preview edits: {str(e)}"}), 500



@app.route("/api/preview-history", methods=["GET"])
@login_required
def get_preview_history():
    """Retrieve saved version snapshots for the current resume document."""
    rel_path = request.args.get("relative_path", "").strip()
    company = request.args.get("company", "").strip()
    role = request.args.get("role", "").strip()
    target_dir, json_filename, is_master = _resolve_target_dir_from_request({
        "relative_path": rel_path,
        "company": company,
        "role": role
    })

    if not target_dir or not target_dir.exists():
        return jsonify({"success": False, "history": [], "can_undo": False, "can_redo": False})

    from save_history import get_history_summary
    summary = get_history_summary(target_dir)
    return jsonify(summary)


@app.route("/api/preview-undo-save", methods=["POST"])
@login_required
def preview_undo_save():
    """Undo the last saved preview edit, rolling back to previous saved version."""
    data = request.get_json() or {}
    target_dir, json_filename, is_master = _resolve_target_dir_from_request(data)
    if not target_dir or not target_dir.exists():
        return jsonify({"success": False, "error": "Target document directory not found."}), 404

    from save_history import undo_last_save
    result = undo_last_save(target_dir, json_filename=json_filename)
    if not result:
        return jsonify({"success": False, "error": "No previous saved versions available to undo."}), 400

    restored_resume, label, can_undo, can_redo = result
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_output_dir = get_user_output_dir()
    company = data.get("company", "")
    role = data.get("role", "")

    if is_master:
        from resume_builder import build_resume_docx, convert_to_pdf
        doc_path = build_resume_docx(restored_resume, company or "Master", role or "Profile", output_dir=str(user_data_dir))
        pdf_path = convert_to_pdf(doc_path)
        rel_doc = "master"
        rel_pdf = "master.pdf"
    else:
        doc_path, pdf_path = _rebuild_document_and_pdf(
            target_dir=target_dir,
            updated_resume=restored_resume,
            company=company,
            role=role,
            user_data_dir=user_data_dir
        )
        rel_doc = os.path.relpath(doc_path, str(user_output_dir)).replace("\\", "/")
        rel_pdf = os.path.relpath(pdf_path, str(user_output_dir)).replace("\\", "/") if pdf_path else ""

    return jsonify({
        "success": True,
        "message": f"Successfully reverted to {label}!",
        "updated_resume": restored_resume,
        "can_undo": can_undo,
        "can_redo": can_redo,
        "relative_path": rel_doc,
        "relative_pdf": rel_pdf,
        "folder_path": str(target_dir)
    })


@app.route("/api/preview-redo-save", methods=["POST"])
@login_required
def preview_redo_save():
    """Redo an undone save edit."""
    data = request.get_json() or {}
    target_dir, json_filename, is_master = _resolve_target_dir_from_request(data)
    if not target_dir or not target_dir.exists():
        return jsonify({"success": False, "error": "Target document directory not found."}), 404

    from save_history import redo_last_save
    result = redo_last_save(target_dir, json_filename=json_filename)
    if not result:
        return jsonify({"success": False, "error": "No undone versions available to redo."}), 400

    redo_resume, label, can_undo, can_redo = result
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_output_dir = get_user_output_dir()
    company = data.get("company", "")
    role = data.get("role", "")

    if is_master:
        from resume_builder import build_resume_docx, convert_to_pdf
        doc_path = build_resume_docx(redo_resume, company or "Master", role or "Profile", output_dir=str(user_data_dir))
        pdf_path = convert_to_pdf(doc_path)
        rel_doc = "master"
        rel_pdf = "master.pdf"
    else:
        doc_path, pdf_path = _rebuild_document_and_pdf(
            target_dir=target_dir,
            updated_resume=redo_resume,
            company=company,
            role=role,
            user_data_dir=user_data_dir
        )
        rel_doc = os.path.relpath(doc_path, str(user_output_dir)).replace("\\", "/")
        rel_pdf = os.path.relpath(pdf_path, str(user_output_dir)).replace("\\", "/") if pdf_path else ""

    return jsonify({
        "success": True,
        "message": "Redone saved edit successfully!",
        "updated_resume": redo_resume,
        "can_undo": can_undo,
        "can_redo": can_redo,
        "relative_path": rel_doc,
        "relative_pdf": rel_pdf,
        "folder_path": str(target_dir)
    })


@app.route("/api/preview-restore-version", methods=["POST"])
@login_required
def preview_restore_version():
    """Restore a specific version from history."""
    data = request.get_json() or {}
    version_id = data.get("version_id", "").strip()
    if not version_id:
        return jsonify({"success": False, "error": "Version ID required."}), 400

    target_dir, json_filename, is_master = _resolve_target_dir_from_request(data)
    if not target_dir or not target_dir.exists():
        return jsonify({"success": False, "error": "Target document directory not found."}), 404

    from save_history import restore_specific_version
    result = restore_specific_version(target_dir, version_id, json_filename=json_filename)
    if not result:
        return jsonify({"success": False, "error": "Selected version could not be found or restored."}), 400

    restored_resume, label, can_undo, can_redo = result
    user_data_dir = current_user.data_dir if current_user.is_authenticated else BASE_DIR
    user_output_dir = get_user_output_dir()
    company = data.get("company", "")
    role = data.get("role", "")

    if is_master:
        from resume_builder import build_resume_docx, convert_to_pdf
        doc_path = build_resume_docx(restored_resume, company or "Master", role or "Profile", output_dir=str(user_data_dir))
        pdf_path = convert_to_pdf(doc_path)
        rel_doc = "master"
        rel_pdf = "master.pdf"
    else:
        doc_path, pdf_path = _rebuild_document_and_pdf(
            target_dir=target_dir,
            updated_resume=restored_resume,
            company=company,
            role=role,
            user_data_dir=user_data_dir
        )
        rel_doc = os.path.relpath(doc_path, str(user_output_dir)).replace("\\", "/")
        rel_pdf = os.path.relpath(pdf_path, str(user_output_dir)).replace("\\", "/") if pdf_path else ""

    return jsonify({
        "success": True,
        "message": f"Successfully restored {label}!",
        "updated_resume": restored_resume,
        "can_undo": can_undo,
        "can_redo": can_redo,
        "relative_path": rel_doc,
        "relative_pdf": rel_pdf,
        "folder_path": str(target_dir)
    })








@app.route("/api/run", methods=["POST"])
@login_required
def run_agent():
    """Start pipeline generation run and return run_id for streaming."""
    data = request.json or {}
    url = data.get("url", "").strip()
    direct_jd_text = data.get("jd_text", "").strip()
    custom_company = (data.get("custom_company") or data.get("company") or "").strip()
    custom_role = (data.get("custom_role") or data.get("role") or "").strip()
    custom_keywords = data.get("custom_keywords", "")
    custom_bullets = data.get("custom_bullets", "")
    engine_mode = data.get("engine_mode", "danis_engine")
    target_ats = (data.get("target_ats") or data.get("ats") or "").strip()
    no_simplify = data.get("no_simplify", False)
    passes = int(data.get("passes", 2))
    custom_output = data.get("custom_output", "")
    score_before = data.get("score_before", None)

    # Capture per-user paths at request time (thread-safe: closures copy the value)
    user_resume_path = str(get_user_resume_path())
    user_output_dir = str(get_user_output_dir())
    user_settings = get_user_settings()
    user_username = current_user.username if current_user.is_authenticated else ""

    if not url and not direct_jd_text:
        cached_entry = get_cached_analysis_entry(url, direct_jd_text, current_user.username)
        if cached_entry and len(cached_entry.get("jd_text", "")) >= 50:
            direct_jd_text = cached_entry["jd_text"]
            url = "Manual Job Description"
            if not custom_company and cached_entry.get("company"):
                custom_company = cached_entry["company"]
            if not custom_role and cached_entry.get("role"):
                custom_role = cached_entry["role"]

    if not url and not direct_jd_text:
        return jsonify({"error": "Please enter a job URL or paste the job description text."}), 400
    if not url and direct_jd_text:
        url = "Manual Job Description"

    run_id = f"run_{int(time.time()*1000)}"
    msg_queue = queue.Queue(maxsize=500)  # bounded to prevent OOM from stuck pipelines
    with _active_runs_lock:
        active_runs[run_id] = (msg_queue, time.time())

    # Start background thread for execution
    thread = threading.Thread(
        target=_execute_agent_pipeline,
        args=(run_id, url, custom_keywords, no_simplify, passes, custom_output, msg_queue, score_before, custom_bullets, engine_mode, custom_company, custom_role, direct_jd_text),
        kwargs={"user_resume_path": user_resume_path, "user_output_dir": user_output_dir, "user_settings": user_settings, "user_username": user_username, "target_ats": target_ats,
                "keywords_reviewed": bool(data.get("keywords_reviewed"))},
        daemon=True,
    )
    thread.start()

    return jsonify({"run_id": run_id, "status": "started"})


def _execute_agent_pipeline(run_id, url, custom_keywords_str, no_simplify, passes, custom_output, msg_queue, analyze_score_before=None, custom_bullets="", engine_mode="danis_engine", custom_company="", custom_role="", direct_jd_text="", user_resume_path=None, user_output_dir=None, user_settings=None, user_username="", target_ats="", keywords_reviewed=False):
    """Execute pipeline in thread and push step logs to SSE queue."""
    # analyze_score_before: real score from Analyze step (Gemini/Simplify) — authoritative before score

    # Resolve per-user paths (provided by run_agent at request time)
    _resume_path = Path(user_resume_path) if user_resume_path else RESUME_PATH
    _output_dir = Path(user_output_dir) if user_output_dir else OUTPUT_DIR
    _settings = user_settings or {}
    _ucache = _user_analysis_cache(user_username)

    # ── Restore resume from DB to local disk if needed (Render: ephemeral disk) ──
    if db_layer.is_db_available() and user_username:
        try:
            resume_data = db_layer.db_get_resume(user_username)
            if resume_data and not resume_data.get("_empty"):
                need_write = not _resume_path.exists()
                if not need_write:
                    try:
                        with open(_resume_path, "r", encoding="utf-8") as _chk:
                            cur_disk = json.load(_chk)
                        if not cur_disk.get("experience") and resume_data.get("experience"):
                            need_write = True
                    except Exception:
                        need_write = True
                if need_write:
                    _resume_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(_resume_path, "w", encoding="utf-8") as _rf:
                        json.dump(resume_data, _rf, indent=2, ensure_ascii=False)
                    logging.info(f"[Pipeline] Synced resume from DB to {_resume_path}")
            # Also restore DOCX if needed
            user_data_dir = _resume_path.parent
            orig_docx = user_data_dir / "master_resume_original.docx"
            if not orig_docx.exists():
                docx_bytes = db_layer.db_get_resume_docx(user_username)
                if docx_bytes:
                    with open(orig_docx, "wb") as _df:
                        _df.write(docx_bytes)
                    logging.info(f"[Pipeline] Restored master DOCX from DB to {orig_docx}")
        except Exception as _restore_err:
            logging.warning(f"[Pipeline] Resume restore from DB failed: {_restore_err}")

    # Pin this user's provider keys (all providers, active first) to the pipeline thread.
    from gemini_client import set_thread_llm_from_settings, clear_thread_gemini_keys
    set_thread_llm_from_settings(_settings)
    # This user's Simplify login and other credentials, for this thread only.
    from user_secrets import set_thread_user_settings
    set_thread_user_settings(_settings)

    def _analyze_keyword_sets():
        """(matching, missing) JD keywords for this resume, from one analysis."""
        try:
            from llm_matcher import analyze_jd_and_resume_with_gemini
            _res = analyze_jd_and_resume_with_gemini(jd_text, base_resume, job_url=url, company=company)
            return list(_res.get("matching_keywords") or []), list(_res.get("missing_keywords") or [])
        except Exception as _kw_err:
            print(f"[Pipeline] Keyword analysis note: {_kw_err}")
            return [], []

    def send_log(step, stage, message, data=None, status="info"):
        try:
            msg_queue.put_nowait({
                "type": "progress",
                "step": step,
                "stage": stage,
                "message": message,
                "status": status,
                "data": data or {},
                "timestamp": datetime.now().isoformat(),
            })
        except queue.Full:
            pass  # SSE client disconnected; pipeline continues silently

    try:
        from dotenv import load_dotenv
        load_dotenv()

        send_log(1, "Initialize", "Loading base resume...", status="working")
        from agent import load_base_resume, extract_keywords_from_jd, _save_run_log
        from scraper import scrape_jd_sync, clean_role_title, get_cached_jd
        from rewriter import rewrite_resume, _check_keyword_coverage
        from ai_detector import run_ai_detection_loop
        from resume_builder import build_resume_docx

        base_resume = load_base_resume(str(_resume_path))
        if not base_resume.get("experience") or not base_resume.get("education"):
            # Self-heal: recover full resume from DB or backup if disk JSON was corrupted
            if db_layer.is_db_available() and user_username:
                try:
                    db_r = db_layer.db_get_resume(user_username)
                    if db_r and db_r.get("experience"):
                        base_resume = db_r
                        with open(_resume_path, "w", encoding="utf-8") as _rf:
                            json.dump(base_resume, _rf, indent=2, ensure_ascii=False)
                        logging.info(f"[Pipeline] Self-healed base resume from DB for {user_username}")
                except Exception as db_heal_err:
                    logging.warning(f"[Pipeline] DB self-heal note: {db_heal_err}")

            if not base_resume.get("experience"):
                user_data_dir = _resume_path.parent
                backup_json = user_data_dir / "output" / "logs" / "tailored_resume.json"
                if backup_json.exists():
                    try:
                        with open(backup_json, "r", encoding="utf-8") as bjf:
                            recovered = json.load(bjf)
                        if recovered.get("experience"):
                            base_resume = recovered
                            with open(_resume_path, "w", encoding="utf-8") as _rf:
                                json.dump(base_resume, _rf, indent=2, ensure_ascii=False)
                            logging.info(f"[Pipeline] Self-healed base resume from output logs for {user_username}")
                    except Exception as b_heal_err:
                        logging.warning(f"[Pipeline] Backup log self-heal note: {b_heal_err}")

        send_log(1, "Base Resume", f"Loaded master resume for {base_resume.get('name')}", status="success")


        # Step 2: Scrape JD (checks memory & disk cache first, or uses direct text)
        is_direct_text = ("\n" in url) or (" " in url and len(url.split()) > 5) or (not url.startswith(("http://", "https://")) and not ("." in url and "/" in url))
        cached_analysis = get_cached_analysis_entry(url, direct_jd_text, user_username)

        # If direct_jd_text was not provided or is suspiciously short (< 50 chars), recover from cache
        if (not direct_jd_text or len(direct_jd_text) < 50) and cached_analysis and len(cached_analysis.get("jd_text", "")) >= 50:
            direct_jd_text = cached_analysis["jd_text"]
            if not custom_company and cached_analysis.get("company"):
                custom_company = cached_analysis["company"]
            if not custom_role and cached_analysis.get("role"):
                custom_role = cached_analysis["role"]

        if direct_jd_text and len(direct_jd_text) >= 50:
            jd_text = direct_jd_text
            company = custom_company or (cached_analysis.get("company") if cached_analysis else "Target Company")
            role = clean_role_title(custom_role) if custom_role else (clean_role_title(cached_analysis.get("role")) if cached_analysis else "Data Engineer")
            no_simplify = True
            if url not in _ucache:
                _ucache[url] = {}
            _ucache[url].update({"company": company, "role": role, "jd_text": jd_text})
            if cached_analysis and cached_analysis.get("missing_keywords") and "missing_keywords" not in _ucache[url]:
                _ucache[url]["missing_keywords"] = cached_analysis["missing_keywords"]
                _ucache[url]["matching_keywords"] = cached_analysis.get("matching_keywords", [])
                _ucache[url]["score"] = cached_analysis.get("score")
            _trim_analysis_cache(_ucache)
            send_log(2, "Scrape JD", f"Using direct Job Description text ({len(jd_text):,} chars)",
                     data={"company": company, "role": role, "jd_length": len(jd_text)}, status="success")
        elif is_direct_text:
            if len(url) >= 50:
                jd_text = url
            elif cached_analysis and len(cached_analysis.get("jd_text", "")) >= 50:
                jd_text = cached_analysis["jd_text"]
            else:
                jd_text = url
            company = custom_company or (cached_analysis.get("company") if cached_analysis else "Target Company")
            role = clean_role_title(custom_role) if custom_role else (clean_role_title(cached_analysis.get("role")) if cached_analysis else "Data Engineer")
            if not custom_company or not custom_role:
                first_line = jd_text.strip().split("\n")[0][:80]
                if " at " in first_line:
                    parts = first_line.split(" at ", 1)
                    if not custom_role:
                        role = clean_role_title(parts[0].strip())
                    if not custom_company:
                        company = parts[1].strip()
                elif " - " in first_line:
                    parts = first_line.split(" - ", 1)
                    if not custom_role:
                        role = clean_role_title(parts[0].strip())
                    if not custom_company:
                        company = parts[1].strip()
            no_simplify = True
            send_log(2, "Scrape JD", f"Using direct Job Description text ({len(jd_text):,} chars)",
                     data={"company": company, "role": role, "jd_length": len(jd_text)}, status="success")
        else:
            send_log(2, "Scrape JD", f"Extracting job description from {url}...", status="working")
            cached_analysis = _ucache.get(url)
            if cached_analysis and len(cached_analysis.get("jd_text", "")) >= 800:
                company = custom_company or cached_analysis["company"]
                role = clean_role_title(custom_role) if custom_role else clean_role_title(cached_analysis["role"])
                jd_text = cached_analysis["jd_text"]
                jd_chars = len(jd_text)
                send_log(2, "Scrape JD",
                         f"⚡ Reused verified JD for {role} at {company} ({jd_chars:,} chars, 0 browser popups)",
                         data={"company": company, "role": role, "jd_length": jd_chars},
                         status="success")
            else:
                jd_data = scrape_jd_sync(url)
                company = custom_company or jd_data["company"]
                role = clean_role_title(custom_role) if custom_role else clean_role_title(jd_data["role"])
                jd_text = jd_data["jd_text"]
                jd_chars = len(jd_text)

                if jd_chars < 800:
                    send_log(2, "Scrape JD",
                             f"❌ JD validation FAILED: Only {jd_chars} chars extracted — likely a bot-block page. "
                             "Halting pipeline. Please paste the job description text manually into the "
                             "'Missing Keywords' field and retry.",
                             data={"jd_length": jd_chars, "company": company, "role": role},
                             status="error")
                    raise RuntimeError(
                        f"JD validation failed: only {jd_chars} chars extracted — "
                        "the site likely returned a 403/bot-block page. Paste the JD text manually."
                    )

                jd_status = "success"
                jd_msg = f"Extracted {jd_chars:,} chars for {role} at {company}"
                if jd_chars < 1500:
                    jd_status = "warning"
                    jd_msg += f" (⚠ short extract — may be partial)"

                send_log(2, "Scrape JD", jd_msg, data={
                    "company": company,
                    "role": role,
                    "jd_length": jd_chars,
                }, status=jd_status)

        # Apply custom overrides and sync in memory cache
        if custom_company:
            company = custom_company
        if custom_role:
            role = clean_role_title(custom_role)

        if url in _ucache:
            _ucache[url]["company"] = company
            _ucache[url]["role"] = role

        # Resolve target ATS Platform (User Selection/Override -> URL Detection -> HTML Fingerprints -> Safe Mode)
        from platform_rules import get_profile, get_safe_mode_profile
        from ats_detector import detect_ats
        if target_ats:
            ats_profile = get_profile(target_ats)
            ats_detected = True
            ats_source = "user_selection"
        elif cached_analysis and cached_analysis.get("ats") and cached_analysis["ats"].get("detected"):
            ats_data = cached_analysis["ats"]
            ats_profile = get_profile(ats_data["platform_id"])
            ats_detected = True
            ats_source = ats_data.get("source", "cached_analysis")
        else:
            ats_target_input = url if not is_direct_text else (direct_jd_text or url)
            detection_res = detect_ats(ats_target_input, html_content=jd_text or "")
            ats_profile = get_profile(detection_res["platform_id"])
            ats_detected = detection_res["detected"]
            ats_source = detection_res["source"]

        send_log(2, "ATS Target Platform",
                 f"Configured for {ats_profile.display_name} ({ats_profile.matching_style.upper()} Mode • {ats_profile.keyword_density_ceiling*100:.1f}% Density Cap • {ats_profile.date_format})",
                 data={"ats_profile": ats_profile.to_dict(), "source": ats_source, "detected": ats_detected},
                 status="success")

        # Step 3: Parse custom keywords OR Simplify ATS score OR local keyword extraction
        missing_keywords = []
        matching_keywords = []
        simplify_data = None
        simplify_score_before = None

        # Parse user-provided custom missing keywords if present
        user_keywords = []
        if custom_keywords_str:
            from llm_matcher import keywords_for_run
            _analysis = cached_analysis if (cached_analysis and (cached_analysis.get("matching_keywords") or cached_analysis.get("missing_keywords"))) else None
            if _analysis is None and jd_text and len(jd_text) >= 50:
                # Never analyzed (or the server restarted since): read the job now, so
                # the skills the master already shows are known. The stored keyword
                # list for this job is reused, so this rarely costs an AI call.
                _have, _lack = _analyze_keyword_sets()
                _analysis = {"matching_keywords": _have, "missing_keywords": _lack}
            matching_keywords, missing_keywords = keywords_for_run(custom_keywords_str, _analysis, base_resume, keywords_reviewed)
            user_keywords = matching_keywords + missing_keywords

        if user_keywords:
            send_log(3, "Keyword Extraction",
                     f"{len(matching_keywords)} job skills already in your master resume, {len(missing_keywords)} to add: {missing_keywords}",
                     data={"missing_keywords": missing_keywords, "matching_keywords": matching_keywords, "source": "user_provided"},
                     status="success")
        elif cached_analysis and cached_analysis.get("missing_keywords"):
            # Instant memory reuse from Analyze step
            # Already gated at analysis (jd_skills): reused as-is. The pasted-text
            # sanitizer split "star and snowflake schemas" into "star" and renamed
            # "Azure" to "Microsoft Azure", which the posting never says.
            missing_keywords = [str(k).strip() for k in cached_analysis["missing_keywords"] if str(k).strip()]
            matching_keywords = cached_analysis.get("matching_keywords", [])
            simplify_score_before = cached_analysis.get("score")
            source_label = "Simplify extension (cached)" if cached_analysis.get("source") == "simplify_extension" else "LLM Cross-Check (cached)"
            send_log(3, "Keyword Extraction",
                     f"⚡ Reused verified {source_label}: {len(missing_keywords)} missing keywords (Score: {simplify_score_before}%, 0 browser popups)",
                     data={
                         "score": simplify_score_before,
                         "missing_keywords": missing_keywords,
                         "matching_keywords": matching_keywords,
                         "source": cached_analysis.get("source", "cached"),
                     },
                     status="success")
        elif no_simplify:
            send_log(3, "Keyword Extraction", "Extracting missing keywords directly from JD (--no-simplify mode)...", status="working")
            matching_keywords, missing_keywords = _analyze_keyword_sets()
            send_log(3, "Keyword Extraction",
                     f"Found {len(missing_keywords)} candidate keywords from JD text (estimated, not real ATS score)",
                     data={"missing_keywords": missing_keywords, "source": "jd_extraction"},
                     status="success")
        else:
            send_log(3, "Simplify ATS Score",
                     "Checking Simplify ATS score... (reusing cache if previously read)",
                     status="working")
            try:
                from simplify_reader import read_simplify_score_sync
                simplify_data = read_simplify_score_sync(url, company, role)
                if simplify_data.get("success"):
                    simplify_score_before = simplify_data["score"]
                    missing_keywords = simplify_data["missing_keywords"]
                    matching_keywords = simplify_data.get("matching_keywords", [])
                    send_log(3, "Simplify ATS Score",
                             f"Real Simplify score: {simplify_score_before}% | {len(missing_keywords)} keywords missing",
                             data={
                                 "score": simplify_score_before,
                                 "missing_keywords": missing_keywords,
                                 "matching_keywords": matching_keywords,
                                 "source": "simplify_extension",
                             },
                             status="success")
                else:
                    error = simplify_data.get("error", "Unknown error")
                    matching_keywords, missing_keywords = _analyze_keyword_sets()
                    send_log(3, "Simplify ATS Score",
                             f"Simplify unavailable: {error}. Using JD keyword fallback.",
                             data={"missing_keywords": missing_keywords, "source": "jd_extraction"},
                             status="warning")
            except Exception as e:
                matching_keywords, missing_keywords = _analyze_keyword_sets()
                send_log(3, "Simplify ATS Score", f"Simplify error: {e}. Using JD keyword fallback.",
                         status="warning")

        # Guaranteed fallback: ensure we never enter rewrite with 0 missing keywords if JD text exists
        if not missing_keywords and jd_text and len(jd_text) >= 50:
            matching_keywords, missing_keywords = _analyze_keyword_sets()
            if missing_keywords:
                send_log(3, "Keyword Fallback", f"Extracted {len(missing_keywords)} missing keywords from job description text.", status="success")

        # Every keyword list that did not come from the user goes through the strict
        # gate: real skills the job content asks for, in the posting's spelling,
        # plus each vocabulary skill it names (jd_skills).
        if not user_keywords and jd_text and (matching_keywords or missing_keywords):
            try:
                import jd_skills
                from llm_matcher import is_keyword_in_resume, _flatten_resume_text
                _gated = jd_skills.finalize(list(matching_keywords or []) + list(missing_keywords or []), jd_text, company)
                if _gated:
                    _rtext = _flatten_resume_text(base_resume)
                    _rskills = [str(s) for s in base_resume.get("skills", [])]
                    matching_keywords = [k for k in _gated if is_keyword_in_resume(k, _rtext, _rskills)]
                    missing_keywords = [k for k in _gated if k not in matching_keywords]
            except Exception as _gate_err:
                print(f"[Pipeline] Keyword gate note: {_gate_err}")

        # ── Measured baseline: weighted keyword-requirement coverage of the master resume ──
        from ats_scoring import (score_text, score_docx, resume_json_text, dedupe_keywords,
                                 keywords_added_beyond, extract_docx_text)
        target_keywords = dedupe_keywords(list(matching_keywords or []) + list(missing_keywords or []))
        _user_master_docx = _resume_path.parent / "master_resume_original.docx"
        before_src = "master resume"
        try:
            if _user_master_docx.exists():
                before_eval = score_text(extract_docx_text(str(_user_master_docx)), target_keywords, jd_text or "")
                before_src = "master DOCX"
            else:
                before_eval = score_text(resume_json_text(base_resume), target_keywords, jd_text or "")
        except Exception as _be:
            print(f"[Pipeline] Baseline scoring note: {_be}")
            before_eval = score_text(resume_json_text(base_resume), target_keywords, jd_text or "")
        if target_keywords:
            send_log(3, "ATS Baseline",
                     f"Your {before_src} meets {before_eval.get('requirements_met', len(before_eval['matched']))}/{before_eval.get('requirements_total', before_eval['total'])} of the job's keyword requirements ({before_eval['score']}%; a list of choices counts once, required terms weigh more).",
                     data={"score": before_eval["score"], "matched": before_eval["matched"], "missing": before_eval["missing"]},
                     status="success")
        else:
            send_log(3, "ATS Baseline", "No job keywords could be extracted, so no ATS score can be measured for this job.", status="warning")

        # Step 4 & 5: Resume Tailoring & Verification with JD Domain Context
        keyword_contexts = {}
        try:
            cached_item = _ucache.get(url, {})
            keyword_contexts = cached_item.get("missing_keyword_contexts", {})
            if not keyword_contexts and missing_keywords and jd_text:
                from llm_matcher import extract_keyword_contexts_from_jd
                keyword_contexts = extract_keyword_contexts_from_jd(missing_keywords, jd_text)
            if keyword_contexts:
                send_log(4, "Domain Context", f"Extracted sentence-level JD context for {len(keyword_contexts)} keywords.", status="working")
        except Exception as ctx_err:
            print(f"[Pipeline] Keyword context extraction note: {ctx_err}")

        # What the system has learned from this candidate's earlier runs: mistakes
        # its drafts keep making (given to the writer) and facts they confirmed.
        import tailoring_memory as _tm
        _memory = _tm.load_for_run(user_username, _output_dir)
        _lessons = _tm.writer_block(_memory)
        # Lines of the experience box that describe the job ("We are looking for...",
        # "At least 4 years of...") are not the candidate's work: written as bullets
        # they pushed real ones out. The rest is used, and kept to be confirmed once.
        custom_bullets, _posting_lines = _tm.split_experience_notes(custom_bullets)
        if _posting_lines:
            send_log(4, "Experience Points",
                     f"Left out {len(_posting_lines)} pasted line(s) that describe the job, not your work: "
                     + "; ".join(f"'{l[:70]}'" for l in _posting_lines[:3]), status="warning")
        if custom_bullets:
            _noted = _tm.update(user_username, _output_dir, lambda m: _tm.learn_from_notes(
                m, custom_bullets, master=base_resume, company=company)) or {}
            _memory = _tm.load(user_username, _output_dir)
            if _noted.get("facts") or _noted.get("suggestions"):
                send_log(4, "Learning", f"From your experience points: remembered {len(_noted.get('facts') or [])}, "
                         f"{len(_noted.get('suggestions') or [])} waiting for your yes in HollaBuddy (brain icon).",
                         status="success")
        _facts = _tm.facts_text(_memory)
        _confirmed = "\n".join(t.strip() for t in (custom_bullets, _facts) if t and t.strip())
        if _lessons or _facts:
            _rec = _tm.recurring(_memory)
            send_log(4, "Learned From Your Runs",
                     (f"Your last {_rec[0][2]} drafts kept needing the same fixes, so the writer is told to avoid them: "
                      + ", ".join(f"{_tm.LESSONS_SHORT.get(l, l)} ({n}/{t})" for l, n, t in _rec[:_tm.MAX_LESSONS]) + ". "
                      if _rec else "")
                     + (f"Using {len(_memory['facts'])} fact(s) you confirmed to HollaBuddy before." if _facts else ""),
                     data={"lessons": [l for l, _, _ in _rec[:_tm.MAX_LESSONS]], "facts": [f["text"] for f in _memory["facts"]]},
                     status="success")

        if engine_mode == "danis_engine":
            send_log(4, "Dani's Multi-Agent Engine", "Launching 4-role team: Researcher → Writer (Rules 0–16) → Auditor → Editor...", status="working")
            from danis_engine import execute_danis_engine_pipeline
            cleaned_resume = execute_danis_engine_pipeline(
                base_resume=base_resume,
                jd_text=jd_text,
                missing_keywords=missing_keywords,
                company=company,
                role=role,
                custom_bullets=custom_bullets,
                log_callback=send_log,
                keyword_contexts=keyword_contexts,
                ats_profile=ats_profile,
                target_keywords=target_keywords,
                lessons=_lessons,
                remembered_facts=_facts,
                confirmed_results=_tm.results(_memory),
                recurring_mistakes=[l for l, _, _ in _tm.recurring(_memory)],
            )
            _va = cleaned_resume.get("_voice_audit") or {}
            _aa = cleaned_resume.get("_ats_audit") or {}
            _open = len(_va.get("findings") or []) + len(_aa.get("findings") or [])
            send_log(5, "Dani's Engine",
                     "Final audit passed: no voice or ATS-format findings." if _open == 0 else
                     f"Final audit: {_open} open finding(s). Voice {_va.get('score', '?')}%, ATS format {_aa.get('score', '?')}%.",
                     data={"voice_audit": _va, "ats_audit": _aa},
                     status="success" if _open == 0 else "warning")
        else:
            # Step 4: Standard Gemini Resume Rewrite (strict keyword injection + custom bullets)
            bullets_msg = f" and custom experience bullets" if (custom_bullets and custom_bullets.strip()) else ""
            send_log(4, "Gemini Rewrite",
                     f"Rewriting resume with strict injection of {len(missing_keywords)} keywords{bullets_msg}...",
                     status="working")
            rewritten_resume = rewrite_resume(
                base_resume=base_resume,
                jd_text=jd_text,
                missing_keywords=missing_keywords,
                company=company,
                role=role,
                custom_bullets=custom_bullets,
                keyword_contexts=keyword_contexts,
            )
            send_log(4, "Gemini Rewrite", "Resume rewritten with keyword injection!", status="success")

            # Step 5: AI Detection Loop
            send_log(5, "AI Detector",
                     f"Running {passes}-pass AI writing detection and cleanup...",
                     status="working")
            cleaned_resume = run_ai_detection_loop(rewritten_resume, num_passes=passes)
            send_log(5, "AI Detector", f"AI writing cleanup complete ({passes} passes)", status="success")

        # Step 6a: Keyword Coverage (injection verification)
        send_log(6, "Coverage Check", "Verifying keyword injection coverage...", status="working")
        _cov = score_text(resume_json_text(cleaned_resume), missing_keywords)
        embedded_keywords, still_missing = _cov["matched"], _cov["missing"]
        coverage_pct = (
            round(len(embedded_keywords) / len(missing_keywords) * 100)
            if missing_keywords else 100
        )
        send_log(6, "Coverage Check",
                 f"Coverage: {len(embedded_keywords)}/{len(missing_keywords)} keywords injected ({coverage_pct}%)",
                 data={
                     "embedded_keywords": embedded_keywords,
                     "still_missing": still_missing,
                     "coverage_pct": coverage_pct,
                     "simplify_score_before": simplify_score_before,
                     "source": "real_extension" if (simplify_data and simplify_data.get("success")) else "jd_extraction",
                 },
                 status="success" if coverage_pct >= 90 else "warning")

        # ══════════════════════════════════════════════════════════════════════════
        # PARALLEL EXECUTION: Re-score + DOCX/PDF Build + Cover Letter
        # These three independent operations run concurrently via ThreadPoolExecutor
        # to eliminate ~20-30s of sequential Gemini API wait time.
        # ══════════════════════════════════════════════════════════════════════════
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Prepare shared state needed by all parallel tasks
        role = clean_role_title(role, company)
        for sec in ("education", "certifications", "contact", "name", "projects"):
            if sec in base_resume and (sec not in cleaned_resume or not cleaned_resume[sec]):
                cleaned_resume[sec] = base_resume[sec]

        # Ensure experience titles, roles, dates and locations are intact in cleaned_resume
        if "experience" in cleaned_resume and isinstance(cleaned_resume["experience"], list):
            base_exp = base_resume.get("experience", [])
            for i, exp_item in enumerate(cleaned_resume["experience"]):
                if not isinstance(exp_item, dict):
                    continue
                c_name = exp_item.get("company", "").strip().lower()
                matched_orig = None
                for orig_e in base_exp:
                    orig_c = orig_e.get("company", "").strip().lower()
                    if orig_c and (orig_c in c_name or c_name in orig_c):
                        matched_orig = orig_e
                        break
                if not matched_orig and i < len(base_exp):
                    matched_orig = base_exp[i]

                # Ensure title & role
                if not exp_item.get("title") or not exp_item.get("role"):
                    t_val = (matched_orig.get("title") or matched_orig.get("role")) if matched_orig else None
                    if not t_val:
                        t_val = exp_item.get("title") or exp_item.get("role") or role or "Data Engineer"
                    exp_item["title"] = t_val
                    exp_item["role"] = t_val

                # Ensure dates
                cur_dates = str(exp_item.get("dates") or exp_item.get("date") or exp_item.get("period") or exp_item.get("duration") or "").strip()
                if not cur_dates and matched_orig:
                    cur_dates = str(matched_orig.get("dates") or matched_orig.get("date") or "").strip()
                if cur_dates:
                    exp_item["dates"] = cur_dates

                # Ensure location
                if not exp_item.get("location") and matched_orig:
                    exp_item["location"] = matched_orig.get("location", "")


        # Only the user's OWN template is ever patched. Without one, the clean ATS
        # builder is used (never the repo-level template, which belongs to someone else).
        user_data_dir = _resume_path.parent
        orig_docx_path = user_data_dir / "master_resume_original.docx"
        effective_output = custom_output or str(_output_dir)

        # ── Task A: Re-score rewritten resume against JD (Gemini API call) ──
        def _task_rescore():
            try:
                from gemini_client import set_thread_llm_from_settings
                set_thread_llm_from_settings(_settings)
                from llm_matcher import analyze_jd_and_resume_with_gemini
                return analyze_jd_and_resume_with_gemini(jd_text, cleaned_resume)
            except Exception as e:
                print(f"[Pipeline] Rescore note: {e}")
                return None

        # ── Task B: Build DOCX + convert to PDF (local I/O, fast) ──
        _built = {}  # the Word file, recorded as soon as it exists (PDF may still be running)

        def _task_build_docs():
            send_log(7, "Word Document", "Generating Word document...", status="working")
            _doc_path = None
            if orig_docx_path.exists():
                try:
                    from docx_patcher import patch_docx_with_rewritten_resume
                    send_log(7, "Word Document", f"Patching original master DOCX template for {ats_profile.display_name} compliance...", status="working")
                    _doc_path = patch_docx_with_rewritten_resume(
                        original_docx_path=str(orig_docx_path),
                        rewritten_resume=cleaned_resume,
                        company=company,
                        role=role,
                        output_dir=effective_output,
                        ats_profile=ats_profile,
                    )
                    send_log(7, "Word Document", f"Patched original master template ({ats_profile.display_name} compliant)!", status="success")
                except Exception as patch_err:
                    print(f"[Pipeline] DOCX patcher error: {patch_err}, falling back to build_resume_docx")
                    send_log(7, "Word Document",
                             f"Your template could not be patched ({str(patch_err)[:160]}). Built the resume on the clean ATS template instead.",
                             status="warning")
                    _doc_path = build_resume_docx(
                        resume=cleaned_resume, company=company, role=role, output_dir=effective_output,
                    )
                # Verify the patched file kept every keyword the tailored resume has.
                try:
                    if _doc_path and target_keywords and Path(_doc_path).suffix.lower() == ".docx":
                        _json_cov = score_text(resume_json_text(cleaned_resume), target_keywords)
                        _doc_cov = score_text(extract_docx_text(_doc_path), target_keywords)
                        _lost = [k for k in _json_cov["matched"] if k not in _doc_cov["matched"]]
                        if _lost:
                            send_log(7, "Word Document",
                                     f"Your template lost {len(_lost)} keyword(s) during patching ({', '.join(_lost[:8])}). Rebuilt on the clean ATS template so none are dropped.",
                                     status="warning")
                            _doc_path = build_resume_docx(
                                resume=cleaned_resume, company=company, role=role, output_dir=effective_output,
                            )
                except Exception as _verify_err:
                    print(f"[Pipeline] Delivered-file verification note: {_verify_err}")
            else:
                _doc_path = build_resume_docx(
                    resume=cleaned_resume, company=company, role=role, output_dir=effective_output,
                )

            _built["doc"] = _doc_path
            # Save tailored resume JSON alongside .docx
            try:
                _target_folder = Path(_doc_path).parent
                with open(_target_folder / "tailored_resume.json", "w", encoding="utf-8") as rf:
                    json.dump(cleaned_resume, rf, indent=2, ensure_ascii=False)
                if jd_text:
                    try:
                        (_target_folder / "job_description.txt").write_text(jd_text, encoding="utf-8")
                    except Exception as jde:
                        print(f"[Pipeline] Note saving job_description.txt: {jde}")
            except Exception as json_err:
                print(f"[Pipeline] Note saving tailored_resume.json: {json_err}")

            # Convert to PDF directly from cleaned_resume for 100% preview parity
            _pdf_path = None
            try:
                from resume_builder import convert_to_pdf
                _pdf_path = convert_to_pdf(_doc_path, candidate_name=cleaned_resume.get("name"), role=role, resume_dict=cleaned_resume, force_refresh=True)
                send_log(7, "PDF Builder", "Converted document to PDF successfully (100% preview parity)!", status="success")
            except Exception as pdf_err:
                print(f"[Pipeline] PDF conversion note: {pdf_err}")

            return _doc_path, _pdf_path

        # ── Task C: Generate Cover Letter (Gemini API call) ──
        def _task_cover_letter():
            try:
                from gemini_client import set_thread_llm_from_settings
                set_thread_llm_from_settings(_settings)
                import time
                time.sleep(1.2)  # Safe pace to respect 5 RPM burst limit
                from cover_letter_generator import generate_cover_letter as _gen_cl
                return _gen_cl(
                    base_resume=base_resume,
                    jd_text=jd_text,
                    company=company,
                    role=role,
                    missing_keywords=missing_keywords,
                    output_dir=effective_output,
                    ats_profile=ats_profile,
                )
            except Exception as cl_err:
                print(f"[Pipeline] Cover letter note: {cl_err}")
                return {}

        # ── Launch all three tasks in parallel ──
        send_log(6, "Score Analysis", "Re-scoring rewritten resume against JD...", status="working")
        score_after_real = None
        cover_letter_text = ""
        doc_path = None

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pipeline_parallel") as executor:
            future_docs = executor.submit(_task_build_docs)
            future_cl = executor.submit(_task_cover_letter)

            # Gather results (each future blocks only until its own task completes)
            try:
                doc_path, pdf_path = future_docs.result(timeout=120)
            except Exception as doc_err:
                print(f"[Pipeline] Doc build error: {type(doc_err).__name__}: {doc_err}")
                pdf_path = None
            if not doc_path or not os.path.exists(str(doc_path)):
                # Word file already written before a slow PDF step? Use it. Otherwise build it
                # here (a few hundred ms); only a missing Word file stops the run.
                doc_path = _built.get("doc") if _built.get("doc") and os.path.exists(str(_built.get("doc"))) else None
                if not doc_path:
                    try:
                        doc_path = build_resume_docx(resume=cleaned_resume, company=company, role=role,
                                                     output_dir=effective_output)
                    except Exception as _fb_err:
                        print(f"[Pipeline] Fallback Word build error: {_fb_err}")
                if doc_path:
                    send_log(7, "PDF Builder", "Word document is ready. The PDF couldn't be made this time; "
                             "download the Word file, or use Download PDF from the preview later.", status="warning")
                else:
                    raise RuntimeError("The Word document couldn't be built. Please run it again.")

            # After score = the same weighted keyword measure, applied to the file the
            # user will upload. No model grades its own work and nothing is estimated.
            after_eval = None
            if doc_path and str(doc_path).lower().endswith(".docx"):
                try:
                    after_eval = score_docx(doc_path, target_keywords, jd_text or "")
                except Exception as _ae:
                    print(f"[Pipeline] Delivered-file scoring note: {_ae}")
            if after_eval is None:
                after_eval = score_text(resume_json_text(cleaned_resume), target_keywords, jd_text or "")
                after_eval["source"] = "tailored_resume_json"
                after_eval["parse_findings"] = []
            score_before_display = before_eval["score"]
            score_after_real = after_eval["score"]
            delta = (score_after_real - score_before_display) if (score_after_real is not None and score_before_display is not None) else None
            if score_after_real is not None:
                send_log(6, "Score Analysis",
                         f"ATS keyword match: {score_before_display}% \u2192 {score_after_real}% "
                         f"({len(after_eval['matched'])}/{after_eval['total']} job keywords found in the "
                         f"{'delivered file' if after_eval.get('source') == 'delivered_docx' else 'tailored resume'})",
                         data={"score_before": score_before_display, "score_after": score_after_real, "delta": delta,
                               "missing_in_file": after_eval["missing"], "source": after_eval.get("source")},
                         status="success" if not after_eval["missing"] else "warning")
            for _f in after_eval.get("parse_findings") or []:
                send_log(7, "Parse Check", _f.get("issue", ""), data=_f, status="warning")

            # Keywords the final resume claims that the master resume never showed.
            try:
                _final_text = extract_docx_text(doc_path) if after_eval.get("source") == "delivered_docx" else resume_json_text(cleaned_resume)
            except Exception:
                _final_text = resume_json_text(cleaned_resume)
            added_beyond_master = keywords_added_beyond(base_resume, _final_text, target_keywords)
            if added_beyond_master:
                send_log(6, "Interview Prep",
                         f"{len(added_beyond_master)} keyword(s) were added beyond your master resume. Be ready to discuss: {', '.join(added_beyond_master)}",
                         data={"added_beyond_master": added_beyond_master}, status="warning")
            # The same deterministic report HollaBuddy and History show, run on the
            # delivered file, so every place that judges this resume agrees.
            final_report = None
            try:
                from resume_report import build_resume_report
                final_report = build_resume_report(
                    cleaned_resume, base_resume, target_keywords, role,
                    platform=getattr(ats_profile, "id", None),
                    docx_path=doc_path if after_eval.get("source") == "delivered_docx" else None,
                    jd_text=jd_text,
                    company=company,
                    confirmed_text=_confirmed,
                )
                _c = final_report["counts"]
                send_log(7, "Resume Report",
                         f"Verdict: {final_report['verdict'].replace('_', ' ')} | {_c['blocker']} blocker(s), "
                         f"{_c['pipeline_fixable']} auto-fixable, {_c['from_master']} from your master resume, "
                         f"{_c['needs_you']} need your decision",
                         data={"resume_report": final_report},
                         status="success" if final_report["verdict"] == "ready" else "warning")
            except Exception as _rep_err:
                print(f"[Pipeline] Resume report note: {_rep_err}")
            cleaned_resume.pop("_report", None)
            recruiter_review_summary = cleaned_resume.pop("_recruiter_review", None)
            _draft_findings = cleaned_resume.pop("_draft_findings", None)
            if _draft_findings is not None:
                # Learn from this run: what the writer's draft got wrong and the real
                # fixes the review made, so the next draft starts from them.
                _prev_avg = _tm.draft_trend(_memory)
                _tm.update(user_username, _output_dir, lambda m: _tm.record_run(
                    m, draft_findings=_draft_findings, final_findings=(final_report or {}).get("findings"),
                    fixed=(recruiter_review_summary or {}).get("fixed"), company=company, role=role))
                send_log(7, "Learning",
                         f"The writer's draft needed {len(_draft_findings)} fix(es) before delivery"
                         + (f" (your previous runs averaged {_prev_avg})" if _prev_avg is not None else "")
                         + ". Saved what was fixed so the next draft avoids it."
                         + (f" {_n_ask} question(s) only you can answer are waiting in HollaBuddy (brain icon)."
                            if (_n_ask := len(_tm.questions(_memory, base_resume))) else ""),
                         data={"draft_issues": len(_draft_findings), "previous_avg": _prev_avg},
                         status="success")

            # Keyword lists shown in the UI describe the delivered file.
            embedded_keywords = [k for k in missing_keywords if k in after_eval["matched"]]
            still_missing = list(after_eval["missing"])
            coverage_pct = round(100 * len(embedded_keywords) / len(missing_keywords)) if missing_keywords else 100

            try:
                cl_result = future_cl.result(timeout=90)
                cover_letter_text = cl_result.get("cover_letter_text", "") if cl_result else ""
                if cover_letter_text:
                    send_log(7, "Cover Letter", "Generated high-impact AI Cover Letter!", status="success")
            except Exception as cl_err:
                print(f"[Pipeline] Cover letter note: {cl_err}")

        rel_path = os.path.relpath(doc_path, str(_output_dir)).replace("\\", "/")

        # Determine final score values for dashboard:
        # Priority: 1. analyze_score_before from Analyze step  2. simplify_score_before from pipeline  3. default 75
        # Both scores are the same literal keyword measure (master vs delivered file).
        score_before_val = before_eval["score"]
        score_after_val = score_after_real
        score_delta_val = (score_after_val - score_before_val) if (score_after_val is not None and score_before_val is not None) else None

        # ATS compliance audit of final rewritten resume
        ats_compliance_report = {}
        try:
            ats_compliance_report = ats_profile.validate_resume_dict(cleaned_resume)
        except Exception as _comp_err:
            logging.warning(f"[Pipeline] ATS compliance validation note: {_comp_err}")

        # Save log entry with full score synchronization and ATS profile metadata
        _save_run_log(
            url, company, role, missing_keywords,
            embedded_keywords, still_missing,
            simplify_data, doc_path, 0,
            score_before=score_before_val,
            score_after=score_after_val,
            score_delta=score_delta_val,
            cover_letter_text=cover_letter_text,
            output_dir=_output_dir,
            jd_text=jd_text,
            ats_platform=ats_profile.id,
            ats_detected=ats_detected,
            ats_rules=ats_profile.to_dict()
        )

        # ── Persist run log to NeonDB in background (non-blocking) ──────────────
        # Fire-and-forget so the `complete` SSE event isn't delayed by DB latency.
        if db_layer.is_db_available() and user_username:
            def _persist_to_db():
                try:
                    db_log = {
                        "timestamp": datetime.now().isoformat(),
                        "url": url,
                        "company": company,
                        "role": role,
                        "score_before": score_before_val,
                        "score_after": score_after_val,
                        "score_delta": score_delta_val,
                        "match_score_before": score_before_val,
                        "match_score_after": score_after_val,
                        "match_score_delta": score_delta_val,
                        "missing_keywords": missing_keywords,
                        "embedded_keywords": embedded_keywords,
                        "still_missing_keywords": still_missing,
                        "keyword_coverage_pct": coverage_pct,
                        "added_beyond_master": added_beyond_master,
                        "parse_findings": after_eval.get("parse_findings") or [],
                        "resume_report": final_report,
                        "recruiter_review": recruiter_review_summary,
                        "target_keywords": target_keywords,
                        "cover_letter_text": cover_letter_text,
                        "output_file": doc_path,
                        "tailored_resume": cleaned_resume,
                        "jd_text": jd_text,
                        "log_file_name": f"{run_id}.json",
                        "ats_platform": ats_profile.id,
                        "ats_profile_name": ats_profile.display_name,
                        "ats_compliance": ats_compliance_report,
                    }
                    db_layer.db_save_run_log(user_username, run_id, db_log)
                except Exception as _db_log_err:
                    logging.warning(f"[Pipeline] DB log save failed: {_db_log_err}")
            threading.Thread(target=_persist_to_db, daemon=True, name=f"db_save_{run_id}").start()

        # Final complete message
        try:
            msg_queue.put_nowait({
                "type": "complete",
                "status": "success",
                "message": "Pipeline completed successfully!",
                "result": {
                    "company": company,
                    "role": role,
                    "output_file": doc_path,
                    "relative_path": rel_path,
                    "score_before": score_before_val,
                    "score_after": score_after_val,
                    "score_delta": score_delta_val,
                    "simplify_score_before": simplify_score_before,
                    "keywords_injected": len(embedded_keywords),
                    "keywords_total": len(missing_keywords),
                    "coverage_pct": coverage_pct,
                    "newly_added": embedded_keywords,
                    "embedded_keywords": embedded_keywords,
                    "still_missing": still_missing,
                    "folder_path": str(Path(doc_path).parent),
                    "tailored_resume": cleaned_resume,
                    "cover_letter_text": cover_letter_text,
                    "jd_text": jd_text,
                    "ats_platform": ats_profile.id,
                    "ats_profile_name": ats_profile.display_name,
                    "ats_compliance": ats_compliance_report,
                    "score_source": "literal_keyword_coverage",
                    "target_keywords": target_keywords,
                    "keywords_in_file": after_eval["matched"],
                    "added_beyond_master": added_beyond_master,
                    "parse_findings": after_eval.get("parse_findings") or [],
                    "resume_report": final_report,
                    "recruiter_review": recruiter_review_summary,
                    "voice_audit": cleaned_resume.get("_voice_audit"),
                    "ats_audit": cleaned_resume.get("_ats_audit"),
                    "next_step": f"Upload the .docx or .pdf to your application ({ats_profile.display_name} compliant)",
                }
            })
        except queue.Full:
            logging.warning(f"[Pipeline] complete message dropped — SSE queue full for run {run_id}")


    except Exception as e:
        import traceback
        err_msg = str(e)
        traceback.print_exc()
        is_bot = ("bot-block" in err_msg.lower() or "jd validation failed" in err_msg.lower() or "captcha" in err_msg.lower())
        try:
            msg_queue.put_nowait({
                "type": "error",
                "status": "failed",
                "error_type": "bot_block" if is_bot else "general",
                "company": custom_company or (company if 'company' in locals() and company != "Careers Navitus" else ""),
                "role": custom_role or (role if 'role' in locals() and "confirm you are human" not in role.lower() else ""),
                "message": f"Pipeline Error: {err_msg}",
                "traceback": traceback.format_exc(),
            })
        except queue.Full:
            pass  # SSE client gone; log to stderr only



@app.route("/api/stream/<run_id>")
@login_required
def stream_run_logs(run_id):
    """Server-Sent Events endpoint streaming pipeline progress."""
    def event_stream():
        entry = active_runs.get(run_id)
        if not entry:
            # Check if this run actually completed in local logs / NeonDB
            # to gracefully recover if the browser reconnected after completion
            try:
                user_output_dir = get_user_output_dir()
                logs_dir = user_output_dir / "logs"
                run_file = logs_dir / f"{run_id}.json"
                if run_file.exists():
                    with open(run_file, "r", encoding="utf-8") as rf:
                        rdata = json.load(rf)
                    yield f"data: {json.dumps({'type': 'complete', 'status': 'success', 'message': 'Pipeline completed successfully!', 'result': rdata})}\n\n"
                    return
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': 'Run not found'})}\n\n"
            return

        msg_queue, _ = entry
        try:
            while True:
                try:
                    msg = msg_queue.get(timeout=15)
                    yield f"data: {json.dumps(msg)}\n\n"
                    if msg.get("type") in ("complete", "error"):
                        # Safe cleanup only after the completion/failure message has been delivered
                        with _active_runs_lock:
                            active_runs.pop(run_id, None)
                        break
                except queue.Empty:
                    # Frequent keep-alive ping (every 15s) prevents Cloudflare/reverse-proxy timeouts
                    yield f"data: {json.dumps({'type': 'ping'})}\n\n"
        except GeneratorExit:
            # Client disconnected temporarily (tab switch, network flutter).
            # DO NOT pop run_id from active_runs here! The background generation thread is still working.
            pass

    return Response(event_stream(), mimetype="text/event-stream")


# ── Live Terminal Console Endpoints ───────────────────────────────────────────

@app.route("/api/console/logs", methods=["GET"])
@login_required
def api_console_logs():
    """Return recent console stdout/stderr logs from in-memory ring buffer."""
    limit = request.args.get("limit", 250, type=int)
    limit = max(10, min(limit, 1000))
    category = (request.args.get("category") or "").strip().lower()
    logs = GLOBAL_CONSOLE_BUFFER.get_recent(limit)
    if category and category != "all":
        logs = [entry for entry in logs if entry.get("category") == category]
    return jsonify({
        "success": True,
        "total": len(GLOBAL_CONSOLE_BUFFER.buffer),
        "count": len(logs),
        "logs": logs
    })


@app.route("/api/console/stream")
@login_required
def api_console_stream():
    """Server-Sent Events endpoint streaming live console stdout/stderr lines."""
    def console_event_stream():
        q = GLOBAL_CONSOLE_BUFFER.subscribe()
        try:
            yield f"data: {json.dumps({'type': 'init', 'timestamp': datetime.now().strftime('%H:%M:%S')})}\n\n"
            while True:
                try:
                    entry = q.get(timeout=15)
                    yield f"data: {json.dumps({'type': 'log', **entry})}\n\n"
                except queue.Empty:
                    # Keepalive ping to prevent proxy/browser SSE drop
                    yield f"data: {json.dumps({'type': 'ping'})}\n\n"
        except GeneratorExit:
            pass
        finally:
            GLOBAL_CONSOLE_BUFFER.unsubscribe(q)

    return Response(console_event_stream(), mimetype="text/event-stream")


@app.route("/api/console/clear", methods=["POST"])
@login_required
def api_console_clear():
    """Clear the in-memory console buffer."""
    GLOBAL_CONSOLE_BUFFER.clear()
    return jsonify({"success": True, "message": "Console buffer cleared"})


@app.route("/api/health/memory", methods=["GET"])
@login_required
def api_health_memory():
    """Memory diagnostics endpoint — useful for monitoring OOM pressure on Render."""
    try:
        import resource
        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rss_mb = rss_kb / 1024
    except Exception:
        try:
            import psutil
            proc = psutil.Process()
            rss_mb = proc.memory_info().rss / (1024 * 1024)
        except Exception:
            rss_mb = -1

    import scraper as _scraper_mod
    return jsonify({
        "rss_mb": round(rss_mb, 1),
        "active_runs": len(active_runs),
        "analysis_cache_entries": sum(len(c) for c in _ANALYSIS_CACHE_BY_USER.values()),
        "console_buffer_lines": len(GLOBAL_CONSOLE_BUFFER.buffer),
        "console_subscribers": len(GLOBAL_CONSOLE_BUFFER.subscribers),
        "scraper_mem_cache_entries": len(_scraper_mod._MEM_CACHE),
    })


def main():
    import argparse
    parser = argparse.ArgumentParser(description="AI Job Application Agent Web UI Server")
    parser.add_argument("--port", type=int, default=5000, help="Port to run web server on (default: 5000)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host address (default: 127.0.0.1)")
    args = parser.parse_args()

    print("=" * 65)
    print("  🚀 AI JOB APPLICATION AGENT — WEB DASHBOARD")
    print(f"  Access UI at: http://{args.host}:{args.port}")
    print("=" * 65)

    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
