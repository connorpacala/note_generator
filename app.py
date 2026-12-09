"""Desktop window for drafting a clinical note from a plain-text file of encounter notes.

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

import engine
import models
from encounter_text import (
    MAX_CUSTOM_PROMPT_CHARS,
    NOT_OPENED,
    PROMPT_NOT_TEXT,
    PROMPT_TOO_LONG,
    read_layout_file,
    read_notes_file,
)
from main import generate_note_from_text, local_model_status
from note_templates import NEUTRAL_TITLE, TEMPLATES


WINDOW_TITLE = "Clinical note generator"
PAGE_PATH = engine.resource_dir() / "web" / "index.html"
# Template ids are short words. A longer value is refused without being echoed.
MAX_TEMPLATE_CHARS = 64
# A copied note is plain text. Anything far longer than a note is refused.
MAX_COPY_CHARS = 200_000
NOTES_FILE_TYPES = ("Text files (*.txt)",)
MODEL_FILE_TYPES = ("Model files (*.gguf)",)
MAX_MODEL_ID_CHARS = 64
NOT_CURRENT_FILE = "The chosen notes file changed. Check the file name and generate again."
NOT_CURRENT_LAYOUT = "The chosen output template changed. Check it and generate again."


def _display_name(path: Path) -> str:
    return path.name.strip()[:120] or "notes.txt"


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

    def __init__(
        self,
        choose_file: Optional[Callable[[], Optional[str]]] = None,
        choose_model_file: Optional[Callable[[], Optional[str]]] = None,
        choose_layout_file: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._choose_file = choose_file
        self._choose_model_file = choose_model_file
        self._choose_layout_file = choose_layout_file
        # The output template (layout) file, kept like the notes file. 0 means none.
        self._layout_path: Optional[Path] = None
        self._layout_selection = 0
        self._layout_selections = itertools.count(1)
        self._setup_lock = threading.Lock()
        self._setup_progress: Optional[models.Progress] = None
        self._setup_thread: Optional[threading.Thread] = None
        self._setup_error = ""
        self._notes_path: Optional[Path] = None
        self._selection = 0
        self._selections = itertools.count(1)
        self._state_lock = threading.Lock()
        self._generate_lock = threading.Lock()
        self.drops = NativeDropPaths()
        self.window = None

    def status(self) -> dict:
        """Describe whether the local model can draft a note. "setup" means none is installed."""
        return local_model_status()

    # ------------------------------------------------------------ first-run model setup

    def setup_status(self) -> dict:
        """The models for the setup panel, and what a running download or import is doing."""
        with self._setup_lock:
            running = self._setup_thread is not None and self._setup_thread.is_alive()
            job = self._setup_progress.snapshot() if self._setup_progress else None
            error = self._setup_error
        return {"models": models.describe(), "running": running, "job": job, "error": error}

    def setup_download(self, model_id: str) -> dict:
        """Start downloading the named pinned model. Returns {} or {"error"}."""
        if not isinstance(model_id, str) or len(model_id) > MAX_MODEL_ID_CHARS or model_id not in models.MODELS:
            return {"error": "Unknown model."}
        model = models.MODELS[model_id]
        if models.is_installed(model):
            return {"error": "That model is already set up."}
        return self._start_setup(lambda progress: models.download(model, progress))

    def setup_import(self) -> dict:
        """Ask for a model file the clinic already has and copy it in. Returns {}, or {"error"}."""
        if self._setup_running():
            return {"error": "The model is already being set up."}
        chooser = self._choose_model_file or (lambda: _open_dialog(self.window, MODEL_FILE_TYPES))
        path = chooser()
        if not path:
            return {}
        source = Path(path)
        try:
            model = models.match_import(source)
        except models.SetupError as exc:
            return {"error": str(exc)}
        if models.is_installed(model):
            return {"error": "That model is already set up."}
        return self._start_setup(lambda progress: models.import_file(source, progress))

    def setup_cancel(self) -> dict:
        """Stop a running download or import. A download continues where it left off next time."""
        with self._setup_lock:
            if self._setup_progress is not None:
                self._setup_progress.cancel.set()
        return {}

    def _setup_running(self) -> bool:
        with self._setup_lock:
            return self._setup_thread is not None and self._setup_thread.is_alive()

    def _start_setup(self, install: Callable[[models.Progress], Path]) -> dict:
        # Lock order: _state_lock, then _setup_lock (as in generate()).
        with self._state_lock, self._setup_lock:
            if self._generate_lock.locked():
                return {"error": "A note is being generated. Wait for it to finish."}
            if self._setup_thread is not None and self._setup_thread.is_alive():
                return {"error": "The model is already being set up."}
            progress = models.Progress()
            self._setup_progress = progress
            self._setup_error = ""
            thread = threading.Thread(target=self._run_setup, args=(install, progress), daemon=True)
            self._setup_thread = thread
            # Started under the lock, so a second call sees it alive.
            thread.start()
        return {}

    def _run_setup(self, install: Callable[[models.Progress], Path], progress: models.Progress) -> None:
        try:
            path = install(progress)
        except models.SetupError as exc:
            error = str(exc)
        except Exception as exc:
            print("Model setup failed: %s" % type(exc).__name__, file=sys.stderr)
            error = "The model could not be set up."
        else:
            error = ""
            model = next(m for m in models.MODELS.values() if m.file_name == path.name)
            try:
                models.save_choice(model.id)
            except OSError:
                # The model is installed; without the saved choice the app still finds it.
                print("Could not save the model choice.", file=sys.stderr)
            # Load the new model now, so the first note doesn't wait for it. Not if
            # the window is closing: the engine would start after it was stopped.
            if not progress.cancel.is_set():
                try:
                    engine.default_engine().start_in_background()
                except engine.EngineError:
                    pass
        with self._setup_lock:
            self._setup_error = error

    def cancel_setup_and_wait(self, timeout: float = 5.0) -> None:
        """Called when the window closes."""
        self.setup_cancel()
        thread = self._setup_thread
        if thread is not None:
            thread.join(timeout)

    def choose_notes(self) -> dict:
        """Open the system file dialog and keep the chosen notes file.

        Returns {"name", "size", "selection"}, {"error"}, or {} if cancelled.
        """
        chooser = self._choose_file or (lambda: _open_dialog(self.window))
        path = chooser()
        if not path:
            return {}
        return self.keep_notes(Path(path))

    def keep_notes(self, path: Path) -> dict:
        """Check a chosen or dropped file and keep it. The page gets its name, not its path."""
        try:
            size = len(read_notes_file(path))
        except ValueError as exc:
            return {"error": str(exc)}
        with self._state_lock:
            if self._generate_lock.locked():
                return {"error": "A note is being generated. Wait for it to finish."}
            self._notes_path = path
            self._selection = next(self._selections)
            selection = self._selection
        return {"name": _display_name(path), "size": size, "selection": selection}

    def clear_notes(self) -> dict:
        """Forget the chosen notes file."""
        with self._state_lock:
            self._notes_path = None
            self._selection = 0
        return {}

    def choose_output_template(self) -> dict:
        """Open the system file dialog and keep the chosen output template (layout) file.

        Returns {"name", "size", "selection"}, {"error"}, or {} if cancelled.
        """
        chooser = self._choose_layout_file or (lambda: _open_dialog(self.window))
        path = chooser()
        if not path:
            return {}
        return self.keep_layout(Path(path))

    def keep_layout(self, path: Path) -> dict:
        """Check a chosen output template and keep it. The page gets its name, not its path."""
        try:
            size = len(read_layout_file(path))
        except ValueError as exc:
            return {"error": str(exc)}
        with self._state_lock:
            if self._generate_lock.locked():
                return {"error": "A note is being generated. Wait for it to finish."}
            self._layout_path = path
            self._layout_selection = next(self._layout_selections)
            selection = self._layout_selection
        return {"name": _display_name(path), "size": size, "selection": selection}

    def clear_output_template(self) -> dict:
        """Forget the chosen output template."""
        with self._state_lock:
            if self._generate_lock.locked():
                return {"error": "A note is being generated. Wait for it to finish."}
            self._layout_path = None
            self._layout_selection = 0
        return {}

    def generate(self, template: str, selection: int, custom_prompt: str = "", layout_selection: int = 0) -> dict:
        """Draft a note from the chosen notes file with the named template.

        custom_prompt is the clinician's own instructions ("" for none) and
        layout_selection the page's output template selection (0 for none).
        Returns {"note", "template", "note_title"} or {"error"}.
        """
        if not isinstance(template, str) or len(template) > MAX_TEMPLATE_CHARS or template not in TEMPLATES:
            return {"error": "Unknown note template. Choose one of: %s." % ", ".join(TEMPLATES)}
        if not isinstance(custom_prompt, str):
            return {"error": PROMPT_NOT_TEXT}
        if len(custom_prompt) > MAX_CUSTOM_PROMPT_CHARS:
            return {"error": PROMPT_TOO_LONG}
        with self._state_lock:
            if self._setup_running():
                return {"error": "Wait for the model setup to finish."}
            if self._notes_path is None:
                return {"error": "Choose a notes file first."}
            if type(selection) is not int or selection != self._selection:
                return {"error": NOT_CURRENT_FILE}
            if type(layout_selection) is not int or layout_selection != self._layout_selection:
                return {"error": NOT_CURRENT_LAYOUT}
            if not self._generate_lock.acquire(blocking=False):
                return {"error": "A note is already being generated. Wait for it to finish."}
            path = self._notes_path
            layout_path = self._layout_path
        try:
            # Read and check the files again: they may have changed since they were chosen.
            data = read_notes_file(path)
            extras = {}
            if custom_prompt.strip():
                extras["custom_prompt"] = custom_prompt
            if layout_path is not None:
                extras["layout"] = read_layout_file(layout_path)
            draft = generate_note_from_text(data, template=template, **extras)
        except (ValueError, RuntimeError) as exc:
            return {"error": str(exc)}
        except OSError:
            # Not str(exc): an OSError's text names the file's full path.
            return {"error": NOT_OPENED}
        except Exception as exc:
            print("Could not generate a note: %s" % type(exc).__name__, file=sys.stderr)
            return {"error": "Could not generate a note from that file."}
        finally:
            self._generate_lock.release()
        return {
            "note": draft.text,
            "template": draft.template,
            "note_title": NEUTRAL_TITLE if draft.custom else TEMPLATES[draft.template].note_title,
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
        """Keep a dropped notes file and tell the page its name, or why it was refused."""
        path = dropped_path(event)
        if path is None:
            result = {"error": "Drop a plain text (.txt) file from Finder, or click to choose one."}
        elif not self.drops.take(str(path)):
            result = {"error": "That file could not be read. Click to choose it instead."}
        else:
            result = self.keep_notes(path)
        if self.window is not None:
            # run_js, not evaluate_js: nothing comes back, and the result is plain JSON.
            self.window.run_js("window.notesChosen && window.notesChosen(%s)" % json.dumps(result))


def bridge_functions(api: Api) -> list:
    """The functions the page may call, as window.pywebview.api.<name>().

    They are passed to window.expose(), which looks them up by exact name. The
    window gets no js_api object, because pywebview resolves a dotted name from
    the page with getattr, which would let the page reach the module's globals.
    """

    def status():
        return api.status()

    def choose_notes():
        return api.choose_notes()

    def clear_notes():
        return api.clear_notes()

    def generate(template, selection, custom_prompt, layout_selection):
        return api.generate(template, selection, custom_prompt, layout_selection)

    def choose_output_template():
        return api.choose_output_template()

    def clear_output_template():
        return api.clear_output_template()

    def copy(text):
        return api.copy(text)

    def setup_status():
        return api.setup_status()

    def setup_download(model_id):
        return api.setup_download(model_id)

    def setup_import():
        return api.setup_import()

    def setup_cancel():
        return api.setup_cancel()

    return [
        status,
        choose_notes,
        clear_notes,
        generate,
        choose_output_template,
        clear_output_template,
        copy,
        setup_status,
        setup_download,
        setup_import,
        setup_cancel,
    ]


def _open_dialog(window, file_types=NOTES_FILE_TYPES) -> Optional[str]:
    import webview

    if window is None:
        return None
    chosen = window.create_file_dialog(webview.FileDialog.OPEN, file_types=file_types)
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


def dropped_path(event: dict) -> Optional[Path]:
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
    def on_closing() -> None:
        # A download keeps its .part file and continues on the next start.
        api.cancel_setup_and_wait()
        _stop_engine()

    window.events.closing += on_closing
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
        raise SystemExit("The app's page file is missing. Reinstall Note Generator.")

    import webview

    # Load the model while the clinician picks a notes file. A failure shows in status().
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
