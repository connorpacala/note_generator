"""Run the bundled llama.cpp server and draft text with it.

This module starts llama-server itself, on a random loopback port with a
random key, and stops it when the program exits. Prompt text is sent only to
that server. Nothing here reads OLLAMA_HOST or talks to Ollama.

In a developer checkout the server comes from vendor/llama/ (see README). In the
built app it comes from the bundle's llama/ folder. The model is the installed
pinned model (models.py), or NOTE_MODEL_PATH.
"""

from __future__ import annotations

import atexit
import collections
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent
VENDOR_DIR = ROOT / "vendor" / "llama"
# The built app's engine folder, inside the bundle (see note_generator.spec).
BUNDLED_ENGINE_FOLDER = "llama"
SERVER_NAME = "llama-server.exe" if sys.platform == "win32" else "llama-server"

# Context window for each request, in tokens.
CONTEXT_TOKENS = 8192
# Room kept in the context window for the note the model writes. A note that
# needs more is stopped and reported as cut off.
NOTE_TOKENS = 2048
TEMPERATURE = 0.2
# Sampling for the pinned Ministral 3 models. No repeat penalty: a note repeats
# the form's own words, and with Ollama's penalty (1.1) the 8B model wrote
# "Objective: Not documented" over entered exam findings in 6 of 16 drafts of
# the sample form, against 0 of 24 without it (2026-12-02).
SAMPLING = {
    "top_k": 40,
    "top_p": 0.95,
    "min_p": 0.0,
    "repeat_penalty": 1.0,
}
# Loading a model from a cold disk can take a while on a small machine.
START_TIMEOUT_SECONDS = 180
REQUEST_TIMEOUT_SECONDS = 300

# Environment variables that llama-server or its libraries read as settings.
# They are removed so the user's environment cannot change how the server
# runs, for example by turning on prompt logging or a model download.
_SETTING_PREFIXES = ("LLAMA_", "GGML_", "HF_", "HUGGINGFACE_")
_PROXY_NAMES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}

TOO_LONG_MESSAGE = (
    "The form has too much text for the local model to read in one pass. "
    "Shorten the longest narrative fields and try again."
)
CUT_OFF_MESSAGE = (
    "The local model stopped before the note was finished, because the note "
    "reached the app's length limit. Try again, or shorten the longest narrative fields."
)


# A file path in server output: a quoted string with a slash in it (paths can
# hold spaces), or an unquoted absolute, home-relative or Windows drive path.
_PATH_PATTERN = re.compile(
    r"""'[^'\n]*[\\/][^'\n]*'|"[^"\n]*[\\/][^"\n]*"|(?:~|[A-Za-z]:)?[\\/][^\s'"`]*[\\/][^\s'"`]*"""
)


class EngineError(RuntimeError):
    """The local engine could not start or could not draft the text."""


class ModelMissing(EngineError):
    """No model file is installed yet. The app shows its setup panel."""


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Ignore HTTP_PROXY and system proxy settings, which urllib would otherwise
# apply even to 127.0.0.1, and never follow a redirect.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects)


def app_data_dir() -> Path:
    """Return the folder where this app keeps models and its engine PID file."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Note Generator"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Note Generator"
    return Path.home() / ".local" / "share" / "note-generator"


def models_dir() -> Path:
    return app_data_dir() / "models"


def is_bundled() -> bool:
    """Return True when running as the built app (PyInstaller), not from the repo."""
    return bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")


def resource_dir() -> Path:
    """Return the folder that holds the app's own files: the bundle, or the repo."""
    return Path(sys._MEIPASS) if is_bundled() else ROOT


def find_server() -> Path:
    """Return the llama-server binary from the bundle or vendor/llama/, or raise."""
    if is_bundled():
        path = resource_dir() / BUNDLED_ENGINE_FOLDER / SERVER_NAME
        if not path.is_file():
            # No path in the message: the app shows it to the clinician.
            raise EngineError("The app's local engine is missing. Reinstall Note Generator.")
        return path
    path = VENDOR_DIR / SERVER_NAME
    if not path.is_file():
        raise EngineError(
            f"The local engine is missing: {SERVER_NAME} was not found in {VENDOR_DIR}. "
            "See 'Set up the local engine' in README.md."
        )
    return path


def find_model() -> Path:
    """Return the model file: NOTE_MODEL_PATH, or the installed pinned model (see models.py)."""
    override = os.environ.get("NOTE_MODEL_PATH", "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise EngineError(f"NOTE_MODEL_PATH does not point to a file: {path}")
        return path
    import models  # models imports this module.

    path = models.installed_model()
    if path is None:
        raise ModelMissing(
            "The local model is not set up yet. Open the app to download or import it, "
            "or set NOTE_MODEL_PATH to a .gguf file."
        )
    return path


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _server_environment() -> dict:
    return {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(_SETTING_PREFIXES) and name.lower() not in _PROXY_NAMES
    }


def _pid_file() -> Path:
    return app_data_dir() / "engine.pid"


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_llama_server(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip().endswith("llama-server")


def _stop_leftover_server() -> None:
    """Stop a server left running by a copy of this app that crashed.

    The PID file records the server and the app that started it. A server is
    only stopped when that app is gone, so a second copy that is still running
    keeps its server. On Windows a Job Object will do this job (phase 5).
    """
    if sys.platform == "win32":
        return
    try:
        server_pid, owner_pid = (int(part) for part in _pid_file().read_text().split())
    except (OSError, ValueError):
        return
    if _process_alive(owner_pid) or not _process_alive(server_pid):
        return
    if _is_llama_server(server_pid):
        try:
            os.kill(server_pid, signal.SIGTERM)
        except OSError:
            pass
    try:
        _pid_file().unlink()
    except OSError:
        pass


class Engine:
    """One llama-server process and the requests sent to it."""

    def __init__(self, command: Sequence[str], model: Path, context_tokens: int = CONTEXT_TOKENS):
        """command is the server program, such as [path to llama-server]."""
        self._command = [str(part) for part in command]
        self.model = Path(model)
        self.context_tokens = context_tokens
        self._process: Optional[subprocess.Popen] = None
        self._url = ""
        self._key = ""
        self._stderr: collections.deque = collections.deque(maxlen=40)
        self._lock = threading.Lock()
        self.state = "stopped"  # stopped, loading, ready or failed
        self.failure = ""

    def launch_args(self, port: int, key_file: str) -> list:
        """Return the full command line. No flag here downloads anything."""
        return [
            *self._command,
            "--model", str(self.model),
            "--host", "127.0.0.1",
            "--port", str(port),
            "--api-key-file", key_file,
            "--ctx-size", str(self.context_tokens),
            "--parallel", "1",
            "--cache-ram", "0",
            "--no-webui",
            "--no-slots",
            "--offline",
            "--jinja",
        ]

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, timeout: float = START_TIMEOUT_SECONDS) -> None:
        """Start the server and wait until the model is loaded. Does nothing if it is running."""
        with self._lock:
            if self.running and self.state == "ready":
                return
            self.state = "loading"
            self.failure = ""
            try:
                self._start(timeout)
            except EngineError as exc:
                self.state = "failed"
                self.failure = str(exc)
                raise
            self.state = "ready"

    def start_in_background(self) -> None:
        """Start loading the model now, so it is ready by the time a note is drafted."""

        def run() -> None:
            try:
                self.start()
            except EngineError:
                pass

        threading.Thread(target=run, name="engine-start", daemon=True).start()

    def _start(self, timeout: float) -> None:
        _stop_leftover_server()
        if not self.model.is_file():
            raise EngineError(f"The model file is missing: {self.model}")
        for _attempt in range(3):
            self._end_process()
            port = _free_port()
            key = secrets.token_urlsafe(32)
            # mkstemp creates the file readable by this user only.
            handle, key_file = tempfile.mkstemp(prefix="note-engine-", suffix=".key")
            try:
                with os.fdopen(handle, "w") as stream:
                    stream.write(key + "\n")
                self._spawn(port, key_file)
                # Recorded before the model loads, so a server left behind by
                # a crash during loading can still be found and stopped.
                self._write_pid_file()
                ready = self._wait_until_ready(port, key, timeout)
            finally:
                # The server reads the key at startup, so the file is not needed afterwards.
                try:
                    os.unlink(key_file)
                except OSError:
                    pass
            if ready:
                self._url = f"http://127.0.0.1:{port}"
                self._key = key
                return
            tail = self._stderr_tail()
            self._end_process()
            if "bind" in tail.lower() or "address already in use" in tail.lower():
                continue
            raise EngineError(
                "The local engine stopped while loading the model."
                + (f" It reported: {tail}" if tail else "")
            )
        raise EngineError("The local engine could not find a free port on this computer.")

    def _spawn(self, port: int, key_file: str) -> None:
        self._stderr.clear()
        self._process = subprocess.Popen(
            self.launch_args(port, key_file),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=_server_environment(),
        )
        # Keep the last lines in memory only, to explain a failed start.
        threading.Thread(target=self._read_stderr, args=(self._process,), daemon=True).start()

    def _read_stderr(self, process: subprocess.Popen) -> None:
        assert process.stderr is not None
        try:
            for raw in process.stderr:
                self._stderr.append(raw.decode("utf-8", "replace").rstrip())
        except (OSError, ValueError):
            pass  # The pipe was closed when the server was stopped.

    def _stderr_tail(self, lines: int = 3) -> str:
        """Return the server's last output lines, with file paths removed.

        The text is shown to the clinician, and a path can carry the user name
        or a file name (see "No paths in error messages", HANDOFF.md).
        """
        useful = [line for line in list(self._stderr) if line.strip()]
        return _PATH_PATTERN.sub("[path]", " ".join(useful[-lines:]))[:500]

    def _wait_until_ready(self, port: int, key: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/health", headers={"Authorization": f"Bearer {key}"}
        )
        while time.monotonic() < deadline:
            if self._process is None or self._process.poll() is not None:
                return False
            try:
                with _OPENER.open(request, timeout=2) as response:
                    if response.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                pass  # Not listening yet, or 503 while the model loads.
            time.sleep(0.25)
        self._end_process()
        raise EngineError(f"The local model did not finish loading within {int(timeout)} seconds.")

    def _write_pid_file(self) -> None:
        if self._process is None:
            return
        try:
            _pid_file().parent.mkdir(parents=True, exist_ok=True)
            _pid_file().write_text(f"{self._process.pid} {os.getpid()}\n")
        except OSError:
            pass

    def stop(self) -> None:
        """Stop the server if it is running."""
        self._end_process()
        self.state = "stopped"

    def _end_process(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.stderr is not None:
            process.stderr.close()
        try:
            server_pid = int(_pid_file().read_text().split()[0])
            if server_pid == process.pid:
                _pid_file().unlink()
        except (OSError, ValueError, IndexError):
            pass

    def _post(self, path: str, payload: dict) -> dict:
        if not self.running:
            raise EngineError("The local engine is not running.")
        request = urllib.request.Request(
            self._url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"},
            method="POST",
        )
        try:
            with _OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise EngineError(
                "The local model could not draft the note. The engine reported: "
                + (_error_text(exc) or f"HTTP {exc.code}")
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise EngineError(self._stopped_message()) from exc

    def _stopped_message(self) -> str:
        """Explain a request that got no answer, with the server's last output if it exited."""
        process = self._process
        if process is not None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                return "The local engine stopped responding."
            time.sleep(0.1)  # Let the reader thread collect the last lines.
        tail = self._stderr_tail()
        return "The local engine stopped while drafting the note." + (
            f" It reported: {tail}" if tail else ""
        )

    def count_tokens(self, messages: list) -> int:
        """Return the prompt's size in tokens, with the chat template's own tokens included."""
        prompt = self._post("/apply-template", {"messages": messages}).get("prompt", "")
        return len(self._post("/tokenize", {"content": prompt}).get("tokens", []))

    def chat(self, system: str, user: str) -> str:
        """Return the model's reply, or raise if the prompt or reply does not fit."""
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        # A prompt that is too long would have its start, the instructions,
        # dropped without any error. Refuse it instead.
        if self.count_tokens(messages) + NOTE_TOKENS > self.context_tokens:
            raise EngineError(TOO_LONG_MESSAGE)
        body = self._post(
            "/v1/chat/completions",
            {
                "messages": messages,
                "temperature": TEMPERATURE,
                **SAMPLING,
                "max_tokens": NOTE_TOKENS,
                "stream": False,
            },
        )
        try:
            choice = body["choices"][0]
        except (KeyError, IndexError, TypeError) as exc:
            raise EngineError("The local model returned an unreadable reply.") from exc
        if choice.get("finish_reason") == "length":
            raise EngineError(CUT_OFF_MESSAGE)
        content = (choice.get("message") or {}).get("content") or ""
        if not content.strip():
            raise EngineError("The local model returned an empty note.")
        return content.strip()


def _error_text(exc: urllib.error.HTTPError) -> str:
    """Return the message the server sent with a failed request, or an empty string."""
    try:
        detail = json.loads(exc.read().decode("utf-8", "replace")).get("error", "")
    except (OSError, ValueError, AttributeError):
        return ""
    if isinstance(detail, dict):
        detail = detail.get("message", "")
    return " ".join(str(detail).split())[:300]


def _exit_on_signal(signum, frame) -> None:
    raise SystemExit(128 + signum)


def _stop_on_termination() -> None:
    """Make `kill` and a closed terminal exit normally, so the server is stopped.

    Python skips its exit handlers when these signals keep their default action.
    """
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            if signal.getsignal(number) is signal.SIG_DFL:
                signal.signal(number, _exit_on_signal)
        except ValueError:
            pass  # Not the main thread. The leftover-server cleanup covers this case.


_default: Optional[Engine] = None
_default_lock = threading.Lock()


def default_engine() -> Engine:
    """Return the app's one engine, created on first use and stopped at exit."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Engine([find_server()], find_model())
            atexit.register(_default.stop)
            _stop_on_termination()
        return _default


def generate(system: str, user: str) -> str:
    """Start the engine if needed and return the model's reply."""
    engine = default_engine()
    engine.start()
    return engine.chat(system, user)


def status() -> dict:
    """Describe whether the local model can draft a note, without starting it."""
    try:
        engine = default_engine()
    except ModelMissing as exc:
        return {"ready": False, "setup": True, "model": "", "detail": str(exc)}
    except EngineError as exc:
        return {"ready": False, "model": "", "detail": str(exc)}
    name = engine.model.name
    if engine.state == "ready" and engine.running:
        return {"ready": True, "model": name, "detail": f"Local model {name} is ready."}
    if engine.state == "failed":
        return {"ready": False, "model": name, "detail": engine.failure}
    if engine.state == "loading":
        return {
            "ready": False,
            "loading": True,
            "model": name,
            "detail": f"Loading the local model {name}…",
        }
    return {
        "ready": True,
        "model": name,
        "detail": f"Local model {name} is installed. It loads when the first note is drafted.",
    }
