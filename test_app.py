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
import main
from note_templates import TEMPLATES


ROOT = Path(__file__).resolve().parent
SAMPLE_PDF = ROOT / "samples" / "sample-followup.pdf"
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
        return self.api.choose_pdf()

    def test_page_gets_only_the_name_size_and_selection(self):
        result = self._choose(SAMPLE_PDF)
        self.assertEqual(
            result,
            {"name": SAMPLE_PDF.name, "size": SAMPLE_PDF.stat().st_size, "selection": 1},
        )

    def test_cancelled_dialog_keeps_nothing(self):
        self.assertEqual(self._choose(None), {})
        self.assertEqual(self.api.generate("followup", 0), {"error": "Choose a completed PDF first."})

    def test_non_pdf_is_rejected(self):
        result = self._choose(self._file("notes.pdf", b"hello"))
        self.assertEqual(result, {"error": "That file does not look like a PDF."})

    def test_pdf_over_20_mb_is_rejected(self):
        path = self._file("big.pdf", b"%PDF-1.7\n")
        with path.open("r+b") as handle:
            handle.truncate(app.MAX_PDF_BYTES + 1)
        self.assertEqual(self._choose(path), {"error": "That PDF is larger than 20 MB."})

    def test_missing_file_is_rejected(self):
        result = self._choose(Path(self.tmp.name) / "gone.pdf")
        self.assertEqual(result, {"error": "That file could not be found."})

    def test_generate_reads_the_kept_file_with_the_template(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        draft = main.DraftNote(text="note", template="initial", warning="check it")
        with mock.patch.object(app, "generate_note_from_pdf", return_value=draft) as generate:
            result = self.api.generate("initial", selection)
        self.assertEqual(
            result,
            {
                "note": "note",
                "template": "initial",
                "note_title": TEMPLATES["initial"].note_title,
                "warning": "check it",
            },
        )
        self.assertEqual(generate.call_args[0][0], SAMPLE_PDF.read_bytes())
        self.assertEqual(generate.call_args.kwargs, {"name": SAMPLE_PDF.name, "template": "initial"})

    def test_generate_refuses_a_file_the_page_does_not_show(self):
        first = self._choose(SAMPLE_PDF)["selection"]
        second = self._choose(self._file("other.pdf", SAMPLE_PDF.read_bytes()))["selection"]
        self.assertNotEqual(first, second)
        with mock.patch.object(app, "generate_note_from_pdf") as generate:
            for stale in (first, None, "2", True, 2.0):
                self.assertEqual(self.api.generate("followup", stale), {"error": app.NOT_CURRENT_FILE})
        generate.assert_not_called()

    def test_unknown_template_is_rejected_without_echo(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        long_value = "bogus" + "x" * 500
        with mock.patch.object(app, "generate_note_from_pdf") as generate:
            for template in ("bogus", long_value, None, ["followup"]):
                result = self.api.generate(template, selection)
                self.assertTrue(result["error"].startswith("Unknown note template."))
                self.assertNotIn("bogus", result["error"])
        generate.assert_not_called()

    def test_file_changed_after_choosing_is_checked_again(self):
        path = self._file("visit.pdf", SAMPLE_PDF.read_bytes())
        selection = self._choose(path)["selection"]
        path.write_bytes(b"not a pdf")
        with mock.patch.object(app, "generate_note_from_pdf") as generate:
            self.assertEqual(
                self.api.generate("followup", selection), {"error": "That file does not look like a PDF."}
            )
        generate.assert_not_called()

    def test_file_gone_while_reading_does_not_show_its_path(self):
        path = self._file("visit.pdf", SAMPLE_PDF.read_bytes())
        selection = self._choose(path)["selection"]
        missing = FileNotFoundError(2, "No such file or directory", str(path))
        with mock.patch.object(Path, "read_bytes", side_effect=missing):
            result = self.api.generate("followup", selection)
        self.assertEqual(result, {"error": "That file could not be opened."})

    def test_clear_forgets_the_file(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        self.api.clear_pdf()
        self.assertEqual(self.api.generate("followup", selection), {"error": "Choose a completed PDF first."})

    def test_one_note_at_a_time(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        started = threading.Event()
        release = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(5)
            return main.DraftNote(text="note", template="followup")

        with mock.patch.object(app, "generate_note_from_pdf", side_effect=slow):
            first = threading.Thread(target=self.api.generate, args=("followup", selection))
            first.start()
            self.assertTrue(started.wait(5))
            self.assertIn("already being generated", self.api.generate("followup", selection)["error"])
            self.assertIn("Wait for it to finish", self._choose(SAMPLE_PDF)["error"])
            release.set()
            first.join(5)

    def test_engine_errors_are_shown(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        with mock.patch.object(app, "generate_note_from_pdf", side_effect=RuntimeError("Model failed.")):
            self.assertEqual(self.api.generate("followup", selection), {"error": "Model failed."})

    def test_unexpected_errors_do_not_reach_the_page_or_the_log(self):
        selection = self._choose(SAMPLE_PDF)["selection"]
        with mock.patch.object(app, "generate_note_from_pdf", side_effect=KeyError("secret")):
            with mock.patch("sys.stderr") as stderr:
                result = self.api.generate("followup", selection)
        self.assertEqual(result, {"error": "Could not generate a note from that PDF."})
        logged = "".join(str(call) for call in stderr.mock_calls)
        self.assertIn("KeyError", logged)
        self.assertNotIn("secret", logged)


class BridgeSurfaceTests(unittest.TestCase):
    """The page reaches Python only through the functions given to window.expose()."""

    def test_exposed_functions(self):
        functions = app.bridge_functions(app.Api())
        self.assertEqual(
            {f.__name__: list(inspect.signature(f).parameters) for f in functions},
            {
                "status": [],
                "choose_pdf": [],
                "clear_pdf": [],
                "generate": ["template", "selection"],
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
                "status", "choose_pdf", "clear_pdf", "generate", "copy",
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
        event = {"dataTransfer": {"files": [{"name": "v.pdf", "pywebviewFullPath": "/x/v.pdf"}]}}
        self.assertEqual(app.dropped_pdf_path(event), Path("/x/v.pdf"))

    def test_drop_without_a_path_is_ignored(self):
        self.assertIsNone(app.dropped_pdf_path({"dataTransfer": {"files": [{"name": "v.pdf"}]}}))
        self.assertIsNone(app.dropped_pdf_path({}))

    def test_native_drop_tells_the_page_the_name(self):
        self.api.drops += [(SAMPLE_PDF.name, str(SAMPLE_PDF))]
        self.api.on_drop(self._event(SAMPLE_PDF))
        script = self._sent()
        self.assertIn('"name": "%s"' % SAMPLE_PDF.name, script)
        self.assertNotIn(str(SAMPLE_PDF.parent), script)
        self.window.evaluate_js.assert_not_called()

    def test_path_the_system_did_not_report_is_refused(self):
        self.api.on_drop(self._event(SAMPLE_PDF))
        self.assertIn("error", self._sent())
        self.assertNotIn(SAMPLE_PDF.name, self._sent())
        with mock.patch.object(app, "generate_note_from_pdf") as generate:
            self.assertEqual(self.api.generate("followup", 0), {"error": "Choose a completed PDF first."})
        generate.assert_not_called()

    def test_a_native_path_is_accepted_once(self):
        self.api.drops += [(SAMPLE_PDF.name, str(SAMPLE_PDF))]
        self.assertTrue(self.api.drops.take(str(SAMPLE_PDF)))
        self.assertFalse(self.api.drops.take(str(SAMPLE_PDF)))

    def test_drops_list_still_works_for_pywebview(self):
        drops = app.NativeDropPaths()
        drops += [("v.pdf", "/x/v.pdf")]
        self.assertIsInstance(drops, app.NativeDropPaths)
        self.assertEqual(list(drops), [("v.pdf", "/x/v.pdf")])
        drops.remove(("v.pdf", "/x/v.pdf"))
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
