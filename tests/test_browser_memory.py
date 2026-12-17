"""
tests/test_browser_memory.py - Analyze must not take the server down.
(Regression: an RMT Portal job page made Chromium's renderer grow to ~970 MB on
Render's 512 MB plan; the server restarted and the user saw an empty "HTTP 502".
RMT Portal jobs are now read from their public JSON API, and a memory guard kills
only the browser when the container nears its limit.)
"""
import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import browser_guard
import scraper

URL = "https://nexzentek.rmtportal.com/#/home/open-position-details?id=NEX-JOB-24832"
DESC = ("<p><strong>Job Title: Data Engineer</strong></p><p>We are looking for an experienced Data "
        "Engineer with strong hands-on experience in dbt, Snowflake, Azure Databricks, and Azure SQL. "
        "The candidate will develop and maintain data pipelines and ETL/ELT processes.</p>")


def _resp(payload):
    m = MagicMock()
    m.json.return_value = payload
    return m


class TestRmtPortal(unittest.TestCase):
    def test_reads_job_from_public_api(self):
        calls = []

        def fake_post(url, **kw):
            calls.append((url, kw.get("json")))
            if url.endswith("/public-api/job-details"):
                return _resp({"result": {"designation": "Data Engineer ", "description": DESC,
                                         "workLocation": "Remote", "expFrom": 6, "expTo": 10,
                                         "skillDetails": [{"name": "Snowflake"}, {"name": "Azure Databricks"}]}})
            return _resp({"result": {"name": "NexZenTek Solutions Inc"}})

        with patch("requests.post", side_effect=fake_post):
            r = scraper.fetch_rmtportal_via_api(URL)
        self.assertEqual(r["role"], "Data Engineer")
        self.assertEqual(r["company"], "NexZenTek Solutions Inc")
        self.assertIn("Azure SQL", r["jd_text"])
        self.assertIn("Skills: Snowflake, Azure Databricks", r["jd_text"])
        self.assertEqual(calls[0], ("https://nexzentek.rmtportal.com/public-api/job-details",
                                    {"jobId": "NEX-JOB-24832", "noAuthRequired": True}))

    def test_non_job_url_is_ignored(self):
        self.assertIsNone(scraper.fetch_rmtportal_via_api("https://nexzentek.rmtportal.com/#/home"))

    def test_empty_description_falls_through(self):
        with patch("requests.post", return_value=_resp({"result": {"description": ""}})):
            self.assertIsNone(scraper.fetch_rmtportal_via_api(URL))


class TestBrowserMemoryGuard(unittest.TestCase):
    def test_kills_browser_when_near_limit(self):
        async def run():
            with patch.object(browser_guard, "memory_limit_mb", return_value=512.0), \
                 patch.object(browser_guard, "memory_used_mb", return_value=470.0), \
                 patch.object(browser_guard, "kill_browsers", return_value=6) as kill:
                async with browser_guard.BrowserMemoryGuard(interval=0.01) as g:
                    await asyncio.sleep(0.1)
                return g, kill
        g, kill = asyncio.run(run())
        self.assertTrue(g.tripped)
        kill.assert_called_once()

    def test_leaves_browser_alone_below_limit(self):
        async def run():
            with patch.object(browser_guard, "memory_limit_mb", return_value=512.0), \
                 patch.object(browser_guard, "memory_used_mb", return_value=250.0), \
                 patch.object(browser_guard, "kill_browsers") as kill:
                async with browser_guard.BrowserMemoryGuard(interval=0.01) as g:
                    await asyncio.sleep(0.1)
                return g, kill
        g, kill = asyncio.run(run())
        self.assertFalse(g.tripped)
        kill.assert_not_called()

    def test_no_limit_means_no_watch(self):
        async def run():
            with patch.object(browser_guard, "memory_limit_mb", return_value=None):
                async with browser_guard.BrowserMemoryGuard() as g:
                    return g._task
        self.assertIsNone(asyncio.run(run()))

    def test_render_without_cgroup_assumes_free_plan(self):
        with patch.dict(os.environ, {"RENDER": "true"}, clear=False), \
             patch.object(browser_guard, "_CGROUP", Path("/nonexistent-cgroup")):
            os.environ.pop("SCRAPER_MEMORY_LIMIT_MB", None)
            self.assertEqual(browser_guard.memory_limit_mb(), 512.0)


if __name__ == "__main__":
    unittest.main()
