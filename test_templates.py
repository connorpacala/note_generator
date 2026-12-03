"""Tests for note templates. Run: python -m unittest

The local model is never called. Calls to the local engine are replaced with stubs.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

import main
from note_templates import DEFAULT_TEMPLATE, INITIAL_HEADINGS, TEMPLATES, get_template
from pdf_form import build_form_prompt, read_form


ROOT = Path(__file__).resolve().parent
SAMPLE_PDF = ROOT / "samples" / "sample-followup.pdf"
# The follow-up prompt for the sample PDF before templates were added.
SAMPLE_PROMPT = ROOT / "samples" / "sample-followup-prompt.txt"
PAGE = ROOT / "web" / "index.html"

SHARED_SAFEGUARDS = (
    "Use only the completed form entries below.",
    "Do not invent symptoms, history, medications, exam findings, or risk.",
    "Preserve clinically important negatives that were checked.",
    "Do not add a signature. Include the clinician and signed date only if they were entered.",
)

class TemplateTests(unittest.TestCase):
    def test_default_is_followup(self):
        self.assertEqual(DEFAULT_TEMPLATE, "followup")
        self.assertIs(get_template(None), TEMPLATES["followup"])

    def test_unknown_template_is_rejected(self):
        with self.assertRaises(ValueError):
            get_template("bogus")

    def test_followup_prompt_is_unchanged(self):
        entries = read_form(SAMPLE_PDF).entries
        expected = SAMPLE_PROMPT.read_text(encoding="utf-8").rstrip("\n")
        self.assertEqual(build_form_prompt(entries), expected)
        self.assertEqual(build_form_prompt(entries, get_template("followup")), expected)

    def test_every_template_keeps_the_shared_safeguards(self):
        entries = read_form(SAMPLE_PDF).entries
        for template in TEMPLATES.values():
            prompt = build_form_prompt(entries, template)
            for line in SHARED_SAFEGUARDS:
                self.assertIn(line, prompt, template.id)

    def test_initial_prompt_has_headings_and_limits(self):
        entries = read_form(SAMPLE_PDF).entries
        prompt = build_form_prompt(entries, get_template("initial"))
        for number, heading in enumerate(INITIAL_HEADINGS, 1):
            self.assertIn(f"{number}. {heading}", prompt)
        self.assertIn("**Chief Complaint**", prompt)
        self.assertIn("Do not assign, infer, or suggest diagnoses", prompt)
        self.assertIn("Do not state an overall risk level unless one was entered.", prompt)
        self.assertIn("Do not state age, gender, or other demographics", prompt)
        self.assertNotIn("SOAP", prompt)


class MismatchTests(unittest.TestCase):
    def test_no_warning_for_the_matching_template(self):
        self.assertEqual(read_form(SAMPLE_PDF, template=get_template("followup")).warning, "")

    def test_warning_when_followup_form_is_read_as_initial(self):
        reading = read_form(SAMPLE_PDF, template=get_template("initial"))
        self.assertIn("Follow-up visit form", reading.warning)
        self.assertIn("Initial evaluation template is selected", reading.warning)
        # The follow-up form's labels are kept rather than raw field names.
        self.assertNotIn("Other", {entry.section for entry in reading.entries})


class PageTests(unittest.TestCase):
    def test_page_offers_every_template(self):
        page = PAGE.read_text(encoding="utf-8")
        radios = set(re.findall(r'<input type="radio" name="template" value="(\w+)"', page))
        self.assertEqual(radios, set(TEMPLATES))
        for template_id in TEMPLATES:
            self.assertRegex(page, rf"\n\s+{template_id}: \{{", template_id)
        self.assertIn('value="followup" checked', page)


class ModelTests(unittest.TestCase):
    def test_generate_note_from_pdf_uses_template(self):
        with mock.patch.object(main, "generate_from_prompt", return_value="note") as generate:
            draft = main.generate_note_from_pdf(SAMPLE_PDF, template="initial")
        self.assertEqual(draft.template, "initial")
        self.assertTrue(draft.warning)
        self.assertIn("psychiatric initial evaluation", generate.call_args[0][0])
        with self.assertRaises(ValueError):
            main.generate_note_from_pdf(SAMPLE_PDF, template="bogus")


if __name__ == "__main__":
    unittest.main()
