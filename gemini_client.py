"""
gemini_client.py — Intelligent Multi-Key Gemini API Pool & Failover Manager

Supports multiple API keys via:
1. GEMINI_API_KEY (Primary)
2. GEMINI_API_KEY_2 (Backup / Secondary)
3. GEMINI_API_KEY_3 or GEMINI_BACKUP_KEY
4. Comma-separated list in GEMINI_API_KEY: "key1, key2, key3"

Automatically catches RESOURCE_EXHAUSTED / 429 / Quota limits, rotates to the next
healthy API key, and transparently retries requests so your application never stalls.
"""

import os
import sys
import time
import logging
import re
from typing import List, Callable, Any
from dotenv import load_dotenv
from google import genai
from google.genai import types

# Ensure Windows stdout never crashes on unicode characters
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# Suppress Google GenAI internal SDK AFC (Automatic Function Calling) advisory warnings
logging.getLogger("google_genai.models").setLevel(logging.ERROR)
logging.getLogger("google_genai").setLevel(logging.ERROR)

import threading

logger = logging.getLogger("gemini_client")

# Global pool state (fallback for single-user/local script runs)
_ACTIVE_KEY_INDEX = 0

# Production-level thread-local storage for isolated per-user/per-pipeline execution
_THREAD_LOCAL = threading.local()

# Global set of permanently revoked / invalid API keys (ONLY true API_KEY_INVALID errors)
_DEAD_KEYS = set()

import llm_providers as _llm


# ── Multi-provider plan ───────────────────────────────────────────────────────
# The app can use any provider (Gemini, OpenAI, DeepSeek, Grok, Claude, custom).
# Everything below still speaks in terms of "keys" so the existing failover code
# is unchanged; a "key" is now one entry in an attempt plan that can span
# providers. The active provider's keys come first, then (for auto fallback) the
# other configured providers' keys.
def _settings_source() -> dict:
    """Best-effort current settings: thread override, then the logged-in user."""
    s = getattr(_THREAD_LOCAL, "llm_settings", None)
    if s is not None:
        return s
    try:
        from flask_login import current_user
        if current_user and current_user.is_authenticated:
            return current_user.get_settings() or {}
    except Exception:
        pass
    return {}


def _load_entries() -> List[dict]:
    """Ordered provider key entries from the active source."""
    entries = getattr(_THREAD_LOCAL, "llm_entries", None)
    if entries is not None:
        return list(entries)
    thread_keys = getattr(_THREAD_LOCAL, "gemini_keys", None)
    if thread_keys:
        return [{"provider": "gemini", "key": k, "label": "", "base_url": "", "model": ""} for k in thread_keys]
    settings = _settings_source()
    entries = _llm.extract_llm_entries(settings)
    if entries:
        return entries
    # Server/.env fallback: Gemini only.
    load_dotenv(override=False)
    env_keys: List[str] = []
    for env_name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GEMINI_BACKUP_KEY", "GEMINI_KEY_2"):
        val = os.getenv(env_name, "").strip()
        for part in val.split(","):
            p = part.strip()
            if p and p not in env_keys:
                env_keys.append(p)
    return [{"provider": "gemini", "key": k, "label": "", "base_url": "", "model": ""} for k in env_keys]


def get_active_provider() -> str:
    """Which provider the user has toggled on (gemini by default)."""
    p = getattr(_THREAD_LOCAL, "llm_provider", None)
    if p:
        return _llm.known_provider(p)
    return _llm.active_provider(_settings_source(), _load_entries())


def get_attempt_plan() -> List[dict]:
    """Full ordered list of key entries to try: the active provider first, then
    the other configured providers (auto fallback). Dead keys removed; keys whose
    quota is cooling are moved to the end."""
    entries = [e for e in _load_entries() if (e.get("key") or "").strip() and e["key"] not in _DEAD_KEYS]
    active = get_active_provider()
    primary = [e for e in entries if e["provider"] == active]
    rest = [e for e in entries if e["provider"] != active]
    ordered = primary + rest
    if not ordered:
        return []
    now = time.time()
    with _KEY_LOCK:
        healthy = [e for e in ordered if now >= _KEY_COOLDOWNS.get(e["key"], 0)]
        cooling = [e for e in ordered if now < _KEY_COOLDOWNS.get(e["key"], 0)]
    return (healthy + cooling) if healthy else cooling


def set_thread_llm_from_settings(settings: dict):
    """Pin a user's full provider config to this thread (for background pipelines
    that run without a Flask request context)."""
    entries = _llm.extract_llm_entries(settings or {})
    _THREAD_LOCAL.llm_entries = entries
    _THREAD_LOCAL.llm_provider = _llm.active_provider(settings or {}, entries)
    _THREAD_LOCAL.llm_settings = settings or {}
    _THREAD_LOCAL.active_index = 0
    _THREAD_LOCAL.llm_owner = "app"  # a feature that wants its own keys re-tags after this
    for attr in ("timeout_seconds", "deadline"):
        if hasattr(_THREAD_LOCAL, attr):
            delattr(_THREAD_LOCAL, attr)
    if entries:
        logger.info(f"[LLM Pool] Pinned {len(entries)} key(s); active provider: {_THREAD_LOCAL.llm_provider}.")


# ── Per-feature key isolation ────────────────────────────────────────────────
# Every client hand-out stamps which feature ("owner") last used a key. A feature
# such as outreach can then pin the keys nobody else has touched recently, so it
# never competes with a running resume pipeline for the same key's rate limit.
_KEY_LAST_USED: dict = {}   # key -> (timestamp, owner)


def _stamp_key_use(key: str) -> None:
    if not key:
        return
    owner = getattr(_THREAD_LOCAL, "llm_owner", "app")
    with _KEY_LOCK:
        _KEY_LAST_USED[key] = (time.time(), owner)


def keys_in_use_elsewhere(owner: str, window_seconds: float = 120.0) -> set:
    """Keys another feature used within the window (i.e. probably still busy)."""
    now = time.time()
    with _KEY_LOCK:
        return {k for k, (ts, o) in _KEY_LAST_USED.items() if o != owner and now - ts < window_seconds}


def pin_thread_for_feature(settings: dict, owner: str, offset: int = 0, window_seconds: float = 120.0,
                           timeout_seconds: float = 0) -> dict:
    """Pin this thread to the user's keys, ordered for a background feature.

    Within the active provider: keys no other feature used recently come first
    (least recently used first), busy and cooling keys last. `offset` rotates the
    free keys so parallel workers of the same feature start on different keys.
    Other providers keep their place as fallback. Returns a small summary.
    """
    set_thread_llm_from_settings(settings or {})
    _THREAD_LOCAL.llm_owner = owner
    if timeout_seconds:
        _THREAD_LOCAL.timeout_seconds = timeout_seconds
    entries = list(getattr(_THREAD_LOCAL, "llm_entries", None) or [])
    if not entries:
        # No keys in settings: fall back to the server's .env keys, as other features do.
        if hasattr(_THREAD_LOCAL, "llm_entries"):
            delattr(_THREAD_LOCAL, "llm_entries")
        entries = _load_entries()
        if not entries:
            return {"free": 0, "busy": 0, "total": 0}
    active = getattr(_THREAD_LOCAL, "llm_provider", None) or get_active_provider()
    busy = keys_in_use_elsewhere(owner, window_seconds)
    now = time.time()
    with _KEY_LOCK:
        cooling = {k for k, t in _KEY_COOLDOWNS.items() if now < t}
        last = {k: v[0] for k, v in _KEY_LAST_USED.items()}
    primary = [e for e in entries if e.get("provider") == active and e.get("key") not in _DEAD_KEYS]
    rest = [e for e in entries if e.get("provider") != active]
    free = sorted((e for e in primary if e["key"] not in busy and e["key"] not in cooling),
                  key=lambda e: last.get(e["key"], 0))
    taken = [e for e in primary if e not in free]
    if free and offset:
        k = offset % len(free)
        free = free[k:] + free[:k]
    _THREAD_LOCAL.llm_entries = free + taken + rest
    _THREAD_LOCAL.active_index = 0
    return {"free": len(free), "busy": len(taken), "total": len(primary)}


def is_key_invalid_error(e: Exception) -> bool:
    """Return True ONLY if the error indicates a truly malformed/deleted/invalid API key."""
    err_str = str(e).upper()
    return "API_KEY_INVALID" in err_str or "API KEY NOT VALID" in err_str or "CONSUMER_INVALID" in err_str


def is_auth_invalid_error(e: Exception) -> bool:
    """Return True ONLY if error indicates a permanently revoked/invalid key or real 403 Forbidden."""
    if is_quota_error(e):
        return False
    err_str = str(e).upper()
    if is_key_invalid_error(e):
        return True
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if code == 403:
        return True
    # Ensure '403' is not part of a quota backoff number like 'retryDelay: 40330s'
    if re.search(r'\b403\b', err_str) and "RETRYDELAY" not in err_str and "RESOURCE_EXHAUSTED" not in err_str:
        return True
    if "PERMISSION_DENIED" in err_str and "RESOURCE_EXHAUSTED" not in err_str:
        return True
    return False


def extract_retry_delay(err: Exception) -> float:
    """Extract Google's requested backoff delay in seconds."""
    msg = str(err)
    m2 = re.search(r"retryDelay['\"]?:\s*['\"]?(\d+)s?", msg, re.IGNORECASE)
    if m2:
        try:
            return float(m2.group(1))
        except Exception:
            pass
    m_hms = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(?:([\d\.]+)s)?", msg, re.IGNORECASE)
    if m_hms and any(m_hms.groups()):
        h = float(m_hms.group(1) or 0)
        m = float(m_hms.group(2) or 0)
        s = float(m_hms.group(3) or 0)
        tot = h * 3600.0 + m * 60.0 + s
        if tot > 0:
            return tot
    return 10.0


def mark_key_dead(key: str, reason: str = "invalid"):
    """Mark an API key as permanently invalid so it is purged from all future rotations."""
    if key and isinstance(key, str):
        clean = key.strip()
        _DEAD_KEYS.add(clean)
        masked = (clean[:6] + "..." + clean[-4:]) if len(clean) > 10 else "key"
        logger.error(f"[Gemini Pool] Permanently disabling invalid key {masked} ({reason})")
        print(f"\n[Gemini Pool] [DEAD KEY PURGED] Key {masked} removed from pool: {reason}")


# ── Per-Key Health & Quota Cooldown Tracking ────────────────────────────────
_KEY_COOLDOWNS = {}
_KEY_LOCK = threading.Lock()


def record_key_failure(key: str, error: Exception):
    """Mark a specific API key as exhausted or cooling down (per-project quota)."""
    if not key or not isinstance(key, str):
        return
    clean = key.strip()
    now = time.time()
    with _KEY_LOCK:
        if is_auth_invalid_error(error):
            mark_key_dead(clean, reason="Invalid or Permission Denied")
        elif is_quota_error(error) or "429" in str(error) or "RESOURCE_EXHAUSTED" in str(error).upper():
            delay = extract_retry_delay(error)
            # Cap cooldown to at most 120s so other healthy models on this key can still be utilized
            cool_duration = min(max(delay, 30.0), 120.0)
            _KEY_COOLDOWNS[clean] = now + cool_duration
            masked = (clean[:6] + "..." + clean[-4:]) if len(clean) > 10 else "key"
            print(f"[Key Cooldown] ⚠️ Key {masked} cooling down for {cool_duration:.0f}s. Deprioritizing.")


def record_key_success(key: str):
    """Clear cooldown on successful operation with this key."""
    if not key or not isinstance(key, str):
        return
    clean = key.strip()
    with _KEY_LOCK:
        _KEY_COOLDOWNS.pop(clean, None)


# ── Dynamic Model Health & Cooldown Tracking ─────────────────────────────────
_MODEL_COOLDOWNS = {}
_MODEL_LOCK = threading.Lock()

DEPRECATED_MODELS = {
    "gemini-2.5-flash-lite",    # Shut down (404 NOT_FOUND: no longer available to new users)
    "gemini-1.5-flash", "gemini-1.5-pro", "gemini-1.0-pro", "gemini-2.0-flash", # Deprecated/shut down
    "gemini-3.8-flash",         # Severe capacity limits on free tier
    "gemini-flash-latest",      # Constant 504 timeouts
}

DEFAULT_MODELS_CASCADE = [
    "gemini-3.5-flash-lite",    # Primary: 1,500 RPD, lowest spike rate, sub-second latency
    "gemini-flash-lite-latest", # High-capacity flash-lite fallback (1,500 RPD)
    "gemini-3.5-flash",         # Full Flash: higher concurrency limits, handles 503 spikes gracefully
    "gemini-3.6-flash",         # Gemini 3.6 generation
    "gemini-3-flash-preview",   # Gemini 3 Preview
    "gemini-2.5-flash",         # Reliable fallback
]


def extract_clean_text(response) -> str:
    """Extract model output text cleanly, stripping reasoning/thought tokens."""
    if not response:
        return ""
    try:
        if hasattr(response, "text") and response.text:
            return response.text
    except Exception:
        pass
    if hasattr(response, "candidates") and response.candidates:
        c = response.candidates[0]
        if hasattr(c, "content") and hasattr(c.content, "parts") and c.content.parts:
            text_parts = [
                p.text for p in c.content.parts
                if hasattr(p, "text") and p.text and not getattr(p, "thought", False)
            ]
            if text_parts:
                return "".join(text_parts).strip()
    return ""


def get_standard_genai_config(
    model_name: str = "",
    max_output_tokens: int = 4096,
    temperature: float = 0.3,
    top_p: float = 0.88,
    is_json: bool = False,
) -> types.GenerateContentConfig:
    """Generate standardized config with model-appropriate parameters to prevent timeouts/503 errors."""
    cfg_kwargs = {
        "temperature": temperature,
        "top_p": top_p,
        "max_output_tokens": max_output_tokens,
    }
    # Disable thinking overhead on full Flash models (2.5, 3.5, 3.6, 3-flash-preview)
    # by setting thinking_budget=0. This avoids reasoning timeouts (504) and high-demand
    # compute spikes (503) while returning structured/text output immediately.
    # Flash-lite models do not accept thinking_budget=0 (400 INVALID_ARGUMENT), so omit it for them.
    if model_name and "flash-lite" not in model_name and "gemma" not in model_name:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass
    return types.GenerateContentConfig(**cfg_kwargs)


def record_model_failure(model_name: str, error: Exception):
    """Mark a model as temporarily spiked/cooling down (e.g. 4 seconds on 503)."""
    if not model_name:
        return
    err_str = str(error).upper()
    now = time.time()
    with _MODEL_LOCK:
        if "404" in err_str or "NOT_FOUND" in err_str:
            # Model not supported on this account - cool down for 24 hours
            _MODEL_COOLDOWNS[model_name] = now + 86400.0
            print(f"[Model Cooldown] ⚠️ '{model_name}' not available on this API key (404 Not Found). Skipping.")
        elif "503" in err_str or "UNAVAILABLE" in err_str or "HIGH DEMAND" in err_str or "OVERLOADED" in err_str:
            _MODEL_COOLDOWNS[model_name] = now + 6.0  # 6s momentary cooldown
            print(f"[Model Cooldown] ⚠️ '{model_name}' spiked (503 High Demand). Deprioritizing for 6s.")
        elif "504" in err_str or "DEADLINE_EXCEEDED" in err_str or "TIMEOUT" in err_str:
            _MODEL_COOLDOWNS[model_name] = now + 10.0  # 10s cooldown on deadline exceeded
            print(f"[Model Cooldown] ⚠️ '{model_name}' timed out (504 Deadline Exceeded). Deprioritizing for 10s.")
        elif "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            # Quota is per-key/per-project (tracked in _KEY_COOLDOWNS), not a global model defect.
            # We only apply a brief 2-second cooldown to let current key rotate smoothly.
            _MODEL_COOLDOWNS[model_name] = now + 2.0


def record_model_success(model_name: str):
    """Clear cooldown on model success so it returns to healthy priority."""
    if not model_name:
        return
    with _MODEL_LOCK:
        _MODEL_COOLDOWNS.pop(model_name, None)


def get_candidate_models(base_models: List[str] = None) -> List[str]:
    """
    Return candidate models with currently spiked/cooling models pushed to the end.
    Healthy models always run first so subsequent calls don't waste time on overloaded models.
    Supports user preferred model override via GEMINI_MODEL env or settings.
    """
    if not base_models:
        # Non-Gemini providers bring their own model list (entry model first).
        try:
            entry = get_active_entry()
        except Exception:
            entry = {"provider": "gemini"}
        if entry.get("provider") != "gemini":
            models = _llm.provider_models(entry["provider"], entry.get("model", ""))
            return models or [entry.get("model") or ""]
        pref = os.getenv("GEMINI_MODEL", "").strip()
        models = [m for m in DEFAULT_MODELS_CASCADE if m not in DEPRECATED_MODELS]
        if pref and pref not in DEPRECATED_MODELS:
            if pref in models:
                models.remove(pref)
            models.insert(0, pref)
        base_models = models
    now = time.time()
    with _MODEL_LOCK:
        healthy = []
        cooling = []
        for m in base_models:
            cd = _MODEL_COOLDOWNS.get(m, 0)
            if now < cd:
                cooling.append(m)
            else:
                healthy.append(m)
        if not healthy:
            return list(base_models)
        return healthy + cooling


def set_thread_gemini_keys(keys: List[str]):
    """Assign specific Gemini keys to the current thread/pipeline execution."""
    clean = [k.strip() for k in keys if k and isinstance(k, str) and k.strip() and k.strip() not in _DEAD_KEYS]
    _THREAD_LOCAL.gemini_keys = clean
    _THREAD_LOCAL.active_index = 0
    if clean:
        logger.info(f"[Gemini Pool] Set {len(clean)} thread-isolated keys for active user execution.")


def clear_thread_gemini_keys():
    """Clear thread-local keys/provider upon request/pipeline completion."""
    for attr in ("gemini_keys", "llm_entries", "llm_provider", "llm_settings", "active_index", "llm_owner",
                 "timeout_seconds", "current_key", "deadline"):
        if hasattr(_THREAD_LOCAL, attr):
            delattr(_THREAD_LOCAL, attr)


def get_all_gemini_keys() -> List[str]:
    """Keys to try, in order, across every configured provider (active first).

    Kept under this name because the whole failover path is written in terms of
    it; a "key" is now one entry in the multi-provider attempt plan.
    """
    return [e["key"] for e in get_attempt_plan()]


def _plan_index() -> int:
    plan_len = len(get_attempt_plan()) or 1
    if hasattr(_THREAD_LOCAL, "active_index"):
        _THREAD_LOCAL.active_index %= plan_len
        return _THREAD_LOCAL.active_index
    global _ACTIVE_KEY_INDEX
    _ACTIVE_KEY_INDEX %= plan_len
    return _ACTIVE_KEY_INDEX


def get_active_entry() -> dict:
    """The provider key entry currently selected for this user/thread."""
    plan = get_attempt_plan()
    if not plan:
        raise RuntimeError(
            "No AI provider key found. Add a Gemini, OpenAI, DeepSeek, Grok or Claude "
            "key in the Setup tab and toggle the one you want to use."
        )
    entry = plan[_plan_index()]
    _set_current_key(entry["key"])
    return entry


def _set_current_key(key: str) -> None:
    if hasattr(_THREAD_LOCAL, "active_index"):
        _THREAD_LOCAL.current_key = key
    else:
        global _CURRENT_KEY
        _CURRENT_KEY = key


def _get_current_key() -> str:
    if hasattr(_THREAD_LOCAL, "active_index"):
        return getattr(_THREAD_LOCAL, "current_key", "")
    return _CURRENT_KEY


_CURRENT_KEY = ""


def get_active_key() -> str:
    """Return the currently selected API key (of the active provider entry)."""
    return get_active_entry()["key"]


def rotate_key(reason: str = "quota") -> str:
    """Rotate to the next available API key in the pool for this user/thread."""
    keys = get_all_gemini_keys()
    if not keys:
        raise RuntimeError("No Gemini API keys available to rotate.")

    # The plan re-orders itself when a key fails (cooling keys move to the end),
    # so "index + 1" would skip the next healthy key — with two keys it retried the
    # failed key and never reached the backup. Move from the key that was actually
    # in use to the next one after it, preferring keys that are not cooling.
    prev = _get_current_key()
    old_idx = keys.index(prev) if prev in keys else _plan_index()
    now = time.time()
    with _KEY_LOCK:
        cooling = {k for k in keys if now < _KEY_COOLDOWNS.get(k, 0)}
    order = [(old_idx + i) % len(keys) for i in range(1, len(keys) + 1)]
    new_idx = next((i for i in order if keys[i] not in cooling and keys[i] != prev), order[0])

    if hasattr(_THREAD_LOCAL, "active_index"):
        _THREAD_LOCAL.active_index = new_idx
    else:
        global _ACTIVE_KEY_INDEX
        _ACTIVE_KEY_INDEX = new_idx
    _set_current_key(keys[new_idx])

    new_key = keys[new_idx]
    masked_old = (keys[old_idx][:6] + "..." + keys[old_idx][-4:]) if len(keys[old_idx]) > 10 else f"Key #{old_idx+1}"
    masked_new = (new_key[:6] + "..." + new_key[-4:]) if len(new_key) > 10 else f"Key #{new_idx+1}"

    print(f"\n[Gemini Pool] [ROTATING] {reason.upper()}: Rotating from Key #{old_idx+1} ({masked_old}) to Key #{new_idx+1} ({masked_new})...")
    return new_key


class DeadlineExceeded(RuntimeError):
    """The request's time budget for LLM calls ran out."""


def set_thread_deadline(seconds: float):
    """Give every LLM call on this thread a shared time budget (seconds from now).

    Web requests must answer before the server's worker timeout; past the budget
    no new attempt starts and the caller falls back instead of being killed.
    """
    _THREAD_LOCAL.deadline = time.time() + max(0.0, seconds)


def thread_time_left():
    """Seconds left in this thread's budget, or None when there is no budget."""
    dl = getattr(_THREAD_LOCAL, "deadline", None)
    return None if dl is None else dl - time.time()


def check_thread_deadline(min_seconds: float = 3.0):
    """Raise DeadlineExceeded when too little budget is left to start a call."""
    left = thread_time_left()
    if left is not None and left < min_seconds:
        raise DeadlineExceeded(f"LLM time budget for this request ran out ({max(0.0, left):.1f}s left)")


def get_gemini_client(force_rotate: bool = False, timeout_seconds: float = 30.0):
    """Return a client for the active provider entry.

    For Gemini this is a real google-genai Client. For every other provider it is
    a `CompatClient` that exposes the same `.models.generate_content(...)` surface
    the call sites use, so nothing downstream needs to know which provider it is.
    """
    if force_rotate:
        rotate_key(reason="manual request")
    entry = get_active_entry()
    _stamp_key_use(entry.get("key", ""))
    if entry["provider"] != "gemini":
        return _llm.CompatClient(entry["provider"], entry["key"],
                                 entry.get("base_url", ""), entry.get("model", ""))
    key = entry["key"]
    timeout_seconds = getattr(_THREAD_LOCAL, "timeout_seconds", None) or timeout_seconds
    timeout_ms = max(20000, int(timeout_seconds * 1000))
    left = thread_time_left()
    if left is not None:
        # A call never outlives the request's budget.
        timeout_ms = max(3000, min(timeout_ms, int(left * 1000)))
    try:
        http_opts = types.HttpOptions(
            api_version="v1beta",
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(
                attempts=1,
                http_status_codes=[408, 429, 500, 502, 503, 504],
            ),
        )
        return genai.Client(api_key=key, http_options=http_opts)
    except Exception:
        return genai.Client(api_key=key, http_options=types.HttpOptions(api_version="v1beta"))


def is_quota_error(exc: Exception) -> bool:
    """Check if an exception is due to 429 rate limits or quota exhaustion."""
    err_msg = str(exc).upper()
    # Explicitly exclude permission denied or invalid key errors
    if "API_KEY_INVALID" in err_msg or "INVALID_ARGUMENT" in err_msg:
        return False
    if "PERMISSION_DENIED" in err_msg or "403" in err_msg:
        return False
    quota_signals = (
        "RESOURCE_EXHAUSTED",
        "429",
        "QUOTA",
        "RATE_LIMIT",
        "EXHAUSTED",
        "TOO MANY REQUESTS",
    )
    return any(sig in err_msg for sig in quota_signals)


def execute_with_failover(fn: Callable[[genai.Client], Any], max_rotations: int = None) -> Any:
    """
    Execute a Gemini operation with automatic multi-key failover.
    If a quota/rate-limit error occurs, rotates to the backup key and retries immediately.
    """
    keys = get_all_gemini_keys()
    if not keys:
        raise RuntimeError("GEMINI_API_KEY is not configured in .env.")

    if max_rotations is None:
        # Rotate through all available keys so every user key in pool gets tried!
        max_rotations = len(keys)

    last_exception = None
    for attempt in range(max_rotations):
        left = thread_time_left()
        if left is not None and left < 3 and last_exception is not None:
            raise last_exception
        check_thread_deadline()
        current_k = get_active_key()
        try:
            client = get_gemini_client()
            res = fn(client)
            record_key_success(current_k)
            return res
        except Exception as e:
            last_exception = e
            err_str = str(e).upper()
            record_key_failure(current_k, e)

            # If the current active key is revoked or permission denied, purge it permanently and rotate
            if is_auth_invalid_error(e):
                mark_key_dead(current_k, reason="Revoked or Permission Denied")
                remaining = get_all_gemini_keys()
                if remaining and attempt < max_rotations - 1:
                    rotate_key(reason="Invalid key purged")
                    continue
                raise e

            # Handle quota exhausted, 503 high demand spike, 504 deadline, or model unavailable
            if is_quota_error(e) or "503" in str(e) or "UNAVAILABLE" in err_str or "504" in str(e) or "DEADLINE" in err_str or "404" in err_str or "NOT_FOUND" in err_str:
                active_keys = get_all_gemini_keys()
                if len(active_keys) > 1 and attempt < max_rotations - 1:
                    rotate_key(reason=f"Failover ({type(e).__name__} / Rate-Limit/503/504/404)")
                    time.sleep(0.8)
                    continue
                else:
                    # Single key with daily quota limit or final key in pool — do not loop/sleep repeatedly
                    raise e
            else:
                raise e

    raise last_exception or RuntimeError("Gemini operations failed after all key failovers.")
