"""Why tailored resumes were rejected: lost evidence, forced practice words,
padded Skills, inflated years. These guard the fixes."""
import unittest

import resume_rules as rr

MASTER = {
    "summary": "Data Engineer with 5 years building healthcare lakehouses.",
    "skills": ["Microsoft Azure", "Microsoft Purview", "Apache Spark", "PySpark", "dbt", "Power BI"],
    "experience": [
        {"title": "Senior Data Engineer", "company": "Strive", "dates": "2021 - Present", "bullets": [
            "Built gold marts in Spark SQL for risk stratification and total cost of care, serving 10+ payor partners.",
            "Modeled Power BI Direct Lake semantic models with row-level security for health-system partners.",
            "Worked with stakeholders to turn report requests into governed gold tables.",
            "Transformed 20-40 partner EHR, claims and lab feeds from silver to gold in PySpark.",
        ]},
        {"title": "Data Engineer", "company": "Cornerstone", "dates": "2019 - 2021", "bullets": [
            "Created 25-40 production dbt models with tests running on pull requests.",
            "Built Algolia indexing jobs serving search under 200 ms.",
        ]},
    ],
}


def tailored(strive, corner):
    return {"summary": MASTER["summary"], "skills": list(MASTER["skills"]),
            "experience": [dict(MASTER["experience"][0], bullets=strive),
                           dict(MASTER["experience"][1], bullets=corner)]}


class LostEvidence(unittest.TestCase):
    def test_dropped_bullets_are_found_and_restored(self):
        final = tailored(MASTER["experience"][0]["bullets"][:2], ["Created dbt models."])
        lost = rr.dropped_master_bullets(MASTER, final)
        self.assertEqual({d["company"] for d in lost}, {"Strive", "Cornerstone"})
        out, notes = rr.restore_dropped_master_bullets(final, MASTER, ["dbt"], [], [])
        self.assertTrue(notes)
        self.assertEqual(rr.dropped_master_bullets(MASTER, out), [])

    def test_converted_bullet_counts_as_kept(self):
        final = tailored([
            "Built Spark SQL gold marts for risk stratification and total cost of care, serving 10+ payor partners.",
            "Modeled Power BI Direct Lake semantic models with row-level security for health-system partners.",
            "Partnered with stakeholders to turn report requests into governed gold tables.",
            "Transformed 20-40 partner EHR, claims and lab feeds from silver to gold with PySpark.",
        ], MASTER["experience"][1]["bullets"])
        self.assertEqual(rr.dropped_master_bullets(MASTER, final), [])


class MultiSentenceMasterBullet(unittest.TestCase):
    def test_only_lost_sentence_is_restored(self):
        master = {"experience": [{"company": "A", "bullets": [
            "Used Delta Lake MERGE for change-data updates on late HR files. Scheduled Databricks Jobs with daily "
            "freshness checks and failure alerts.", "Built Algolia indexing jobs serving search under 200 ms."]}]}
        final = {"experience": [{"company": "A", "bullets": [
            "Executed Delta Lake MERGE for change-data updates on late HR files."]}]}
        out, _ = rr.restore_dropped_master_bullets(final, master, [], [], [])
        bullets = out["experience"][0]["bullets"]
        self.assertEqual(sum("MERGE" in b for b in bullets), 1)
        self.assertTrue(any(b.startswith("Scheduled Databricks Jobs") for b in bullets))
        self.assertTrue(any("Algolia" in b for b in bullets))


class PracticesAreNotForced(unittest.TestCase):
    JD = ("Requirements:\n- Python and Spark\n- documentation\n- code review\n- observability\n"
          "- metric governance\n- CI\n- data governance\n")

    def test_only_top_unshown_concepts_stay_must_have(self):
        kws = ["Python", "documentation", "code review", "observability", "metric governance", "data governance"]
        t = rr.split_keyword_tiers(kws, self.JD, master_text="Python, Spark pipelines")
        forced = [k for k in t["must_have"] if k != "Python"]
        self.assertLessEqual(len(forced), rr.MAX_FORCED_CONCEPTS)
        self.assertTrue(t["show_in_work"])
        self.assertFalse(set(t["show_in_work"]) & set(t["nice_to_have"]))

    def test_named_protocol_is_a_tool(self):
        self.assertTrue(rr.is_tool_keyword("Model Context Protocol servers"))
        self.assertFalse(rr.is_tool_keyword("data modeling"))


class ThemesNeedEvidence(unittest.TestCase):
    def test_mentoring_not_in_master_is_unsupported(self):
        self.assertEqual(rr.unsupported_themes(MASTER, ["Mentoring and technical leadership"]),
                         ["Mentoring and technical leadership"])
        self.assertEqual(rr.unsupported_themes(MASTER, ["Mentoring and technical leadership"], "Mentored 2 juniors"), [])


class SkillsKeepTheCandidate(unittest.TestCase):
    def test_master_skills_beat_the_other_options_of_a_met_choice(self):
        # "Hex, Sigma or Metabase": one option is enough; listing the rest is padding.
        skills = ["Hex", "Sigma", "Metabase"] + MASTER["skills"]
        out = rr.cap_skills(skills, ["Hex", "Sigma", "Metabase", "dbt"], "dbt models", limit=7, master=MASTER,
                            protected=["Hex"], extra_choices=["Sigma", "Metabase"])
        for s in MASTER["skills"]:
            self.assertIn(s, out)
        self.assertIn("Hex", out)
        self.assertEqual(len(out), 7)

    def test_job_tool_beats_a_skill_the_job_does_not_ask_for(self):
        # A tailored Skills list trims the candidate's off-topic skills before the
        # posting's own tools (GitHub was crowded out by Algolia and OData).
        master = {"skills": ["Python", "dbt", "Algolia", "OData"]}
        out = rr.cap_skills(["Python", "dbt", "Algolia", "OData", "GitHub"], ["Python", "dbt", "GitHub"],
                            "Python dbt", limit=4, master=master)
        self.assertIn("GitHub", out)
        self.assertNotIn("OData", out)

    def test_protected_required_tool_stays(self):
        out = rr.cap_skills(["Snowflake"] + MASTER["skills"], ["Snowflake"], "", limit=3, master=MASTER,
                            protected=["Snowflake"])
        self.assertIn("Snowflake", out)


class YearsAreAFact(unittest.TestCase):
    def test_summary_years_match_master(self):
        out, notes = rr.restore_summary_years({"summary": "Data Engineer with 8+ years of Spark."}, MASTER)
        self.assertIn("5+ years", out["summary"])
        self.assertTrue(notes)

    def test_matching_years_untouched(self):
        final = {"summary": "Data Engineer with 5 years of Spark."}
        self.assertEqual(rr.restore_summary_years(final, MASTER), (final, []))


if __name__ == "__main__":
    unittest.main()
