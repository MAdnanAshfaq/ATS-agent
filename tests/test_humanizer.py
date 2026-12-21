"""
tests/test_humanizer.py - the AI Lab Humanizer really rewrites, measures, and keeps facts.
(Regression: one "sound human" prompt whose output still scored 94% AI, with no check of
the score or the facts; both detectors behind the AI Lab page had been shut down.)
No network, no model files: the LLM and the detector are stand-ins.
"""
import os
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_text_detector
import humanizer as H

TEXT = ("I leveraged Airflow to orchestrate 40 daily pipelines for Acme. "
        "This initiative cut reporting time by 35% for the finance team.")
GOOD1 = "At Acme I ran 40 daily pipelines in Airflow."
GOOD2 = "Reporting for the finance team got 35% faster."


def llm_with(alts, reject=None):
    def llm(prompt, temperature):
        return {"reject": reject or {}} if "must not be used" in prompt else alts
    return llm


def by_words(texts, model):
    """AI-sounding when it holds an AI word."""
    return [0.99 if any(w in t.lower() for w in ("leverag", "initiative")) else 0.05 for t in texts]


def run(text, llm, score=by_words, **kw):
    return H.humanize(text, llm=llm, score=score, rng=random.Random(1), **kw)


class TestFacts(unittest.TestCase):
    def test_changed_facts_are_reported(self):
        o = "Cut costs by 15% with AWS Glue at [Company Name]."
        self.assertEqual(H.fact_problems(o, "With AWS Glue, costs at [Company Name] fell 15%."), [])
        for bad in ("Cut costs by 25% with AWS Glue at [Company Name].", "Cut costs by 15% with AWS at [Company Name].",
                    "Cut costs by 15% with AWS Glue and Spark at [Company Name].", "Cut costs by 15% with AWS Glue."):
            self.assertTrue(H.fact_problems(o, bad), bad)

    def test_number_words_and_acronyms(self):
        self.assertEqual(H.fact_problems("Managed 60 people.", "Sixty people were managed."), [])
        self.assertEqual(H.fact_problems("Used Building Information Modeling (BIM) daily.", "Worked with BIM daily."), [])

    def test_layout_survives(self):
        t = "Dear team,\n\nI built 3 jobs at Acme Inc. in 2020. They ran daily.\n\n• Led AWS work\n• Cut cost by 5%.\n\nThanks,\nSam"
        us = H.units(t)
        self.assertEqual(H.join(us, [u["text"] for u in us]), t)


class TestEngine(unittest.TestCase):
    def test_picks_the_version_that_reads_human(self):
        r = run(TEXT, llm_with({"1": ["I leveraged Airflow for 40 daily pipelines at Acme.", GOOD1],
                                "2": ["The initiative cut finance team reporting time by 35%.", GOOD2]}))
        self.assertEqual(r["text"], f"{GOOD1} {GOOD2}")
        self.assertEqual((r["ai_before"], r["ai_after"]), (99.0, 5.0))

    def test_wrong_facts_never_get_in_even_if_they_score_best(self):
        r = run(TEXT, llm_with({"1": ["At Acme I ran 400 daily pipelines in Airflow."], "2": [GOOD2]}))
        self.assertIn("I leveraged Airflow to orchestrate 40 daily pipelines for Acme.", r["text"])
        self.assertNotIn("400", r["text"])

    def test_versions_struck_by_the_reading_are_not_used(self):
        other = "Reports for the finance team took 35% less time."
        r = run(TEXT, llm_with({"1": [GOOD1], "2": [GOOD2, other]}, {"2a": "changed"}))
        self.assertNotIn(GOOD2, r["text"])

    def test_bullets_stay_bullets(self):
        text = "• Leveraged SQL to cut load time by 20% for sales\n• Leveraged Python to test 12 daily feeds for errors"
        r = run(text, llm_with({"1": ["I cut load time by 20% for sales with SQL.", "Cut load time for sales by 20% using SQL."],
                                "2": ["Tested 12 daily feeds for errors in Python."]}))
        self.assertEqual(r["text"], "• Cut load time for sales by 20% using SQL\n• Tested 12 daily feeds for errors in Python")

    def test_works_and_says_so_without_the_detector(self):
        def dead(texts, model):
            raise ai_text_detector.DetectorUnavailable("not enough memory")
        r = run(TEXT, llm_with({"1": [GOOD1], "2": [GOOD2]}), dead)
        self.assertTrue(r["changed"])
        self.assertIsNone(r["ai_after"])
        self.assertIn("Not scored", " ".join(r["notes"]))

    def test_model_failure_leaves_the_text_alone(self):
        def llm(prompt, temperature):
            raise RuntimeError("no free calls left")
        r = run(TEXT, llm)
        self.assertEqual((r["text"], r["changed"], r["error"]), (TEXT, False, "no free calls left"))

    def test_never_returns_something_worse(self):
        r = run(TEXT, llm_with({"1": [GOOD1], "2": [GOOD2]}), lambda ts, m: [0.1 if t == TEXT else 0.9 for t in ts])
        self.assertEqual(r["text"], TEXT)
        self.assertFalse(r["changed"])

    def test_slow_detector_stays_inside_the_time_budget(self):
        now = [0.0]

        def slow(texts, model):
            now[0] += 4.0 * len(texts)
            return by_words(texts, model)

        def llm(prompt, temperature):
            now[0] += 10
            return llm_with({str(i): [f"Version {c} of the sentence with plain words." for c in "abcdef"] for i in range(1, 9)})(prompt, 0)
        text = " ".join(["We leveraged version a of the sentence with plain words."] * 8)
        H.humanize(text, llm=llm, score=slow, rng=random.Random(1), clock=lambda: now[0])
        self.assertLess(now[0], 150)

    def test_own_writing_is_the_example(self):
        seen = []

        def llm(prompt, temperature):
            seen.append(prompt)
            return {}
        run(TEXT, llm, voice="My own words about the garden shed.")
        self.assertIn("garden shed", seen[0])
        self.assertNotIn(H.samples()[0][:60], seen[0])


class TestEndpoints(unittest.TestCase):
    def setUp(self):
        import app
        self.app = app
        self.client = app.app.test_client()

    def post(self, url, body):
        user = MagicMock(is_authenticated=True, username="testuser")
        with patch("flask_login.utils._get_user", return_value=user), \
             patch.object(self.app, "get_user_settings", return_value={"GEMINI_API_KEY": "test-key-for-the-humanizer"}):
            return self.client.post(url, json=body)

    def test_login_required(self):
        for url in ("/api/humanize", "/api/hf-detect"):
            self.assertIn(self.client.post(url, json={"text": TEXT}).status_code, (302, 401), url)

    def test_humanize(self):
        with patch.object(self.app, "_humanizer_llm", llm_with({"1": [GOOD1], "2": [GOOD2]})), \
             patch.object(ai_text_detector, "score", lambda texts, model, timeout: by_words(texts, model)):
            r = self.post("/api/humanize", {"text": TEXT})
        d = r.get_json()
        self.assertEqual(r.status_code, 200, d)
        self.assertEqual(d["humanized_text"], f"{GOOD1} {GOOD2}")
        self.assertLess(d["ai_after"], d["ai_before"])

    def test_quota_is_an_error_not_a_fake_success(self):
        with patch.object(self.app, "_humanizer_llm", side_effect=RuntimeError("your AI key has used up its free calls")), \
             patch.object(ai_text_detector, "score", lambda texts, model, timeout: by_words(texts, model)):
            r = self.post("/api/humanize", {"text": TEXT})
        self.assertEqual(r.status_code, 503)
        self.assertIn("free calls", r.get_json()["error"])

    def test_detector_down_is_reported(self):
        with patch.object(ai_text_detector, "detect", side_effect=ai_text_detector.DetectorUnavailable("not enough memory")):
            r = self.post("/api/hf-detect", {"text": TEXT})
        self.assertEqual(r.status_code, 503)
        self.assertIn("memory", r.get_json()["error"])


class TestModelCalls(unittest.TestCase):
    """(Regression: two "503 high demand" answers in a row ended the run with
    "the AI model did not answer".)"""

    def call(self, *answers):
        import app
        import gemini_client as g
        answers = list(answers)
        self.models = []

        def generate(model, contents, config):
            self.models.append(model)
            a = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(a, Exception):
                raise a
            return MagicMock(text=a)
        client = MagicMock()
        client.models.generate_content = generate
        g._MODEL_COOLDOWNS.clear()
        g.set_thread_llm_from_settings({"GEMINI_API_KEY": "test-key-for-the-humanizer"})
        try:
            with patch.object(g, "get_gemini_client", return_value=client), patch.object(app.time, "sleep"), \
                 patch.object(g, "extract_clean_text", side_effect=lambda r: r.text):
                return app._humanizer_llm("p", 1.0)
        finally:
            g.clear_thread_gemini_keys()
            g._MODEL_COOLDOWNS.clear()

    def test_busy_provider_is_tried_again(self):
        busy = RuntimeError("503 UNAVAILABLE. high demand")
        self.assertEqual(self.call(busy, busy, busy, '{"1": ["a"]}'), {"1": ["a"]})

    def test_unreadable_answer_is_tried_again(self):
        self.assertEqual(self.call("Sure! Here", '{"1": ["a"]}'), {"1": ["a"]})

    def test_the_reason_is_named(self):
        for err, words in (("503 UNAVAILABLE", "overloaded"), ("429 RESOURCE_EXHAUSTED retry in 11.403s", "per minute"),
                           ("429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier 53.401", "for today"),
                           ("400 INVALID_ARGUMENT API_KEY_INVALID", "refused"), ("The read operation timed out", "too long")):
            with self.assertRaisesRegex(RuntimeError, words):
                self.call(RuntimeError(err))

    def test_client_stays_open_until_the_answer(self):
        """(Regression: the client was a temporary, closed before the request was sent.)"""
        import app
        import gemini_client as g

        class Models:
            open = True

            def generate_content(self, **kw):
                if not self.open:
                    raise RuntimeError("Cannot send a request, as the client has been closed.")
                return MagicMock(text='{"1": ["a"]}')

        class Client:                      # like genai.Client: closes when nothing refers to it
            def __init__(self):
                self.models = Models()

            def __del__(self):
                self.models.open = False
        g.set_thread_llm_from_settings({"GEMINI_API_KEY": "test-key-for-the-humanizer"})
        try:
            with patch.object(g, "get_gemini_client", side_effect=lambda **kw: Client()), patch.object(app.time, "sleep"), \
                 patch.object(g, "extract_clean_text", side_effect=lambda r: r.text):
                self.assertEqual(app._humanizer_llm("p", 1.0), {"1": ["a"]})
        finally:
            g.clear_thread_gemini_keys()

    def test_refused_key_is_not_tried_over_and_over(self):
        with self.assertRaises(RuntimeError):
            self.call(RuntimeError("400 API_KEY_INVALID"))
        self.assertEqual(len(self.models), 1)


if __name__ == "__main__":
    unittest.main()
