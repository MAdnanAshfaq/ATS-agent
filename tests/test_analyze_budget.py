"""
tests/test_analyze_budget.py - Analyze answers before the server kills it.
(Regression: the matcher retried 6 models x 2 tries x 30s on every key, which ran
past gunicorn's 180s timeout; the worker was killed and Render returned an empty
"HTTP 502". Now a request-wide budget stops new LLM attempts and the matcher
falls back to the local keyword matcher.)
"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemini_client as g
import llm_matcher

JD = ("Senior Data Engineer. We need Python, SQL, Airflow, Spark and AWS experience. "
      "Build data pipelines, own dbt models and Snowflake warehouses. ") * 5
RESUME = {"name": "Test", "skills": ["Python", "SQL"],
          "experience": [{"title": "Data Engineer", "bullets": ["Built Airflow pipelines in Python"]}]}


class TestAnalyzeBudget(unittest.TestCase):
    def setUp(self):
        g._KEY_COOLDOWNS.clear()
        g._DEAD_KEYS.clear()
        g.set_thread_gemini_keys(["k1-aaaaaaaaaaaa", "k2-bbbbbbbbbbbb"])

    def tearDown(self):
        g.clear_thread_gemini_keys()
        g._KEY_COOLDOWNS.clear()
        g._MODEL_COOLDOWNS.clear()  # fake 503s must not leave models cooling for later tests

    def test_no_budget_means_no_limit(self):
        self.assertIsNone(g.thread_time_left())
        g.check_thread_deadline()  # no raise

    def test_spent_budget_stops_failover_loop(self):
        calls = []

        def fn(_c):
            calls.append(1)
            time.sleep(0.05)
            raise Exception("504 DEADLINE_EXCEEDED")

        g.set_thread_deadline(3.02)  # room for one attempt only
        with patch("gemini_client.get_gemini_client", return_value=None):
            with self.assertRaises(Exception):
                g.execute_with_failover(fn)
        self.assertEqual(len(calls), 1)

    def test_matcher_falls_back_when_budget_runs_out(self):
        attempts = []

        class SlowModels:
            def generate_content(self, **kw):
                attempts.append(kw.get("model"))
                g._THREAD_LOCAL.deadline -= 2  # each slow attempt spends 2s of budget
                raise Exception("503 UNAVAILABLE high demand")

        class Client:
            models = SlowModels()

        g.set_thread_deadline(9)  # room for ~3 attempts
        start = time.time()
        with patch("gemini_client.get_gemini_client", return_value=Client()), \
             patch("gemini_client.time.sleep"), patch("llm_matcher.time.sleep"):
            res = llm_matcher._analyze_uncached(JD, RESUME, "Acme")
        self.assertLess(time.time() - start, 10)
        self.assertLess(len(attempts), 6)  # did not walk the whole cascade
        self.assertTrue(res.get("matching_keywords") or res.get("missing_keywords"))

    def test_client_timeout_never_outlives_budget(self):
        g.set_thread_deadline(10)
        captured = {}
        real = g.types.HttpOptions

        def spy(**kw):
            captured.update(kw)
            return real(**kw)

        with patch.object(g.types, "HttpOptions", side_effect=spy), \
             patch("gemini_client.get_active_entry", return_value={"provider": "gemini", "key": "k1-aaaaaaaaaaaa"}):
            g.get_gemini_client()
        self.assertLessEqual(captured["timeout"], 10000)

    def test_new_request_clears_old_budget(self):
        g.set_thread_deadline(0)
        g.clear_thread_gemini_keys()
        self.assertIsNone(g.thread_time_left())


if __name__ == "__main__":
    unittest.main()
