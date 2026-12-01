"""HollaBuddy and every AI role know they are part of the system, and a
"is this a good fit?" question gets the system's review AND fixes, not just a
report. LLM calls are faked."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest
from unittest.mock import MagicMock, patch

import recruiter_review as rv
import resume_rules as rr
import system_knowledge

MASTER = {"skills": ["SQL", "Python", "dbt", "Power BI"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present", "bullets": [
        "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
        "Cut nightly load time from 4 hours to 50 minutes by rewriting Python ingestion jobs.",
        "Shipped Power BI dashboards on gold tables for finance leaders.",
    ]},
    {"company": "Shopco", "title": "Analyst", "dates": "2019 - 2021", "bullets": [
        "Wrote SQL reports on 40 store sales for regional managers.",
        "Automated weekly inventory exports with Python scripts.",
    ]},
]}
TAILORED = {"summary": "Data Engineer with 5 years building health data pipelines in SQL and dbt.",
            "skills": ["SQL", "Python", "dbt", "Power BI"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present", "bullets": [
        "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
        "Cut nightly load time from 4 hours to 50 minutes by rewriting Python ingestion jobs.",
        "Shipped Power BI and Tableau dashboards on gold tables for finance leaders.",
    ]},
    MASTER["experience"][1],
]}
JD = "Analytics Engineer\nRequirements\ndbt, SQL and Python.\nTableau dashboards.\nData modeling."
KW = ["dbt", "SQL", "Python", "Tableau", "data modeling"]


class TestEveryPartKnowsTheSystem(unittest.TestCase):
    def test_brief_and_overview_carry_the_live_rules(self):
        b = system_knowledge.brief("Writer")
        self.assertIn("You are the Writer inside an ATS resume-tailoring system", b)
        self.assertIn("Skills only", b)
        self.assertIn(str(rr.MAX_KEYWORD_MENTIONS), b)
        o = system_knowledge.overview()
        for stage in ("Writer", "Final Quality Gate", "Recruiter Review", "HollaBuddy"):
            self.assertIn(stage, o)

    def test_every_ai_role_gets_the_brief(self):
        import inspect
        import cover_letter_generator
        import danis_engine
        import qa_generator
        import resume_refiner
        import rewriter
        for mod in (danis_engine, recruiter_review_module(), resume_refiner, cover_letter_generator, qa_generator, rewriter):
            self.assertIn("system_knowledge", inspect.getsource(mod), mod.__name__)

    def test_hollabuddy_prompt_has_system_overview_and_live_review(self):
        from hollabuddy import chat_with_hollabuddy
        captured = {}

        def fake_exec(call_fn):
            client = MagicMock()
            resp = MagicMock()
            resp.text = "Here is how a recruiter reads it."
            resp.candidates = [MagicMock(finish_reason="STOP")]

            def gen(model, contents, config):
                captured["system"] = config.system_instruction
                return resp
            client.models.generate_content.side_effect = gen
            return call_fn(client)

        with patch("hollabuddy.get_all_gemini_keys", return_value=["k"]), \
             patch("hollabuddy.execute_with_failover", side_effect=fake_exec), \
             patch("gemini_client.extract_clean_text", side_effect=lambda r: r.text):
            chat_with_hollabuddy("Is this resume a good fit?", base_resume=MASTER, drafted_resume=TAILORED,
                                 live_review="FIXED (padding): Tableau claimed")
        sysmsg = captured["system"]
        self.assertIn("You ARE the system", sysmsg)
        self.assertIn("Final Quality Gate", sysmsg)
        self.assertIn("FIXED (padding): Tableau claimed", sysmsg)
        self.assertNotIn("NEVER call these additions inauthentic", sysmsg)   # old policy is gone


def recruiter_review_module():
    return rv


class TestReviewAndFix(unittest.TestCase):
    def test_rules_fix_unshown_tool_and_review_fix_is_validated(self):
        flags = [{"severity": "high", "category": "redundancy",
                  "line": "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
                  "problem": "Generic opener; say it is data modeling.", "action": "rewrite",
                  "rewrite": "Built dbt data modeling layers in SQL for claims and lab feeds covering 100,000+ members."},
                 {"severity": "medium", "category": "gap", "line": "", "problem": "No Tableau experience shown.",
                  "action": "candidate", "ask": "Have you built Tableau dashboards anywhere?"}]

        def llm(prompt, **_):
            self.assertIn("Recruiter Review step", prompt)
            return {"fit_score": 70, "ats_score": 80, "interview_probability": 45, "verdict": "Good match.",
                    "strengths": ["Real dbt work"], "flags": flags}

        out = rv.review_and_fix(TAILORED, MASTER, jd_text=JD, role="Analytics Engineer", company="Co",
                                keywords=KW, llm=llm)
        bullets = " ".join(b for e in out["resume"]["experience"] for b in e["bullets"])
        self.assertTrue(out["changed"])
        self.assertNotIn("Tableau", bullets)                     # unshown tool out of the experience
        self.assertIn("Tableau", out["resume"]["skills"])        # ...but still in Skills for the ATS scan
        self.assertIn("data modeling", bullets)                  # validated review fix applied
        self.assertEqual(out["review"]["needs_you"][0]["ask"], "Have you built Tableau dashboards anywhere?")
        text = rv.review_as_text(out)
        self.assertIn("FIXED", text)
        self.assertIn("NEEDS THE CANDIDATE", text)
        self.assertIn("IS being saved now", text)

    def test_candidate_confirmation_lets_the_tool_stay(self):
        out = rv.review_and_fix(TAILORED, MASTER, jd_text=JD, role="Analytics Engineer", company="Co", keywords=KW,
                                confirmed_text="I used Tableau for the finance dashboards", llm=lambda *a, **k: None)
        bullets = " ".join(b for e in out["resume"]["experience"] for b in e["bullets"])
        self.assertIn("Tableau", bullets)

    def test_review_questions_and_confirmations_are_detected(self):
        import app
        for q in ("Is this resume a good fit for the role?", "what are my interview chances?", "will it pass ATS",
                  "any red flags?", "fix the rest"):
            self.assertTrue(app._is_review_question(q), q)
        for q in ("write me a cover letter", "tell me about a time I led a team"):
            self.assertFalse(app._is_review_question(q), q)
        self.assertIn("Snowflake", app._confirmations_in("Yes, I used Snowflake at Strive for the claims marts.", []))


if __name__ == "__main__":
    unittest.main()
