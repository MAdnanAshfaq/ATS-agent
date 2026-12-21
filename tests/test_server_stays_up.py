"""
tests/test_server_stays_up.py - open tabs and reloads cannot take the site down.
(Regression: every dashboard load opened a console stream that held one of 4 server
threads, and the only worker was recycled every ~200 requests, health checks included.)
"""
import os
import re
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app as app_module


class TestServerStaysUp(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def test_old_start_command_flags_are_overridden(self):
        conf = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
        cfg = SimpleNamespace(threads=4, max_requests=200)
        cfg.set = lambda k, v: setattr(cfg, k, v)
        conf["on_starting"](SimpleNamespace(cfg=cfg))
        self.assertGreater(cfg.threads, app_module._MAX_CONSOLE_STREAMS + 10)
        self.assertGreaterEqual(cfg.max_requests, 20000)

    def test_health_check_and_static_files_need_no_user_or_database(self):
        with patch.object(app_module.auth_module, "load_user_by_id", side_effect=AssertionError("user loaded")), \
             patch.object(app_module.db_layer, "get_conn", side_effect=AssertionError("database used")):
            with self.client.session_transaction() as s:
                s["_user_id"] = "testuser"
            self.assertEqual(self.client.get("/livez").status_code, 200)
            r = self.client.get("/static/app.js?v=1")
            self.assertEqual(r.status_code, 200)
            self.assertIn("max-age=31536000", r.headers["Cache-Control"])
            r.close()

    def test_console_streams_are_limited(self):
        user = MagicMock(is_authenticated=True, username="testuser")
        with patch("flask_login.utils._get_user", return_value=user), \
             patch.object(app_module.GLOBAL_CONSOLE_BUFFER, "subscribers", [None] * app_module._MAX_CONSOLE_STREAMS):
            self.assertEqual(self.client.get("/api/console/stream").status_code, 503)

    def test_page_load_does_not_open_the_console_stream(self):
        js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"\binitConsoleStream\b", js)), 2)      # its definition and syncConsoleStream


if __name__ == "__main__":
    unittest.main()
