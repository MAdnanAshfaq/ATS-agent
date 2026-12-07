"""Per-user secrets for the current thread.

A user's API keys and credentials must never be written into the process-wide
environment: every other user's request on the same server reads that, so one
user's keys would be spent (and their Simplify login used) for someone else.

Each request (and each background pipeline) sets the signed-in user's settings
here for its own thread; `user_setting` reads them, falling back only to the
server's own environment (.env), never to another user's values.
"""
from __future__ import annotations

import os
import threading

_LOCAL = threading.local()


def set_thread_user_settings(settings: dict | None) -> None:
    """Use these settings for the rest of this thread's work (None clears them)."""
    _LOCAL.settings = dict(settings) if settings else None


def clear_thread_user_settings() -> None:
    _LOCAL.settings = None


def user_setting(name: str, default: str = "") -> str:
    """The current user's value for `name`, else the server's own environment."""
    settings = getattr(_LOCAL, "settings", None)
    if settings and settings.get(name):
        return str(settings[name]).strip()
    return os.getenv(name, default)
