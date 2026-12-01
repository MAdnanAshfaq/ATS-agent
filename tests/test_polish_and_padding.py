"""Checks for three recruiter red flags on tailored resumes: broken AI edits
(placeholders, debris), heavy redundancy / keyword repetition, and padding
(unbacked skills, inflated wording, overloaded roles)."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

import resume_rules as rr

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


class TestArtifacts(unittest.TestCase):
    def test_placeholders_are_detected(self):
        for text in ("Cut latency by X% with Redis.", "Reduced costs by [metric].", "Served N users daily.",
                     "Shipped the app in X months.", "Managed a $X budget.", "Owner TBD.", "Built ETL jobs..."):
            self.assertTrue(rr._placeholder_hits(text), text)
        for text in ("Led 3x faster deploys on AWS (EKS).", "Ran 25-40 dbt models.", "Fixed N+1 queries in Django.",
                     "Worked on X (Twitter) ads data.", "Owned 100,000+ member feeds."):
            self.assertFalse(rr._placeholder_hits(text), text)

    def test_cleanup_removes_debris_without_changing_facts(self):
        self.assertEqual(rr.clean_text_artifacts("Cut report latency by X% using Redis ."), "Cut report latency using Redis.")
        self.assertEqual(rr.clean_text_artifacts("Built **pipelines** with with Airflow,."), "Built pipelines with Airflow.")
        self.assertEqual(rr.clean_text_artifacts("Owned 100,000+ member feeds; ran 25-40 dbt models."),
                         "Owned 100,000+ member feeds; ran 25-40 dbt models.")

    def test_unfixable_placeholder_falls_back_to_the_real_master_bullet(self):
        tailored = {"summary": "Data Engineer with 5 years in health data. Saved $X per year.", "experience": [
            {"company": "Acme Health", "bullets": [
                "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
                "Rewrote Python ingestion jobs, serving N analysts with Snowflake.",
                "Set up data quality tests on partner feeds and alerted owners in Slack.",
            ]},
            MASTER["experience"][1],
        ]}
        fixed, notes = rr.repair_placeholders(tailored, MASTER)
        self.assertTrue(notes)
        self.assertEqual(fixed["summary"], "Data Engineer with 5 years in health data.")
        self.assertIn("Cut nightly load time from 4 hours to 50 minutes by rewriting Python ingestion jobs.",
                      fixed["experience"][0]["bullets"])
        self.assertEqual(rr.artifact_issues(fixed), [])

    def test_trailing_fragments_and_leaked_labels_are_flagged(self):
        resume = {"experience": [{"company": "Acme", "bullets": [
            "Built dbt models in SQL for claims feeds and", "Keyword: Built Snowflake marts for finance.",
            "Moved reporting to Plan A.",
        ]}]}
        whys = [a["why"] for a in rr.artifact_issues(resume)]
        self.assertEqual(len(whys), 2)


class TestRedundancy(unittest.TestCase):
    def test_keyword_repeated_in_too_many_lines(self):
        resume = {"summary": "Data Engineer using Snowflake.", "experience": [{"company": "Acme", "bullets": [
            "Built Snowflake marts for claims.", "Tuned Snowflake warehouses for cost.",
            "Loaded lab feeds into Snowflake.", "Modeled Snowflake tables with Snowflake streams.",
        ]}]}
        over = {o["keyword"]: o for o in rr.overused_keywords(resume, ["Snowflake", "dbt"], MASTER)}
        self.assertEqual(over["Snowflake"]["count"], 5)
        self.assertTrue(over["Snowflake"]["doubled_in"])
        self.assertNotIn("dbt", over)

    def test_repeated_phrase_and_duplicate_bullets(self):
        resume = {"experience": [{"company": "Acme Health", "bullets": [
            "Built dbt models to support data-driven decisions for claims.",
            "Rewrote ingestion jobs to support data-driven decisions for finance.",
            "Set up tests to support data-driven decisions for partners.",
            "Built dbt models in SQL for claims and lab feeds covering 100,000+ members.",
            "Built dbt models in SQL for claims and lab feeds for 100,000+ members.",
        ]}]}
        self.assertTrue(any("data-driven decisions" in p["phrase"] for p in rr.repeated_phrases(resume, MASTER)))
        self.assertEqual(len(rr.near_duplicate_bullets(resume, MASTER)), 1)
        fixed, dropped = rr.drop_duplicate_bullets(resume, ["dbt"])
        self.assertEqual(len(dropped), 1)
        self.assertEqual(len(fixed["experience"][0]["bullets"]), 4)

    def test_duplicate_is_kept_when_it_alone_carries_a_keyword(self):
        resume = {"experience": [{"company": "Acme", "bullets": [
            "Built dbt models in SQL for claims and lab feeds covering members.",
            "Built dbt models in SQL for claims and lab feeds covering members on Snowflake.",
            "Set up data quality tests on partner feeds.",
        ]}]}
        _, dropped = rr.drop_duplicate_bullets(resume, ["Snowflake"])
        self.assertEqual(dropped, [])


class TestPadding(unittest.TestCase):
    def test_unbacked_skills_are_capped_and_off_job_ones_dropped(self):
        jd_kws = ["Snowflake", "Airflow", "Kafka", "Looker", "Tableau", "Terraform", "Kubernetes", "Go"]
        resume = {"summary": "", "experience": [{"company": "Acme", "bullets": ["Built Snowflake marts in SQL."]}],
                  "skills": ["SQL", "Python", "Snowflake"] + jd_kws[1:] + ["Rust"]}
        self.assertIn("Rust", rr.unevidenced_skills(MASTER, resume))
        kept, dropped = rr.cap_unevidenced_skills(resume, MASTER, jd_kws)
        self.assertIn("Rust", dropped)                      # neither the master nor the job has it
        self.assertIn("SQL", kept)                          # master skill
        self.assertIn("Snowflake", kept)                    # backed by a bullet
        self.assertEqual(len([s for s in kept if s in jd_kws[1:]]), rr.MAX_UNEVIDENCED_SKILLS)
        self.assertIn("Go", dropped)                        # lowest-priority unbacked keyword

    def test_inflated_wording_and_years(self):
        resume = {"summary": "Data Engineer with 12+ years and deep expertise in Snowflake.", "experience": [
            {"company": "Acme", "bullets": ["Built marts with a proven track record of quality."]}]}
        whys = " | ".join(i["why"] for i in rr.inflated_claims(resume, MASTER))
        self.assertIn("deep expertise", whys)
        self.assertIn("proven track record", whys)
        self.assertIn("12 years", whys)
        self.assertEqual(rr.inflated_claims({"summary": "Data Engineer with 5 years in health data."}, MASTER), [])

    def test_old_role_overloaded_with_new_tools(self):
        resume = {"experience": [MASTER["experience"][0], {"company": "Shopco", "bullets": [
            "Wrote SQL reports in Looker and Tableau on Snowflake.", "Automated exports with Airflow and Kafka.",
        ]}]}
        over = rr.overloaded_roles(MASTER, resume, ["Looker", "Tableau", "Snowflake", "Airflow", "Kafka", "SQL"])
        self.assertEqual([o["company"] for o in over], ["Shopco"])
        self.assertNotIn("SQL", over[0]["keywords"])        # the master already shows SQL


class TestNoFalsePositivesOnTheMaster(unittest.TestCase):
    def test_master_against_itself_is_clean(self):
        self.assertEqual(rr.artifact_issues(MASTER), [])
        self.assertEqual(rr.near_duplicate_bullets(MASTER, MASTER), [])
        self.assertEqual(rr.repeated_phrases(MASTER, MASTER), [])
        self.assertEqual(rr.unevidenced_skills(MASTER, MASTER), [])
        self.assertEqual(rr.inflated_claims(MASTER, MASTER), [])
        self.assertEqual(rr.overloaded_roles(MASTER, MASTER, ["SQL", "Python", "dbt"]), [])


if __name__ == "__main__":
    unittest.main()
