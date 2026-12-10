"""Recruiter skim checks: duties instead of impact, missing scale, flat
hierarchy, junior tone, keyword-dense lines. Detected by the report, fixed by
the shared rule pass where that needs no new facts, and handed to the review
(or the candidate) where it does."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import unittest

import recruiter_review as rv
import resume_rules as rr
from resume_report import build_resume_report

MASTER = {"skills": ["SQL", "Python", "dbt"], "experience": [
    {"company": "Acme", "title": "Senior Data Engineer", "dates": "2021 - Present", "bullets": [
        "Maintain runbooks and on-call rotation for nightly loads.",
        "Built dbt models in SQL for claims feeds.",
        "Designed the Python ingestion framework that cut nightly load time from 4 hours to 50 minutes for 30 feeds.",
    ]},
]}


def resume(bullets, role_title="Senior Data Engineer"):
    return {"summary": "Senior Data Engineer with 5 years building data pipelines in SQL and dbt.",
            "skills": ["SQL", "Python", "dbt"],
            "experience": [{"company": "Acme", "title": role_title, "dates": "2021 - Present", "bullets": bullets}]}


class TestDetection(unittest.TestCase):
    def test_duties_without_result_are_task_focused(self):
        g = rr.impact_gaps(resume(["Built pipelines in Python.", "Wrote SQL queries.",
                                   "Maintained dbt models."]), MASTER)[0]
        self.assertEqual(len(g["task_only"]), 3)
        self.assertEqual(len(g["no_scale"]), 3)
        self.assertTrue(rr.has_outcome("Cut nightly load time from 4 hours to 50 minutes."))
        self.assertTrue(rr.has_outcome("Built row-level security so 10+ partners see only their own members."))

    def test_weak_openers_and_senior_tone(self):
        r = resume(["Helped with dbt model migration.", "Worked on Python ingestion jobs.",
                    "Responsible for maintaining SQL reports.", "Built claims marts."])
        self.assertEqual(len(rr.weak_tone_bullets(r)), 3)
        self.assertIsNotNone(rr.seniority_tone_gap(r, "Senior Analytics Engineer"))
        self.assertIsNone(rr.seniority_tone_gap(r, "Analytics Engineer"))

    def test_buried_strength_is_flagged_and_reordered(self):
        r = resume(["Maintained runbooks and on-call rotation for nightly loads.", "Built dbt models in SQL for claims feeds.",
                    "Designed the Python ingestion framework that cut nightly load time from 4 hours to 50 minutes."])
        self.assertTrue(rr.flat_hierarchy_roles(r))
        out, notes = rr.order_bullets_by_strength(r)
        self.assertTrue(out["experience"][0]["bullets"][0].startswith("Designed"))
        self.assertTrue(out["experience"][0]["bullets"][-1].startswith("Maintained"))
        self.assertTrue(notes)

    def test_keyword_dense_line(self):
        kws = ["SQL", "Python", "dbt", "Airflow", "Snowflake"]
        r = resume(["Built dbt models in SQL and Python on Snowflake with Airflow for claims feeds."])
        self.assertTrue(rr.keyword_dense_lines(r, kws, MASTER))

    def test_report_names_all_five(self):
        r = resume(["Maintained runbooks and on-call rotation for nightly loads.", "Helped with dbt models.",
                    "Worked on Python ingestion jobs.",
                    "Designed the Python ingestion framework that cut nightly load time from 4 hours to 50 minutes."])
        rep = build_resume_report(r, MASTER, ["SQL", "Python", "dbt"], "Senior Data Engineer")
        cats = {f["category"] for f in rep["findings"]}
        for c in ("impact", "tone", "hierarchy"):
            self.assertIn(c, cats)
        self.assertIn("impact", rep)


class TestFixes(unittest.TestCase):
    def test_duty_phrase_becomes_active_without_upgrading_claim(self):
        out, _ = rr.strengthen_openers(resume(["Responsible for maintaining SQL reports for finance.",
                                               "Helped with dbt model migration."]), None)
        bl = out["experience"][0]["bullets"]
        self.assertEqual(bl[0], "Maintained SQL reports for finance.")
        self.assertEqual(bl[1], "Helped with dbt model migration.")   # participation is not turned into ownership

    def test_master_ownership_verb_is_restored(self):
        out, _ = rr.strengthen_openers(resume(["Worked on the Python ingestion framework that cut nightly load "
                                               "time from 4 hours to 50 minutes for 30 feeds."]), MASTER)
        self.assertTrue(out["experience"][0]["bullets"][0].startswith("Designed the Python ingestion framework"))

    def test_review_rejects_invented_ownership_and_accepts_told_numbers(self):
        mb = MASTER["experience"][0]["bullets"]
        why = rv._line_problems("Led the dbt model build in SQL for claims feeds.", "Helped build dbt models in SQL for claims feeds.",
                                "bullet", mb, MASTER, "", ["SQL", "dbt"])
        self.assertTrue(any("ownership" in w for w in why))
        why = rv._line_problems("Built dbt models in SQL for claims feeds, cutting report prep from 3 days to 1.",
                                "Built dbt models in SQL for claims feeds.", "bullet", mb, MASTER, "", ["SQL", "dbt"],
                                confirmed_text="it cut report prep from 3 days to 1")
        self.assertEqual(why, [])

    def test_review_rejects_invented_results_and_unheld_title(self):
        mb = MASTER["experience"][0]["bullets"]
        why = rv._line_problems("Reduced time-to-insight for finance by building dbt models in SQL for claims feeds.",
                                "Built dbt models in SQL for claims feeds.", "bullet", mb, MASTER, "", ["SQL", "dbt"])
        self.assertTrue(any("result" in w for w in why))
        why = rv._line_problems("Built dbt models in SQL for claims feeds so finance could self-serve reports.",
                                "Built dbt models in SQL for claims feeds.", "bullet", mb, MASTER, "", ["SQL", "dbt"])
        self.assertEqual(why, [])                                 # purpose grounded in the work is fine
        why = rv._line_problems("Senior Analytics Engineer with 5 years building data pipelines in SQL and dbt.",
                                "Senior Data Engineer with 5 years building data pipelines in SQL and dbt.", "summary", [],
                                MASTER, "", ["SQL", "dbt"], role="Senior Analytics Engineer")
        self.assertTrue(any("title" in w for w in why))

    def test_invented_gain_and_template_are_rewritten(self):
        r = resume(["Accelerated claims reporting by building dbt models in SQL for claims feeds.",
                    "Protected member data by applying row-level security in SQL for 30 feeds.",
                    "Prevented stale data by running freshness checks on nightly loads.",
                    "Designed the Python ingestion framework that cut nightly load time from 4 hours to 50 minutes for 30 feeds."])
        self.assertEqual(len(rr.templated_openers(r)), 3)
        self.assertEqual([u["words"] for u in rr.unsupported_results(r, MASTER)][0], ["Accelerated"])
        out, notes = rr.untemplate_outcomes(r, MASTER)
        bl = out["experience"][0]["bullets"]
        self.assertEqual(bl[0], "Built dbt models in SQL for claims feeds, for claims reporting.")
        self.assertEqual(bl[1], "Applied row-level security in SQL for 30 feeds, to protect member data.")
        self.assertEqual(bl[2], "Ran freshness checks on nightly loads, to prevent stale data.")
        self.assertTrue(bl[3].startswith("Designed"))          # a real, master-backed result is untouched
        # The invented gain no longer counts as impact in the report.
        g = rr.impact_gaps(r, MASTER)[0]
        self.assertIn(r["experience"][0]["bullets"][0], g["task_only"])

    def test_summary_claiming_target_title_is_restored(self):
        r = {"summary": "Analytics Engineer with 5 years building data pipelines. Built dbt models."}
        out, notes = rr.restore_summary_title(r, "Analytics Engineer", MASTER)
        self.assertEqual(out["summary"], "Senior Data Engineer with 5 years building data pipelines, "
                                         "focused on analytics engineering. Built dbt models.")
        ok = {"summary": "Senior Data Engineer with 5 years building pipelines, focused on analytics engineering."}
        self.assertEqual(rr.restore_summary_title(ok, "Analytics Engineer", MASTER), (ok, []))

    def test_hyphenated_tool_is_not_a_repeat(self):
        self.assertEqual(rr._count_term("dbt", "Built dbt models with dbt-expectations tests."), 1)
        self.assertEqual(rr._count_term("SQL", "Built marts in Spark SQL and T-SQL."), 1)

    def test_review_prompt_gets_measured_findings(self):
        r = resume(["Helped with dbt models.", "Worked on Python ingestion jobs.", "Wrote SQL queries."])
        rep = build_resume_report(r, MASTER, ["SQL", "Python", "dbt"], "Senior Data Engineer")
        measured = rv.measured_issues(rep)
        self.assertTrue(any("ownership" in m or "support work" in m for m in measured))
        prompt = rv.build_prompt(r, MASTER, "Requirements: SQL", "Senior Data Engineer", "Co", ["SQL"], [], measured,
                                 "I led the dbt migration")
        self.assertIn("THE SYSTEM'S CHECKS ALREADY FOUND THESE", prompt)
        self.assertIn("I led the dbt migration", prompt)
        self.assertIn("impact:", prompt)

    def test_chat_picks_up_results_and_ownership_not_pasted_examples(self):
        import app
        told = app._confirmations_in("The Fabric migration cut the nightly load from 6 hours to 2. I led the dbt rollout.", [])
        self.assertIn("6 hours to 2", told)
        self.assertIn("I led the dbt rollout", told)
        pasted = ('Task-focused instead of impact-focused: Listing daily duties ("Built pipelines," "Wrote queries") '
                  'instead of business outcomes ("Cut processing time by 40%," "Saved $50K/year").')
        self.assertNotIn("40%", app._confirmations_in(pasted, []))
        self.assertTrue(app._is_review_question(pasted))

    def test_everyday_phrasings_are_remembered(self):
        import app
        cases = {
            "I've used Snowflake for 3 years": "Snowflake",
            "I have experience with Kafka and dbt": "Kafka",
            "I know Terraform": "Terraform",
            "I worked on the Fabric migration at Strive": "Fabric migration",
            "I mentored three juniors": "mentored",
            "I'm AWS certified": "AWS certified",
            "I did CI/CD with GitHub Actions": "GitHub Actions",
            "Remember that I mentored 2 junior engineers": "mentored 2 junior",
            "add this to your memory: I was the on-call lead for pipelines": "on-call lead",
        }
        for msg, want in cases.items():
            self.assertIn(want, app._confirmations_in(msg, []), msg)

    def test_negations_questions_and_instructions_are_not_remembered(self):
        import app
        for msg in ["I haven't used Kafka", "I never used Terraform", "I don't know Scala",
                    "remember to quantify bullets", "do you remember what I used?",
                    "save this, then rewrite the summary", "add Kafka to my skills please"]:
            self.assertEqual("", app._confirmations_in(msg, []), msg)

    def test_explicit_remember_works_in_a_long_message(self):
        import app
        long_msg = "x" * 700 + "\nRemember that I led the Snowflake cutover at Strive.\n" + "y" * 100
        self.assertEqual("I led the Snowflake cutover at Strive", app._remember_command(long_msg))


if __name__ == "__main__":
    unittest.main()
