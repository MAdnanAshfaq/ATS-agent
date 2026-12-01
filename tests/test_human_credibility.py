"""Checks that catch the 'bluffing / AI-stuffed / not human' patterns in a
tailored resume. Cases come from a real generated resume that read as invented."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

import resume_rules as rr

MASTER = {"experience": [
    {"company": "Strive Health", "title": "Senior Data Engineer", "dates": "2021 - 2026", "bullets": [
        "Own silver-to-gold transforms for 20-40 partner EHR, claims, and lab feeds covering 100,000+ CKD/ESKD members.",
        "Build gold marts in Spark SQL and Warehouse T-SQL for risk stratification, hospitalization, and total cost of care.",
        "Apply row-level security on Fabric Warehouse and Power BI semantic models for 10+ payor and health-system partners.",
    ]},
    {"company": "Cornerstone OnDemand", "title": "Junior Data Engineer", "dates": "2018 - 2021", "bullets": [
        "Built 25-40 production dbt models in SQL with incremental logic and automated tests running on pull requests.",
        "Built Algolia indexing jobs on curated course, skills, and people tables, serving search under 200 ms.",
    ]},
]}

TAILORED = {"summary": "Senior Data Engineer with 8 years, now focused on analytics engineering.", "experience": [
    {"company": "Strive Health", "bullets": [
        "Apply row-level security on Fabric Warehouse and Power BI semantic models for 10+ payor and health-system partners.",
        "Built gold marts for risk stratification and total cost of care as tested dbt models on Snowflake.",
        "Supported the data engineering group on Fivetran connector setup and Snowflake configuration.",
        "Participated in code reviews and leveraged GitHub Copilot and Claude for analytics engineering tasks.",
    ]},
    {"company": "Cornerstone OnDemand", "bullets": [
        "Built 25-40 production dbt models in SQL with incremental logic and automated tests running on pull requests.",
        "Integrated ERP systems like SAP and project-based platforms like Oracle to unify enterprise reporting data.",
    ]},
]}


class TestHumanCredibility(unittest.TestCase):
    def test_company_name_and_boilerplate_are_not_themes(self):
        jd = ("Harbor Compliance is launching its first data platform.\nKey Responsibilities\n"
              "Build tested dbt models.\nAdd monitoring and alerting.\n"
              "Equal Opportunity Statement\nHarbor Compliance is an equal opportunity employer and does not discriminate.\n"
              "Harbor Compliance helps businesses with entity compliance, licensing and privacy.")
        self.assertIn("Security and compliance", rr.extract_core_themes(jd))
        self.assertNotIn("Security and compliance", rr.extract_core_themes(jd, company="Harbor Compliance"))

    def test_invented_bullets_are_flagged_and_rewrites_are_not(self):
        flagged = {u["bullet"][:20] for u in rr.ungrounded_bullets(MASTER, TAILORED)}
        self.assertIn("Supported the data e", flagged)
        self.assertIn("Integrated ERP syste", flagged)
        self.assertNotIn("Built gold marts for", flagged)   # a real master bullet, re-angled
        self.assertNotIn("Apply row-level secu", flagged)
        self.assertEqual(rr.ungrounded_bullets(MASTER, MASTER), [])

    def test_dropped_real_numbers_are_reported(self):
        lost = {d["company"]: d["numbers"] for d in rr.dropped_master_numbers(MASTER, TAILORED)}
        self.assertIn("100,000+", lost["Strive Health"])
        self.assertIn("200", lost["Cornerstone OnDemand"])

    def test_vague_filler_is_flagged(self):
        whys = {v["bullet"][:12]: v["why"] for v in rr.vague_bullets(TAILORED)}
        self.assertIn("Supported th", whys)
        self.assertIn("Participated", whys)
        self.assertIn("Integrated E", whys)

    def test_copied_job_posting_text_is_flagged(self):
        jd = "Build and maintain clean, tested, documented dbt models in Snowflake, organized in clear staging, intermediate, and mart layers."
        copy = {"experience": [{"company": "Strive Health", "bullets": [
            "Designed clean dbt models in Snowflake organized into clear staging, intermediate, and gold mart layers."]}]}
        self.assertEqual(len(rr.copied_jd_phrases(copy, jd, MASTER)), 1)
        self.assertEqual(rr.copied_jd_phrases(MASTER, jd), [])

    def test_mixed_tense_roles_are_normalised_to_past(self):
        self.assertEqual(rr.mixed_tense_roles(TAILORED), ["Strive Health"])
        fixed = rr.normalize_tense(TAILORED)
        self.assertTrue(fixed["experience"][0]["bullets"][0].startswith("Applied row-level security"))
        self.assertEqual(rr.mixed_tense_roles(fixed), [])
        two = {"experience": [{"company": "X", "bullets": ["Built the lakehouse. Share on-call and run triage."]}]}
        self.assertEqual(rr.normalize_tense(two)["experience"][0]["bullets"][0],
                         "Built the lakehouse. Shared on-call and run triage.")

    def test_trimming_keeps_real_work_over_generic_keyword_bullets(self):
        final = {"summary": "", "experience": [{"company": "Cornerstone OnDemand", "bullets": [
            "Built Algolia indexing jobs on curated course, skills, and people tables, serving search under 200 ms.",
            "Partnered with stakeholders to deliver dbt and Tableau dashboards for reliable metrics.",
            "Built 25-40 production dbt models in SQL with incremental logic and automated tests running on pull requests.",
            "Used Tableau and dbt to translate requirements into reliable self-service metrics for stakeholders.",
            "Applied dbt and Tableau to model and visualize metrics for business stakeholders.",
        ]}]}
        master = {"experience": [MASTER["experience"][1]]}
        out, dropped = rr.trim_bullets(final, master, ["dbt", "Tableau"], [], [])
        kept = out["experience"][0]["bullets"]
        self.assertTrue(any(b.startswith("Built Algolia") for b in kept))
        self.assertTrue(all("Algolia" not in d for d in dropped))


class TestFactsStayTrue(unittest.TestCase):
    def test_tool_swap_is_flagged_but_additions_are_not(self):
        master = {"skills": ["dbt", "SQL"], "experience": [{"company": "A", "bullets": [
            "Built 25-40 production dbt models in SQL with incremental logic and automated tests on pull requests."]}]}
        swapped = {"experience": [{"company": "A", "bullets": [
            "Created 25-40 production models in Python with incremental logic and automated tests on pull requests."]}]}
        added = {"experience": [{"company": "A", "bullets": [
            "Built 25-40 production dbt models in SQL on Snowflake with incremental logic and automated tests on pull requests."]}]}
        sw = rr.swapped_tools(master, swapped, ["Python", "Snowflake"])
        self.assertEqual(len(sw), 1)
        self.assertEqual(set(sw[0]["removed"]), {"dbt", "SQL"})
        self.assertEqual(rr.swapped_tools(master, added, ["Python", "Snowflake"]), [])

    def test_summary_must_not_claim_an_unheld_title(self):
        m = {"experience": [{"title": "Registered Nurse"}]}
        self.assertEqual(rr.summary_claims_unheld_title("Nurse Manager with 9 years leading units.", "Nurse Manager", m),
                         "Registered Nurse")
        self.assertEqual(rr.summary_claims_unheld_title(
            "Registered Nurse with 9 years, focused on moving into nurse management.", "Nurse Manager", m), "")

    def test_ranges_count_as_one_number(self):
        self.assertEqual(rr.bullets_with_too_many_numbers(
            {"experience": [{"bullets": ["Owned 20-40 feeds covering 100,000+ members."]}]}), [])


class TestKeywordTiersAnyProfession(unittest.TestCase):
    def test_alternatives_need_only_one(self):
        jd = ("Requirements\nExperience with a modern BI tool (Metabase, Hex, Looker or Tableau).\n"
              "Strong SQL.\nNice to haves:\nAirflow or Dagster")
        t = rr.split_keyword_tiers(["Metabase", "Hex", "Looker", "Tableau", "SQL", "Airflow", "Dagster"], jd,
                                   master_text="Built Tableau dashboards")
        self.assertEqual(t["must_have"], ["Tableau"])            # the one the candidate has
        self.assertEqual(t["skills_only"], ["SQL"])              # required, but not shown: Skills only
        self.assertNotIn("Airflow", t["must_have"])              # "Nice to haves" heading (plural)

    def test_nurse_and_examples_and_company_context(self):
        jd = ("Mercy Health runs its records on Epic.\nRequirements\nCharting in Epic or Cerner.\n"
              "Office tools (e.g., Excel, Word).\nBLS certification.")
        t = rr.split_keyword_tiers(["Epic", "Cerner", "Excel", "Word", "BLS"], jd, master_text="Charted in Cerner")
        self.assertIn("Cerner", t["must_have"])
        self.assertIn("BLS", t["unheld_credentials"])            # never claimed unless listed
        self.assertNotIn("BLS", t["must_have"] + t["nice_to_have"])
        self.assertTrue({"Epic", "Excel", "Word"} <= set(t["nice_to_have"]))

    def test_llm_json_with_trailing_data_parses(self):
        import json
        from danis_engine import _clean_json
        self.assertEqual(json.loads(_clean_json('[{"a": 1}]\n{"b": 2}')), [{"a": 1}])
        self.assertEqual(json.loads(_clean_json('```json\n{"x": [1]}\n```\nDone.')), {"x": [1]})


if __name__ == "__main__":
    unittest.main()
