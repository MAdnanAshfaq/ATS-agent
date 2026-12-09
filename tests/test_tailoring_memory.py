"""The system learns from its own runs: mistakes the writer's drafts keep making
become lessons in the next writer prompt, real fixes become its examples, and
facts the candidate confirms to HollaBuddy are kept for every later resume.
Also: a recruiter-review fix that takes a false tool claim out of a line is no
longer rejected as a "dropped keyword"."""
import json
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tailoring_memory as tm
import recruiter_review as rv
from resume_report import build_resume_report


def finding(category, issue="x", fix="pipeline"):
    return {"category": category, "issue": issue, "fix": fix}


STUFFED = finding("keyword_stuffing", "A bullet at Acme crams 3 new job keywords")
UNGROUNDED = finding("grounding", "A bullet at Acme keeps nothing of your real work there")
RHYTHM = finding("writing_style", "Bullet lengths lack rhythmic burstiness: CV=0.19 (target >= 0.25)")


class LessonsTest(unittest.TestCase):
    def test_lesson_mapping(self):
        self.assertEqual(tm.lesson_for("grounding"), "evidence")
        self.assertEqual(tm.lesson_for("keyword_density"), "stuffing")
        self.assertEqual(tm.lesson_for("writing_style", RHYTHM["issue"]), "rhythm")
        self.assertEqual(tm.lesson_for("writing_style", "Low quantified impact: Only 5/13 bullets"), "evidence")
        self.assertIsNone(tm.lesson_for("keywords"))
        self.assertEqual(tm.lesson_for_review("credibility"), "padding")

    def test_one_off_mistake_is_not_a_lesson_but_a_recurring_one_is(self):
        mem = tm.empty()
        tm.record_run(mem, draft_findings=[STUFFED, UNGROUNDED])
        self.assertEqual(tm.writer_block(mem), "")
        tm.record_run(mem, draft_findings=[STUFFED, RHYTHM])
        tm.record_run(mem, draft_findings=[STUFFED, finding("impact", fix="you")])
        block = tm.writer_block(mem)
        self.assertIn("caught in 3 of 3 drafts", block)
        self.assertIn(tm.LESSONS["stuffing"], block)
        self.assertNotIn(tm.LESSONS["evidence"], block)   # only once
        self.assertNotIn(tm.LESSONS["impact"], block)     # "you" findings are not writer mistakes
        self.assertEqual([l for l, _, _ in tm.recurring(mem)], ["stuffing"])

    def test_only_recent_runs_count_so_a_fixed_habit_drops_out(self):
        mem = tm.empty()
        for _ in range(3):
            tm.record_run(mem, draft_findings=[UNGROUNDED])
        for _ in range(tm.WINDOW):
            tm.record_run(mem, draft_findings=[])
        self.assertEqual(tm.recurring(mem), [])
        self.assertEqual(tm.draft_trend(mem), 0)

    def test_real_fixes_become_examples(self):
        mem = tm.empty()
        fixed = [{"category": "credibility", "problem": "AWS at an Azure shop",
                  "old": "Ran pipelines on AWS and Azure Data Factory.", "new": "Ran pipelines on Azure Data Factory."},
                 {"category": "impact", "problem": "p", "old": "Same.", "new": "(removed)"}]
        tm.record_run(mem, draft_findings=[finding("padding")], fixed=fixed)
        tm.record_run(mem, draft_findings=[finding("padding")])
        block = tm.writer_block(mem)
        self.assertIn('"Ran pipelines on AWS and Azure Data Factory." -> "Ran pipelines on Azure Data Factory."', block)
        self.assertNotIn("(removed)", block)
        self.assertEqual(len(mem["examples"]["padding"]), 1)

    def test_examples_are_capped_and_newest_kept(self):
        mem = tm.empty()
        for i in range(5):
            tm.add_examples(mem, [{"category": "stuffing", "old": f"old {i}", "new": f"new {i}"}])
        self.assertEqual([e["before"] for e in mem["examples"]["stuffing"]], ["old 3", "old 4"])


class FactsTest(unittest.TestCase):
    def test_facts_are_deduplicated_and_forgettable(self):
        mem = tm.empty()
        self.assertEqual(tm.add_facts(mem, "I used Snowflake at Strive for the claims marts\nok"),
                         ["I used Snowflake at Strive for the claims marts"])
        self.assertEqual(tm.add_facts(mem, "i used snowflake at strive for the claims marts."), [])
        self.assertIn("Snowflake", tm.facts_text(mem))
        self.assertIn("SAVED FROM THIS MESSAGE", tm.memory_as_text(mem, ["x y z"]))
        self.assertTrue(tm.forget_fact(mem, 0))
        self.assertFalse(tm.forget_fact(mem, 0))
        self.assertEqual(tm.facts_text(mem), "")


class StorageTest(unittest.TestCase):
    def test_file_mode_round_trip(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("db.is_db_available", return_value=False):
            tm.update("someone", Path(d), lambda m: tm.add_facts(m, "I led the Fabric migration at Strive"))
            tm.update("someone", Path(d), lambda m: tm.record_run(m, draft_findings=[STUFFED]))
            mem = tm.load("someone", Path(d))
            self.assertEqual(len(mem["facts"]), 1)
            self.assertEqual(mem["runs"][0]["draft"], ["stuffing"])
            self.assertEqual(tm.summary(mem)["runs"], 1)

    def test_broken_memory_never_breaks_a_run(self):
        with mock.patch.object(tm, "load", side_effect=RuntimeError("db down")):
            self.assertIsNone(tm.update("u", None, lambda m: 1))
        self.assertEqual(tm._normalized("garbage"), tm.empty())


class WriterGetsLessonsTest(unittest.TestCase):
    def test_lessons_and_facts_reach_the_writer_prompt(self):
        import danis_engine
        seen = {}

        master = {"name": "A", "skills": ["SQL"], "experience": [
            {"company": "Acme", "title": "Engineer", "dates": "2020 - Present", "bullets": ["Built SQL reports for 40 stores."]}]}

        class FakeModels:
            def generate_content(self, model, contents, config):
                seen["prompt"] = contents[0].parts[0].text
                return mock.Mock(text='{"summary": "s", "skills": [], "experience": []}')

        class FakeClient:
            models = FakeModels()

        with mock.patch("gemini_client.get_candidate_models", return_value=["m"]), \
                mock.patch("gemini_client.extract_clean_text", side_effect=lambda r: r.text), \
                mock.patch("gemini_client.record_model_success"), \
                mock.patch.object(danis_engine, "get_gemini_client", return_value=FakeClient()):
            danis_engine.run_writer_phase(master, {}, ["dbt"], "Co", "Analytics Engineer", "", FakeClient(),
                                          lessons="LESSONS FROM THIS CANDIDATE'S LAST 4 DRAFTS: be careful",
                                          remembered_facts="I used dbt at Acme for the store models")
        self.assertIn("LESSONS FROM THIS CANDIDATE'S LAST 4 DRAFTS", seen.get("prompt", ""))
        self.assertIn("FACTS THE CANDIDATE CONFIRMED EARLIER", seen["prompt"])
        self.assertIn("I used dbt at Acme for the store models", seen["prompt"])


MASTER = {"skills": ["SQL", "Python", "AWS", "Azure Data Factory"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present", "bullets": [
        "Built Azure Data Factory pipelines in Python for claims feeds covering 100,000+ members.",
        "Wrote SQL checks on partner feeds and alerted owners in Slack.",
    ]},
    {"company": "Shopco", "title": "Analyst", "dates": "2019 - 2021", "bullets": [
        "Moved store sales reports to AWS with Python scripts for 40 stores.",
        "Wrote SQL reports on store sales for regional managers.",
    ]},
]}
FALSE_LINE = "Built Azure Data Factory and AWS pipelines in Python for claims feeds covering 100,000+ members."
TAILORED = {"summary": "Data Engineer with 5 years building claims pipelines in Python and SQL.",
            "skills": ["SQL", "Python", "AWS", "Azure Data Factory"], "experience": [
    {"company": "Acme Health", "title": "Data Engineer", "dates": "2021 - Present",
     "bullets": [FALSE_LINE, MASTER["experience"][0]["bullets"][1]]},
    {"company": "Shopco", "title": "Analyst", "dates": "2019 - 2021",
     "bullets": ["Moved store sales reports to AWS with Python scripts for 40 stores.",
                 MASTER["experience"][1]["bullets"][1]]},
]}
KW = ["AWS", "Azure Data Factory", "Python", "SQL"]
JD = "Data Engineer\nRequirements\nAWS, Azure Data Factory, Python and SQL."


def report_fn(r):
    return build_resume_report(r, MASTER, KW, "Data Engineer", None, jd_text=JD, company="Co")


class FalseClaimFixTest(unittest.TestCase):
    FIX = "Built Azure Data Factory pipelines in Python for claims feeds covering 100,000+ members."

    def fix(self, category):
        flag = {"severity": "high", "category": category, "where": "Acme Health", "line": FALSE_LINE,
                "problem": "AWS at a role whose work was on Azure", "action": "rewrite", "rewrite": self.FIX}
        return rv.apply_fixes(TAILORED, MASTER, {"flags": [flag]}, keywords=KW, must_have=KW,
                              jd_text=JD, company="Co", report_fn=report_fn)

    def test_credibility_fix_may_take_out_a_tool_that_role_never_used(self):
        out, applied, rejected = self.fix("credibility")
        self.assertEqual(len(applied), 1, rejected)
        self.assertIn(self.FIX, out["experience"][0]["bullets"])

    def test_other_fixes_still_may_not_drop_a_keyword(self):
        _, applied, rejected = self.fix("redundancy")
        self.assertEqual(applied, [])
        self.assertIn("AWS", rejected[0]["why"])

    def test_keyword_the_role_really_used_is_still_protected(self):
        why = rv._line_problems("Wrote checks on partner feeds and alerted owners in Slack.",
                                MASTER["experience"][0]["bullets"][1], "bullet",
                                MASTER["experience"][0]["bullets"], MASTER, "", KW, false_claim=True)
        self.assertTrue(any("SQL" in w for w in why), why)


class RestoreDroppedWorkTest(unittest.TestCase):
    """The reviewer can put back real master work the tailoring dropped (it used to
    be lost as "could not find that line": there is no line to quote)."""
    DROPPED = "Wrote SQL reports on store sales for regional managers."

    def tailored(self, extra=()):
        t = json.loads(json.dumps(TAILORED))
        t["experience"][1]["bullets"] = [t["experience"][1]["bullets"][0], *extra]
        return t

    def add(self, resume, text, where="Shopco"):
        flag = {"severity": "high", "category": "fit", "where": where, "line": "", "problem": "Master work dropped",
                "action": "add", "rewrite": text}
        return rv.apply_fixes(resume, MASTER, {"flags": [flag]}, keywords=KW, must_have=KW,
                              jd_text=JD, company="Co", report_fn=report_fn)

    def test_dropped_master_bullet_is_put_back_in_its_role(self):
        out, applied, rejected = self.add(self.tailored(), self.DROPPED)
        self.assertEqual(len(applied), 1, rejected)
        self.assertIn(self.DROPPED, out["experience"][1]["bullets"])
        self.assertEqual(applied[0]["new"], self.DROPPED)

    def test_invented_work_is_not_added(self):
        _, applied, rejected = self.add(self.tailored(), "Deployed Kubernetes clusters for store sales analytics.")
        self.assertEqual(applied, [])
        self.assertIn("not real work", rejected[0]["why"])

    def test_full_role_is_not_overfilled(self):
        full = self.tailored(extra=["Wrote Python scripts for store inventory checks each week.",
                                    "Built SQL views of returns by region for the finance team.",
                                    "Cleaned store sales data in Python before monthly reporting."])
        _, applied, rejected = self.add(full, self.DROPPED)
        self.assertEqual(applied, [])
        self.assertIn("bullet limit", rejected[0]["why"])

    def test_unknown_role_is_rejected(self):
        _, applied, rejected = self.add(self.tailored(), self.DROPPED, where="Nowhere Inc")
        self.assertEqual(applied, [])
        self.assertIn("no role", rejected[0]["why"])



class SeedTest(unittest.TestCase):
    def test_first_run_learns_from_saved_history(self):
        hist = [{"company": f"Co{i}", "resume_report": {"findings": [STUFFED, UNGROUNDED if i % 2 else RHYTHM]},
                 "recruiter_review": {"fixed": [{"category": "stuffing", "old": f"o{i}", "new": f"n{i}"}]}}
                for i in range(4)] + [{"company": "old run without report"}]
        mem = tm.empty()
        self.assertEqual(tm.seed_from_history(mem, hist), 4)
        self.assertEqual(tm.recurring(mem)[0][:2], ("stuffing", 4))
        self.assertIsNone(tm.draft_trend(mem))           # seeded runs are not draft counts
        self.assertEqual(mem["runs"][-1]["company"], "Co0")  # stored newest first, kept oldest first

    def test_load_for_run_seeds_once(self):
        hist = [{"resume_report": {"findings": [STUFFED]}}] * 3
        with tempfile.TemporaryDirectory() as d, mock.patch("db.is_db_available", return_value=False), \
                mock.patch.object(tm, "_recent_history", return_value=hist) as h:
            self.assertEqual(len(tm.load_for_run("u", Path(d))["runs"]), 3)
            self.assertEqual(len(tm.load_for_run("u", Path(d))["runs"]), 3)
            self.assertEqual(h.call_count, 1)



class SummaryTitleTest(unittest.TestCase):
    """Seen in every real draft: 'Senior Data Engineer' flagged as an unheld title
    for a 'Lead Data Engineer' job, then "fixed" to the same words."""
    M = {"experience": [{"company": "Strive", "title": "Senior Data Engineer", "bullets": []}]}

    def test_real_title_is_not_an_unheld_claim(self):
        import resume_rules as rr
        s = "Senior Data Engineer with 8 years building pipelines on Azure."
        self.assertEqual(rr.summary_claims_unheld_title(s, "Lead Data Engineer", self.M), "")
        self.assertEqual(rr.restore_summary_title({"summary": s}, "Lead Data Engineer", self.M)[1], [])

    def test_unheld_title_is_still_caught(self):
        import resume_rules as rr
        s = "Lead Data Engineer with 8 years building pipelines on Azure."
        self.assertEqual(rr.summary_claims_unheld_title(s, "Lead Data Engineer", self.M), "Senior Data Engineer")


class MemoryApiTest(unittest.TestCase):
    """The "What I remember about you" panel: list facts, forget one."""
    def test_list_and_forget_a_fact(self):
        import app as flask_app
        user = mock.MagicMock(is_authenticated=True, username="mem_user")
        user.get_id.return_value = "mem_user"
        with tempfile.TemporaryDirectory() as d, mock.patch("db.is_db_available", return_value=False), \
                mock.patch("flask_login.utils._get_user", return_value=user), \
                mock.patch("app.get_user_output_dir", return_value=Path(d)):
            tm.update("mem_user", Path(d), lambda m: tm.add_facts(m, "I ran Airflow DAGs at Acme Health.\n"
                                                                    "The migration cut load time from 6 h to 2 h.", "chat"))
            client = flask_app.app.test_client()
            facts = client.get("/api/tailoring-memory").get_json()["facts"]
            self.assertEqual([f["index"] for f in facts], [0, 1])
            self.assertEqual(client.delete("/api/tailoring-memory/facts/0").status_code, 200)
            left = client.get("/api/tailoring-memory").get_json()["facts"]
            self.assertEqual(len(left), 1)
            self.assertIn("6 h to 2 h", left[0]["text"])
            self.assertEqual(client.delete("/api/tailoring-memory/facts/9").status_code, 404)


if __name__ == "__main__":
    unittest.main()
