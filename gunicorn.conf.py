"""gunicorn.conf.py - server settings, read automatically by `gunicorn app:app`.

Why these numbers (both reproduced in a 512 MB container, Dec 2026):
- threads: every open live stream (console, resume progress) holds one thread for as
  long as it is open. With 4 threads, 4 open tabs blocked the whole site; the health
  check then failed too, and Render restarts a server that fails it.
- max_requests: there is one worker, so each recycle is an outage while the app starts
  again, and it loses any resume being generated. At 200, health checks alone used
  that up in a short while. Now it is only a rare safety net against slow leaks.
"""
import os

THREADS = 24
MAX_REQUESTS = 20000

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = 1               # runs and caches live in this process's memory
threads = THREADS
timeout = 180
graceful_timeout = 30
keepalive = 5
max_requests = MAX_REQUESTS
max_requests_jitter = 1000


def on_starting(server):
    """Flags on the start command beat this file, and the command saved in the Render
    dashboard may still carry the old ones (--threads 4 --max-requests 200)."""
    server.cfg.set("threads", max(THREADS, server.cfg.threads))
    if 0 < server.cfg.max_requests < MAX_REQUESTS:
        server.cfg.set("max_requests", MAX_REQUESTS)
