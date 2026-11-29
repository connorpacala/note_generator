"""Local page for drafting a clinical note from a completed encounter PDF.

The page is served only on this computer. Encounter text is not sent anywhere
except the local engine that engine.py starts.

Run: python gui.py
"""

from __future__ import annotations

import json
import sys
import threading
import webbrowser
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from pypdf.errors import PyPdfError

import engine
from main import generate_note_from_pdf, local_model_status
from note_templates import DEFAULT_TEMPLATE, TEMPLATES


DEFAULT_PORT = 8765
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# Template ids are short words. A longer value is rejected before it is decoded.
MAX_TEMPLATE_BYTES = 64
_PAGE_PATH = Path(__file__).resolve().parent / "web" / "index.html"
_generate_lock = threading.Lock()
# The page may only talk to this server and may not load anything from the web.
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


@dataclass(frozen=True)
class UploadPart:
    """One field from a multipart upload."""

    filename: str
    data: bytes


def parse_multipart(content_type: str, body: bytes) -> dict[str, UploadPart]:
    """Return every named field in a multipart body. A repeated field name is rejected."""
    if content_type.split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise ValueError("Expected a PDF upload.")
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body
    )
    if not message.is_multipart():
        raise ValueError("Expected a PDF upload.")
    parts: dict[str, UploadPart] = {}
    for part in message.iter_parts():
        disposition = part["Content-Disposition"]
        params = disposition.params if disposition is not None else {}
        field = params.get("name", "")
        filename = params.get("filename", "")
        if not field and not filename:
            continue
        if field in parts:
            raise ValueError("The upload could not be read.")
        parts[field] = UploadPart(filename, part.get_payload(decode=True) or b"")
    return parts


def read_upload(content_type: str, body: bytes) -> tuple[str, bytes, str]:
    """Return the PDF's name, its bytes, and the note template id from an upload.

    The name is only shown in error messages. The PDF is never written to disk.

    The PDF is the "pdf" field, or else the first field with a filename. A
    missing "template" field means the default template.
    """
    parts = parse_multipart(content_type, body)
    pdf = parts.get("pdf") or next((part for part in parts.values() if part.filename), None)
    if pdf is None:
        raise ValueError("Choose a completed PDF first.")
    if not pdf.data.lstrip().startswith(b"%PDF"):
        raise ValueError("That file does not look like a PDF.")
    filename = Path(pdf.filename).name.strip()[:120] or "encounter.pdf"

    template_part = parts.get("template")
    if template_part is None:
        return filename, pdf.data, DEFAULT_TEMPLATE
    template_id = ""
    if len(template_part.data) <= MAX_TEMPLATE_BYTES:
        template_id = template_part.data.decode("utf-8", "replace").strip()
    if template_id not in TEMPLATES:
        raise ValueError("Unknown note template. Choose one of: %s." % ", ".join(TEMPLATES))
    return filename, pdf.data, template_id


class NoteRequestHandler(BaseHTTPRequestHandler):
    """Serve the page and turn one uploaded PDF into a draft note."""

    server_version = "NoteGenerator/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        """Log the request line only. The PDF and the note are not written here."""
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden.\n")
            return
        path = urlparse(self.path).path
        if path == "/favicon.ico":
            self._send_bytes(204, "text/plain", b"")
            return
        if path == "/status":
            self._send_json(200, local_model_status())
            return
        if path in ("/", "/index.html"):
            try:
                page = _PAGE_PATH.read_bytes()
            except OSError:
                self._send_bytes(500, "text/plain; charset=utf-8", b"The page file is missing.\n")
                return
            self._send_bytes(200, "text/html; charset=utf-8", page)
            return
        self._send_bytes(404, "text/plain; charset=utf-8", b"Not found.\n")

    def do_POST(self) -> None:
        if not self._host_allowed() or not self._origin_allowed():
            self._send_json(403, {"error": "Forbidden."})
            return
        if urlparse(self.path).path != "/generate":
            self._send_json(404, {"error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "The upload could not be read."})
            return
        if length <= 0:
            self._send_json(400, {"error": "Choose a completed PDF first."})
            return
        if length > MAX_UPLOAD_BYTES:
            self._send_json(400, {"error": "That PDF is larger than 20 MB."})
            return
        body = self.rfile.read(length)
        try:
            filename, data, template_id = read_upload(self.headers.get("Content-Type", ""), body)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        if not _generate_lock.acquire(blocking=False):
            self._send_json(
                409,
                {"error": "A note is already being generated. Wait for it to finish."},
            )
            return
        try:
            draft = generate_note_from_pdf(data, name=filename, template=template_id)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except PyPdfError:
            self._send_json(
                400,
                {"error": "Could not read that PDF. Use a completed fillable encounter form."},
            )
            return
        except Exception as exc:
            print("Could not generate a note: %s" % exc, file=sys.stderr)
            self._send_json(
                500,
                {"error": "Could not generate a note from that PDF."},
            )
            return
        else:
            self._send_json(
                200,
                {
                    "note": draft.text,
                    "template": draft.template,
                    "note_title": TEMPLATES[draft.template].note_title,
                    "warning": draft.warning,
                },
            )
        finally:
            _generate_lock.release()

    def _local_origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {"127.0.0.1:%s" % port, "localhost:%s" % port}

    def _host_allowed(self) -> bool:
        """Reject DNS-rebinding requests whose Host is another site's name."""
        return (self.headers.get("Host") or "").lower() in self._local_origins()

    def _origin_allowed(self) -> bool:
        """Reject uploads posted from pages on other sites."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin.lower() in {"http://" + item for item in self._local_origins()}

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, status: int, payload: dict) -> None:
        self._send_bytes(
            status,
            "application/json; charset=utf-8",
            json.dumps(payload).encode("utf-8"),
        )


class NoteServer(ThreadingHTTPServer):
    """Serve the generator on loopback only."""

    daemon_threads = True
    allow_reuse_address = True


def _listen() -> NoteServer:
    last_error: OSError | None = None
    for port in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            return NoteServer(("127.0.0.1", port), NoteRequestHandler)
        except OSError as exc:
            last_error = exc
    raise SystemExit("Could not start the local page: %s" % last_error)


def serve(open_browser: bool = True) -> None:
    """Start the local page and keep it running until interrupted."""
    if not _PAGE_PATH.is_file():
        raise SystemExit("Missing the page file: %s" % _PAGE_PATH)
    server = _listen()
    # Load the model while the clinician picks a PDF. A failure shows in /status.
    try:
        engine.default_engine().start_in_background()
    except engine.EngineError:
        pass
    host, port = server.server_address[:2]
    url = "http://%s:%s/" % (host, port)
    print("Clinical note generator", flush=True)
    print(url, flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> None:
    """Open the local upload page. Pass --no-browser to skip opening a window."""
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ("-h", "--help") for arg in args):
        print("Usage: python gui.py [--no-browser]")
        return
    unknown = [arg for arg in args if arg != "--no-browser"]
    if unknown:
        print("Usage: python gui.py [--no-browser]", file=sys.stderr)
        raise SystemExit(2)
    serve(open_browser="--no-browser" not in args)


if __name__ == "__main__":
    main()
