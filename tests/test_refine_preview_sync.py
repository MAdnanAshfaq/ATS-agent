import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401  (keeps tests off the real DB cache and data/ files)
import unittest
import json
import tempfile
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

from hollabuddy import chat_with_hollabuddy


class TestRefinePreviewSync(unittest.TestCase):
    def test_hollabuddy_refine_param_parsing_order_independence(self):
        """Verify that instruction and company are parsed correctly regardless of ordering."""
        def fake_exec(call_fn):
            mock_client = MagicMock()
            mock_resp = MagicMock()
            mock_resp.text = "I've revised your bullet point! [[ACTION:refine_resume|company=Beehiiv|instruction=Rewrite bullet 2 to highlight Kafka and high-scale ingestion]]"
            mock_resp.candidates = [MagicMock(finish_reason="STOP")]
            mock_client.models.generate_content.return_value = mock_resp
            return call_fn(mock_client)

        with patch("hollabuddy.get_all_gemini_keys", return_value=["dummy_key"]), \
             patch("hollabuddy.execute_with_failover", side_effect=fake_exec):
            res = chat_with_hollabuddy("update bullet 2 for beehiiv")
            self.assertIsNotNone(res.get("action"))
            action = res["action"]
            self.assertEqual(action["type"], "refine_resume")
            self.assertEqual(action["params"].get("company"), "Beehiiv")
            self.assertIn("Kafka", action["params"].get("instruction", ""))

    def test_refine_updates_run_log_and_preview_serves_tailored(self):
        """Test that preview endpoint inspects run logs and serves tailored resume."""
        from app import app
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            logs_dir = tmp_path / "logs"
            logs_dir.mkdir(parents=True)

            log_file = logs_dir / "run_20260909_999999.json"
            sample_tailored = {
                "name": "Jane Doe",
                "title": "Lead Kafka Architect",
                "experience": [
                    {
                        "company": "Beehiiv",
                        "role": "Lead Data Engineer",
                        "bullets": ["Engineered high-scale Kafka pipelines handling 10M events daily."]
                    }
                ]
            }
            log_file.write_text(json.dumps({
                "company": "Beehiiv",
                "role": "Lead Data Engineer",
                "output_file": "Beehiiv_Lead_Data_Engineer/Jane_Doe_Resume.docx",
                "relative_file_path": "Beehiiv_Lead_Data_Engineer/Jane_Doe_Resume.docx",
                "tailored_resume": sample_tailored
            }), encoding="utf-8")

            with app.test_client() as client, \
                 patch("app.get_user_output_dir", return_value=tmp_path), \
                 patch("flask_login.utils._get_user", return_value=MagicMock(is_authenticated=True, data_dir=tmp_path, username="testuser")):
                
                resp = client.get("/api/preview/Beehiiv_Lead_Data_Engineer/Jane_Doe_Resume.docx")
                self.assertEqual(resp.status_code, 200)
                html_text = resp.data.decode("utf-8")
                self.assertIn("Lead Kafka Architect", html_text)
                self.assertIn("Engineered high-scale Kafka pipelines", html_text)


class TestChatEditIsApplied(unittest.TestCase):
    """HollaBuddy said the resume was changed but the preview showed the old one."""

    BASE = {"name": "Jane Doe", "contact": {}, "summary": "Old summary.", "skills": ["Python"],
            "experience": [{"company": "Strive", "title": "Data Engineer", "dates": "2020 – 2024",
                            "bullets": ["OLD BULLET built pipelines."]}], "education": []}

    def test_requested_edit_is_not_replaced_by_review_fixes(self):
        from app import _resolve_chat_action
        fixed = dict(self.BASE, summary="Reviewed summary.")
        llm = {"type": "refine_resume", "params": {"company": "Acme", "instruction": "Rewrite bullet 1 about Kafka"}}
        act = _resolve_chat_action(llm, "change bullet 1 to mention Kafka and improve it", self.BASE,
                                   {"changed": True, "resume": fixed, "review": {"fixed": ["x"]}}, "Acme", "DE")
        self.assertEqual(act["type"], "refine_resume")
        self.assertEqual(act["params"]["instruction"], "Rewrite bullet 1 about Kafka")
        self.assertIs(act["params"]["current_resume"], fixed)  # edit applied on top of the fixed resume
        self.assertNotIn("replacement_resume", act["params"])

    def test_review_fixes_alone_still_saved(self):
        from app import _resolve_chat_action
        fixed = dict(self.BASE, summary="Reviewed summary.")
        act = _resolve_chat_action(None, "is this a good fit?", self.BASE, {"changed": True, "resume": fixed}, "Acme", "DE")
        self.assertIs(act["params"]["replacement_resume"], fixed)

    def test_edit_request_does_not_rerun_full_pipeline(self):
        from app import _resolve_chat_action
        act = _resolve_chat_action({"type": "tailor_resume", "params": {}}, "make my summary shorter", self.BASE, None, "Acme", "DE")
        self.assertEqual(act["type"], "refine_resume")
        self.assertEqual(act["params"]["instruction"], "make my summary shorter")
        act = _resolve_chat_action({"type": "tailor_resume", "params": {}}, "re-run the pipeline please", self.BASE, None, "Acme", "DE")
        self.assertEqual(act["type"], "tailor_resume")

    def _env(self, tmp):
        out = tmp / "output"
        (out / "logs").mkdir(parents=True)
        (tmp / "base_resume.json").write_text(json.dumps(self.BASE), encoding="utf-8")
        from resume_builder import build_resume_docx
        doc = build_resume_docx(self.BASE, "Acme", "Data Engineer", output_dir=str(out))
        (out / "logs" / "run_20260101_000000.json").write_text(json.dumps({
            "company": "Acme", "role": "Data Engineer", "output_file": doc, "tailored_resume": self.BASE}), encoding="utf-8")
        user = MagicMock(is_authenticated=True, data_dir=tmp, username="t", output_dir=str(out))
        patches = [patch("app.get_user_output_dir", return_value=out),
                   patch("app.get_user_resume_path", return_value=tmp / "base_resume.json"),
                   patch("app.db_layer.is_db_available", return_value=False),
                   patch("flask_login.utils._get_user", return_value=user),
                   patch("resume_builder.convert_to_pdf", return_value=None)]
        return out, doc, patches

    def test_saved_edit_shows_in_preview_for_old_and_new_paths(self):
        import copy
        from app import app
        with tempfile.TemporaryDirectory() as d:
            out, doc, patches = self._env(Path(d))
            new = copy.deepcopy(self.BASE)
            new["experience"][0]["bullets"] = ["NEW BULLET cut load time in half."]
            for p in patches:
                p.start()
            try:
                with app.test_client() as c:
                    r = c.post("/api/refine-resume", json={
                        "instruction": "x", "folder_path": os.path.dirname(doc), "company": "Acme",
                        "role": "Data Engineer", "current_resume": self.BASE, "replacement_resume": new}).get_json()
                    self.assertTrue(r["changed"])
                    # Files stay in the job's folder, next to the saved resume JSON.
                    self.assertEqual(r["relative_path"].count("/"), 1)
                    old_rel = os.path.relpath(doc, out).replace("\\", "/")
                    for path in (r["relative_path"], old_rel):
                        html = c.get("/api/preview/" + path).data.decode()
                        self.assertIn("NEW BULLET", html)
                        self.assertNotIn("OLD BULLET", html)
            finally:
                for p in patches:
                    p.stop()

    def test_no_change_is_reported_not_claimed(self):
        from app import app
        with tempfile.TemporaryDirectory() as d:
            out, doc, patches = self._env(Path(d))
            for p in patches:
                p.start()
            try:
                with app.test_client() as c, \
                     patch("resume_refiner.refine_tailored_resume", return_value=(self.BASE, "Applied revisions.")), \
                     patch("resume_rules.apply_system_rules", side_effect=lambda r, *a, **k: (r, [])):
                    r = c.post("/api/refine-resume", json={
                        "instruction": "add Snowflake", "folder_path": os.path.dirname(doc), "company": "Acme",
                        "role": "Data Engineer", "current_resume": self.BASE}).get_json()
                self.assertTrue(r["success"])
                self.assertFalse(r["changed"])
                self.assertIn("No change was made", r["change_summary"])
                self.assertFalse((Path(os.path.dirname(doc)) / "tailored_resume.json").exists())
            finally:
                for p in patches:
                    p.stop()


if __name__ == "__main__":
    unittest.main()

