"""Strict job-description skill extraction: every skill the job asks for, in the
posting's own spelling, and nothing that is not a skill."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

import jd_skills as js

ONESIX = """Job Description & Responsibilities
The Senior Lead Engineer at OneSix works with clients to refine BI strategies.
Manage cloud-based data platforms (AWS, Azure, GCP) and data warehousing solutions (Snowflake)
Implement and optimize BI solutions using Power BI, Tableau, Looker, or similar tools.
Establish and enforce BI best practices, including data governance, security, and documentation.
Experience, Qualification, & Skills
Bachelor's or Master's degree in Computer Science, Data Science, or a related field.
Expert-level proficiency in SQL, data modeling, and ETL development.
Strong programming skills in Python, R, or other scripting languages for data automation.
Familiarity with data pipeline orchestration tools (Airflow, dbt, or similar).
Knowledge of version control (Git) and CI/CD for data workflows.
Compensation / Benefits
Company-paid medical, vision, dental, and wellness benefits
OneSix provides equal employment opportunities to all employees."""

COINBASE = """Coinbase is building the future of finance, with one place to trade crypto and equities.
What you'll do:
Build and maintain ETL/ELT pipelines in dbt and Airflow that load source data into Snowflake.
Design modular data models (star and snowflake schemas) for business domains.
Required Skills and Experience:
Familiarity with version-controlled workflows in GitHub, including pull requests and CI/CD."""


class ScanTest(unittest.TestCase):
    def test_finds_every_skill_the_job_names_in_its_spelling(self):
        found = js.scan(ONESIX, "https://www.onesixsolutions.com/")
        for k in ("AWS", "Azure", "GCP", "Snowflake", "Power BI", "Tableau", "Looker", "SQL", "Python", "R",
                  "Airflow", "dbt", "Git", "CI/CD", "data governance", "data modeling", "version control"):
            self.assertIn(k, found)
        # Never a renamed form the posting does not use.
        for k in ("Microsoft Azure", "Apache Airflow", "Google Cloud (GCP)"):
            self.assertNotIn(k, found)

    def test_degree_line_benefits_and_company_intro_are_not_skills(self):
        found = js.scan(ONESIX, "https://www.onesixsolutions.com/")
        self.assertNotIn("Data Science", found)          # from the degree line
        cb = js.scan(COINBASE, "Coinbase")
        self.assertFalse([k for k in cb if "crypto" in k.lower()])

    def test_shared_head_gives_both_skills_and_the_warehouse_stays_separate(self):
        found = js.scan(COINBASE, "Coinbase")
        self.assertIn("star schemas", found)
        self.assertIn("snowflake schemas", found)
        self.assertIn("Snowflake", found)                 # the warehouse, named on its own
        self.assertIn("pull requests", found)

    def test_one_line_posting_with_a_salary_sentence_is_still_read(self):
        one_line = ("About Acme Acme builds software. Requirements: experience with Kafka, Redshift and "
                    "PostgreSQL. Strong SQL and data modeling. The base salary range is $150,000-$180,000.")
        found = js.scan(one_line, "Acme")
        for k in ("Kafka", "Redshift", "PostgreSQL", "SQL", "data modeling"):
            self.assertIn(k, found)

    def test_ambiguous_short_words_only_in_a_list(self):
        self.assertIn("R", js.scan("Requirements\nPython, R, or SQL for analysis."))
        self.assertNotIn("R", js.scan("Requirements\nWork with the R&D team on reporting."))
        self.assertNotIn("Workday", js.scan("Requirements\nAvailable on workdays for support."))


class VetTest(unittest.TestCase):
    def test_ai_terms_are_gated(self):
        ai = ["OneSix", "Microsoft Azure", "Apache Airflow", "Google Cloud (GCP)", "star", "technical",
              "data solutions", "pipeline support", "visualization layers", "Python scripts", "BI strategy"]
        out = js.finalize(ai, ONESIX + "\n" + COINBASE, "https://www.onesixsolutions.com/", add_scanned=False)
        self.assertIn("Azure", out)            # the posting's spelling, not "Microsoft Azure"
        self.assertIn("Airflow", out)
        self.assertIn("GCP", out)
        for junk in ("OneSix", "star", "technical", "data solutions", "pipeline support", "visualization layers",
                     "Python scripts", "Microsoft Azure", "Apache Airflow", "Google Cloud (GCP)"):
            self.assertNotIn(junk, out)

    def test_company_products_in_an_our_sentence_are_dropped(self):
        jd = ("Requirements\nOur teams have built platforms such as SchoolTool and ClearTrack.\n"
              "Experience with Matillion and Snowflake.")
        out = js.finalize(["SchoolTool", "ClearTrack", "Matillion", "Snowflake"], jd, "Mindex")
        self.assertEqual([k for k in out if k in ("SchoolTool", "ClearTrack")], [])
        self.assertIn("Matillion", out)

    def test_joined_phrase_becomes_each_skill(self):
        out = js.finalize(["star and snowflake schemas"], COINBASE, "Coinbase", add_scanned=False)
        self.assertEqual(out, ["star schemas", "snowflake schemas"])

    def test_term_not_in_the_posting_is_dropped(self):
        self.assertIsNone(js.vet("Kubernetes", "Requirements\nPython and SQL.", ""))


class SkillsCleanerKeepsSpellingTest(unittest.TestCase):
    def test_no_renaming_but_duplicates_merge(self):
        from skills_cleaner import clean_technical_skills_list
        out = clean_technical_skills_list(["Azure", "Airflow", "GCP", "Microsoft Azure"])
        self.assertEqual(out, ["Azure", "Airflow", "GCP"])


if __name__ == "__main__":
    unittest.main()
