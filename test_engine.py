"""Tests for engine.py. Run: python -m unittest

They start stub_llama_server.py in place of llama-server, so no model is needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import engine
import main


ROOT = Path(__file__).resolve().parent
STUB = ROOT / "stub_llama_server.py"


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.model = Path(self.folder.name) / "model.gguf"
        self.model.write_bytes(b"GGUF")
        self.record = Path(self.folder.name) / "record.jsonl"
        # Keep the PID file out of the real app data folder.
        patcher = mock.patch.object(engine, "app_data_dir", return_value=Path(self.folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _engine(self, **stub_env) -> engine.Engine:
        env = {"STUB_RECORD": str(self.record), **stub_env}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        started = engine.Engine([sys.executable, str(STUB)], self.model)
        self.addCleanup(started.stop)
        return started

    def _records(self, kind: str) -> list:
        lines = self.record.read_text().splitlines() if self.record.exists() else []
        return [entry[kind] for entry in map(json.loads, lines) if kind in entry]

    def test_launch_flags_keep_the_server_private_and_offline(self):
        started = self._engine()
        started.start(timeout=20)
        argv = self._records("argv")[0]
        for flag in ("--no-webui", "--no-slots", "--offline", "--jinja"):
            self.assertIn(flag, argv)
        pairs = dict(zip(argv, argv[1:]))
        self.assertEqual(pairs["--host"], "127.0.0.1")
        self.assertEqual(pairs["--ctx-size"], str(engine.CONTEXT_TOKENS))
        self.assertEqual(pairs["--parallel"], "1")
        self.assertEqual(pairs["--cache-ram"], "0")
        self.assertEqual(pairs["--model"], str(self.model))
        for unwanted in ("-hf", "--hf-repo", "-mu", "--model-url", "--api-key", "--connect", "--rpc"):
            self.assertNotIn(unwanted, argv)
        # The key is passed in a file, and the file is gone once the server is up.
        self.assertNotIn(started._key, " ".join(argv))
        self.assertFalse(Path(pairs["--api-key-file"]).exists())
        self.assertEqual(started.state, "ready")

    def test_setting_variables_are_not_passed_to_the_server(self):
        started = self._engine(
            LLAMA_ARG_LOG_PROMPTS_DIR="/tmp/prompts", HF_TOKEN="x", HTTPS_PROXY="http://proxy:1"
        )
        started.start(timeout=20)
        names = set(self._records("env")[0])
        self.assertFalse({"LLAMA_ARG_LOG_PROMPTS_DIR", "HF_TOKEN", "HTTPS_PROXY"} & names)
        self.assertIn("STUB_RECORD", names)

    def test_chat_returns_the_note_and_sends_the_settings(self):
        started = self._engine()
        started.start(timeout=20)
        self.assertEqual(started.chat("system text", "user text"), "draft note")
        request = self._records("/v1/chat/completions")[0]
        self.assertEqual(request["temperature"], engine.TEMPERATURE)
        self.assertEqual(request["max_tokens"], engine.NOTE_TOKENS)
        for name, value in engine.SAMPLING.items():
            self.assertEqual(request[name], value)
        # A repeat penalty made the 8B model drop entered exam findings.
        self.assertEqual(request["repeat_penalty"], 1.0)
        self.assertEqual(
            [message["role"] for message in request["messages"]], ["system", "user"]
        )

    def test_too_long_prompt_is_refused_before_the_model_runs(self):
        started = self._engine()
        started.start(timeout=20)
        with self.assertRaises(engine.EngineError) as raised:
            started.chat("system", "x" * (engine.CONTEXT_TOKENS * 4))
        self.assertIn("The notes are too long", str(raised.exception))
        self.assertEqual(self._records("/v1/chat/completions"), [])

    def test_cut_off_note_is_an_error(self):
        started = self._engine(STUB_FINISH="length")
        started.start(timeout=20)
        with self.assertRaises(engine.EngineError) as raised:
            started.chat("system", "user")
        self.assertIn("stopped before the note was finished", str(raised.exception))

    def test_engine_error_text_is_shown(self):
        started = self._engine(STUB_ERROR="failed to allocate memory")
        started.start(timeout=20)
        with self.assertRaises(engine.EngineError) as raised:
            started.chat("system", "user")
        self.assertIn("failed to allocate memory", str(raised.exception))

    def test_server_that_exits_reports_its_output(self):
        started = self._engine(STUB_EXIT="error: failed to load model")
        with self.assertRaises(engine.EngineError) as raised:
            started.start(timeout=20)
        self.assertIn("failed to load model", str(raised.exception))
        self.assertEqual(started.state, "failed")

    def test_crash_while_drafting_reports_the_server_output(self):
        started = self._engine(STUB_CRASH="error: insufficient memory")
        started.start(timeout=20)
        with self.assertRaises(engine.EngineError) as raised:
            started.chat("system", "user")
        self.assertIn("stopped while drafting", str(raised.exception))
        self.assertIn("insufficient memory", str(raised.exception))

    def test_pid_file_and_status_while_the_model_loads(self):
        started = self._engine(STUB_LOAD_SECONDS="1.5")
        pid_file = Path(self.folder.name) / "engine.pid"
        started.start_in_background()
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        with mock.patch.object(engine, "default_engine", return_value=started):
            self.assertEqual(started.state, "loading")
            self.assertEqual(
                pid_file.read_text().split(), [str(started._process.pid), str(os.getpid())]
            )
            loading = engine.status()
            self.assertTrue(loading["loading"])
            self.assertFalse(loading["ready"])
            started.start(timeout=20)
            ready = engine.status()
            self.assertTrue(ready["ready"])
            self.assertNotIn("loading", ready)
            started.stop()
            self.assertFalse(pid_file.exists())
            self.assertTrue(engine.status()["ready"])  # Installed; loads on the next note.

    def test_failed_start_shows_in_status(self):
        started = self._engine(STUB_EXIT="error: failed to load model")
        with self.assertRaises(engine.EngineError):
            started.start(timeout=20)
        with mock.patch.object(engine, "default_engine", return_value=started):
            failed = engine.status()
        self.assertFalse(failed["ready"])
        self.assertNotIn("loading", failed)
        self.assertIn("failed to load model", failed["detail"])
        self.assertFalse((Path(self.folder.name) / "engine.pid").exists())

    def test_model_that_never_loads_times_out(self):
        started = self._engine(STUB_LOAD_SECONDS="60")
        with self.assertRaises(engine.EngineError) as raised:
            started.start(timeout=1)
        self.assertIn("did not finish loading", str(raised.exception))
        self.assertFalse(started.running)
        self.assertFalse((Path(self.folder.name) / "engine.pid").exists())

    def test_taken_port_is_retried_then_reported(self):
        started = self._engine(STUB_EXIT="couldn't bind HTTP server socket: address already in use")
        with self.assertRaises(engine.EngineError) as raised:
            started.start(timeout=20)
        self.assertIn("free port", str(raised.exception))
        ports = [dict(zip(argv, argv[1:]))["--port"] for argv in self._records("argv")]
        self.assertEqual(len(ports), 3)

    def test_stop_ends_the_server(self):
        started = self._engine()
        started.start(timeout=20)
        process = started._process
        started.stop()
        self.assertIsNotNone(process.poll())
        self.assertFalse(started.running)


class LeftoverServerTests(unittest.TestCase):
    """The cleanup stops a server only when the app that started it is gone."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = mock.patch.object(engine, "app_data_dir", return_value=Path(self.folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pid_file = Path(self.folder.name) / "engine.pid"
        self.server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self._end_server)
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait()
        self.gone_pid = finished.pid

    def _end_server(self):
        if self.server.poll() is None:
            self.server.kill()
        self.server.wait()

    def _stopped(self) -> bool:
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return False
        return True

    @unittest.skipIf(sys.platform == "win32", "Windows will use a Job Object")
    def test_server_of_a_crashed_app_is_stopped(self):
        self.pid_file.write_text(f"{self.server.pid} {self.gone_pid}\n")
        with mock.patch.object(engine, "_is_llama_server", return_value=True):
            engine._stop_leftover_server()
        self.assertTrue(self._stopped())
        self.assertFalse(self.pid_file.exists())

    @unittest.skipIf(sys.platform == "win32", "Windows will use a Job Object")
    def test_server_of_a_running_app_is_kept(self):
        self.pid_file.write_text(f"{self.server.pid} {os.getpid()}\n")
        with mock.patch.object(engine, "_is_llama_server", return_value=True):
            engine._stop_leftover_server()
        self.assertIsNone(self.server.poll())
        self.assertTrue(self.pid_file.exists())

    @unittest.skipIf(sys.platform == "win32", "Windows will use a Job Object")
    def test_another_program_with_a_reused_pid_is_not_stopped(self):
        # The process is Python, not llama-server, so the real name check refuses it.
        self.pid_file.write_text(f"{self.server.pid} {self.gone_pid}\n")
        engine._stop_leftover_server()
        self.assertIsNone(self.server.poll())
        self.assertFalse(self.pid_file.exists())

    def test_unreadable_pid_file_is_ignored(self):
        self.pid_file.write_text("not a pid\n")
        engine._stop_leftover_server()
        self.assertIsNone(self.server.poll())


class StderrTailTests(unittest.TestCase):
    def test_paths_are_removed_from_reported_output(self):
        server = engine.Engine(["llama-server"], Path("model.gguf"))
        server._stderr.extend([
            "llama_model_load: error loading model '/Users/someone/Library/Application Support/x.gguf'",
            "dyld: Library not loaded: @rpath/libggml.1.dylib from C:\\Users\\someone\\a.dll",
            "main: exiting due to model loading error",
        ])
        tail = server._stderr_tail()
        self.assertNotIn("someone", tail)
        self.assertNotIn("x.gguf", tail)
        self.assertNotIn("a.dll", tail)
        self.assertIn("[path]", tail)
        self.assertIn("exiting due to model loading error", tail)


class FindFilesTests(unittest.TestCase):
    def test_missing_server_names_the_folder(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            engine, "VENDOR_DIR", Path(folder)
        ):
            with self.assertRaises(engine.EngineError) as raised:
                engine.find_server()
        self.assertIn(folder, str(raised.exception))

    def test_built_app_finds_the_server_in_its_bundle(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            sys, "frozen", True, create=True
        ), mock.patch.object(sys, "_MEIPASS", folder, create=True):
            self.assertTrue(engine.is_bundled())
            self.assertEqual(engine.resource_dir(), Path(folder))
            with self.assertRaises(engine.EngineError) as raised:
                engine.find_server()
            # The clinician sees this message, so it names no path.
            self.assertNotIn(folder, str(raised.exception))
            self.assertNotIn("README", str(raised.exception))
            server = Path(folder) / "llama" / engine.SERVER_NAME
            server.parent.mkdir()
            server.write_bytes(b"")
            self.assertEqual(engine.find_server(), server)

    def test_repo_checkout_is_not_bundled(self):
        self.assertFalse(engine.is_bundled())
        self.assertEqual(engine.resource_dir(), engine.ROOT)

    def test_model_path_from_the_environment(self):
        with tempfile.NamedTemporaryFile(suffix=".gguf") as model, mock.patch.dict(
            os.environ, {"NOTE_MODEL_PATH": model.name}
        ):
            self.assertEqual(engine.find_model(), Path(model.name))
        with mock.patch.dict(os.environ, {"NOTE_MODEL_PATH": "/no/such/model.gguf"}):
            with self.assertRaises(engine.EngineError):
                engine.find_model()

    def test_no_installed_model_asks_for_setup(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(
            os.environ, {"NOTE_MODEL_PATH": ""}
        ), mock.patch.object(engine, "app_data_dir", return_value=Path(folder)):
            models_folder = Path(folder) / "models"
            models_folder.mkdir()
            # A .gguf that is not a pinned model is not used.
            (models_folder / "other.gguf").write_bytes(b"x")
            with self.assertRaises(engine.ModelMissing):
                engine.find_model()
            with mock.patch.object(engine, "_default", None), mock.patch.object(
                engine, "find_server", return_value=Path("llama-server")
            ):
                self.assertTrue(engine.status()["setup"])


class MainTests(unittest.TestCase):
    def test_generate_from_prompt_uses_the_engine_and_system_prompt(self):
        with mock.patch.object(engine, "generate", return_value="note") as generate:
            self.assertEqual(main.generate_from_prompt("user prompt"), "note")
        generate.assert_called_once_with(main.SYSTEM_PROMPT, "user prompt")


if __name__ == "__main__":
    unittest.main()
