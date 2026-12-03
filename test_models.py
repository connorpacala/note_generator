"""Tests for the pinned models, the default choice, download, import and the setup bridge.

No network: downloads go through a fake opener. Run: python -m unittest
"""

from __future__ import annotations

import hashlib
import http.client
import io
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import app
import engine
import models

GB = 1000 ** 3
GIB = 1024 ** 3
CONTENT = b"GGUF" + bytes(range(256)) * 40


def tiny_model(model_id="tiny", content=CONTENT, min_ram=0) -> models.Model:
    return models.Model(
        id=model_id,
        label="Tiny",
        file_name=model_id + ".gguf",
        url="https://example.invalid/%s.gguf" % model_id,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        min_ram_bytes=min_ram,
    )


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, headers=None, fail_after=None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}
        self._fail_after = fail_after

    error: Exception = urllib.error.URLError("connection reset")

    def read(self, size=-1):
        if self._fail_after is not None and self.tell() >= self._fail_after:
            raise self.error
        if self._fail_after is not None:
            size = min(size, self._fail_after - self.tell())
        return super().read(size)


class CancelAfter(models.Progress):
    """Asks to cancel once this many bytes have been reported."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def update(self, **values):
        super().update(**values)
        if values.get("done", 0) >= self.limit:
            self.cancel.set()


class FakeOpener:
    """Answers each open() with the next response, and records the requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        answer = self.responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(engine, "app_data_dir", return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.models_dir = Path(self.tmp.name) / "models"


class PinnedListTests(unittest.TestCase):
    def test_urls_are_https_and_pin_a_commit(self):
        for model in models.MODELS.values():
            self.assertTrue(model.url.startswith("https://huggingface.co/"), model.id)
            self.assertRegex(model.url, r"/resolve/[0-9a-f]{40}/" + model.file_name.replace(".", r"\.") + "$")
            self.assertRegex(model.sha256, r"^[0-9a-f]{64}$")

    def test_apache_files_are_pinned(self):
        self.assertEqual(sorted(models.MODELS), ["ministral-3-3b", "ministral-3-8b"])
        for model in models.MODELS.values():
            self.assertIn("huggingface.co/mistralai/", model.url)
        small = models.MODELS["ministral-3-3b"]
        self.assertEqual(small.size, 2_147_023_008)
        self.assertEqual(small.sha256, "9ed150d4367e68df0ac8e1540f6ddc65b42d0ee26378329d1ecbca60f93fc5f8")
        large = models.MODELS["ministral-3-8b"]
        self.assertEqual(large.size, 5_198_911_904)
        self.assertEqual(large.sha256, "33e7a72cf5e6e2cfc2f2847075acc013d68bba023e35310cef86b5cf8fdca761")

    def test_default_choice(self):
        self.assertEqual(models.default_model_id(8 * GIB, True), "ministral-3-3b")
        self.assertEqual(models.default_model_id(16 * GIB, True), "ministral-3-8b")
        # A "16 GB" PC reports a little under 16 GiB.
        self.assertEqual(models.default_model_id(int(15.8 * GIB), True), "ministral-3-8b")
        self.assertEqual(models.default_model_id(36 * GIB, True), "ministral-3-8b")
        # Memory alone is not enough: no usable GPU gets the small model.
        self.assertEqual(models.default_model_id(32 * GIB, False), "ministral-3-3b")
        # Memory that could not be read.
        self.assertEqual(models.default_model_id(0, True), "ministral-3-3b")



class InstalledTests(Folder):
    def test_describe_marks_one_default_and_partial_downloads(self):
        listed = models.describe(8 * GIB, True)
        self.assertEqual([m["id"] for m in listed if m["default"]], ["ministral-3-3b"])
        self.assertEqual({m["partial"] for m in listed}, {0})
        self.models_dir.mkdir()
        big = models.MODELS["ministral-3-8b"]
        (self.models_dir / (big.file_name + ".part")).write_bytes(b"GGUF1234")
        partial = {m["id"]: m["partial"] for m in models.describe(8 * GIB, True)}
        self.assertEqual(partial["ministral-3-8b"], 8)

    def test_installed_needs_the_pinned_size(self):
        small, large = tiny_model("small"), tiny_model("large", CONTENT * 2, min_ram=16 * GIB)
        with mock.patch.dict(models.MODELS, {"small": small, "large": large}, clear=True):
            self.assertIsNone(models.installed_model())
            self.models_dir.mkdir()
            (self.models_dir / "small.gguf").write_bytes(CONTENT[:-1])
            self.assertIsNone(models.installed_model())
            (self.models_dir / "small.gguf").write_bytes(CONTENT)
            self.assertEqual(models.installed_model(), self.models_dir / "small.gguf")

    def test_saved_choice_wins_over_the_default(self):
        small, large = tiny_model("small"), tiny_model("large", CONTENT * 2, min_ram=16 * GIB)
        with mock.patch.dict(models.MODELS, {"small": small, "large": large}, clear=True), mock.patch.object(
            models, "default_model_id", return_value="large"
        ):
            self.models_dir.mkdir()
            (self.models_dir / "small.gguf").write_bytes(CONTENT)
            (self.models_dir / "large.gguf").write_bytes(CONTENT * 2)
            self.assertEqual(models.installed_model().name, "large.gguf")
            models.save_choice("small")
            self.assertEqual(models.installed_model().name, "small.gguf")

    def test_unreadable_settings_are_ignored(self):
        Path(self.tmp.name, models.SETTINGS_NAME).write_text("not json")
        self.assertIsNone(models.chosen_model_id())
        Path(self.tmp.name, models.SETTINGS_NAME).write_text('{"model": "nope"}')
        self.assertIsNone(models.chosen_model_id())


class DownloadTests(Folder):
    def setUp(self):
        super().setUp()
        self.model = tiny_model()
        self.final = self.models_dir / self.model.file_name
        self.part = self.models_dir / (self.model.file_name + ".part")

    def test_download_verifies_then_places_the_file(self):
        opener = FakeOpener(FakeResponse(CONTENT))
        progress = models.Progress()
        self.assertEqual(models.download(self.model, progress, opener), self.final)
        self.assertEqual(self.final.read_bytes(), CONTENT)
        self.assertFalse(self.part.exists())
        self.assertEqual(progress.snapshot()["phase"], "done")
        self.assertEqual(opener.requests[0].get_header("User-agent"), models.USER_AGENT)

    def test_hash_mismatch_is_rejected_and_deleted(self):
        bad = bytearray(CONTENT)
        bad[100] ^= 1
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(bytes(bad))))
        self.assertIn("checksum", str(raised.exception))
        self.assertFalse(self.final.exists())
        self.assertFalse(self.part.exists())
        self.assertFalse(list(self.models_dir.glob("*.gguf")))

    def test_interrupted_download_resumes(self):
        cut = 1000
        with self.assertRaises(models.SetupError):
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(CONTENT, fail_after=cut)))
        self.assertEqual(self.part.stat().st_size, cut)
        self.assertFalse(self.final.exists())  # A half file never has the .gguf name.
        rest = FakeResponse(CONTENT[cut:], 206, {"Content-Range": "bytes %d-%d/%d" % (cut, len(CONTENT) - 1, len(CONTENT))})
        opener = FakeOpener(rest)
        models.download(self.model, models.Progress(), opener)
        self.assertEqual(opener.requests[0].get_header("Range"), "bytes=%d-" % cut)
        self.assertEqual(self.final.read_bytes(), CONTENT)

    def test_server_that_ignores_the_range_starts_over(self):
        self.models_dir.mkdir()
        self.part.write_bytes(b"junk")
        models.download(self.model, models.Progress(), FakeOpener(FakeResponse(CONTENT, 200)))
        self.assertEqual(self.final.read_bytes(), CONTENT)

    def test_oversized_body_is_stopped(self):
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(CONTENT + b"extra")))
        self.assertIn("larger", str(raised.exception))
        self.assertFalse(self.part.exists())

    def test_complete_part_is_only_verified(self):
        self.models_dir.mkdir()
        self.part.write_bytes(CONTENT)
        opener = FakeOpener()
        models.download(self.model, models.Progress(), opener)
        self.assertEqual(opener.requests, [])
        self.assertEqual(self.final.read_bytes(), CONTENT)

    def test_network_failure_has_a_plain_message(self):
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(urllib.error.URLError("no route")))
        self.assertIn("import the file", str(raised.exception))

    def test_not_enough_disk_space(self):
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=10)), self.assertRaises(
            models.SetupError
        ) as raised:
            models.download(self.model, models.Progress(), FakeOpener())
        self.assertIn("disk space", str(raised.exception))

    def test_cancel_keeps_the_part_file_for_resume(self):
        progress = CancelAfter(2000)
        with mock.patch.object(models, "CHUNK_BYTES", 1000), self.assertRaises(models.Cancelled):
            models.download(self.model, progress, FakeOpener(FakeResponse(CONTENT)))
        self.assertFalse(self.final.exists())
        kept = self.part.read_bytes()
        self.assertTrue(2000 <= len(kept) < len(CONTENT))
        self.assertEqual(kept, CONTENT[: len(kept)])  # A valid prefix to resume from.

    def test_cancel_while_verifying_keeps_the_whole_part(self):
        self.models_dir.mkdir()
        self.part.write_bytes(CONTENT)
        progress = models.Progress()
        real_update = progress.update

        def update(**values):
            if values.get("phase") == "verifying":
                progress.cancel.set()
            real_update(**values)

        progress.update = update
        with self.assertRaises(models.Cancelled):
            models.download(self.model, progress, FakeOpener())
        self.assertEqual(self.part.read_bytes(), CONTENT)
        self.assertFalse(self.final.exists())

    def test_an_error_page_is_not_kept(self):
        """A proxy's or filter's page sent with status 200 is not kept as the start of the file."""
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(b"<html>blocked</html>")))
        self.assertIn("proxy", str(raised.exception))
        self.assertFalse(self.part.exists())

    def test_wrong_content_length_is_refused(self):
        response = FakeResponse(CONTENT, headers={"Content-Length": "18"})
        with self.assertRaises(models.SetupError):
            models.download(self.model, models.Progress(), FakeOpener(response))
        self.assertFalse(self.part.exists())
        response = FakeResponse(CONTENT, headers={"Content-Length": str(len(CONTENT))})
        models.download(self.model, models.Progress(), FakeOpener(response))
        self.assertEqual(self.final.read_bytes(), CONTENT)

    def test_resume_with_the_wrong_range_starts_over(self):
        self.models_dir.mkdir()
        self.part.write_bytes(CONTENT[:1000])
        wrong = FakeResponse(CONTENT[500:], 206, {"Content-Range": "bytes 500-%d/%d" % (len(CONTENT) - 1, len(CONTENT))})
        with self.assertRaises(models.SetupError):
            models.download(self.model, models.Progress(), FakeOpener(wrong))
        self.assertFalse(self.part.exists())

    def test_416_on_resume_starts_over(self):
        self.models_dir.mkdir()
        self.part.write_bytes(CONTENT[:1000])
        refused = urllib.error.HTTPError(self.model.url, 416, "Range Not Satisfiable", {}, None)
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(refused))
        self.assertIn("continue", str(raised.exception))
        self.assertFalse(self.part.exists())

    def test_incomplete_read_keeps_the_part_and_says_try_again(self):
        response = FakeResponse(CONTENT, fail_after=1000)
        response.error = http.client.IncompleteRead(b"")
        with self.assertRaises(models.SetupError) as raised:
            models.download(self.model, models.Progress(), FakeOpener(response))
        self.assertIn("continue where it left off", str(raised.exception))
        self.assertEqual(self.part.stat().st_size, 1000)

    def test_install_removes_retired_llama_files_only(self):
        self.models_dir.mkdir()
        retired = [self.models_dir / (name + suffix) for name in models.RETIRED_FILE_NAMES for suffix in ("", ".part", ".import")]
        for path in retired:
            path.write_bytes(b"old")
        kept = self.models_dir / "someone-elses.gguf"
        kept.write_bytes(b"keep")
        models.download(self.model, models.Progress(), FakeOpener(FakeResponse(CONTENT)))
        self.assertEqual(sorted(p.name for p in self.models_dir.iterdir()), ["someone-elses.gguf", "tiny.gguf"])

    def test_failed_install_keeps_retired_files(self):
        self.models_dir.mkdir()
        old = self.models_dir / models.RETIRED_FILE_NAMES[0]
        old.write_bytes(b"old")
        with self.assertRaises(models.SetupError):
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(b"GGUF" + b"x" * (len(CONTENT) - 4))))
        self.assertTrue(old.exists())

    def test_install_removes_leftover_partials(self):
        other = tiny_model("other")
        with mock.patch.dict(models.MODELS, {"tiny": self.model, "other": other}, clear=True):
            self.models_dir.mkdir()
            (self.models_dir / "other.gguf.part").write_bytes(b"GGUF")
            models.download(self.model, models.Progress(), FakeOpener(FakeResponse(CONTENT)))
            self.assertEqual(sorted(p.name for p in self.models_dir.iterdir()), ["tiny.gguf"])

    def test_redirects_only_to_https(self):
        handler = models._HttpsOnlyRedirects()
        request = urllib.request.Request("https://huggingface.co/x")
        with self.assertRaises(models.SetupError):
            handler.redirect_request(request, None, 302, "Found", {}, "http://cdn.example/x")
        followed = handler.redirect_request(request, None, 302, "Found", {}, "https://cdn.example/x")
        self.assertEqual(followed.full_url, "https://cdn.example/x")

    def test_download_opener_uses_system_proxies_unlike_the_engine(self):
        with mock.patch.object(urllib.request, "getproxies", return_value={"https": "http://proxy.clinic:3128"}):
            opener = models._download_opener()
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers))
        self.assertTrue(any(isinstance(h, models._HttpsOnlyRedirects) for h in opener.handlers))


    def test_download_trusts_the_bundled_certifi_store(self):
        import certifi

        context = models.ssl.create_default_context(cafile=certifi.where())
        with mock.patch.object(models.ssl, "create_default_context", return_value=context) as made:
            opener = models._download_opener()
        made.assert_called_once_with(cafile=certifi.where())
        https = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https), 1)
        self.assertIs(https[0]._context, context)


class ImportTests(Folder):
    def setUp(self):
        super().setUp()
        self.model = tiny_model()
        patcher = mock.patch.dict(models.MODELS, {"tiny": self.model}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.source_dir.cleanup)

    def _source(self, data: bytes) -> Path:
        path = Path(self.source_dir.name) / "copy.gguf"
        path.write_bytes(data)
        return path

    def test_import_copies_and_leaves_the_source(self):
        source = self._source(CONTENT)
        placed = models.import_file(source, models.Progress())
        self.assertEqual(placed.read_bytes(), CONTENT)
        self.assertEqual(source.read_bytes(), CONTENT)

    def test_import_of_a_different_file_is_refused(self):
        with self.assertRaises(models.SetupError) as raised:
            models.import_file(self._source(b"not a model"), models.Progress())
        self.assertIn("tiny.gguf", str(raised.exception))

    def test_import_leaves_a_partial_download_alone(self):
        self.models_dir.mkdir()
        part = self.models_dir / "tiny.gguf.part"
        part.write_bytes(CONTENT[:1000])
        with self.assertRaises(models.SetupError):
            models.import_file(self._source(bytes(len(CONTENT))), models.Progress())
        self.assertEqual(part.read_bytes(), CONTENT[:1000])

    def test_import_with_the_right_size_but_wrong_content(self):
        with self.assertRaises(models.SetupError):
            models.import_file(self._source(bytes(len(CONTENT))), models.Progress())
        self.assertFalse(list(self.models_dir.iterdir()))


class SetupBridgeTests(Folder):
    def setUp(self):
        super().setUp()
        self.model = tiny_model()
        patcher = mock.patch.dict(models.MODELS, {"tiny": self.model}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _wait(self, api):
        api._setup_thread.join(5)
        return api.setup_status()

    def test_unknown_model_is_refused_without_echo(self):
        api = app.Api()
        for value in ("nope<script>", None, 3, "x" * 500):
            self.assertEqual(api.setup_download(value), {"error": "Unknown model."})

    def test_download_saves_the_choice_and_starts_the_engine(self):
        api = app.Api()
        opener = FakeOpener(FakeResponse(CONTENT))
        with mock.patch.object(models, "_download_opener", return_value=opener), mock.patch.object(
            engine, "default_engine"
        ) as default:
            self.assertEqual(api.setup_download("tiny"), {})
            info = self._wait(api)
        self.assertEqual(info["error"], "")
        self.assertFalse(info["running"])
        self.assertEqual(info["job"]["phase"], "done")
        self.assertEqual(models.chosen_model_id(), "tiny")
        default.return_value.start_in_background.assert_called_once()
        self.assertTrue(info["models"][0]["installed"])

    def test_choice_not_saved_still_finishes_setup(self):
        api = app.Api()
        with mock.patch.object(models, "_download_opener", return_value=FakeOpener(FakeResponse(CONTENT))), \
                mock.patch.object(models, "save_choice", side_effect=OSError("disk full")), \
                mock.patch.object(engine, "default_engine") as default, mock.patch("sys.stderr"):
            api.setup_download("tiny")
            info = self._wait(api)
        self.assertEqual(info["error"], "")
        default.return_value.start_in_background.assert_called_once()

    def test_installed_model_is_not_set_up_again(self):
        self.models_dir.mkdir()
        (self.models_dir / "tiny.gguf").write_bytes(CONTENT)
        self.assertIn("already set up", app.Api().setup_download("tiny")["error"])
        with tempfile.NamedTemporaryFile(suffix=".gguf") as source:
            source.write(CONTENT)
            source.flush()
            api = app.Api(choose_model_file=lambda: source.name)
            self.assertIn("already set up", api.setup_import()["error"])

    def test_no_setup_while_a_note_is_drafting(self):
        api = app.Api()
        api._generate_lock.acquire()
        try:
            self.assertIn("note is being generated", api.setup_download("tiny")["error"])
        finally:
            api._generate_lock.release()

    def test_simultaneous_starts_run_one_setup(self):
        for _ in range(50):
            api = app.Api()
            calls = []
            release = threading.Event()
            barrier = threading.Barrier(2)

            def slow(model, progress):
                calls.append(1)
                release.wait(5)
                raise models.SetupError("stopped")

            def start():
                barrier.wait()
                api.setup_download("tiny")

            with mock.patch.object(models, "download", slow):
                threads = [threading.Thread(target=start) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
                release.set()
                self._wait(api)
            self.assertEqual(len(calls), 1)

    def test_failure_is_reported(self):
        api = app.Api()
        with mock.patch.object(models, "_download_opener", return_value=FakeOpener(urllib.error.URLError("x"))):
            api.setup_download("tiny")
            info = self._wait(api)
        self.assertIn("could not be downloaded", info["error"])

    def test_one_setup_at_a_time_and_no_note_meanwhile(self):
        api = app.Api()
        release = threading.Event()

        def slow(model, progress):
            release.wait(5)
            raise models.SetupError("stopped")

        with mock.patch.object(models, "download", slow):
            self.assertEqual(api.setup_download("tiny"), {})
            self.assertIn("already", api.setup_download("tiny")["error"])
            self.assertIn("setup", api.generate("followup", 1)["error"])
            release.set()
            self._wait(api)

    def test_import_dialog_cancelled_and_wrong_file(self):
        api = app.Api(choose_model_file=lambda: None)
        self.assertEqual(api.setup_import(), {})
        with tempfile.NamedTemporaryFile(suffix=".gguf") as other:
            other.write(b"short")
            other.flush()
            api = app.Api(choose_model_file=lambda: other.name)
            self.assertIn("not one of the model files", api.setup_import()["error"])

    def test_import_through_the_bridge(self):
        with tempfile.NamedTemporaryFile(suffix=".gguf") as source:
            source.write(CONTENT)
            source.flush()
            api = app.Api(choose_model_file=lambda: source.name)
            with mock.patch.object(engine, "default_engine"):
                self.assertEqual(api.setup_import(), {})
                info = self._wait(api)
        self.assertEqual(info["error"], "")
        self.assertTrue((self.models_dir / "tiny.gguf").is_file())

    def test_closing_the_window_cancels_setup(self):
        api = app.Api()
        started = threading.Event()

        def wait_for_cancel(model, progress):
            started.set()
            progress.cancel.wait(5)
            progress.update()  # Raises Cancelled.

        with mock.patch.object(models, "download", wait_for_cancel):
            api.setup_download("tiny")
            started.wait(5)
            api.cancel_setup_and_wait()
        self.assertFalse(api._setup_thread.is_alive())
        self.assertEqual(api.setup_status()["error"], "Cancelled.")

    def test_window_closing_cancels_setup_before_stopping_the_engine(self):
        import webview
        from test_app import fake_window

        api = app.Api()
        order = []
        with mock.patch.object(webview, "create_window", return_value=fake_window()):
            window = app.create_window(api)
        [closing] = window.events.closing
        with mock.patch.object(api, "cancel_setup_and_wait", lambda: order.append("cancel")), \
                mock.patch.object(app, "_stop_engine", lambda: order.append("stop")):
            closing()
        self.assertEqual(order, ["cancel", "stop"])

    def test_no_engine_start_after_a_late_cancel(self):
        """A close that lands after the file is placed must not start the engine behind the window."""
        api = app.Api()

        def install(progress):
            path = models.model_path(self.model)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(CONTENT)
            progress.cancel.set()
            return path

        with mock.patch.object(engine, "default_engine") as default:
            api._start_setup(install)
            self._wait(api)
        default.return_value.start_in_background.assert_not_called()


if __name__ == "__main__":
    unittest.main()
