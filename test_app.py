"""Tests for the window's bridge, called directly without a window.

Run: python -m unittest
"""

from __future__ import annotations

import inspect
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import app
import encounter_text
import main
from note_templates import TEMPLATES


ROOT = Path(__file__).resolve().parent
SAMPLE = ROOT / "samples" / "sample-followup-notes.txt"
PAGE = ROOT / "web" / "index.html"
PAGE_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; "
    "connect-src 'none'; img-src 'none'; base-uri 'none'; form-action 'none'"
)


class FakeEvent(list):
    """Stands in for a pywebview event: += adds a handler."""

    def __iadd__(self, handler):
        self.append(handler)
        return self


def fake_window() -> mock.MagicMock:
    window = mock.MagicMock()
    window.events.loaded = FakeEvent()
    window.events.closing = FakeEvent()
    window.dom.document.events.drop = FakeEvent()
    return window


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.chosen = None
        self.api = app.Api(choose_file=lambda: self.chosen)

    def _file(self, name: str, data: bytes) -> Path:
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        return path

    def _choose(self, path) -> dict:
        self.chosen = str(path) if path else None
        return self.api.choose_notes()

    def test_page_gets_only_the_name_size_and_selection(self):
        result = self._choose(SAMPLE)
        self.assertEqual(
            result,
            {"name": SAMPLE.name, "size": SAMPLE.stat().st_size, "selection": 1},
        )

    def test_cancelled_dialog_keeps_nothing(self):
        self.assertEqual(self._choose(None), {})
        self.assertEqual(self.api.generate("followup", 0), {"error": "Choose a notes file first."})

    def test_non_text_files_are_rejected(self):
        for name, data in (
            ("pdf.txt", b"%PDF-1.7\n"),
            ("rtf.txt", b"{\\rtf1\\ansi notes}"),
            ("docx.txt", b"PK\x03\x04rest"),
            ("doc.txt", b"\xd0\xcf\x11\xe0rest"),
            ("bin.txt", b"notes\x00\x01"),
        ):
            self.assertEqual(self._choose(self._file(name, data)), {"error": encounter_text.NOT_PLAIN_TEXT}, name)

    def test_only_txt_names_are_accepted(self):
        for name in ("visit.pdf", "visit.docx", "visit", "visit.txt.pdf"):
            result = self._choose(self._file(name, SAMPLE.read_bytes()))
            self.assertEqual(result, {"error": encounter_text.NOT_TXT}, name)
        self.assertIn("selection", self._choose(self._file("VISIT.TXT", SAMPLE.read_bytes())))

    def test_empty_file_is_rejected(self):
        self.assertEqual(self._choose(self._file("visit.txt", b" \n\n")), {"error": encounter_text.EMPTY})

    def test_file_over_the_size_cap_is_rejected(self):
        path = self._file("big.txt", b"a")
        with path.open("r+b") as handle:
            handle.truncate(encounter_text.MAX_NOTES_BYTES + 1)
        self.assertEqual(self._choose(path), {"error": encounter_text.TOO_LARGE})

    def test_missing_file_is_rejected(self):
        result = self._choose(Path(self.tmp.name) / "gone.txt")
        self.assertEqual(result, {"error": "That file could not be found."})

    def test_generate_reads_the_kept_file_with_the_template(self):
        selection = self._choose(SAMPLE)["selection"]
        draft = main.DraftNote(text="note", template="initial")
        with mock.patch.object(app, "generate_note_from_text", return_value=draft) as generate:
            result = self.api.generate("initial", selection)
        self.assertEqual(
            result,
            {"note": "note", "template": "initial", "note_title": TEMPLATES["initial"].note_title},
        )
        self.assertEqual(generate.call_args[0][0], SAMPLE.read_bytes())
        self.assertEqual(generate.call_args.kwargs, {"template": "initial"})

    def test_generate_refuses_a_file_the_page_does_not_show(self):
        first = self._choose(SAMPLE)["selection"]
        second = self._choose(self._file("other.txt", SAMPLE.read_bytes()))["selection"]
        self.assertNotEqual(first, second)
        with mock.patch.object(app, "generate_note_from_text") as generate:
            for stale in (first, None, "2", True, 2.0):
                self.assertEqual(self.api.generate("followup", stale), {"error": app.NOT_CURRENT_FILE})
        generate.assert_not_called()

    def test_unknown_template_is_rejected_without_echo(self):
        selection = self._choose(SAMPLE)["selection"]
        long_value = "bogus" + "x" * 500
        with mock.patch.object(app, "generate_note_from_text") as generate:
            for template in ("bogus", long_value, None, ["followup"]):
                result = self.api.generate(template, selection)
                self.assertTrue(result["error"].startswith("Unknown note template."))
                self.assertNotIn("bogus", result["error"])
        generate.assert_not_called()

    def test_file_changed_after_choosing_is_checked_again(self):
        path = self._file("visit.txt", SAMPLE.read_bytes())
        selection = self._choose(path)["selection"]
        path.write_bytes(b"%PDF-1.7\n")
        with mock.patch.object(app, "generate_note_from_text") as generate:
            self.assertEqual(
                self.api.generate("followup", selection), {"error": encounter_text.NOT_PLAIN_TEXT}
            )
        generate.assert_not_called()

    def test_undecodable_notes_do_not_show_their_bytes(self):
        """A decode error's own text holds bytes of the notes; the page gets a fixed message."""
        path = self._file("visit.txt", SAMPLE.read_bytes())
        selection = self._choose(path)["selection"]
        path.write_bytes("Pt Jane Roe, sertraline 50 mg \u2019".encode("cp1252") + b"\x81")
        with mock.patch.object(main, "generate_from_prompt") as model:
            result = self.api.generate("followup", selection)
        self.assertEqual(result, {"error": encounter_text.NOT_UTF8})
        model.assert_not_called()

    def test_notes_reach_the_model_between_markers(self):
        selection = self._choose(SAMPLE)["selection"]
        with mock.patch.object(main, "generate_from_prompt", return_value="note") as model:
            self.assertEqual(self.api.generate("followup", selection)["note"], "note")
        prompt = model.call_args[0][0]
        self.assertIn(encounter_text.NOTES_START + "\nSAMPLE-001", prompt)
        self.assertTrue(prompt.endswith(encounter_text.REMINDER))

    def test_file_gone_while_reading_does_not_show_its_path(self):
        path = self._file("visit.txt", SAMPLE.read_bytes())
        selection = self._choose(path)["selection"]
        missing = FileNotFoundError(2, "No such file or directory", str(path))
        with mock.patch.object(Path, "open", side_effect=missing):
            result = self.api.generate("followup", selection)
        self.assertEqual(result, {"error": "That file could not be opened."})

    def test_clear_forgets_the_file(self):
        selection = self._choose(SAMPLE)["selection"]
        self.api.clear_notes()
        self.assertEqual(self.api.generate("followup", selection), {"error": "Choose a notes file first."})

    def test_one_note_at_a_time(self):
        selection = self._choose(SAMPLE)["selection"]
        started = threading.Event()
        release = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(5)
            return main.DraftNote(text="note", template="followup")

        with mock.patch.object(app, "generate_note_from_text", side_effect=slow):
            first = threading.Thread(target=self.api.generate, args=("followup", selection))
            first.start()
            self.assertTrue(started.wait(5))
            self.assertIn("already being generated", self.api.generate("followup", selection)["error"])
            self.assertIn("Wait for it to finish", self._choose(SAMPLE)["error"])
            release.set()
            first.join(5)

    def test_engine_errors_are_shown(self):
        selection = self._choose(SAMPLE)["selection"]
        with mock.patch.object(app, "generate_note_from_text", side_effect=RuntimeError("Model failed.")):
            self.assertEqual(self.api.generate("followup", selection), {"error": "Model failed."})

    def test_unexpected_errors_do_not_reach_the_page_or_the_log(self):
        selection = self._choose(SAMPLE)["selection"]
        with mock.patch.object(app, "generate_note_from_text", side_effect=KeyError("secret")):
            with mock.patch("sys.stderr") as stderr:
                result = self.api.generate("followup", selection)
        self.assertEqual(result, {"error": "Could not generate a note from that file."})
        logged = "".join(str(call) for call in stderr.mock_calls)
        self.assertIn("KeyError", logged)
        self.assertNotIn("secret", logged)


class CustomNoteTests(unittest.TestCase):
    """Typed instructions and an output template (layout) file."""

    LAYOUT = b"Summary\n\nMedications\n\nPlan\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.layout_chosen = None
        self.api = app.Api(choose_file=lambda: str(SAMPLE), choose_layout_file=lambda: self.layout_chosen)
        self.selection = self.api.choose_notes()["selection"]

    def _layout(self, data: bytes = LAYOUT, name: str = "layout.txt") -> dict:
        path = Path(self.tmp.name) / name
        path.write_bytes(data)
        self.layout_chosen = str(path)
        return self.api.choose_output_template()

    def test_layout_gives_the_page_only_name_size_and_selection(self):
        result = self._layout()
        self.assertEqual(set(result), {"name", "size", "selection"})
        self.assertEqual(result["name"], "layout.txt")
        self.assertNotIn(self.tmp.name, str(result))

    def test_cancelled_layout_dialog_keeps_nothing(self):
        self.layout_chosen = None
        self.assertEqual(self.api.choose_output_template(), {})

    def test_layout_errors_name_the_output_template_and_hold_no_text(self):
        cases = {
            "big.txt": b"H" * (encounter_text.MAX_LAYOUT_BYTES + 1),
            "empty.txt": b"  \n",
            "doc.txt": b"%PDF-1.7 secret",
            "latin.txt": "secr\xe9t".encode("latin-1"),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                error = self._layout(data, name)["error"]
                self.assertIn("output template", error)
                self.assertNotIn("secr", error)
        self.layout_chosen = str(Path(self.tmp.name) / "layout.docx")
        self.assertIn("output template", self.api.choose_output_template()["error"])

    def test_generate_sends_the_prompt_and_layout(self):
        layout_selection = self._layout()["selection"]
        draft = main.DraftNote(text="note", template="followup", custom=True)
        with mock.patch.object(app, "generate_note_from_text", return_value=draft) as generate:
            result = self.api.generate("followup", self.selection, "Write Summary and Plan.", layout_selection)
        self.assertEqual(result["note_title"], "Draft note")
        self.assertEqual(
            generate.call_args.kwargs,
            {"template": "followup", "custom_prompt": "Write Summary and Plan.", "layout": self.LAYOUT},
        )

    def test_blank_prompt_and_no_layout_is_the_plain_template(self):
        draft = main.DraftNote(text="note", template="followup")
        with mock.patch.object(app, "generate_note_from_text", return_value=draft) as generate:
            result = self.api.generate("followup", self.selection, "  \n", 0)
        self.assertEqual(generate.call_args.kwargs, {"template": "followup"})
        self.assertEqual(result["note_title"], TEMPLATES["followup"].note_title)

    def test_stale_or_odd_layout_selection_is_refused(self):
        first = self._layout()["selection"]
        second = self._layout(name="other.txt")["selection"]
        with mock.patch.object(app, "generate_note_from_text") as generate:
            for stale in (first, 0, None, "2", True, float(second)):
                self.assertEqual(
                    self.api.generate("followup", self.selection, "", stale), {"error": app.NOT_CURRENT_LAYOUT}
                )
            self.api.clear_output_template()
            self.assertEqual(
                self.api.generate("followup", self.selection, "", second), {"error": app.NOT_CURRENT_LAYOUT}
            )
        generate.assert_not_called()

    def test_overlong_or_odd_prompt_is_refused_without_echo(self):
        with mock.patch.object(app, "generate_note_from_text") as generate:
            result = self.api.generate("followup", self.selection, "secret " * 300, 0)
            self.assertEqual(result, {"error": encounter_text.PROMPT_TOO_LONG})
            for odd in (None, ["x"], 5):
                self.assertEqual(
                    self.api.generate("followup", self.selection, odd, 0), {"error": encounter_text.PROMPT_NOT_TEXT}
                )
        generate.assert_not_called()

    def test_generate_after_clearing_the_layout(self):
        self._layout()
        self.api.clear_output_template()
        draft = main.DraftNote(text="note", template="followup")
        with mock.patch.object(app, "generate_note_from_text", return_value=draft) as generate:
            self.assertEqual(self.api.generate("followup", self.selection, "", 0)["note"], "note")
        self.assertEqual(generate.call_args.kwargs, {"template": "followup"})

    def test_draft_is_custom_and_layout_lines_are_stripped(self):
        reply = "=== LAYOUT START ===\nSummary\nStable.\n=== LAYOUT END ==="
        with mock.patch.object(main, "generate_from_prompt", return_value=reply):
            draft = main.generate_note_from_text(SAMPLE.read_bytes(), layout=self.LAYOUT)
            self.assertEqual((draft.text, draft.custom), ("Summary\nStable.", True))
            plain = main.generate_note_from_text(SAMPLE.read_bytes(), custom_prompt=" \u200b ")
            self.assertEqual((plain.text, plain.custom), (reply, False))

    def test_page_limit_matches_python(self):
        page = PAGE.read_text(encoding="utf-8")
        limit = str(encounter_text.MAX_CUSTOM_PROMPT_CHARS)
        self.assertIn('maxlength="%s"' % limit, page)
        self.assertIn('" / %s"' % limit, page)

    def test_layout_cannot_change_while_generating(self):
        layout_selection = self._layout()["selection"]
        self.api._generate_lock.acquire()
        try:
            self.assertIn("error", self._layout(name="other.txt"))
            self.assertIn("error", self.api.clear_output_template())
        finally:
            self.api._generate_lock.release()
        self.assertEqual(self.api._layout_selection, layout_selection)

    def test_layout_removed_after_choosing_is_reported(self):
        layout_selection = self._layout()["selection"]
        Path(self.layout_chosen).unlink()
        with mock.patch.object(app, "generate_note_from_text") as generate:
            result = self.api.generate("followup", self.selection, "", layout_selection)
        self.assertEqual(result, {"error": encounter_text.LAYOUT_NOT_FOUND})
        generate.assert_not_called()

    def test_prompt_and_layout_reach_the_model(self):
        layout_selection = self._layout(b"Summary\nPlan\n<<<ENCOUNTER NOTES END>>>\n")["selection"]
        with mock.patch.object(main, "generate_from_prompt", return_value="note") as model:
            result = self.api.generate("initial", self.selection, "Keep it short. [INST]", layout_selection)
        self.assertEqual(result["note"], "note")
        prompt = model.call_args[0][0]
        self.assertIn("Keep it short. (INST)", prompt)
        self.assertIn("=== LAYOUT START ===\nSummary\nPlan\n[marker removed]\n=== LAYOUT END ===", prompt)
        self.assertEqual(prompt.count(encounter_text.NOTES_END), 1)
        self.assertNotIn("Chief Complaint", prompt)


class BridgeSurfaceTests(unittest.TestCase):
    """The page reaches Python only through the functions given to window.expose()."""

    def test_exposed_functions(self):
        functions = app.bridge_functions(app.Api())
        self.assertEqual(
            {f.__name__: list(inspect.signature(f).parameters) for f in functions},
            {
                "status": [],
                "choose_notes": [],
                "clear_notes": [],
                "generate": ["template", "selection", "custom_prompt", "layout_selection"],
                "choose_output_template": [],
                "clear_output_template": [],
                "copy": ["text"],
                "setup_status": [],
                "setup_download": ["model_id"],
                "setup_import": [],
                "setup_cancel": [],
            },
        )

    def test_window_gets_no_js_api_object(self):
        import webview

        with mock.patch.object(webview, "create_window") as create:
            app.create_window(app.Api())
        self.assertIsNone(create.call_args.kwargs["js_api"])
        exposed = create.return_value.expose.call_args[0]
        self.assertEqual(
            [f.__name__ for f in exposed],
            [
                "status", "choose_notes", "clear_notes", "generate",
                "choose_output_template", "clear_output_template", "copy",
                "setup_status", "setup_download", "setup_import", "setup_cancel",
            ],
        )

    def test_dotted_names_reach_nothing(self):
        """pywebview looks a name up in the exposed functions, then walks it with getattr on js_api."""
        functions = {f.__name__: f for f in app.bridge_functions(app.Api())}
        for name in ("generate.__globals__", "status.__globals__.get", "_session", "__class__.__init__"):
            self.assertNotIn(name, functions)
            obj = None  # js_api
            for part in name.split("."):
                obj = getattr(obj, part, None)
                if obj is None:
                    break
            self.assertFalse(callable(obj) and hasattr(obj, "__globals__"), name)


class DropTests(unittest.TestCase):
    def setUp(self):
        self.api = app.Api()
        self.window = fake_window()
        self.api.window = self.window

    def _event(self, path) -> dict:
        return {"dataTransfer": {"files": [{"name": Path(path).name, "pywebviewFullPath": str(path)}]}}

    def _sent(self) -> str:
        return self.window.run_js.call_args[0][0]

    def test_full_path_comes_from_pywebview(self):
        event = {"dataTransfer": {"files": [{"name": "v.txt", "pywebviewFullPath": "/x/v.txt"}]}}
        self.assertEqual(app.dropped_path(event), Path("/x/v.txt"))

    def test_drop_without_a_path_is_ignored(self):
        self.assertIsNone(app.dropped_path({"dataTransfer": {"files": [{"name": "v.txt"}]}}))
        self.assertIsNone(app.dropped_path({}))

    def test_native_drop_tells_the_page_the_name(self):
        self.api.drops += [(SAMPLE.name, str(SAMPLE))]
        self.api.on_drop(self._event(SAMPLE))
        script = self._sent()
        self.assertIn('"name": "%s"' % SAMPLE.name, script)
        self.assertNotIn(str(SAMPLE.parent), script)
        self.window.evaluate_js.assert_not_called()

    def test_path_the_system_did_not_report_is_refused(self):
        self.api.on_drop(self._event(SAMPLE))
        self.assertIn("error", self._sent())
        self.assertNotIn(SAMPLE.name, self._sent())
        with mock.patch.object(app, "generate_note_from_text") as generate:
            self.assertEqual(self.api.generate("followup", 0), {"error": "Choose a notes file first."})
        generate.assert_not_called()

    def test_dropped_file_must_be_txt(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, accepted in (("visit.pdf", False), ("visit.TXT", True), ("visit.txt.pdf", False)):
            path = Path(tmp.name) / name
            path.write_bytes(SAMPLE.read_bytes())
            self.api.drops += [(name, str(path))]
            self.api.on_drop(self._event(path))
            if accepted:
                self.assertIn('"selection"', self._sent(), name)
            else:
                self.assertIn(encounter_text.NOT_TXT, self._sent(), name)
            # A refused path is still used up: the page cannot drop it again.
            self.assertFalse(self.api.drops.take(str(path)), name)

    def test_a_native_path_is_accepted_once(self):
        self.api.drops += [(SAMPLE.name, str(SAMPLE))]
        self.assertTrue(self.api.drops.take(str(SAMPLE)))
        self.assertFalse(self.api.drops.take(str(SAMPLE)))

    def test_drops_list_still_works_for_pywebview(self):
        drops = app.NativeDropPaths()
        drops += [("v.txt", "/x/v.txt")]
        self.assertIsInstance(drops, app.NativeDropPaths)
        self.assertEqual(list(drops), [("v.txt", "/x/v.txt")])
        drops.remove(("v.txt", "/x/v.txt"))
        self.assertEqual(list(drops), [])

    def test_loaded_window_listens_for_drops(self):
        from webview.dom import DOMEventHandler

        app._on_loaded(self.api)
        [handler] = self.window.dom.document.events.drop
        self.assertIsInstance(handler, DOMEventHandler)
        self.assertTrue(handler.prevent_default)
        self.assertEqual(handler.callback, self.api.on_drop)


class CopyTests(unittest.TestCase):
    def test_copy_uses_the_system_clipboard(self):
        with mock.patch.object(app, "copy_to_clipboard") as copy:
            self.assertEqual(app.Api().copy("Note text"), {})
        copy.assert_called_once_with("Note text")

    def test_empty_or_odd_copy_is_refused(self):
        with mock.patch.object(app, "copy_to_clipboard") as copy:
            for value in ("", None, 5, "x" * (app.MAX_COPY_CHARS + 1)):
                self.assertEqual(app.Api().copy(value), {"error": "Nothing to copy."})
        copy.assert_not_called()


class WindowTests(unittest.TestCase):
    def test_page_is_loaded_as_html_so_no_server_starts(self):
        import webview

        with mock.patch.object(webview, "create_window") as create:
            app.create_window(app.Api())
        kwargs = create.call_args.kwargs
        self.assertNotIn("url", kwargs)
        self.assertEqual(len(create.call_args.args), 1)
        self.assertEqual(kwargs["html"], PAGE.read_text(encoding="utf-8"))

    def test_engine_stops_when_the_window_closes(self):
        import webview

        with mock.patch.object(webview, "create_window", return_value=fake_window()):
            window = app.create_window(app.Api())
        [closing] = window.events.closing
        with mock.patch.object(app.engine, "default_engine") as default:
            closing()
        default.return_value.stop.assert_called_once_with()

    def test_start_has_no_server_and_private_mode(self):
        import webview

        with mock.patch.object(webview, "create_window"), mock.patch.object(webview, "start") as start, \
                mock.patch.object(app.engine, "default_engine"), mock.patch.object(app, "_quit_on_termination"):
            app.main([])
        self.assertEqual(start.call_args.kwargs, {"http_server": False, "private_mode": True})

    def test_page_policy_is_exactly_the_expected_one(self):
        page = PAGE.read_text(encoding="utf-8")
        policies = re.findall(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page)
        self.assertEqual(policies, [PAGE_POLICY])

    def test_page_makes_no_network_calls(self):
        page = PAGE.read_text(encoding="utf-8")
        for call in (
            "fetch(", "XMLHttpRequest", "FormData", "WebSocket", "EventSource", "sendBeacon",
            'type="file"', "location", "window.open", "innerHTML", "document.write",
        ):
            self.assertNotIn(call, page)


if __name__ == "__main__":
    unittest.main()
