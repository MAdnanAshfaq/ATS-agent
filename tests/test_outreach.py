import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _isolation  # noqa: F401

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from flask import Flask

import outreach_context as oc
import outreach_generator as og
import outreach_store as store
from outreach_routes import create_outreach_blueprint

MASTER = {
    "name": "Alex Morgan",
    "contact": {"email": "alex@example.com", "phone": "+1 555-0100", "linkedin": "linkedin.com/in/alexm"},
    "summary": "Data engineer building streaming pipelines.",
    "skills": ["Python", "Spark", "Kafka", "Airflow"],
    "experience": [{"company": "Acme", "title": "Data Engineer", "bullets": [
        "Built Spark pipelines processing 40M events a day for billing analytics.",
        "Cut Airflow DAG failures by 35% by adding data contracts and retries.",
    ]}],
}

RUN = {
    "company": "Northwind", "role": "Senior Data Engineer",
    "url": "https://boards.greenhouse.io/northwind/jobs/4567890?gh_jid=4567890",
    "jd_text": "Senior Data Engineer, Data Platform team. Req ID: R-20431. You will run Spark and Kafka "
               "pipelines and own Airflow orchestration. Must have Spark experience.",
    "target_keywords": ["Spark", "Airflow", "Kafka"],
    "tailored_resume": MASTER,
}

APOLLO_CSV = (
    "First Name,Last Name,Title,Company,Email,Email Status,Person Linkedin Url\n"
    "Jamie,Rivera,Engineering Manager - Data Platform,Northwind,jamie@northwind.com,Verified,linkedin.com/in/jamier\n"
    "Sam,Lee,Technical Recruiter,Northwind,sam@northwind.com,Guessed,\n"
    "Bad,Row,Engineer,Northwind,not-an-email,Verified,\n"
)


class TestContext(unittest.TestCase):
    def test_req_id_and_domain(self):
        self.assertEqual(oc.extract_req_id(RUN["jd_text"]), "R-20431")
        self.assertEqual(oc.extract_req_id("", RUN["url"]), "4567890")
        self.assertEqual(oc.company_domain_from_url(RUN["url"]), "")
        self.assertEqual(oc.company_domain_from_url("https://careers.northwind.com/x"), "northwind.com")

    def test_fallback_context_pairs_requirements_with_real_bullets(self):
        ctx = oc.build_context(RUN, use_llm=False)
        self.assertEqual(ctx["req_id"], "R-20431")
        bullets = {b["text"] for b in oc.collect_bullets(MASTER)}
        for r in ctx["top_requirements"]:
            if r["proof_point"]:
                self.assertIn(r["proof_point"], bullets)
        self.assertEqual(ctx["top_requirements"][0]["requirement"], "Spark")
        self.assertIn("Data Engineering Manager", ctx["personas"][0]["titles"])

    def test_llm_context_rejects_out_of_range_proof(self):
        fake = {"top_requirements": [{"requirement": "Spark in production", "proof_index": 0},
                                     {"requirement": "Kafka", "proof_index": 99}],
                "hiring_manager_titles": ["Data Platform Manager"]}
        with patch.object(oc, "_llm_json", return_value=fake):
            ctx = oc.build_context(RUN)
        self.assertEqual(ctx["top_requirements"][0]["proof_point"], MASTER["experience"][0]["bullets"][0])
        self.assertEqual(ctx["top_requirements"][1]["proof_point"], "")
        self.assertEqual(ctx["personas"][0]["titles"], ["Data Platform Manager"])

    def test_persona_classification(self):
        self.assertEqual(oc.classify_persona("Senior Technical Recruiter"), "recruiter")
        self.assertEqual(oc.classify_persona("Engineering Manager"), "hiring_manager")
        self.assertEqual(oc.classify_persona("Co-Founder & CTO"), "skip_level")
        self.assertEqual(oc.classify_persona("Senior Data Engineer"), "peer")

    def test_apollo_csv_import(self):
        contacts, errors = oc.parse_contacts_csv(APOLLO_CSV)
        self.assertEqual(len(contacts), 2)
        self.assertEqual(len(errors), 1)
        jamie, sam = contacts
        self.assertEqual(jamie["persona"], "hiring_manager")
        self.assertEqual(jamie["email_status"], "verified")
        self.assertTrue(jamie["linkedin_url"].startswith("https://"))
        self.assertEqual(sam["persona"], "recruiter")
        self.assertEqual(sam["email_status"], "guessed")


class TestReview(unittest.TestCase):
    def setUp(self):
        self.allowed = og.allowed_numbers(MASTER, RUN["jd_text"])

    def test_ungrounded_numbers(self):
        self.assertEqual(og.ungrounded_numbers("Cut failures by 35% across 40M events.", self.allowed), [])
        self.assertEqual(og.ungrounded_numbers("Saved $2M and grew usage 3x.", self.allowed), ["$2M", "3x"])
        self.assertEqual(og.ungrounded_numbers("Open to a 15-minute chat?", self.allowed), [])

    def test_check_step_flags_problems(self):
        step = {"id": "s", "step": 0, "channel": "email", "subject": "",
                "body": "I hope this finds you well. I improved revenue by 50%. Resume attached. Hi [Name]"}
        issues = " ".join(og.check_step(step, "hiring_manager", self.allowed, og._banned_terms()))
        self.assertIn("hope this finds you well", issues)
        self.assertIn("50%", issues)
        self.assertIn("placeholder", issues)
        self.assertIn("subject", issues)
        self.assertIn("attach", issues)

    def test_fallback_sequence_is_grounded_and_has_opt_out(self):
        camp = {"job_key": "run_1", "company": "Northwind", "role": "Senior Data Engineer",
                "context": oc.build_context(RUN, use_llm=False), "applied_at": ""}
        contact = oc.make_contact({"full_name": "Jamie Rivera", "title": "Engineering Manager"})
        seq = og.generate_sequence(camp, contact, MASTER, oc.candidate_profile(MASTER), self.allowed, use_llm=False)
        emails = [s for s in seq["steps"] if s["channel"] == "email"]
        self.assertEqual([s["day"] for s in emails], [0, 4, 10])
        self.assertIn(og.OPT_OUT_LINE, emails[-1]["body"])
        self.assertTrue(emails[1]["subject"].startswith("Re: "))
        self.assertFalse([f for f in seq["review"]["findings"] if "not in your resume" in f["issue"]])

    def test_llm_fix_is_applied(self):
        camp = {"job_key": "run_1", "company": "Northwind", "role": "Senior Data Engineer",
                "context": oc.build_context(RUN, use_llm=False), "applied_at": ""}
        contact = oc.make_contact({"full_name": "Jamie Rivera", "title": "Engineering Manager"})
        raw = {"emails": [{"subject": "Spark at Northwind", "body": "Hi Jamie, I grew revenue by 80%. Chat?"},
                          {"body": "Hi Jamie, another example."}, {"body": "Hi Jamie, last note."}],
               "linkedin_note": "Hi Jamie, applied for the data role.", "grounding": []}
        calls = []

        def fake_llm(prompt, label, **kw):
            calls.append(label)
            if label == "Outreach Writer":
                return raw
            step_id = json.loads(prompt.split("MESSAGES:\n", 1)[1])[0]["id"]
            return {"fixed": [{"id": step_id, "subject": "Spark at Northwind",
                               "body": "Hi Jamie, I built Spark pipelines processing 40M events a day. Chat?"}]}

        with patch.object(og, "_llm_json", side_effect=fake_llm):
            seq = og.generate_sequence(camp, contact, MASTER, oc.candidate_profile(MASTER), self.allowed)
        first = seq["steps"][0]
        self.assertIn("40M", first["body"])
        self.assertNotIn("80%", first["body"])
        self.assertTrue(seq["review"]["changes"])
        self.assertIn("HollaBuddy Outreach Review", calls)


class TestScheduleAndReplies(unittest.TestCase):
    def _contact_with_sequence(self):
        camp = {"job_key": "run_1", "company": "Northwind", "role": "Senior Data Engineer",
                "context": oc.build_context(RUN, use_llm=False), "applied_at": "", "status": "draft"}
        contact = oc.make_contact({"full_name": "Sam Lee", "title": "Technical Recruiter", "email": "sam@n.com"})
        contact["sequence"] = og.generate_sequence(camp, contact, MASTER, oc.candidate_profile(MASTER),
                                                   og.allowed_numbers(MASTER), use_llm=False)
        camp["contacts"] = [contact]
        return camp, contact

    def test_followups_are_due_after_first_send(self):
        camp, contact = self._contact_with_sequence()
        steps = contact["sequence"]["steps"]
        e0, e1 = steps[0], steps[1]
        due_now = {i["step_id"] for i in og.due_items(camp)}
        self.assertIn(e0["id"], due_now)
        self.assertNotIn(e1["id"], due_now)
        with self.assertRaises(ValueError):
            og.mark_step(contact, e1["id"], "sent")
        og.mark_step(contact, e0["id"], "sent")
        self.assertEqual(contact["status"], "active")
        later = datetime.now(timezone.utc) + timedelta(days=3, minutes=1)
        self.assertIn(e1["id"], {i["step_id"] for i in og.due_items(camp, now=later)})
        self.assertNotIn(e1["id"], {i["step_id"] for i in og.due_items(camp)})

    def test_reply_stops_sequence(self):
        camp, contact = self._contact_with_sequence()
        og.mark_step(contact, contact["sequence"]["steps"][0]["id"], "sent")
        analysis = og.classify_reply("Happy to chat, here is my calendly.", camp, contact, {}, use_llm=False)
        self.assertEqual(analysis["classification"], "interested")
        og.apply_reply(camp, contact, "Happy to chat", analysis)
        self.assertEqual(contact["status"], "replied")
        self.assertEqual(camp["status"], "replied")
        self.assertFalse(og.due_items(camp))

    def test_auto_reply_keeps_sequence(self):
        camp, contact = self._contact_with_sequence()
        analysis = og.classify_reply("Automatic reply: I am out of the office", camp, contact, {}, use_llm=False)
        self.assertEqual(analysis["classification"], "auto_reply")
        og.apply_reply(camp, contact, "ooo", analysis)
        self.assertEqual(contact["status"], "new")
        self.assertTrue(og.due_items(camp))


class TestRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="outreach_test_"))
        (self.tmp / "logs").mkdir()
        with open(self.tmp / "logs" / "run_20260101_120000.json", "w", encoding="utf-8") as f:
            json.dump(RUN, f)
        self.db_patch = patch.object(store.db_layer, "is_db_available", return_value=False)
        self.db_patch.start()
        app = Flask(__name__)
        app.register_blueprint(create_outreach_blueprint(
            login_required=lambda f: f, get_username=lambda: "alex", get_output_dir=lambda: self.tmp,
            get_settings=lambda: {}, load_master_resume=lambda: MASTER, use_llm=False))
        self.client = app.test_client()

    def tearDown(self):
        self.db_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_flow(self):
        c = self.client
        r = c.post("/api/outreach/campaigns", json={"job_key": "run_20260101_120000.json"})
        self.assertEqual(r.status_code, 200, r.get_json())
        key = r.get_json()["campaign"]["job_key"]
        self.assertEqual(key, "run_20260101_120000")

        r = c.post(f"/api/outreach/campaigns/{key}/contacts/import", json={"csv": APOLLO_CSV})
        body = r.get_json()
        self.assertEqual(body["added"], 2)
        self.assertEqual(len(body["skipped"]), 1)
        jamie = body["campaign"]["contacts"][0]

        r = c.post(f"/api/outreach/campaigns/{key}/contacts/import", json={"csv": APOLLO_CSV})
        self.assertEqual(r.get_json()["added"], 0)

        r = c.post(f"/api/outreach/campaigns/{key}/contacts/{jamie['id']}/generate", json={})
        seq = r.get_json()["campaign"]["contacts"][0]["sequence"]
        first = seq["steps"][0]

        r = c.patch(f"/api/outreach/campaigns/{key}/contacts/{jamie['id']}/steps/{first['id']}",
                    json={"body": "Hi Jamie, I boosted revenue 90%. Chat?"})
        findings = r.get_json()["campaign"]["contacts"][0]["sequence"]["review"]["findings"]
        self.assertTrue(any("90%" in f["issue"] for f in findings))

        r = c.patch(f"/api/outreach/campaigns/{key}/contacts/{jamie['id']}/steps/{first['id']}", json={"action": "sent"})
        self.assertEqual(r.get_json()["campaign"]["status"], "active")

        r = c.post(f"/api/outreach/campaigns/{key}/contacts/{jamie['id']}/replies",
                   json={"text": "Please remove me from your list."})
        self.assertEqual(r.get_json()["reply"]["classification"], "opt_out")

        # Opted-out people can't be added to another campaign.
        with open(self.tmp / "logs" / "run_20260102_120000.json", "w", encoding="utf-8") as f:
            json.dump(RUN, f)
        c.post("/api/outreach/campaigns", json={"job_key": "run_20260102_120000"})
        r = c.post("/api/outreach/campaigns/run_20260102_120000/contacts",
                   json={"full_name": "Jamie Rivera", "email": "jamie@northwind.com"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not to be contacted", r.get_json()["error"])

        r = c.get("/api/outreach/campaigns")
        self.assertEqual(len(r.get_json()["campaigns"]), 2)

    def test_bad_keys_and_missing(self):
        self.assertEqual(self.client.post("/api/outreach/campaigns", json={"job_key": "../etc"}).status_code, 400)
        self.assertEqual(self.client.post("/api/outreach/campaigns", json={"job_key": "run_missing"}).status_code, 404)
        self.assertEqual(self.client.get("/api/outreach/campaigns/run_missing").status_code, 404)


if __name__ == "__main__":
    unittest.main()
