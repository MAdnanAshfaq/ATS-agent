"""Multi-provider LLM layer.

Lets the app use any of several AI providers (Gemini, OpenAI, DeepSeek, Grok/xAI,
Claude/Anthropic, or any OpenAI-compatible endpoint) with the same code path the
rest of the app already uses for Gemini.

Non-Gemini providers are reached over plain HTTPS with httpx (already a
dependency), so no new SDKs are needed. `CompatClient` mimics the small slice of
the google-genai client surface the codebase relies on —
`client.models.generate_content(model=..., contents=..., config=...)` returning an
object with a `.text` attribute — so `gemini_client` can hand one back and every
existing call site keeps working unchanged.

Gemini itself is NOT handled here; `gemini_client` keeps using the native SDK for
it. This module only covers the other providers and the static registry both share.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

import httpx

# ── Provider registry ─────────────────────────────────────────────────────────
# kind: how we talk to it — "gemini" (native SDK, handled in gemini_client),
# "openai" (OpenAI-compatible /chat/completions), or "anthropic" (/v1/messages).
PROVIDERS: dict[str, dict] = {
    "gemini": {
        "label": "Google Gemini",
        "kind": "gemini",
        "models": [],  # gemini_client owns the Gemini cascade
        "key_hint": "AIza…",
        "console": "https://aistudio.google.com/apikey",
    },
    "openai": {
        "label": "OpenAI",
        "kind": "openai",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o-mini", "gpt-4o"],
        "key_hint": "sk-…",
        "console": "https://platform.openai.com/api-keys",
    },
    "deepseek": {
        "label": "DeepSeek",
        "kind": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "key_hint": "sk-…",
        "console": "https://platform.deepseek.com/api_keys",
    },
    "grok": {
        "label": "Grok (xAI)",
        "kind": "openai",
        "base_url": "https://api.x.ai/v1",
        "models": ["grok-2-latest", "grok-beta"],
        "key_hint": "xai-…",
        "console": "https://console.x.ai",
    },
    "anthropic": {
        "label": "Claude (Anthropic)",
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "models": ["claude-3-5-haiku-latest", "claude-3-5-sonnet-latest"],
        "key_hint": "sk-ant-…",
        "console": "https://console.anthropic.com/settings/keys",
    },
    "custom": {
        "label": "Custom (OpenAI-compatible)",
        "kind": "openai",
        "base_url": "",  # user supplies base_url + model
        "models": [],
        "key_hint": "your key",
        "console": "",
    },
}

DEFAULT_PROVIDER = "gemini"
_ANTHROPIC_VERSION = "2023-06-01"
_HTTP_TIMEOUT = 60.0


def known_provider(provider: str) -> str:
    provider = (provider or "").strip().lower()
    return provider if provider in PROVIDERS else DEFAULT_PROVIDER


def provider_kind(provider: str) -> str:
    return PROVIDERS.get(known_provider(provider), {}).get("kind", "gemini")


def provider_base_url(provider: str, override: str = "") -> str:
    return (override or "").strip() or PROVIDERS.get(known_provider(provider), {}).get("base_url", "")


def provider_models(provider: str, preferred: str = "") -> list[str]:
    """Candidate models for a provider, the entry's own `model` first when set."""
    base = list(PROVIDERS.get(known_provider(provider), {}).get("models", []) or [])
    preferred = (preferred or "").strip()
    if preferred:
        base = [preferred] + [m for m in base if m != preferred]
    return base or ([preferred] if preferred else [])


# ── Error normalisation ───────────────────────────────────────────────────────
# Messages are shaped so gemini_client's existing detectors
# (is_quota_error / is_auth_invalid_error / 503 checks) classify them correctly.
class ProviderError(Exception):
    pass


def _raise_for_status(provider: str, resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    body = ""
    try:
        body = resp.text[:300]
    except Exception:
        pass
    sc = resp.status_code
    if sc in (401, 403):
        raise ProviderError(f"{provider} API_KEY_INVALID / PERMISSION_DENIED ({sc}): {body}")
    if sc == 429:
        raise ProviderError(f"{provider} RESOURCE_EXHAUSTED 429 (rate limit / quota): {body}")
    if sc in (404,):
        raise ProviderError(f"{provider} NOT_FOUND 404: {body}")
    if sc >= 500:
        raise ProviderError(f"{provider} 503 UNAVAILABLE ({sc}): {body}")
    raise ProviderError(f"{provider} error {sc}: {body}")


# ── genai contents/config → portable messages ─────────────────────────────────
def _role(role: str) -> str:
    r = (role or "user").lower()
    return "assistant" if r in ("model", "assistant") else ("system" if r == "system" else "user")


def _text_of(part: Any) -> str:
    if isinstance(part, str):
        return part
    return getattr(part, "text", "") or ""


def _to_messages(contents: Any) -> list[dict]:
    """Convert the `contents` argument (str, list of genai Content, or dicts) to
    a flat [{role, content}] list."""
    msgs: list[dict] = []
    items = contents if isinstance(contents, list) else [contents]
    for c in items:
        if isinstance(c, str):
            msgs.append({"role": "user", "content": c})
        elif isinstance(c, dict):
            text = c.get("content")
            if text is None:
                text = "".join(_text_of(p) for p in (c.get("parts") or []))
            msgs.append({"role": _role(c.get("role", "user")), "content": text})
        else:  # genai types.Content
            parts = getattr(c, "parts", None) or []
            text = "".join(_text_of(p) for p in parts)
            msgs.append({"role": _role(getattr(c, "role", "user")), "content": text})
    return [m for m in msgs if (m.get("content") or "").strip()]


def _read_config(config: Any) -> dict:
    return {
        "temperature": getattr(config, "temperature", None),
        "max_tokens": getattr(config, "max_output_tokens", None) or 4096,
        "system": getattr(config, "system_instruction", None),
        "json": getattr(config, "response_mime_type", None) == "application/json",
    }


# ── Response shim (only `.text` is read by extract_clean_text) ─────────────────
class _Resp:
    def __init__(self, text: str):
        self.text = text or ""
        self.candidates = [type("C", (), {"content": type("Ct", (), {"parts": []})()})()]


# ── The client surface the codebase expects ───────────────────────────────────
class _CompatModels:
    def __init__(self, provider: str, key: str, base_url: str = "", default_model: str = ""):
        self.provider = known_provider(provider)
        self.kind = provider_kind(self.provider)
        self.key = key
        self.base_url = provider_base_url(self.provider, base_url).rstrip("/")
        self.default_model = default_model

    def _pick_model(self, model: str) -> str:
        """Use the requested model only if it belongs to this provider; otherwise
        fall back to the entry/provider default. This makes cross-provider
        failover safe when a call site passes a model name from another provider."""
        valid = provider_models(self.provider, self.default_model)
        if model and (model in valid or self.provider == "custom"):
            return model
        return (valid[0] if valid else model) or self.default_model

    def generate_content(self, model: str = "", contents: Any = None, config: Any = None, **_):
        cfg = _read_config(config)
        messages = _to_messages(contents)
        use_model = self._pick_model(model)
        if not use_model:
            raise ProviderError(f"{self.provider}: no model configured (set one in Settings).")
        if self.kind == "anthropic":
            return self._anthropic(use_model, messages, cfg)
        return self._openai(use_model, messages, cfg)

    def _openai(self, model: str, messages: list[dict], cfg: dict) -> _Resp:
        if not self.base_url:
            raise ProviderError(f"{self.provider}: no base URL configured.")
        if cfg["system"]:
            messages = [{"role": "system", "content": str(cfg["system"])}] + messages
        body: dict = {"model": model, "messages": messages, "max_tokens": cfg["max_tokens"]}
        if cfg["temperature"] is not None:
            body["temperature"] = cfg["temperature"]
        if cfg["json"]:
            body["response_format"] = {"type": "json_object"}
        try:
            resp = httpx.post(f"{self.base_url}/chat/completions",
                              headers={"Authorization": f"Bearer {self.key}",
                                       "Content-Type": "application/json"},
                              json=body, timeout=_HTTP_TIMEOUT)
        except httpx.HTTPError as e:
            raise ProviderError(f"{self.provider} 503 UNAVAILABLE (network): {e}")
        if resp.status_code == 400 and cfg["json"]:
            # Some OpenAI-compatible models reject response_format; retry without it.
            body.pop("response_format", None)
            resp = httpx.post(f"{self.base_url}/chat/completions",
                              headers={"Authorization": f"Bearer {self.key}",
                                       "Content-Type": "application/json"},
                              json=body, timeout=_HTTP_TIMEOUT)
        _raise_for_status(self.provider, resp)
        data = resp.json()
        try:
            return _Resp(data["choices"][0]["message"]["content"])
        except Exception:
            raise ProviderError(f"{self.provider}: unexpected response shape: {json.dumps(data)[:200]}")

    def _anthropic(self, model: str, messages: list[dict], cfg: dict) -> _Resp:
        headers = {"x-api-key": self.key, "anthropic-version": _ANTHROPIC_VERSION,
                   "Content-Type": "application/json"}
        body: dict = {"model": model, "max_tokens": cfg["max_tokens"],
                      "messages": [{"role": m["role"], "content": m["content"]}
                                   for m in messages if m["role"] in ("user", "assistant")]}
        if cfg["temperature"] is not None:
            body["temperature"] = cfg["temperature"]
        sys_txt = str(cfg["system"]) if cfg["system"] else ""
        if cfg["json"]:
            sys_txt = (sys_txt + "\n\nReturn ONLY a single valid JSON object. No prose, no code fences.").strip()
        if sys_txt:
            body["system"] = sys_txt
        if not body["messages"]:
            body["messages"] = [{"role": "user", "content": "Continue."}]
        base = provider_base_url(self.provider, self.base_url).rstrip("/")
        try:
            resp = httpx.post(f"{base}/messages", headers=headers, json=body, timeout=_HTTP_TIMEOUT)
        except httpx.HTTPError as e:
            raise ProviderError(f"{self.provider} 503 UNAVAILABLE (network): {e}")
        _raise_for_status(self.provider, resp)
        data = resp.json()
        try:
            return _Resp("".join(blk.get("text", "") for blk in data.get("content", [])
                                 if blk.get("type") == "text"))
        except Exception:
            raise ProviderError(f"{self.provider}: unexpected response shape: {json.dumps(data)[:200]}")


class CompatClient:
    """Stand-in for a google-genai Client for non-Gemini providers."""

    def __init__(self, provider: str, key: str, base_url: str = "", default_model: str = ""):
        self.models = _CompatModels(provider, key, base_url, default_model)


def extract_llm_entries(settings: dict) -> list[dict]:
    """Normalise a user's stored settings into an ordered list of provider keys:
    [{provider, key, label, base_url, model}]. New multi-provider `LLM_KEYS` are
    used when present; otherwise the legacy Gemini fields are read as gemini keys,
    so existing accounts keep working with no migration."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def push(provider, key, label="", base_url="", model=""):
        provider = known_provider(provider)
        key = (key or "").strip()
        if not key or (provider, key) in seen:
            return
        seen.add((provider, key))
        out.append({"provider": provider, "key": key, "label": (label or "").strip(),
                    "base_url": (base_url or "").strip(), "model": (model or "").strip()})

    raw = (settings or {}).get("LLM_KEYS")
    if isinstance(raw, list) and raw:
        for item in raw:
            if isinstance(item, dict):
                push(item.get("provider"), item.get("key"), item.get("label"),
                     item.get("base_url"), item.get("model"))
        if out:
            return out

    # Legacy: Gemini-only accounts.
    g = (settings or {}).get("GEMINI_API_KEYS")
    if isinstance(g, list):
        for item in g:
            if isinstance(item, dict):
                push("gemini", item.get("key"), item.get("label"))
            elif isinstance(item, str):
                push("gemini", item)
    for fld in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        val = (settings or {}).get(fld) or ""
        for part in str(val).split(","):
            push("gemini", part)
    return out


def active_provider(settings: dict, entries: Optional[list[dict]] = None) -> str:
    """The provider the user has toggled on. Defaults to the first configured
    provider (usually gemini) when nothing is set."""
    chosen = known_provider((settings or {}).get("ACTIVE_LLM_PROVIDER") or "")
    if (settings or {}).get("ACTIVE_LLM_PROVIDER"):
        return chosen
    entries = entries if entries is not None else extract_llm_entries(settings)
    return entries[0]["provider"] if entries else DEFAULT_PROVIDER


def ping(provider: str, key: str, base_url: str = "", model: str = "") -> tuple[str, str]:
    """Health-check one key. Returns (status, detail) with statuses matching the
    Gemini pinger: ok | quota_exhausted | invalid | transient."""
    provider = known_provider(provider)
    if provider == "gemini":
        return "unknown", "Gemini keys are checked by the Gemini pinger."
    try:
        client = CompatClient(provider, key, base_url, model)
        from types import SimpleNamespace
        cfg = SimpleNamespace(temperature=0, max_output_tokens=8, system_instruction=None, response_mime_type=None)
        client.models.generate_content(model=model, contents="Reply with: ok", config=cfg)
        return "ok", "Active & Working"
    except ProviderError as e:
        msg = str(e).upper()
        if "API_KEY_INVALID" in msg or "PERMISSION_DENIED" in msg or "401" in msg or "403" in msg:
            return "invalid", "Invalid or revoked key"
        if "RESOURCE_EXHAUSTED" in msg or "429" in msg:
            return "quota_exhausted", "Rate limit / quota reached"
        if "503" in msg or "UNAVAILABLE" in msg or "NETWORK" in msg:
            return "transient", "Provider busy or unreachable"
        if "NOT_FOUND" in msg or "404" in msg:
            return "invalid", "Model not found for this key"
        return "transient", str(e)[:120]
    except Exception as e:  # pragma: no cover - defensive
        return "transient", str(e)[:120]
