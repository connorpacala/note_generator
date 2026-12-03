"""The pinned model files: which one this computer should use, and installing it.

A model is installed by downloading it from a commit-pinned Hugging Face URL,
or by importing a copy the clinic already has. Either way the file is written
next to its final name as <name>.part, checked against the SHA-256 pinned
here, and only then renamed into place. Later launches check the size only.

The download is the only network request the app makes, and no patient data
is part of it. Unlike the engine client, it follows the system proxy settings
(clinic networks often need them) and follows redirects, to https URLs only.
"""

from __future__ import annotations

import functools
import hashlib
import http.client
import json
import os
import platform
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import engine

GIB = 1024 ** 3
# Room left on the disk after the model file is written.
SPARE_DISK_BYTES = 512 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
# Every GGUF file starts with these bytes. A proxy's or filter's error page does not.
GGUF_MAGIC = b"GGUF"
DOWNLOAD_TIMEOUT_SECONDS = 60
USER_AGENT = "note-generator"
SETTINGS_NAME = "settings.json"


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    file_name: str
    url: str
    size: int
    sha256: str
    # The default for a computer with at least this much memory and a usable GPU.
    min_ram_bytes: int


# Both are Mistral's own GGUF files on Hugging Face, Apache 2.0, at a fixed commit.
# The hash check, not the URL, is what guarantees the content. The repositories
# also hold a vision projector (mmproj); the app never loads it.
MODELS = {
    model.id: model
    for model in (
        Model(
            id="ministral-3-3b",
            label="Ministral 3 3B Instruct",
            file_name="Ministral-3-3B-Instruct-2512-Q4_K_M.gguf",
            url=(
                "https://huggingface.co/mistralai/Ministral-3-3B-Instruct-2512-GGUF/resolve/"
                "eb599d408350ea2bb60452cb86be7c7b2fc28227/Ministral-3-3B-Instruct-2512-Q4_K_M.gguf"
            ),
            size=2_147_023_008,
            sha256="9ed150d4367e68df0ac8e1540f6ddc65b42d0ee26378329d1ecbca60f93fc5f8",
            min_ram_bytes=0,
        ),
        Model(
            id="ministral-3-8b",
            label="Ministral 3 8B Instruct",
            file_name="Ministral-3-8B-Instruct-2512-Q4_K_M.gguf",
            url=(
                "https://huggingface.co/mistralai/Ministral-3-8B-Instruct-2512-GGUF/resolve/"
                "0102285ad796bd99af90f58de616092e5630e970/Ministral-3-8B-Instruct-2512-Q4_K_M.gguf"
            ),
            size=5_198_911_904,
            sha256="33e7a72cf5e6e2cfc2f2847075acc013d68bba023e35310cef86b5cf8fdca761",
            # A "16 GB" Mac reports exactly 16 GiB; a 16 GB PC reports a little less.
            min_ram_bytes=15 * GIB,
        ),
    )
}


# Model files an earlier version of the app installed (the Llama models it pinned
# before 2026-12-02). They are deleted once a current model is installed.
RETIRED_FILE_NAMES = (
    "Llama-3.2-3B-Instruct-Q4_K_M.gguf",
    "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf",
)


class SetupError(RuntimeError):
    """A model could not be downloaded or imported. The text is safe to show."""


class Cancelled(SetupError):
    pass


# ---------------------------------------------------------------- choosing


@functools.lru_cache(maxsize=1)
def total_ram_bytes() -> int:
    """Return the computer's memory in bytes, or 0 if it cannot be read."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5
            )
            return int(out.stdout.strip())
        if sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return int(status.ullTotalPhys)
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return 0


def has_usable_gpu() -> bool:
    """True on Apple Silicon, where the engine runs on Metal.

    Windows GPU (Vulkan) detection comes with the Windows build; until then a
    PC gets the smaller model by default.
    """
    return sys.platform == "darwin" and platform.machine() == "arm64"


def default_model_id(ram_bytes: Optional[int] = None, gpu: Optional[bool] = None) -> str:
    """The model this computer should use: the largest whose memory floor it meets, with a GPU."""
    ram = total_ram_bytes() if ram_bytes is None else ram_bytes
    gpu = has_usable_gpu() if gpu is None else gpu
    fits = [m for m in MODELS.values() if m.min_ram_bytes == 0 or (gpu and ram >= m.min_ram_bytes)]
    return max(fits, key=lambda m: m.min_ram_bytes).id


# ---------------------------------------------------------------- installed files


def model_path(model: Model) -> Path:
    return engine.models_dir() / model.file_name


def is_installed(model: Model) -> bool:
    """True if the model's file is in place at its pinned size. It was hashed when installed."""
    try:
        return model_path(model).stat().st_size == model.size
    except OSError:
        return False


def _settings_path() -> Path:
    return engine.app_data_dir() / SETTINGS_NAME


def chosen_model_id() -> Optional[str]:
    try:
        value = json.loads(_settings_path().read_text(encoding="utf-8")).get("model")
    except (OSError, ValueError, AttributeError):
        return None
    return value if value in MODELS else None


def save_choice(model_id: str) -> None:
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"model": model_id}), encoding="utf-8")
    os.replace(temp, path)


def installed_model() -> Optional[Path]:
    """Return the installed model to use: the saved choice, else this computer's default, else any."""
    order = [chosen_model_id(), default_model_id()] + list(MODELS)
    for model_id in order:
        if model_id and is_installed(MODELS[model_id]):
            return model_path(MODELS[model_id])
    return None


# ---------------------------------------------------------------- installing


class Progress:
    """What an install is doing, read by the page while it runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cancel = threading.Event()
        self._state = {"phase": "starting", "done": 0, "total": 0}

    def update(self, **values) -> None:
        if self.cancel.is_set():
            raise Cancelled("Cancelled.")
        with self._lock:
            self._state.update(values)

    def finish(self) -> None:
        with self._lock:
            self._state.update(phase="done", done=self._state.get("total", 0))

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)


def _check_disk(model: Model, already: int = 0) -> None:
    folder = engine.models_dir()
    folder.mkdir(parents=True, exist_ok=True)
    needed = model.size - already + SPARE_DISK_BYTES
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise SetupError(
            "There is not enough free disk space. The model needs %.1f GB; %.1f GB is free."
            % (needed / 1e9, free / 1e9)
        )


def _part_path(model: Model) -> Path:
    """Where a download is written, and resumed from."""
    return model_path(model).with_name(model.file_name + ".part")


def _import_path(model: Model) -> Path:
    """Where an import is copied. Separate, so an import never overwrites a resumable download."""
    return model_path(model).with_name(model.file_name + ".import")


def partial_bytes(model: Model) -> int:
    try:
        return _part_path(model).stat().st_size
    except OSError:
        return 0


def _remove_leftovers() -> None:
    """Once a model is installed, delete files of no further use.

    These are partial downloads and copies of any current model, and the retired
    models an earlier version installed, with their partial files. Only these
    exact names in the app's own models folder are deleted; any other file there
    is left alone.
    """
    folder = engine.models_dir()
    paths = [path for model in MODELS.values() for path in (_part_path(model), _import_path(model))]
    paths += [folder / (name + suffix) for name in RETIRED_FILE_NAMES for suffix in ("", ".part", ".import")]
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def _verify_and_place(model: Model, part: Path, progress: Progress) -> Path:
    """Hash the .part file, then rename it into place. A mismatch deletes it."""
    if part.stat().st_size != model.size:
        part.unlink()
        raise SetupError("The model file is not the expected size. Try again.")
    digest = hashlib.sha256()
    done = 0
    progress.update(phase="verifying", done=0, total=model.size)
    with part.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_BYTES * 4), b""):
            digest.update(block)
            done += len(block)
            progress.update(done=done)
    if digest.hexdigest() != model.sha256:
        part.unlink()
        raise SetupError(
            "The model file did not match its checksum, so it was not used. "
            "Download it again, or import an unmodified copy of %s." % model.file_name
        )
    final = model_path(model)
    os.replace(part, final)
    _remove_leftovers()
    progress.finish()  # Not update(): a cancel this late must not report an installed file as cancelled.
    return final


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects (Hugging Face sends files from a CDN host) to https URLs only."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise SetupError("The download was redirected to an insecure address, so it was stopped.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tls_context() -> ssl.SSLContext:
    """Trust certifi's certificate authorities.

    The built app's Python has no CA store of its own; the default paths it
    knows point into the build machine. certifi ships one inside the app.
    """
    import certifi

    return ssl.create_default_context(cafile=certifi.where())


def _download_opener() -> urllib.request.OpenerDirector:
    # build_opener adds a ProxyHandler with the system's proxy settings.
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_tls_context()), _HttpsOnlyRedirects()
    )


_STOPPED = "The download stopped. Try again to continue where it left off."
_NOT_THE_FILE = (
    "The download did not return the model file. If this network uses a proxy or web filter, "
    "import the file instead."
)
_CANNOT_RESUME = "The download could not continue where it left off. Try again."


def download(model: Model, progress: Progress, opener=None) -> Path:
    """Download the model, resuming a .part file if there is one, then verify it."""
    if urllib.parse.urlsplit(model.url).scheme != "https":
        raise SetupError("The model address is not https.")
    opener = opener or _download_opener()
    part = _part_path(model)
    have = part.stat().st_size if part.is_file() else 0
    if have > model.size:
        part.unlink()
        have = 0
    _check_disk(model, have)
    if have == model.size:
        return _verify_and_place(model, part, progress)
    request = urllib.request.Request(model.url, headers={"User-Agent": USER_AGENT})
    if have:
        request.add_header("Range", "bytes=%d-" % have)
    progress.update(phase="downloading", done=have, total=model.size)
    try:
        response = opener.open(request, timeout=DOWNLOAD_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and have:
            # The server says the partial file is already past the end, so it is not
            # a prefix of this model. Start over next time.
            part.unlink()
            raise SetupError(_CANNOT_RESUME) from exc
        raise SetupError("The download failed (HTTP %d). Try again later." % exc.code) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise SetupError(
            "The model could not be downloaded. Check the internet connection, "
            "or import the file instead."
        ) from exc
    with response:
        if have and response.status != 206:
            have = 0  # The server ignored the range and sends the whole file: start over.
        elif have and not (response.headers.get("Content-Range") or "").startswith("bytes %d-" % have):
            part.unlink()
            raise SetupError(_CANNOT_RESUME)
        length = response.headers.get("Content-Length")
        if length is not None and length.strip() != str(model.size - have):
            if not have:
                part.unlink(missing_ok=True)
            raise SetupError(_NOT_THE_FILE if not have else _CANNOT_RESUME)
        done = have
        with part.open("ab" if have else "wb") as out:
            try:
                while True:
                    block = response.read(CHUNK_BYTES)
                    if not block:
                        break
                    if done == 0 and not block.startswith(GGUF_MAGIC):
                        out.close()
                        part.unlink()
                        raise SetupError(_NOT_THE_FILE)
                    done += len(block)
                    if done > model.size:
                        out.close()
                        part.unlink()
                        raise SetupError("The download was larger than the model file should be, so it was stopped.")
                    out.write(block)
                    progress.update(done=done)
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                # The .part file is kept, so the next try resumes.
                raise SetupError(_STOPPED) from exc
    if done < model.size:
        raise SetupError(_STOPPED)
    return _verify_and_place(model, part, progress)


def match_import(path: Path) -> Model:
    """Return the pinned model a file to import should be, by its size, or raise."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise SetupError("That file could not be opened.") from exc
    for model in MODELS.values():
        if size == model.size:
            return model
    names = " or ".join(m.file_name for m in MODELS.values())
    raise SetupError("That is not one of the model files this app uses. Import %s." % names)


def import_file(path: Path, progress: Progress) -> Path:
    """Copy a model file the clinic already has into place, then verify it. The source is left as it is."""
    model = match_import(path)
    part = _import_path(model)
    _check_disk(model)
    progress.update(phase="copying", done=0, total=model.size)
    try:
        with path.open("rb") as source, part.open("wb") as out:
            done = 0
            for block in iter(lambda: source.read(CHUNK_BYTES * 4), b""):
                done += len(block)
                if done > model.size:
                    raise SetupError("That file changed while it was being copied.")
                out.write(block)
                progress.update(done=done)
    except (OSError, SetupError) as exc:
        part.unlink(missing_ok=True)
        if isinstance(exc, SetupError):
            raise
        raise SetupError("That file could not be copied.") from exc
    return _verify_and_place(model, part, progress)


def describe(ram_bytes: Optional[int] = None, gpu: Optional[bool] = None) -> list:
    """The models, for the setup panel."""
    default = default_model_id(ram_bytes, gpu)
    return [
        {
            "id": m.id,
            "label": m.label,
            "file_name": m.file_name,
            "size": m.size,
            "installed": is_installed(m),
            "partial": partial_bytes(m),
            "default": m.id == default,
        }
        for m in MODELS.values()
    ]

