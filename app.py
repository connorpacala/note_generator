"""Desktop window for drafting a clinical note from a completed encounter PDF.

The page runs in a native window (pywebview) and calls Python directly through
its bridge. There is no HTTP server: the page is loaded as an HTML string, so
pywebview does not start its own server either. Encounter text is not sent
anywhere except the local engine that engine.py starts.

Run: python app.py
"""

from __future__ import annotations

import itertools
import json
import signal
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from pypdf.errors import PyPdfError

import engine
from main import generate_note_from_pdf, local_model_status
from note_templates import TEMPLATES


WINDOW_TITLE = "Clinical note generator"
PAGE_PATH = Path(__file__).resolve().parent / "web" / "index.html"
MAX_PDF_BYTES = 20 * 1024 * 1024
# Template ids are short words. A longer value is refused without being echoed.
MAX_TEMPLATE_CHARS = 64
# A copied note is plain text. Anything far longer than a note is refused.
MAX_COPY_CHARS = 200_000
PDF_FILE_TYPES = ("PDF files (*.pdf)",)
NOT_CURRENT_FILE = "The chosen PDF changed. Check the file name and generate again."


def check_pdf(path: Path) -> int:
    """Return the file's size if it is a PDF the app will read, or raise ValueError."""
    try:
        if not path.is_file():
            raise ValueError("That file could not be found.")
        size = path.stat().st_size
        if size > MAX_PDF_BYTES:
            raise ValueError("That PDF is larger than 20 MB.")
        with path.open("rb") as handle:
            start = handle.read(1024)
    except OSError as exc:
        raise ValueError("That file could not be opened.") from exc
    if not start.lstrip().startswith(b"%PDF"):
        raise ValueError("That file does not look like a PDF.")
    return size


def _display_name(path: Path) -> str:
    return path.name.strip()[:120] or "encounter.pdf"


class NativeDropPaths(list):
    """pywebview's list of dropped paths, which also remembers what the system reported.

    pywebview adds a dropped file's full path to the page's drop event, but it
    does not remove one the page put there itself. A drop is accepted only if
    its path was added to this list by the native drag-and-drop code, and each
    such path is accepted once.
    """

    def __init__(self) -> None:
        super().__init__()
        self._native: list = []
        self._lock = threading.Lock()

    def __iadd__(self, files):
        files = list(files)
        with self._lock:
            # pywebview unquotes the path again when it reports it to the page.
            self._native.extend(urllib.parse.unquote(item[1]) for item in files)
        return super().__iadd__(files)

    def take(self, path: str) -> bool:
        """Return True, once, if the system reported this path for a drop."""
        with self._lock:
            if path in self._native:
                self._native.remove(path)
                return True
        return False


class Api:
    """What the page may ask for. Only bridge_functions() is exposed to the page.

    The page never gives a path: Python picks the file, keeps its path, and
    tells the page its name, size and a selection number. generate() drafts
    only if the page's selection number is still the current one, so the note
    is always from the file the page shows.
    """

    def __init__(self, choose_file: Optional[Callable[[], Optional[str]]] = None) -> None:
        self._choose_file = choose_file
        self._pdf_path: Optional[Path] = None
        self._selection = 0
        self._selections = itertools.count(1)
        self._state_lock = threading.Lock()
        self._generate_lock = threading.Lock()
        self.drops = NativeDropPaths()
        self.window = None

    def status(self) -> dict:
        """Describe whether the local model can draft a note."""
        return local_model_status()

    def choose_pdf(self) -> dict:
        """Open the system file dialog and keep the chosen PDF.

        Returns {"name", "size", "selection"}, {"error"}, or {} if cancelled.
        """
        chooser = self._choose_file or (lambda: _open_dialog(self.window))
        path = chooser()
        if not path:
            return {}
        return self.keep_pdf(Path(path))

    def keep_pdf(self, path: Path) -> dict:
        """Check a chosen or dropped file and keep it. The page gets its name, not its path."""
        try:
            size = check_pdf(path)
        except ValueError as exc:
            return {"error": str(exc)}
        with self._state_lock:
            if self._generate_lock.locked():
                return {"error": "A note is being generated. Wait for it to finish."}
            self._pdf_path = path
            self._selection = next(self._selections)
            selection = self._selection
        return {"name": _display_name(path), "size": size, "selection": selection}

    def clear_pdf(self) -> dict:
        """Forget the chosen PDF."""
        with self._state_lock:
            self._pdf_path = None
            self._selection = 0
        return {}

    def generate(self, template: str, selection: int) -> dict:
        """Draft a note from the chosen PDF with the named template.

        Returns {"note", "template", "note_title", "warning"} or {"error"}.
        """
        if not isinstance(template, str) or len(template) > MAX_TEMPLATE_CHARS or template not in TEMPLATES:
            return {"error": "Unknown note template. Choose one of: %s." % ", ".join(TEMPLATES)}
        with self._state_lock:
            if self._pdf_path is None:
                return {"error": "Choose a completed PDF first."}
            if type(selection) is not int or selection != self._selection:
                return {"error": NOT_CURRENT_FILE}
            if not self._generate_lock.acquire(blocking=False):
                return {"error": "A note is already being generated. Wait for it to finish."}
            path = self._pdf_path
        try:
            # Check the file again: it may have changed since it was chosen.
            check_pdf(path)
            data = path.read_bytes()
            if len(data) > MAX_PDF_BYTES:
                raise ValueError("That PDF is larger than 20 MB.")
            draft = generate_note_from_pdf(data, name=_display_name(path), template=template)
        except (ValueError, RuntimeError) as exc:
            return {"error": str(exc)}
        except OSError:
            # Not str(exc): an OSError's text names the file's full path.
            return {"error": "That file could not be opened."}
        except PyPdfError:
            return {"error": "Could not read that PDF. Use a completed fillable encounter form."}
        except Exception as exc:
            print("Could not generate a note: %s" % type(exc).__name__, file=sys.stderr)
            return {"error": "Could not generate a note from that PDF."}
        finally:
            self._generate_lock.release()
        return {
            "note": draft.text,
            "template": draft.template,
            "note_title": TEMPLATES[draft.template].note_title,
            "warning": draft.warning,
        }

    def copy(self, text: str) -> dict:
        """Put plain text on the system clipboard. Returns {} or {"error"}."""
        if not isinstance(text, str) or not text or len(text) > MAX_COPY_CHARS:
            return {"error": "Nothing to copy."}
        try:
            copy_to_clipboard(text)
        except (OSError, subprocess.SubprocessError):
            return {"error": "Copy failed."}
        return {}

    def on_drop(self, event: dict) -> None:
        """Keep a dropped PDF and tell the page its name, or why it was refused."""
        path = dropped_pdf_path(event)
        if path is None:
            result = {"error": "Drop a PDF file from Finder, or click to choose one."}
        elif not self.drops.take(str(path)):
            result = {"error": "That file could not be read. Click to choose it instead."}
        else:
            result = self.keep_pdf(path)
        if self.window is not None:
            # run_js, not evaluate_js: nothing comes back, and the result is plain JSON.
            self.window.run_js("window.pdfChosen && window.pdfChosen(%s)" % json.dumps(result))


def bridge_functions(api: Api) -> list:
    """The functions the page may call, as window.pywebview.api.<name>().

    They are passed to window.expose(), which looks them up by exact name. The
    window gets no js_api object, because pywebview resolves a dotted name from
    the page with getattr, which would let the page reach the module's globals.
    """

    def status():
        return api.status()

    def choose_pdf():
        return api.choose_pdf()

    def clear_pdf():
        return api.clear_pdf()

    def generate(template, selection):
        return api.generate(template, selection)

    def copy(text):
        return api.copy(text)

    return [status, choose_pdf, clear_pdf, generate, copy]


def _open_dialog(window) -> Optional[str]:
    import webview

    if window is None:
        return None
    chosen = window.create_file_dialog(webview.FileDialog.OPEN, file_types=PDF_FILE_TYPES)
    return chosen[0] if chosen else None


def copy_to_clipboard(text: str) -> None:
    """Copy text with the system's own tool, which works outside a web origin."""
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/pbcopy"],
            input=text.encode("utf-8"),
            env={"LANG": "en_US.UTF-8"},
            check=True,
            timeout=10,
        )
    elif sys.platform == "win32":
        # clip.exe reads UTF-16 with a byte order mark as Unicode. (Not yet tried on Windows.)
        subprocess.run(["clip"], input=text.encode("utf-16"), check=True, timeout=10)
    else:
        raise OSError("Copy is not supported on this system.")


def dropped_pdf_path(event: dict) -> Optional[Path]:
    """Return the full path of the first dropped file, as pywebview reports it."""
    files = (event.get("dataTransfer") or {}).get("files") or []
    for item in files:
        full_path = item.get("pywebviewFullPath") if isinstance(item, dict) else None
        if full_path:
            return Path(full_path)
    return None


def _on_loaded(api: Api) -> None:
    from webview.dom import DOMEventHandler

    api.window.dom.document.events.drop += DOMEventHandler(api.on_drop, prevent_default=True)


def _stop_engine() -> None:
    """Stop the model server. Called when the window closes and on quit."""
    try:
        engine.default_engine().stop()
    except engine.EngineError:
        pass


def create_window(api: Api):
    """Create the window with the page as an HTML string, so no HTTP server starts."""
    import webview
    import webview.dom

    # Record which dropped paths came from the system (see NativeDropPaths).
    webview.dom._dnd_state["paths"] = api.drops
    page = PAGE_PATH.read_text(encoding="utf-8")
    window = webview.create_window(
        WINDOW_TITLE,
        html=page,
        js_api=None,
        width=860,
        height=900,
        min_size=(520, 600),
        text_select=True,
    )
    window.expose(*bridge_functions(api))
    api.window = window
    window.events.loaded += lambda: _on_loaded(api)
    # Closing the window, Cmd+Q and Ctrl+C all pass through "closing". Quitting
    # this way exits without running Python's exit handlers, so stop the server here.
    window.events.closing += _stop_engine
    return window


def _quit_on_termination() -> None:
    """Make kill and a closed terminal quit the app the way Cmd+Q does.

    While the window is open, the main thread stays in the Cocoa run loop and
    never runs a Python signal handler. A Mach signal handler runs in the loop.
    """
    if sys.platform != "darwin":
        return
    from AppKit import NSApp
    from PyObjCTools import MachSignals

    def quit_app(signum):
        app = NSApp()
        if app is not None:
            app.terminate_(None)

    for name in ("SIGTERM", "SIGHUP"):
        MachSignals.signal(getattr(signal, name), quit_app)


def main(argv: Optional[list] = None) -> None:
    """Open the note generator window."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print("Usage: python app.py", file=sys.stderr)
        raise SystemExit(0 if args[0] in ("-h", "--help") else 2)
    if not PAGE_PATH.is_file():
        raise SystemExit("Missing the page file: %s" % PAGE_PATH)

    import webview

    # Load the model while the clinician picks a PDF. A failure shows in status().
    try:
        engine.default_engine().start_in_background()
    except engine.EngineError:
        pass
    # After default_engine(), which sets Python signal handlers that this replaces.
    _quit_on_termination()
    create_window(Api())
    # private_mode clears the web engine's stored data when the app starts,
    # so nothing is kept from one session to the next. The page stores nothing itself.
    webview.start(http_server=False, private_mode=True)


if __name__ == "__main__":
    main()
