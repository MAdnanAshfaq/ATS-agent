import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401

import resume_html


class TestPdfRendererNeverBlocksThePipeline(unittest.TestCase):
    """A stuck headless browser made the pipeline time out and crash with 'no path specified'."""

    def setUp(self):
        resume_html._pdf_unavailable_until = 0.0

    def tearDown(self):
        resume_html._pdf_unavailable_until = 0.0

    def test_stuck_render_returns_fast_and_is_skipped_afterwards(self):
        hang = lambda html, path: time.sleep(3)
        out = os.path.join(tempfile.mkdtemp(), "r.pdf")
        with patch.object(resume_html, "PDF_TIMEOUT_SECONDS", 0.3), \
             patch.object(resume_html, "_playwright_pdf_worker", side_effect=hang) as worker:
            t0 = time.time()
            self.assertFalse(resume_html.generate_pdf_from_html("<html></html>", out))
            self.assertLess(time.time() - t0, 1.5)  # did not wait for the stuck browser
            self.assertFalse(resume_html.pdf_renderer_available())
            t0 = time.time()
            self.assertFalse(resume_html.generate_pdf_from_html("<html></html>", out))
            self.assertLess(time.time() - t0, 0.2)  # skipped during the cool-down
            self.assertEqual(worker.call_count, 1)

    def test_crash_also_starts_cooldown(self):
        out = os.path.join(tempfile.mkdtemp(), "r.pdf")
        with patch.object(resume_html, "_playwright_pdf_worker", side_effect=RuntimeError("no chromium")):
            self.assertFalse(resume_html.generate_pdf_from_html("<html></html>", out))
        self.assertFalse(resume_html.pdf_renderer_available())


if __name__ == "__main__":
    unittest.main()
