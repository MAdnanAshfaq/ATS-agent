"""
browser_guard.py - Keep a headless browser from taking the whole server down.

On Render's free plan the app and its Chromium share 512 MB. Some job pages
(heavy single-page apps) make one Chromium renderer grow past 900 MB; the
container then goes over its limit, Render restarts the server, and the user's
request ends in an empty "HTTP 502". Chromium flags cannot cap that reliably.

The guard watches memory while a browser runs and kills only the browser's
processes when the container nears its limit, so the scrape falls back to its
non-browser paths and the server keeps answering.
"""
import asyncio
import os
from pathlib import Path
from typing import Optional

try:
    import psutil
except Exception:  # psutil missing: guard is a no-op
    psutil = None

_CGROUP = Path("/sys/fs/cgroup")
RENDER_FREE_LIMIT_MB = 512


def memory_limit_mb() -> Optional[float]:
    """The container's memory limit in MB, or None when unlimited/unknown."""
    override = os.environ.get("SCRAPER_MEMORY_LIMIT_MB")
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    for f in (_CGROUP / "memory.max", _CGROUP / "memory" / "memory.limit_in_bytes"):
        try:
            raw = f.read_text().strip()
            if raw.isdigit() and int(raw) < (1 << 50):
                return int(raw) / 1e6
        except Exception:
            continue
    if os.environ.get("RENDER") == "true":
        return float(RENDER_FREE_LIMIT_MB)
    return None


def memory_used_mb() -> Optional[float]:
    """Memory that counts against the limit: the cgroup's anonymous memory when
    available (page cache is reclaimable), else the PSS of this process tree."""
    for f in (_CGROUP / "memory.stat", _CGROUP / "memory" / "memory.stat"):
        try:
            for line in f.read_text().splitlines():
                k, v = line.split()[:2]
                if k in ("anon", "total_rss"):
                    return int(v) / 1e6
        except Exception:
            continue
    if psutil is None:
        return None
    total = 0
    try:
        me = psutil.Process()
        for p in [me] + me.children(recursive=True):
            try:
                mi = p.memory_full_info()
                total += getattr(mi, "pss", 0) or mi.rss
            except Exception:
                pass
    except Exception:
        return None
    return total / 1e6


def browser_processes() -> list:
    """Chromium processes started by this app (children of this process)."""
    if psutil is None:
        return []
    out = []
    try:
        for p in psutil.Process().children(recursive=True):
            try:
                name = (p.name() or "").lower()
                if "chrome" in name or "chromium" in name or "headless_shell" in name:
                    out.append(p)
            except Exception:
                pass
    except Exception:
        pass
    return out


def kill_browsers() -> int:
    procs = browser_processes()
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
    return len(procs)


class BrowserMemoryGuard:
    """Async context manager: `async with BrowserMemoryGuard() as g:` around browser work.
    After it exits, `g.tripped` says whether the browser was killed for memory."""

    def __init__(self, fraction: float = 0.80, interval: float = 0.1):
        self.limit = memory_limit_mb()
        self.threshold = self.limit * fraction if self.limit else None
        self.interval = interval
        self.tripped = False
        self.peak = 0.0
        self._task = None

    async def _watch(self):
        while True:
            used = memory_used_mb()
            if used is not None:
                self.peak = max(self.peak, used)
                if used >= self.threshold:
                    n = kill_browsers()
                    self.tripped = True
                    print(f"[Browser Guard] Memory at {used:.0f} MB of {self.limit:.0f} MB — "
                          f"killed {n} browser process(es) so the server stays up")
                    return
            await asyncio.sleep(self.interval)

    async def __aenter__(self):
        if self.threshold and psutil is not None:
            self._task = asyncio.create_task(self._watch())
        return self

    async def __aexit__(self, *exc):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
        return False
