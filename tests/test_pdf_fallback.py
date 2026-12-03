import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401

import pdfplumber

import resume_builder
import resume_html
from resume_pdf_fallback import render_resume_pdf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resume():
    with open(os.path.join(ROOT, "base_resume.json"), encoding="utf-8") as f:
        return json.load(f)


class TestPdfWithoutBrowser(unittest.TestCase):
    """On Render the headless browser dies; Download PDF used to hand the user a JSON error file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        resume_html._pdf_unavailable_until = 0.0

    def test_fallback_renders_selectable_text_in_order(self):
        r = _resume()
        r["summary"] += " Ünïcödé “quotes” — dash → arrow 日本"
        out = os.path.join(self.tmp, "r.pdf")
        self.assertTrue(render_resume_pdf(r, out, role="Data Engineer"))
        with pdfplumber.open(out) as pdf:
            text = "\n".join(p.extract_text() or "" for p in pdf.pages)
        self.assertIn(r["name"].upper(), text)
        self.assertIn(r["experience"][0]["company"], text)
        self.assertLess(text.index("PROFESSIONAL SUMMARY"), text.index("PROFESSIONAL EXPERIENCE"))
        self.assertIn("Ünïcödé", text)

    def test_convert_to_pdf_succeeds_when_browser_is_down(self):
        r = _resume()
        docx = resume_builder.build_resume_docx(r, "Acme", "Data Engineer", output_dir=self.tmp)
        resume_html._pdf_unavailable_until = time.time() + 600  # Chromium marked down
        with patch.object(resume_builder.sys, "platform", "linux"):  # no Word COM either
            pdf = resume_builder.convert_to_pdf(docx, resume_dict=r, force_refresh=True)
        self.assertTrue(pdf and pdf.endswith(".pdf") and os.path.getsize(pdf) > 1000)
        with pdfplumber.open(pdf) as doc:
            self.assertIn(r["name"].upper(), doc.pages[0].extract_text())


class TestFileNamesUseThePlainTitle(unittest.TestCase):
    """A role like 'BI Analytics Engineer (Solaris Health Holdings equivalent)' leaked into file names."""

    def test_parenthetical_note_is_not_in_the_file_name(self):
        tmp = tempfile.mkdtemp()
        r = _resume()
        role = "BI Analytics Engineer (Solaris Health Holdings equivalent)"
        docx = resume_builder.build_resume_docx(r, "Solaris Health Holdings", role, output_dir=tmp)
        self.assertEqual(os.path.basename(os.path.dirname(docx)), "Solaris_Health_Holdings_BI_Analytics_Engineer")

        import docx_patcher
        orig = os.path.join(tmp, "orig.docx")
        import shutil
        shutil.copy2(docx, orig)
        out = docx_patcher.patch_docx_with_rewritten_resume(
            original_docx_path=orig, rewritten_resume=r,
            company="Solaris Health Holdings", role=role, output_dir=tmp)
        self.assertNotIn("equivalent", os.path.basename(out))
        self.assertTrue(os.path.basename(out).endswith("_Solaris_Health_Holdings_BI_Analytics_Engineer.docx"))


if __name__ == "__main__":
    unittest.main()
