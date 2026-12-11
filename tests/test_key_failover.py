"""
tests/test_key_failover.py - When one key hits its quota, the next healthy key is
actually tried. (Regression: cooling keys move to the end of the plan, and an
"index + 1" rotation then skipped the healthy key, so with two keys the backup
was never used and the user saw "quota limit reached".)
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gemini_client as g


class TestKeyFailover(unittest.TestCase):
    def setUp(self):
        g._KEY_COOLDOWNS.clear()
        g._DEAD_KEYS.clear()

    def tearDown(self):
        g.clear_thread_gemini_keys()
        g._KEY_COOLDOWNS.clear()

    def _run(self, keys, good):
        g.set_thread_gemini_keys(keys)
        tried = []

        def fn(_client):
            k = g.get_active_key()
            tried.append(k)
            if k != good:
                raise Exception("429 RESOURCE_EXHAUSTED: quota exceeded")
            return "ok"

        with patch("gemini_client.time.sleep"), patch("gemini_client.get_gemini_client", return_value=None):
            result = g.execute_with_failover(fn)
        return result, tried

    def test_two_keys_backup_is_used(self):
        result, tried = self._run(["key_aaaaaaaa1", "key_bbbbbbbb2"], good="key_bbbbbbbb2")
        self.assertEqual(result, "ok")
        self.assertEqual(tried, ["key_aaaaaaaa1", "key_bbbbbbbb2"])

    def test_three_keys_middle_key_is_not_skipped(self):
        result, tried = self._run(["key_aaaaaaaa1", "key_bbbbbbbb2", "key_cccccccc3"], good="key_bbbbbbbb2")
        self.assertEqual(result, "ok")
        self.assertEqual(tried, ["key_aaaaaaaa1", "key_bbbbbbbb2"])

    def test_every_key_tried_once_before_giving_up(self):
        keys = ["key_aaaaaaaa1", "key_bbbbbbbb2", "key_cccccccc3"]
        g.set_thread_gemini_keys(keys)
        tried = []

        def fn(_client):
            tried.append(g.get_active_key())
            raise Exception("429 RESOURCE_EXHAUSTED")

        with patch("gemini_client.time.sleep"), patch("gemini_client.get_gemini_client", return_value=None):
            with self.assertRaises(Exception):
                g.execute_with_failover(fn)
        self.assertEqual(sorted(tried), sorted(keys))


if __name__ == "__main__":
    unittest.main()
