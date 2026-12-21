"""Skills must survive the section reader, whatever headings a posting uses, and
the skills the master resume already has must reach the pipeline.

Each posting below is shortened from a real one the reader used to empty out."""
import os
import queue
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest
from unittest.mock import patch

import jd_skills as js
import llm_matcher as m

RESUME = {"name": "Sam", "skills": ["Python", "SQL", "ETL", "ELT", "ADF", "R"], "education": [{"degree": "BS"}],
          "experience": [{"title": "Data Engineer", "company": "Acme", "dates": "2019 - Present",
                          "bullets": ["Built Python jobs."]}]}


class SectionReaderTest(unittest.TestCase):
    def has(self, jd, *skills, company=""):
        found = js.scan(jd, company)
        for k in skills:
            self.assertIn(k, found)
        return found

    def test_experience_sentence_is_not_a_heading(self):
        self.has("Enforce data governance and quality standards.\nLead code reviews.\n"
                 "Advanced proficiency in Python, PySpark, and SQL.\nStrong experience with AWS.\n"
                 "Experience leading technical initiatives.\nExperience working in Agile environments.",
                 "data governance", "Python", "PySpark", "SQL", "AWS", "Agile")

    def test_requirements_above_the_only_known_heading_are_kept(self):
        self.has("Build pipelines in Databricks and Unity Catalog.\nStrong SQL and Python.\n"
                 "Experience with orchestration tooling such as dbt.\nPreferred skills:\nGitHub Copilot, Kafka",
                 "Databricks", "Unity Catalog", "SQL", "Python", "dbt", "Kafka")

    def test_a_salary_line_does_not_end_the_job(self):
        self.has("About the role\nSalary range: $85,000-90,000 plus bonus\n"
                 "Publish Power BI datasets using DAX.\nBenefits include:\nPaid time off\n"
                 "Develop solutions using Databricks and dbt.", "Power BI", "DAX", "Databricks", "dbt")

    def test_other_jobs_and_the_apply_form_are_not_read(self):
        jd = "\n".join(["Data Engineer", "Requirements"] + ["Strong SQL and Python."] * 8)
        for tail in ("Similar jobs\nExperience with Kafka and Scala.", "First Name\nLinkedIn Profile\nExperience with Kafka"):
            found = self.has(jd + "\n" + tail, "SQL", "Python")
            self.assertFalse({"Kafka", "Scala"} & set(found))

    def test_degree_line_keeps_the_experience_half_and_ms_sql_is_not_a_degree(self):
        self.has("Requirements\nBachelor's degree in Computer Science and 5+ years with Snowflake and Kafka.\n"
                 "Migrate workloads from MS SQL in one platform to BigQuery.", "Snowflake", "Kafka", "BigQuery")

    def test_everyday_words_are_not_tools(self):
        found = js.scan("Requirements\nWork with the rest of the team, and excel in, react to, and go beyond.\nSpark\nSQL")
        self.assertFalse({"rest", "excel", "react", "go"} & {k.lower() for k in found})
        self.assertIn("Spark", found)
        self.assertIn("SQL", found)

    def test_company_intro_tools_stay_out(self):
        found = js.scan("Acme pulls data from HubSpot into one platform.\nRequirements\nStrong SQL.", "Acme")
        self.assertEqual(found, ["SQL"])

    def test_form_fields_are_not_skills(self):
        jd = "Requirements\nStrong SQL.\nLinkedIn Profile\nQualifications"
        self.assertEqual(js.finalize(["LinkedIn", "Qualifications", "SQL"], jd), ["SQL"])

    def test_other_professions_without_the_ai(self):
        jd = ("Requirements\nExperience with wound care, IV therapy, and electronic health records.\n"
              "Knowledge of infection control and discharge planning.")
        res = m._local_matcher_fallback(jd, {"skills": ["Wound care"]})
        self.assertIn("wound care", res["matching_keywords"])
        for k in ("IV therapy", "infection control", "discharge planning"):
            self.assertIn(k, res["missing_keywords"])


class ExistingInMasterTest(unittest.TestCase):
    ANALYSIS = {"matching_keywords": ["Python", "SQL", "Azure Data Factory"], "missing_keywords": ["Kafka", "Azure", "C"]}

    def test_other_names_for_a_skill_count_as_shown(self):
        r = m._keyword_result(["Azure Data Factory", "ETL/ELT", "Kafka"],
                              "Requirements\nAzure Data Factory, ETL/ELT and Kafka.", RESUME)
        self.assertEqual(set(r["matching_keywords"]), {"Azure Data Factory", "ETL/ELT"})
        self.assertEqual(r["missing_keywords"], ["Kafka"])

    def test_ticked_chips_keep_the_matches_and_the_spelling(self):
        have, lack = m.keywords_for_run("Kafka, Azure, C", self.ANALYSIS, RESUME)
        self.assertEqual(have, ["Python", "SQL"])
        # Shown only as "ADF": still to be written the way the posting spells it.
        self.assertEqual(lack, ["Azure Data Factory", "Kafka", "Azure", "C"])

    def test_unticked_stays_out_but_typed_keywords_add_to_the_job(self):
        self.assertNotIn("Azure", m.keywords_for_run("Kafka", self.ANALYSIS, RESUME)[1])
        lack = m.keywords_for_run("Terraform", self.ANALYSIS, RESUME, reviewed=False)[1]
        for k in ("Terraform", "Kafka", "Azure"):
            self.assertIn(k, lack)

    def test_the_pipeline_scores_and_writes_with_both_lists(self):
        import app
        seen, q = {}, queue.Queue()

        def stop(**kw):
            seen.update(kw)
            raise RuntimeError("stop after the keyword step")

        jd = "Requirements\nStrong Python and SQL. Experience with Kafka and Azure Data Factory. " * 2
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                patch("agent.load_base_resume", return_value=RESUME), \
                patch("danis_engine.execute_danis_engine_pipeline", side_effect=stop), \
                patch.object(app, "get_cached_analysis_entry", return_value=dict(self.ANALYSIS, jd_text=jd)), \
                patch.object(app.db_layer, "is_db_available", return_value=False):
            app._execute_agent_pipeline("t", "Manual Job Description", "Kafka", True, 1, "", q, direct_jd_text=jd,
                                        user_resume_path=os.path.join(tmp, "r.json"), user_output_dir=tmp,
                                        user_settings={}, keywords_reviewed=True)
        self.assertEqual(seen.get("missing_keywords"), ["Azure Data Factory", "Kafka"])
        self.assertEqual(set(seen["target_keywords"]), {"Python", "SQL", "Azure Data Factory", "Kafka"})


if __name__ == "__main__":
    unittest.main()
