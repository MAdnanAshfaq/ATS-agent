"""Plan-then-write: code keeps every master bullet and places keywords; the
model only rewrites each bullet, and a rewrite that breaks a rule is retried
once and otherwise replaced by the candidate's own words."""
import json
import os
import unittest
from unittest.mock import patch

import bullet_plan as bp

MASTER = {
    "name": "Sam",
    "summary": "Data Engineer with 7 years building batch pipelines for healthcare claims.",
    "skills": ["Python", "SQL", "Airflow"],
    "experience": [
        {"title": "Senior Data Engineer", "company": "Acme Health", "dates": "2020 – Present",
         "bullets": ["Built nightly claims pipelines in Python and Airflow loading 2M rows into the warehouse.",
                     "Wrote SQL marts for risk scoring used by 12 analysts.",
                     "Ran data quality checks with alerts on owned feeds."]},
        {"title": "Data Engineer", "company": "Beta", "dates": "2014 – 2017",
         "bullets": ["Maintained SQL reports for the finance team every month.",
                     "Moved monthly finance extracts from spreadsheets into scheduled SQL jobs for the general ledger. "
                     "Documented each job and its inputs for the analysts. Cut the month-end close from five days to "
                     "three with the controller's team."]},
    ],
}


class SlotsTest(unittest.TestCase):
    def test_every_master_bullet_gets_a_slot_and_long_ones_split_when_there_is_room(self):
        slots = bp.build_slots(MASTER)
        sources = " ".join(" ".join(s["sources"]) for s in slots)
        for e in MASTER["experience"]:
            for b in e["bullets"]:
                for piece in b.split(". "):
                    self.assertIn(piece.rstrip(".")[:40], sources)
        self.assertTrue(any(s["kind"] == "split" for s in slots if s["role"] == 1))

    def test_too_many_bullets_merges_the_two_that_tell_one_story(self):
        m = json.loads(json.dumps(MASTER))
        m["experience"][1]["bullets"] = [
            "Maintained SQL reports for the finance team every month across all regions.",
            "Maintained SQL reports for the finance team every quarter across all regions.",
            "Built a vendor invoice loader in Python for accounts payable.",
            "Set up a reconciliation job comparing ledger totals to bank files daily.",
            "Wrote runbooks for the month-end batch and trained two analysts.",
            "Tracked data issues in Jira and fixed root causes within the week.",
            "Archived old extracts to cold storage on a retention schedule.",
        ]
        slots = [s for s in bp.build_slots(m) if s["role"] == 1]
        merged = [s for s in slots if s["kind"] == "merge"]
        self.assertEqual(len(merged), 1)
        self.assertIn("every month", merged[0]["sources"][0])
        self.assertIn("every quarter", merged[0]["sources"][1])


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.slots = bp.build_slots(MASTER)

    def test_model_ranking_is_used_within_the_rules(self):
        p = bp.plan(self.slots, MASTER, must_have=["data modeling"], practices=[], unshown=[],
                    ranking={"data modeling": ["r0b1"]})
        self.assertEqual(p["add"]["r0b1"], ["data modeling"])

    def test_tool_is_never_placed_before_its_era(self):
        # dbt (2018) in a role that ended in 2017 is disprovable from the dates.
        p = bp.plan(self.slots, MASTER, must_have=["dbt"], practices=[], unshown=[],
                    ranking={"dbt": ["r1b0", "r0b1"]})
        self.assertNotIn("dbt", p["add"]["r1b0"])
        self.assertEqual(p["add"]["r0b1"], ["dbt"])

    def test_unshown_tools_are_never_assigned(self):
        p = bp.plan(self.slots, MASTER, must_have=["Kafka"], practices=[], unshown=["Kafka"],
                    ranking={"Kafka": ["r0b0"]})
        self.assertFalse(any("Kafka" in v for v in p["add"].values()))

    def test_no_bullet_gets_more_than_two_new_keywords(self):
        # All three fit only r0b1 by the model's ranking: two go there, the third is
        # not pushed into a bullet whose work it does not describe.
        p = bp.plan(self.slots, MASTER, must_have=["dbt", "data modeling", "CI/CD"], practices=[], unshown=[],
                    ranking={k: ["r0b1"] for k in ("dbt", "data modeling", "CI/CD")})
        self.assertEqual(len(p["add"]["r0b1"]), 2)
        self.assertEqual(len(p["unplaced"]), 1)

    def test_keyword_the_model_says_no_bullet_does_is_not_forced(self):
        p = bp.plan(self.slots, MASTER, must_have=["Terraform"], practices=[], unshown=[],
                    ranking={"Terraform": []})
        self.assertEqual(p["unplaced"], ["Terraform"])

    def test_practice_is_optional_and_never_beside_a_must_have(self):
        p = bp.plan(self.slots, MASTER, must_have=["data modeling"], practices=["observability"], unshown=[],
                    ranking={"data modeling": ["r0b2"], "observability": ["r0b2", "r0b0"]})
        self.assertEqual(p["add"]["r0b2"], ["data modeling"])
        self.assertEqual(p["may"]["r0b0"], ["observability"])
        self.assertNotIn("observability", sum(p["add"].values(), []))


class CheckTest(unittest.TestCase):
    SLOT = {"id": "r0b0", "role": 0, "sources": [MASTER["experience"][0]["bullets"][0]], "kind": "rewrite"}
    PLAN = {"add": {"r0b0": ["orchestration"]}, "may": {"r0b0": []}, "keep": {"r0b0": ["Python"]}}

    def problems(self, text, **kw):
        return bp.check(self.SLOT, text, self.PLAN, job_keywords=["orchestration", "Python", "Kafka", "dbt"],
                        unshown=["Kafka"], **kw)

    def test_a_faithful_rewrite_passes(self):
        self.assertEqual(self.problems(
            "Built nightly claims pipelines in Python with Airflow orchestration, loading 2M rows into the warehouse."), [])

    def test_catches_invented_and_dropped_numbers(self):
        why = " ".join(self.problems("Built nightly claims pipelines in Python with Airflow orchestration, cutting "
                                     "load time 40%."))
        self.assertIn("new number", why)
        self.assertIn("dropped", why)

    def test_catches_unshown_tool_unplanned_keyword_and_inflated_ownership(self):
        why = " ".join(self.problems("Architected nightly claims pipelines in Python, Kafka and dbt with Airflow "
                                     "orchestration, loading 2M rows."))
        self.assertIn("Kafka", why)
        self.assertIn('adds "dbt"', why)
        self.assertIn("Architected", why)

    def test_catches_missing_and_tacked_on_keywords(self):
        self.assertIn('missing the keyword "orchestration"',
                      self.problems("Built nightly claims pipelines in Python loading 2M rows into the warehouse."))
        self.assertTrue(any("tacked on" in w for w in self.problems(
            "Built nightly claims pipelines in Python loading 2M rows into the warehouse via orchestration.")))

    def test_dropping_a_real_tool_is_caught(self):
        why = self.problems("Built nightly claims pipelines in Python with orchestration, loading 2M rows.",
                            tools=["Python", "Airflow", "SQL"])
        self.assertTrue(any("Airflow" in w for w in why), why)
        self.assertEqual(self.problems("Built nightly claims pipelines in Python with Airflow orchestration, "
                                       "loading 2M rows.", tools=["Python", "Airflow", "SQL"]), [])

    def test_stacked_practice_is_caught(self):
        plan = {"add": {"r0b0": []}, "may": {"r0b0": ["observability"]}, "keep": {"r0b0": ["Python"]}}
        why = bp.check(self.SLOT, "Built nightly claims pipelines in Python with observability pipeline alerting, "
                                  "loading 2M rows.", plan, job_keywords=["observability"], unshown=[])
        self.assertTrue(any("label" in w for w in why))

    def test_summary_check(self):
        why = bp.check_summary("Data Engineer offering robust expertise to Target Corp.", MASTER, [], [], "Target Corp")
        self.assertTrue(any("filler" in w for w in why))
        self.assertTrue(any("hiring company" in w for w in why))


class FakeLLM:
    """Answers the planner's three prompts by label."""
    def __init__(self, bullets, retry=None, summary="Senior Data Engineer with 7 years building batch pipelines "
                                                   "for healthcare claims."):
        self.bullets, self.retry, self.summary, self.labels = bullets, retry or {}, summary, []

    def __call__(self, prompt, temperature=0.3, max_tokens=0, label=""):
        self.labels.append(label)
        if label == "Planner":
            return {"orchestration": ["r0b0"]}
        if label == "Planned Writer":
            return {"summary": self.summary, "bullets": self.bullets}
        return {"bullets": self.retry}


class WriteTest(unittest.TestCase):
    GOOD = {
        "r0b0": "Built nightly claims pipelines in Python with Airflow orchestration, loading 2M rows into the warehouse.",
        "r0b1": "Wrote SQL marts for risk scoring used by 12 analysts.",
        "r0b2": "Ran data quality checks with alerts on owned feeds.",
        "r1b0": "Maintained SQL reports for the finance team every month.",
        "r1b1a": "Moved monthly finance extracts from spreadsheets into scheduled SQL jobs for the general ledger.",
        "r1b1b": "Documented each job and its inputs for the analysts, and cut the month-end close from five days "
                 "to three with the controller's team.",
    }

    def write(self, llm):
        return bp.write(MASTER, role="Data Engineer", company="Target", must_have=["orchestration", "SQL"],
                        nice_to_have=["Kafka"], practices=[], unshown=["Kafka"], llm=llm)

    def test_draft_keeps_every_role_and_all_evidence(self):
        out = self.write(FakeLLM(self.GOOD))
        self.assertEqual([e["company"] for e in out["experience"]], ["Acme Health", "Beta"])
        self.assertIn("orchestration", out["experience"][0]["bullets"][0])
        self.assertEqual(out["_plan"]["kept_own_words"], [])
        self.assertIn("Kafka", out["skills"])   # unshown tool: Skills only

    def test_bad_bullet_is_retried_then_falls_back_to_own_words(self):
        bad = dict(self.GOOD, r0b1="Wrote SQL marts for risk scoring used by 40 analysts, cutting costs 30%.")
        llm = FakeLLM(bad, retry={"r0b1": "Wrote SQL marts with Kafka for risk scoring used by 12 analysts."})
        out = self.write(llm)
        self.assertIn("Planned Writer (fixes)", llm.labels)
        self.assertIn(MASTER["experience"][0]["bullets"][1], out["experience"][0]["bullets"])
        self.assertEqual(out["_plan"]["kept_own_words"], ["r0b1"])

    def test_retry_that_fixes_the_bullet_is_used(self):
        bad = dict(self.GOOD, r0b1="Spearheaded SQL marts for risk scoring used by 12 analysts.")
        out = self.write(FakeLLM(bad, retry={"r0b1": self.GOOD["r0b1"]}))
        self.assertIn(self.GOOD["r0b1"], out["experience"][0]["bullets"])

    def test_filler_summary_falls_back_to_the_candidates_own(self):
        out = self.write(FakeLLM(self.GOOD, summary="Results-driven engineer offering robust expertise."))
        self.assertEqual(out["summary"], MASTER["summary"])

    def test_model_unavailable_returns_none(self):
        self.assertIsNone(self.write(lambda *a, **k: None))


class EngineUsesPlannerTest(unittest.TestCase):
    def test_pipeline_drafts_with_the_planner(self):
        import danis_engine
        llm = FakeLLM(WriteTest.GOOD)
        with patch.dict(os.environ, {"RECRUITER_REVIEW": "0", "PLANNED_WRITER": "1"}), \
             patch.object(danis_engine, "get_gemini_client", return_value=None), \
             patch.object(danis_engine, "_call_json_llm", side_effect=llm), \
             patch.object(danis_engine, "run_writer_phase", side_effect=AssertionError("single-pass writer used")), \
             patch.object(danis_engine, "run_editor_phase", side_effect=lambda d, *a, **k: d):
            out = danis_engine.execute_danis_engine_pipeline(
                base_resume=MASTER, jd_text="Data Engineer. Requirements: orchestration, SQL, Python.",
                missing_keywords=["orchestration"], company="Target", role="Data Engineer",
                target_keywords=["orchestration", "SQL", "Python"])
        self.assertIn("Planned Writer", llm.labels)
        self.assertEqual([e["company"] for e in out["experience"]], ["Acme Health", "Beta"])
        self.assertIn("orchestration", " ".join(out["experience"][0]["bullets"]))


if __name__ == "__main__":
    unittest.main()
