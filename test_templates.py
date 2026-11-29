"""Tests for note templates. Run: python -m unittest

The local model is never called. Calls to Ollama are replaced with stubs.
"""

from __future__ import annotations

import io
import json
import re
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import gui
import main
from note_templates import DEFAULT_TEMPLATE, INITIAL_HEADINGS, TEMPLATES, get_template
from pdf_form import build_form_prompt, read_completed_fields, read_form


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

BOUNDARY = "testboundary"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"


def multipart(*parts: tuple[str, str | None, bytes]) -> bytes:
    """Build a multipart body from (field name, filename or None, data) parts."""
    chunks = []
    for name, filename, data in parts:
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        chunks.append(
            f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n\r\n".encode() + data + b"\r\n"
        )
    return b"".join(chunks) + f"--{BOUNDARY}--\r\n".encode()


class TemplateTests(unittest.TestCase):
    def test_default_is_followup(self):
        self.assertEqual(DEFAULT_TEMPLATE, "followup")
        self.assertIs(get_template(None), TEMPLATES["followup"])

    def test_unknown_template_is_rejected(self):
        with self.assertRaises(ValueError):
            get_template("bogus")

    def test_followup_prompt_is_unchanged(self):
        entries = read_completed_fields(SAMPLE_PDF)
        expected = SAMPLE_PROMPT.read_text(encoding="utf-8").rstrip("\n")
        self.assertEqual(build_form_prompt(entries), expected)
        self.assertEqual(build_form_prompt(entries, get_template("followup")), expected)

    def test_every_template_keeps_the_shared_safeguards(self):
        entries = read_completed_fields(SAMPLE_PDF)
        for template in TEMPLATES.values():
            prompt = build_form_prompt(entries, template)
            for line in SHARED_SAFEGUARDS:
                self.assertIn(line, prompt, template.id)

    def test_initial_prompt_has_headings_and_limits(self):
        entries = read_completed_fields(SAMPLE_PDF)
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


class UploadTests(unittest.TestCase):
    PDF = b"%PDF-1.7 test"

    def test_returns_pdf_and_template(self):
        body = multipart(("template", None, b"initial"), ("pdf", "visit.pdf", self.PDF))
        self.assertEqual(gui.read_upload(CONTENT_TYPE, body), ("visit.pdf", self.PDF, "initial"))

    def test_missing_template_uses_default(self):
        body = multipart(("pdf", "visit.pdf", self.PDF))
        self.assertEqual(gui.read_upload(CONTENT_TYPE, body)[2], DEFAULT_TEMPLATE)

    def test_unknown_template_is_rejected_without_echo(self):
        body = multipart(("template", None, b"<script>x</script>"), ("pdf", "visit.pdf", self.PDF))
        with self.assertRaises(ValueError) as caught:
            gui.read_upload(CONTENT_TYPE, body)
        self.assertNotIn("script", str(caught.exception))

    def test_oversized_template_is_rejected(self):
        body = multipart(("template", None, b"initial" + b" " * 100), ("pdf", "visit.pdf", self.PDF))
        with self.assertRaises(ValueError):
            gui.read_upload(CONTENT_TYPE, body)

    def test_duplicate_fields_are_rejected(self):
        body = multipart(
            ("template", None, b"initial"),
            ("template", None, b"followup"),
            ("pdf", "visit.pdf", self.PDF),
        )
        with self.assertRaises(ValueError):
            gui.read_upload(CONTENT_TYPE, body)

    def test_non_pdf_is_rejected(self):
        body = multipart(("pdf", "visit.pdf", b"not a pdf"))
        with self.assertRaises(ValueError):
            gui.read_upload(CONTENT_TYPE, body)

    def test_missing_pdf_is_rejected(self):
        with self.assertRaises(ValueError):
            gui.read_upload(CONTENT_TYPE, multipart(("template", None, b"initial")))


class PageTests(unittest.TestCase):
    def test_page_offers_every_template(self):
        page = PAGE.read_text(encoding="utf-8")
        radios = set(re.findall(r'<input type="radio" name="template" value="(\w+)"', page))
        self.assertEqual(radios, set(TEMPLATES))
        for template_id in TEMPLATES:
            self.assertRegex(page, rf"\n\s+{template_id}: \{{", template_id)
        self.assertIn('value="followup" checked', page)


class ModelTests(unittest.TestCase):
    def _generate(self, response: dict) -> str:
        with mock.patch.object(main, "ensure_local_model"), mock.patch.object(
            main, "_post_json", return_value=response
        ) as post:
            note = main.generate_from_prompt("prompt")
        self.assertEqual(post.call_args[0][2]["options"]["num_ctx"], main.CONTEXT_TOKENS)
        return note

    def test_cut_off_note_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self._generate({"done_reason": "length", "message": {"content": "partial"}})

    def test_finished_note_is_returned(self):
        note = self._generate({"done_reason": "stop", "message": {"content": " note "}})
        self.assertEqual(note, "note")

    def test_prompt_too_long_for_context_is_refused_before_any_request(self):
        too_long = "x" * (main.CONTEXT_TOKENS * main.CHARS_PER_TOKEN)
        with mock.patch.object(main, "ensure_local_model") as check, mock.patch.object(
            main, "_post_json"
        ) as post:
            with self.assertRaises(RuntimeError) as raised:
                main.generate_from_prompt(too_long)
        self.assertIn("too much text", str(raised.exception))
        check.assert_not_called()
        post.assert_not_called()

    def test_sample_prompts_fit_the_context(self):
        for template in TEMPLATES.values():
            entries = read_completed_fields(SAMPLE_PDF, template=template)
            main.ensure_prompt_fits(build_form_prompt(entries, template))

    def test_ollama_error_text_is_shown(self):
        error = urllib.error.HTTPError(
            "http://127.0.0.1:11434/api/chat",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(b'{"error": "model requires more system memory than is available"}'),
        )
        with mock.patch.object(main, "ensure_local_model"), mock.patch.object(
            main, "_post_json", side_effect=error
        ):
            with self.assertRaises(RuntimeError) as raised:
                main.generate_from_prompt("prompt")
        self.assertIn("more system memory", str(raised.exception))
        self.assertNotIn("ollama pull", str(raised.exception))

    def test_generate_note_from_pdf_uses_template(self):
        with mock.patch.object(main, "generate_from_prompt", return_value="note") as generate:
            draft = main.generate_note_from_pdf(SAMPLE_PDF, template="initial")
        self.assertEqual(draft.template, "initial")
        self.assertTrue(draft.warning)
        self.assertIn("psychiatric initial evaluation", generate.call_args[0][0])
        with self.assertRaises(ValueError):
            main.generate_note_from_pdf(SAMPLE_PDF, template="bogus")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.server = gui.NoteServer(("127.0.0.1", 0), gui.NoteRequestHandler)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post(self, body: bytes) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/generate",
            data=body,
            headers={"Content-Type": CONTENT_TYPE},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_generate_returns_template_details(self):
        draft = main.DraftNote(text="note", template="initial", warning="check it")
        with mock.patch.object(gui, "generate_note_from_pdf", return_value=draft) as generate:
            status, data = self._post(
                multipart(("template", None, b"initial"), ("pdf", "v.pdf", SAMPLE_PDF.read_bytes()))
            )
        self.assertEqual(status, 200)
        self.assertEqual(generate.call_args.kwargs["template"], "initial")
        self.assertEqual(
            data,
            {
                "note": "note",
                "template": "initial",
                "note_title": TEMPLATES["initial"].note_title,
                "warning": "check it",
            },
        )

    def test_unknown_template_is_a_400_before_generation(self):
        with mock.patch.object(gui, "generate_note_from_pdf") as generate:
            status, data = self._post(
                multipart(("template", None, b"bogus"), ("pdf", "v.pdf", SAMPLE_PDF.read_bytes()))
            )
        self.assertEqual(status, 400)
        self.assertNotIn("bogus", data["error"])
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
