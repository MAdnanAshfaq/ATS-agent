"""Keyword score the way resume match tools count it: requirements, not words."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

from ats_scoring import score_text
import llm_matcher

JD = """Analytics Engineer
We pull data from HubSpot into one platform.
Requirements
Strong SQL and Python.
Hands-on dbt and a cloud warehouse.
Experience with a modern BI tool (Metabase, Hex, Looker or Tableau).
Nice to haves:
Airbyte or another ingestion tool (ex: Apache Airflow, Dagster)
"""
KW = ["SQL", "Python", "dbt", "Metabase", "Hex", "Looker", "Tableau", "HubSpot", "Airbyte", "Apache Airflow", "Dagster"]


class TestWeightedScore(unittest.TestCase):
    def test_literal_without_jd_is_unchanged(self):
        r = score_text("SQL and Python", ["SQL", "Python", "dbt", "Airflow"])
        self.assertEqual(r["score"], 50)

    def test_choices_count_once_and_any_one_meets_them(self):
        r = score_text("SQL, Python, dbt and Tableau dashboards.", KW, JD)
        self.assertIn(["Metabase", "Hex", "Looker", "Tableau"], [q["terms"] for q in r["requirements"]])
        self.assertNotIn("Looker", r["missing"])                  # the BI requirement is met by Tableau
        self.assertIn("Looker", r["alternatives_covered"])
        # 4 required met; HubSpot (company context) and the ingestion choice are preferred and missing.
        self.assertEqual(r["score"], round(100 * 4 / 5))

    def test_alias_counts_and_is_reported(self):
        r = score_text("SQL, Python, dbt, Tableau, Airflow.", KW, JD)
        self.assertIn("Apache Airflow", r["alias_only"])
        self.assertNotIn("Apache Airflow", r["missing"])

    def test_missing_required_weighs_more_than_preferred(self):
        no_bi = score_text("SQL, Python, dbt, HubSpot.", KW, JD)["score"]
        no_pref = score_text("SQL, Python, dbt, Tableau.", KW, JD)["score"]
        self.assertGreater(no_pref, no_bi)

    def test_analyze_reports_projected_score_after_tailoring(self):
        r = llm_matcher._keyword_result(KW, JD, {"skills": ["SQL", "Python", "dbt"], "experience": []})
        self.assertEqual(r["projected_score"], 100)
        self.assertLess(r["score"], 100)
        self.assertEqual(r["score_method"], "weighted_requirements")

    def test_competency_filter_rejects_headings_and_sentences(self):
        jd = "Model the business.\nShip like an engineer.\nA working grasp of data governance and observability."
        self.assertTrue(llm_matcher._is_competency("data governance", jd))
        self.assertFalse(llm_matcher._is_competency("Model the business", jd))
        self.assertFalse(llm_matcher._is_competency("tests, monitoring, and alerting", jd))
        self.assertFalse(llm_matcher._is_competency("Own metric and data governance across the company", jd))


if __name__ == "__main__":
    unittest.main()
