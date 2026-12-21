"""What the system learns about the candidate has to be collected, confirmed and
used: typed experience is not thrown away after one run, a missing result is asked
once and then written into its bullet, pasted posting text is not taken for the
candidate's work, and code clean-up steps do not change facts."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bullet_plan as bp
import danis_engine as de
import resume_rules as rr
import tailoring_memory as tm

MASTER = {
    "name": "Sam Doe", "summary": "Data engineer with 6 years of experience.",
    "skills": ["Python", "Spark SQL", "Kafka", "Airflow", "Delta Lake"],
    "experience": [
        {"company": "Cornerstone Foods", "title": "Data Engineer", "dates": "2022 - Present", "bullets": [
            "Built gold marts in Spark SQL for store sales and stock reporting.",
            "Built search jobs on product tables, serving search under 200 ms. Worked with HR and store managers to turn "
            "recurring report requests into governed tables."]},
        {"company": "Acme", "title": "Data Engineer", "dates": "2019 - 2022", "bullets": [
            "Ran nightly Airflow loads for 30 supplier feeds."]},
    ],
}


class CollectingTest(unittest.TestCase):
    def test_posting_text_is_not_the_candidates_work(self):
        for line in ("At least 4 years of experience with Ruby on Rails.",
                     "We are looking for a Senior Data Engineer to join our team.",
                     "Strong hands-on experience using public cloud services such as AWS.",
                     "Initech is seeking a Data Engineer to design platforms.",
                     "Requires a bachelor's degree or foreign equivalent degree in Computer Science.",
                     "You focus on removing data bottlenecks."):
            self.assertTrue(tm.is_posting_line(line), line)
        for line in ("Migrated 40 pipelines to Airflow at Acme", "We moved the nightly loads to Kafka",
                     "I have strong experience with Kafka from Acme", "Led a team of 3 engineers",
                     "Built streaming feeds with Debezium and Kafka"):
            self.assertFalse(tm.is_posting_line(line), line)
        text, left_out = tm.split_experience_notes("Led a team of 3 engineers\nMust have 5 years of SQL")
        self.assertEqual((text, left_out), ("Led a team of 3 engineers", ["Must have 5 years of SQL"]))

    def test_typed_points_are_kept_but_only_the_candidates_word_is_a_fact(self):
        mem = tm.empty()
        got = tm.learn_from_notes(mem, "- I mentored two junior engineers at Acme\n"
                                       "- Built streaming feeds with Debezium and Kafka\n"
                                       "- Built gold marts in Spark SQL for store sales and stock reporting",
                                  master=MASTER, company="Initech")
        self.assertEqual(got["facts"], ["I mentored two junior engineers at Acme"])
        self.assertEqual(got["suggestions"], ["Built streaming feeds with Debezium and Kafka"])  # master line: known already
        self.assertNotIn("Debezium", tm.facts_text(mem))
        sid = mem["suggestions"][0]["id"]
        tm.confirm(mem, sid, "Acme")
        self.assertIn("At Acme: Built streaming feeds with Debezium and Kafka", tm.facts_text(mem))
        self.assertEqual(mem["suggestions"], [])

    def test_a_refused_line_is_never_asked_again(self):
        mem = tm.empty()
        tm.suggest(mem, ["Built streaming feeds with Debezium and Kafka"], master=MASTER)
        self.assertTrue(tm.dismiss(mem, mem["suggestions"][0]["id"]))
        self.assertEqual(tm.suggest(mem, ["Built streaming feeds with Debezium and Kafka"], master=MASTER), [])
        self.assertFalse(tm.dismiss(mem, "not an id"))

    def test_hand_edits_are_noticed_and_rewording_is_not(self):
        before = {"experience": [{"bullets": ["Built gold marts in Spark SQL for store sales and stock reporting."]}]}
        reworded = {"experience": [{"bullets": ["Built Spark SQL gold marts for stock reporting and store sales."]}]}
        added = {"experience": [{"bullets": ["Built gold marts in Spark SQL for store sales, cutting report time by 40%."]}]}
        mem = tm.empty()
        self.assertEqual(tm.learn_from_edit(mem, before, reworded, master=MASTER), [])
        self.assertEqual(len(tm.learn_from_edit(mem, before, added, master=MASTER)), 1)
        self.assertEqual(mem["facts"], [])
        self.assertEqual(tm.learn_from_edit(tm.empty(), {}, added, master=MASTER), [])


class QuestionsTest(unittest.TestCase):
    def test_a_result_is_asked_once_and_the_answer_belongs_to_its_bullet(self):
        mem = tm.empty()
        asked = tm.questions(mem, MASTER)
        self.assertTrue(asked[0]["about"].startswith("Built gold marts"))
        self.assertFalse(any("under 200 ms" in q["about"] for q in asked))   # states its result already
        self.assertIsNone(tm.answer(mem, "000000000000", "Cut reporting time by 40%", MASTER))
        self.assertTrue(tm.answer(mem, asked[0]["id"], "Cut reporting time by 40%", MASTER))
        self.assertNotIn(asked[0]["id"], [q["id"] for q in tm.questions(mem, MASTER)])
        self.assertEqual(tm.results(mem)[0]["company"], "Cornerstone Foods")
        again = tm._normalized(json.loads(json.dumps(mem)))      # survives a save and load
        self.assertEqual(tm.results(again), tm.results(mem))

    def test_old_saved_memory_still_loads(self):
        old = {"version": 1, "runs": [{"draft": ["impact"]}], "examples": {}, "facts": [{"text": "Used Airflow at Acme"}]}
        mem = tm._normalized(old)
        self.assertEqual((mem["suggestions"], mem["dismissed"]), ([], []))
        self.assertEqual(tm.facts_text(mem), "Used Airflow at Acme")

    def test_a_confirmed_result_counts_as_impact(self):
        r = {"experience": [{"company": "Cornerstone Foods", "bullets": ["Built gold marts, reduced manual work."]}]}
        self.assertEqual(len(rr.impact_gaps(r, MASTER)[0]["task_only"]), 1)
        self.assertEqual(rr.impact_gaps(r, MASTER, "Reduced manual work")[0]["task_only"], [])


class PlannerUsesItTest(unittest.TestCase):
    def slot(self, i=0):
        return next(s for s in bp.build_slots(MASTER) if s["id"].startswith(f"r0b{i}"))

    def plan(self, s):
        return {"add": {s["id"]: []}, "keep": {s["id"]: []}, "may": {s["id"]: []}}

    def problems(self, s, text):
        return bp.check(s, text, self.plan(s), job_keywords=[], unshown=[], tools=MASTER["skills"])

    def test_the_answer_must_be_in_its_bullet(self):
        s = self.slot()
        bp.attach_results([s], [{"about": MASTER["experience"][0]["bullets"][0], "text": "Cut reporting time by 40%"}])
        self.assertEqual(s["result"], "Cut reporting time by 40%")
        self.assertTrue(any("leaves out the result" in p for p in
                            self.problems(s, "Built gold marts in Spark SQL for store sales and stock reporting.")))
        self.assertEqual(self.problems(
            s, "Built gold marts in Spark SQL for store sales and stock reporting, cutting reporting time by 40%."), [])

    def test_without_an_answer_a_result_is_still_refused(self):
        self.assertTrue(self.problems(
            self.slot(), "Built gold marts in Spark SQL for store sales and stock reporting, cutting reporting time by 40%."))

    def test_losing_half_of_a_bullet_is_caught(self):
        s = {"id": "x", "role": 0, "kind": "merge", "sources": ["Built gold marts in Spark SQL for store sales.",
                                                              "Tuned nightly Kafka consumers with the platform team."]}
        self.assertTrue(any("loses this part" in p for p in self.problems(s, "Built gold marts in Spark SQL for store sales.")))

    def test_same_length_habit_gives_each_bullet_a_length(self):
        slots = bp.build_slots(MASTER)
        bp.set_lengths(slots)
        p = {"add": {}, "keep": {}, "may": {}, "summary": []}
        self.assertIn('"length"', bp.write_prompt(slots, MASTER, p, role="Data Engineer", company="Initech", years=6))
        self.assertIn("short", {s["length"] for s in slots})

    def test_answer_to_an_already_long_bullet_is_not_dropped(self):
        long = ("Built the sales lakehouse on Azure with Spark SQL and Delta Lake, then moved every pipeline, table, job and "
                "report of the finance and store teams to the new platform.")
        m = {**MASTER, "experience": [{**MASTER["experience"][0], "bullets": [long]}]}
        out = bp.write(m, role="Data Engineer", company="Initech", must_have=[], nice_to_have=[], practices=[], unshown=[],
                       results=[{"about": long, "text": "Used by 60 analysts every day"}], llm=lambda *a, **k: {"bullets": {}})
        self.assertIn("Used by 60 analysts every day", out["experience"][0]["bullets"][0])

    def test_answer_reaches_the_page_even_when_the_model_ignores_it(self):
        def llm(prompt, **kw):
            return {"summary": "", "bullets": {}} if kw.get("label", "").startswith("Planned") else {}
        out = bp.write(MASTER, role="Data Engineer", company="Initech", must_have=[], nice_to_have=[], practices=[], unshown=[],
                       results=[{"about": MASTER["experience"][0]["bullets"][0], "text": "Cut reporting time by 40%"}], llm=llm)
        self.assertIn("Cut reporting time by 40%", " ".join(out["experience"][0]["bullets"]))


class FactsAreNotChangedByCleanupTest(unittest.TestCase):
    def test_worked_with_people_is_not_turned_into_built_people(self):
        r = {"experience": [{"company": "Cornerstone Foods", "bullets": [
            "Worked with HR and store managers to turn recurring report requests into governed tables."]}]}
        out, _ = rr.strengthen_openers(r, MASTER)
        self.assertTrue(out["experience"][0]["bullets"][0].startswith("Worked with HR"))

    def test_an_employer_called_cornerstone_keeps_its_name(self):
        self.assertIn("Cornerstone APIs", de._clean_bullet("Loaded product data from Cornerstone APIs into Delta Lake."))
        self.assertNotIn("cornerstone", de._clean_bullet("Made testing a cornerstone of the platform."))
        from human_voice_audit import audit_resume_dict
        said = lambda b: " ".join(audit_resume_dict({"experience": [{"bullets": [b]}]})["findings"])
        self.assertNotIn("'cornerstone'", said("Loaded product data from Cornerstone APIs into Delta Lake."))
        self.assertIn("'cornerstone'", said("Made testing a cornerstone of the platform for all teams."))

    def test_a_rewrite_that_swaps_out_a_real_tool_is_undone_alone(self):
        old = {"experience": [{"bullets": [MASTER["experience"][0]["bullets"][0], "Ran Airflow loads."]}]}
        new = {"experience": [{"bullets": ["Built gold marts in Python for store sales and stock reporting.", "Scheduled Airflow loads."]}]}
        got = de._keep_real_evidence(old, new, MASTER)["experience"][0]["bullets"]
        self.assertEqual(got, [MASTER["experience"][0]["bullets"][0], "Scheduled Airflow loads."])

    def test_an_edit_cannot_turn_a_real_result_into_a_duty(self):
        line = "Tuned job clusters and table partitioning with senior engineers to cut runtime on nightly loads."
        m = {"skills": [], "experience": [{"bullets": [line]}]}
        flat = {"experience": [{"bullets": [line.replace("cut runtime on", "process")]}]}
        self.assertEqual(de._keep_real_evidence(m, flat, m)["experience"][0]["bullets"], [line])

    def test_an_edit_cannot_delete_a_confirmed_result(self):
        import recruiter_review as rv
        told = 'At Cornerstone Foods: Used by 60 analysts every day (result of: "Built gold marts in Spark SQL")'
        line = "Built gold marts in Spark SQL for store sales and stock reporting, used by 60 analysts every day."
        cut = "Built gold marts in Spark SQL for store sales and stock reporting."
        got = de._keep_real_evidence({"experience": [{"bullets": [line]}]}, {"experience": [{"bullets": [cut]}]}, MASTER, told)
        self.assertEqual(got["experience"][0]["bullets"], [line])
        why = rv._line_problems(cut, line, "bullet", MASTER["experience"][0]["bullets"], MASTER, "", [], confirmed_text=told)
        self.assertIn("leaves out a result the candidate confirmed", why)
        self.assertEqual(rr.lost_confirmed_results(line, line, told), [])


class ApiTest(unittest.TestCase):
    def test_answer_confirm_dismiss_over_http(self):
        import app as app_module
        with tempfile.TemporaryDirectory() as d:
            user = mock.Mock(is_authenticated=True, username="", data_dir=Path(d))
            with mock.patch.object(app_module, "current_user", user), \
                    mock.patch.object(app_module, "get_user_output_dir", lambda: Path(d)), \
                    mock.patch.object(app_module, "_master_for_memory", lambda: MASTER), \
                    mock.patch.dict(app_module.app.config, {"LOGIN_DISABLED": True, "TESTING": True}):
                c = app_module.app.test_client()
                first = c.get("/api/tailoring-memory").get_json()
                self.assertEqual(first["pending"], len(first["questions"]))
                self.assertEqual(first["master"]["roles"], 2)
                q = first["questions"][0]["id"]
                post = lambda **kw: c.post("/api/tailoring-memory/answer", json=kw)
                self.assertEqual(post(id=q, action="answer", text="40%").status_code, 400)
                self.assertEqual(post(id=q, action="answer", text="Cut reporting time by 40%").status_code, 200)
                self.assertEqual(post(id=q, action="answer", text="Cut reporting time by 40%").status_code, 404)
                app_module._learn_from_edit(
                    {"experience": [{"bullets": ["Ran Airflow loads."]}]},
                    {"experience": [{"bullets": ["Built streaming feeds with Debezium and Kafka for 12 plants."]}]}, "Initech")
                now = c.get("/api/tailoring-memory").get_json()
                self.assertEqual((len(now["facts"]), len(now["suggestions"])), (1, 1))
                sid = now["suggestions"][0]["id"]
                self.assertEqual(post(id=sid, action="confirm", company="Not Mine").status_code, 400)
                self.assertEqual(post(id=sid, action="confirm", company="Acme").status_code, 200)
                self.assertEqual(post(id=sid, action="nope").status_code, 400)
                self.assertEqual(len(c.get("/api/tailoring-memory").get_json()["facts"]), 2)


if __name__ == "__main__":
    unittest.main()
