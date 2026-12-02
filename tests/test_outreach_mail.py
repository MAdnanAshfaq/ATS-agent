import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _isolation  # noqa: F401

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

import company_research as cr
import outreach_context as oc
import outreach_generator as og
import outreach_mail as mail
import outreach_store as store
from outreach_routes import create_outreach_blueprint
from test_outreach import MASTER, RUN

CSV = ("First Name,Last Name,Title,Email,Email Status\n"
       "Jamie,Rivera,Engineering Manager,jamie@northwind.com,Verified\n"
       "Sam,Lee,Technical Recruiter,sam.lee@northwind.com,Guessed\n")


class TestMailHelpers(unittest.TestCase):
    def test_encrypt_roundtrip_and_wrong_secret(self):
        tok = mail.encrypt("s3cret", "abcd efgh")
        self.assertNotIn("abcd", tok)
        self.assertEqual(mail.decrypt("s3cret", tok), "abcd efgh")
        self.assertEqual(mail.decrypt("other", tok), "")

    def test_config_presets_and_validation(self):
        cfg = mail.normalize_config({"email": "Me@Gmail.com", "daily_cap": 99})
        self.assertEqual((cfg["smtp_host"], cfg["smtp_port"], cfg["imap_host"]), ("smtp.gmail.com", 465, "imap.gmail.com"))
        self.assertEqual(cfg["daily_cap"], mail.MAX_DAILY_CAP)
        with self.assertRaises(ValueError):
            mail.normalize_config({"email": "me@mycompany.dev"})  # unknown provider needs hosts
        with self.assertRaises(ValueError):
            mail.normalize_config({"email": "nope"})

    def test_strip_quoted(self):
        text = "Sure, Thursday works.\n\nOn Mon, Dec 1, 2026 at 9:00 AM Alex <a@x.com> wrote:\n> Hi Jamie"
        self.assertEqual(mail.strip_quoted(text), "Sure, Thursday works.")

    def test_blocked_smtp_is_reported(self):
        with patch("smtplib.SMTP_SSL", side_effect=OSError(101, "Network is unreachable")):
            r = mail.test_smtp({"smtp_host": "smtp.gmail.com", "smtp_port": 465, "email": "a@gmail.com"}, "pw")
        self.assertEqual(r["kind"], "blocked")


class TestResearch(unittest.TestCase):
    def test_hooks_must_quote_the_page(self):
        pages = [{"url": "https://northwind.com/", "text": "Northwind moves freight for 4,000 shippers. "
                                                          "We just launched real-time tracking in Europe."}]
        fake = {"hooks": [
            {"fact": "Launched real-time tracking in Europe", "quote": "We just launched real-time tracking in Europe.", "page": 0},
            {"fact": "Raised a Series C", "quote": "Northwind raised a $90M Series C led by Sequoia.", "page": 0},
        ]}
        with patch.object(oc, "_llm_json", return_value=fake):
            r = cr.find_hooks("Northwind", "Data Engineer", "northwind.com", pages=pages)
        self.assertEqual([h["fact"] for h in r["hooks"]], ["Launched real-time tracking in Europe"])

    def test_context_block_uses_hooks(self):
        camp = {"company": "Northwind", "role": "DE", "context": {"hooks": [{"fact": "Ships in Europe"}]}}
        self.assertIn("Ships in Europe", og._context_block(camp))
        self.assertIn("none researched", og._context_block({"company": "N", "role": "R", "context": {}}))


class TestStats(unittest.TestCase):
    def test_reply_rate_excludes_bounces(self):
        sent = {"steps": [{"channel": "email", "step": 0, "status": "sent"}]}
        camps = [{"status": "interviewing", "contacts": [
            {"persona": "recruiter", "sequence": sent, "replies": [{"classification": "interested"}], "status": "replied"},
            {"persona": "recruiter", "sequence": sent, "replies": [], "status": "active"},
            {"persona": "peer", "sequence": sent, "replies": [{"classification": "bounce"}], "status": "bounced"},
            {"persona": "peer", "sequence": {"steps": []}, "replies": [], "status": "new"},
        ]}]
        st = og.stats(camps)
        self.assertEqual(st["total"]["contacted"], 3)
        self.assertEqual(st["total"]["reply_rate"], 50)
        self.assertEqual(st["by_persona"]["recruiter"]["reply_rate"], 50)
        self.assertIsNone(st["by_persona"]["peer"]["reply_rate"])
        self.assertEqual(st["interviewing"], 1)


class TestMailRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="outreach_mail_test_"))
        (self.tmp / "logs").mkdir()
        (self.tmp / "logs" / "run_20260101_120000.json").write_text(json.dumps(RUN), encoding="utf-8")
        self.db_patch = patch.object(store.db_layer, "is_db_available", return_value=False)
        self.db_patch.start()
        app = Flask(__name__)
        app.register_blueprint(create_outreach_blueprint(
            login_required=lambda f: f, get_username=lambda: "alex", get_output_dir=lambda: self.tmp,
            get_settings=lambda: {}, load_master_resume=lambda: MASTER, get_secret=lambda: "test-secret",
            use_llm=False))
        self.c = app.test_client()
        self.key = "run_20260101_120000"
        self.c.post("/api/outreach/campaigns", json={"job_key": self.key})
        self.c.post(f"/api/outreach/campaigns/{self.key}/contacts/import", json={"csv": CSV})
        camp = self.c.post(f"/api/outreach/campaigns/{self.key}/generate-all", json={}).get_json()["campaign"]
        self.jamie, self.sam = camp["contacts"]

    def tearDown(self):
        self.db_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _connect(self, smtp="ok"):
        ok = {"ok": True, "kind": "ok", "message": "fine"}
        smtp_r = ok if smtp == "ok" else {"ok": False, "kind": smtp, "message": "blocked here"}
        with patch.object(mail, "test_smtp", return_value=smtp_r), patch.object(mail, "test_imap", return_value=ok):
            return self.c.post("/api/outreach/mail", json={"email": "alex@gmail.com", "password": "abcd efgh ijkl mnop"}).get_json()

    def test_settings_store_password_encrypted(self):
        m = self._connect()["mail"]
        self.assertTrue(m["configured"])
        self.assertNotIn("password", json.dumps(m).replace("has_password", ""))
        raw = (self.tmp / "outreach" / "_mail.json").read_text(encoding="utf-8")
        self.assertNotIn("abcdefghijklmnop", raw)
        self.assertEqual(self.c.get("/api/outreach/campaigns").get_json()["campaigns"][0]["job_key"], self.key)

    def test_send_threads_followups_and_guards(self):
        self._connect()
        steps = self.jamie["sequence"]["steps"]
        base = f"/api/outreach/campaigns/{self.key}/contacts/{self.jamie['id']}/steps"
        self.assertEqual(self.c.post(f"{base}/{steps[1]['id']}/send", json={}).status_code, 400)  # email 1 first
        calls = []

        def fake_send(cfg, pw, to, subject, body, in_reply_to="", references=""):
            calls.append((to, subject, in_reply_to, pw))
            return f"<m{len(calls)}@gmail.com>"

        with patch.object(mail, "send", side_effect=fake_send), patch("outreach_routes.time.time", side_effect=[1000, 1000, 2000, 2000, 2000]):
            r = self.c.post(f"{base}/{steps[0]['id']}/send", json={})
            self.assertEqual(r.status_code, 200, r.get_json())
            r = self.c.post(f"{base}/{steps[1]['id']}/send", json={})
            self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(calls[0][3], "abcdefghijklmnop")           # spaces removed from app password
        self.assertEqual(calls[1][2], "<m1@gmail.com>")              # follow-up replies to email 1
        self.assertTrue(calls[1][1].startswith("Re: "))
        sent = r.get_json()["campaign"]["contacts"][0]["sequence"]["steps"]
        self.assertEqual(sent[0]["message_id"], "<m1@gmail.com>")

        # Guessed address needs confirmation.
        sam_first = self.sam["sequence"]["steps"][0]["id"]
        r = self.c.post(f"/api/outreach/campaigns/{self.key}/contacts/{self.sam['id']}/steps/{sam_first}/send", json={})
        self.assertEqual(r.status_code, 409)

    def test_blocked_host_refuses_send(self):
        self._connect(smtp="blocked")
        first = self.jamie["sequence"]["steps"][0]["id"]
        r = self.c.post(f"/api/outreach/campaigns/{self.key}/contacts/{self.jamie['id']}/steps/{first}/send", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("blocked", r.get_json()["error"])

    def test_inbox_replies_and_bounces(self):
        self._connect()
        for ct in (self.jamie, self.sam):
            first = ct["sequence"]["steps"][0]["id"]
            self.c.patch(f"/api/outreach/campaigns/{self.key}/contacts/{ct['id']}/steps/{first}", json={"action": "sent"})
        found = [
            {"contact_id": self.jamie["id"], "kind": "reply", "message_id": "<r1@nw.com>", "text": "Happy to chat, here is my calendly", "subject": "", "date": ""},
            {"contact_id": self.sam["id"], "kind": "bounce", "message_id": "<b1@google.com>", "text": "", "subject": "", "date": ""},
        ]
        with patch.object(mail, "fetch_messages", return_value=found) as fm:
            r = self.c.post("/api/outreach/replies/check", json={"force": True}).get_json()
            self.assertEqual(len(fm.call_args[0][2]), 2)
        self.assertEqual(r["new"], 2)
        with patch.object(mail, "fetch_messages", return_value=found):
            again = self.c.post("/api/outreach/replies/check", json={"force": True}).get_json()
        self.assertEqual(again["new"], 0)                            # same messages aren't recorded twice
        camp = self.c.get(f"/api/outreach/campaigns/{self.key}").get_json()["campaign"]
        jamie, sam = camp["contacts"]
        self.assertEqual(jamie["status"], "replied")
        self.assertEqual(jamie["replies"][0]["classification"], "interested")
        self.assertEqual(sam["status"], "bounced")
        self.assertEqual(sam["email_suggestion"]["email"], "sam@northwind.com")  # jamie@ taught "first"
        st = self.c.get("/api/outreach/stats").get_json()["stats"]
        self.assertEqual(st["total"]["reply_rate"], 100)


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL for fetch_messages."""
    def __init__(self, msgs):
        self.msgs = msgs  # list of (from, raw bytes)
        self.searches = []

    def login(self, *a):
        return "OK", []

    def select(self, *a, **k):
        return "OK", [b"3"]

    def search(self, charset, query):
        self.searches.append(query)
        if "mailer-daemon" in query:
            ids = [str(i + 1).encode() for i, (frm, _) in enumerate(self.msgs) if "mailer-daemon" in frm]
        else:
            addr = query.split('FROM "')[1].split('"')[0]
            ids = [str(i + 1).encode() for i, (frm, _) in enumerate(self.msgs) if frm == addr]
        return "OK", [b" ".join(ids)]

    def fetch(self, num, what):
        return "OK", [(b"1", self.msgs[int(num) - 1][1])]

    def logout(self):
        pass


class TestFetchMessages(unittest.TestCase):
    def test_reply_bounce_and_seen(self):
        from datetime import datetime, timezone
        crlf = "\r\n"
        reply = crlf.join([
            "From: Jamie <jamie@northwind.com>", "Message-ID: <r1@nw>", "Subject: Re: Spark",
            "Content-Type: text/plain", "", "Sure, Thursday 2pm works.", "",
            "On Mon, Dec 1, 2026 at 9:00 AM Alex <a@gmail.com> wrote:", "> Hi Jamie", ""]).encode()
        old = crlf.join(["From: jamie@northwind.com", "Message-ID: <old@nw>", "", "Thanks"]).encode()
        bounce = crlf.join([
            "From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Message-ID: <b1@g>",
            "Content-Type: text/plain", "", "Address not found: sam.lee@northwind.com", ""]).encode()
        fake = FakeIMAP([("jamie@northwind.com", reply), ("jamie@northwind.com", old),
                         ("mailer-daemon@googlemail.com", bounce)])
        since = datetime(2026, 12, 1, tzinfo=timezone.utc)
        watch = [{"contact_id": "c1", "email": "jamie@northwind.com", "since": since, "seen": {"<old@nw>"}},
                 {"contact_id": "c2", "email": "sam.lee@northwind.com", "since": since, "seen": set()}]
        with patch("imaplib.IMAP4_SSL", return_value=fake):
            found = mail.fetch_messages({"imap_host": "imap.gmail.com", "imap_port": 993, "email": "a@gmail.com"}, "pw", watch)
        self.assertEqual([(f["contact_id"], f["kind"]) for f in found], [("c1", "reply"), ("c2", "bounce")])
        self.assertEqual(found[0]["text"], "Sure, Thursday 2pm works.")
        self.assertIn("SINCE 30-Nov-2026", fake.searches[0])


if __name__ == "__main__":
    unittest.main()
