"""The built-in recruiter review: its suggestions are applied only when they pass
the deterministic rules (no invented numbers, no placeholders, grounded in the
master, no lost keywords), and questions only the candidate can answer are
handed to them. A fake reviewer stands in for the LLM."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

import recruiter_review as rv
from resume_report import build_resume_report

MASTER = {"skills": ["SQL", "Python", "dbt"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present", "bullets": [
        "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
        "Cut nightly load time from 4 hours to 50 minutes by rewriting Python ingestion jobs.",
        "Set up data quality tests on partner feeds and alerted owners in Slack.",
    ]},
    {"company": "Shopco", "title": "Analyst", "dates": "2019 - 2021", "bullets": [
        "Wrote SQL reports on 40 store sales for regional managers.",
        "Automated weekly inventory exports with Python scripts.",
    ]},
]}

TAILORED = {"summary": "Data Engineer with 5 years building health data pipelines in SQL and Snowflake.",
            "skills": ["SQL", "Python", "dbt", "Snowflake"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present", "bullets": [
        "Built dbt models in SQL on Snowflake for claims and lab feeds covering 100,000+ members.",
        "Cut nightly load time from 4 hours to 50 minutes by rewriting Python ingestion jobs.",
        "Set up data quality tests on partner feeds, ensuring data quality and data quality alerts.",
    ]},
    MASTER["experience"][1],
]}
JD = "Analytics Engineer\nRequirements\nSnowflake and dbt experience.\nSQL and Python."
KW = ["Snowflake", "dbt", "SQL", "Python"]


def report_fn(r):
    return build_resume_report(r, MASTER, KW, "Analytics Engineer", None, jd_text=JD, company="Co")


def fake_llm(flags, scores=(60, 70, 40)):
    def llm(prompt, **_):
        return {"fit_score": scores[0], "ats_score": scores[1], "interview_probability": scores[2],
                "verdict": "Solid match.", "strengths": ["Real dbt work"], "flags": flags}
    return llm


DQ = "Set up data quality tests on partner feeds, ensuring data quality and data quality alerts."


class TestRecruiterReview(unittest.TestCase):
    def fix(self, flag):
        return rv.apply_fixes(TAILORED, MASTER, rv.normalize_review({"flags": [flag]}), keywords=KW,
                              must_have=["Snowflake", "dbt"], jd_text=JD, company="Co", report_fn=report_fn)

    def test_grounded_rewrite_is_applied(self):
        new = "Set up data quality tests on partner feeds and alerted owners in Slack."
        out, applied, rejected = self.fix({"severity": "high", "category": "redundancy", "line": DQ,
                                           "problem": "Repeats 'data quality' three times.", "action": "rewrite",
                                           "rewrite": new})
        self.assertEqual(len(applied), 1, rejected)
        self.assertIn(new, out["experience"][0]["bullets"])

    def test_invented_number_and_placeholder_are_rejected(self):
        for rewrite in ("Set up data quality tests on 300 partner feeds and alerted owners in Slack.",
                        "Set up data quality tests on partner feeds, cutting incidents by X%."):
            out, applied, rejected = self.fix({"line": DQ, "problem": "p", "action": "rewrite", "rewrite": rewrite})
            self.assertEqual(applied, [], rewrite)
            self.assertEqual(out, TAILORED)

    def test_rewrite_that_drops_a_must_have_keyword_is_rejected(self):
        line = TAILORED["experience"][0]["bullets"][0]
        _, applied, rejected = self.fix({"line": line, "problem": "p", "action": "rewrite",
                                         "rewrite": "Built dbt models in SQL for claims and lab feeds covering 100,000+ members."})
        self.assertEqual(applied, [])
        self.assertIn("Snowflake", rejected[0]["why"])

    def test_must_have_skill_is_never_removed(self):
        _, applied, _ = self.fix({"line": "Snowflake", "where": "Skills", "problem": "p", "action": "remove"})
        self.assertEqual(applied, [])

    def test_run_rereviews_and_hands_questions_to_the_candidate(self):
        flags = [
            {"severity": "high", "category": "redundancy", "line": DQ, "problem": "Repeats 'data quality'.",
             "action": "rewrite", "rewrite": "Set up data quality tests on partner feeds and alerted owners in Slack."},
            {"severity": "medium", "category": "gap", "line": "", "problem": "No sense of scale for the Snowflake work.",
             "action": "candidate", "ask": "How much data did the Snowflake models process?"},
        ]
        calls = []

        def llm(prompt, **kw):
            calls.append(prompt)
            if len(calls) == 1:
                return fake_llm(flags)(prompt)
            return fake_llm([flags[1]], scores=(72, 80, 55))(prompt)

        out, summary = rv.run(TAILORED, MASTER, jd_text=JD, role="Analytics Engineer", company="Co", keywords=KW,
                              must_have=["Snowflake", "dbt"], report_fn=report_fn, llm=llm)
        self.assertEqual(len(calls), 2)
        self.assertEqual(summary["before"]["interview_probability"], 40)
        self.assertEqual(summary["after"]["interview_probability"], 55)
        self.assertEqual(len(summary["fixed"]), 1)
        self.assertEqual(summary["needs_you"][0]["ask"], "How much data did the Snowflake models process?")
        self.assertEqual(summary["remaining"], [])

    def test_review_failure_leaves_resume_unchanged(self):
        out, summary = rv.run(TAILORED, MASTER, jd_text=JD, role="r", company="c", keywords=KW, must_have=[],
                              report_fn=report_fn, llm=lambda *a, **k: None)
        self.assertIsNone(summary)
        self.assertIs(out, TAILORED)


if __name__ == "__main__":
    unittest.main()
