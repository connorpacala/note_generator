"""A stand-in for llama-server, used by test_engine.py. It loads no model.

It accepts llama-server's flags and serves the endpoints engine.py uses.
Its behavior is set with STUB_* environment variables:

- STUB_RECORD: a file to write the command line, environment names and requests to
- STUB_EXIT: print this to stderr and exit before serving
- STUB_FINISH: the finish_reason to return (default "stop")
- STUB_ERROR: return HTTP 500 with this message from /v1/chat/completions
- STUB_LOAD_SECONDS: answer /health with 503 for this long, like a loading model
- STUB_CRASH: print this to stderr and exit when /v1/chat/completions is called
"""

from __future__ import annotations

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


def _arg(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1]


def _record(kind: str, value: object) -> None:
    path = os.environ.get("STUB_RECORD")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({kind: value}) + "\n")


def main() -> None:
    _record("argv", sys.argv[1:])
    _record("env", sorted(os.environ))
    if os.environ.get("STUB_EXIT"):
        sys.stderr.write(os.environ["STUB_EXIT"] + "\n")
        sys.exit(1)
    with open(_arg("--api-key-file"), encoding="utf-8") as stream:
        key = next(line.strip() for line in stream if line.strip() and not line.startswith("#"))

    loaded_at = time.monotonic() + float(os.environ.get("STUB_LOAD_SECONDS", "0"))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health" and time.monotonic() < loaded_at:
                self._send(503, {"error": {"message": "Loading model"}})
            elif self.path == "/health":
                self._send(200, {"status": "ok"})
            else:
                self._send(404, {"error": {"message": "not found"}})

        def do_POST(self):
            if self.headers.get("Authorization") != f"Bearer {key}":
                self._send(401, {"error": {"message": "Invalid API Key"}})
                return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            _record(self.path, payload)
            if self.path == "/apply-template":
                text = "".join(f"<{m['role']}>{m['content']}" for m in payload["messages"])
                self._send(200, {"prompt": text})
            elif self.path == "/tokenize":
                # Four characters per token, like English text.
                self._send(200, {"tokens": list(range(len(payload["content"]) // 4))})
            elif self.path == "/v1/chat/completions":
                if os.environ.get("STUB_CRASH"):
                    sys.stderr.write(os.environ["STUB_CRASH"] + "\n")
                    sys.stderr.flush()
                    os._exit(1)
                if os.environ.get("STUB_ERROR"):
                    self._send(500, {"error": {"message": os.environ["STUB_ERROR"]}})
                    return
                finish = os.environ.get("STUB_FINISH", "stop")
                self._send(
                    200,
                    {"choices": [{"finish_reason": finish, "message": {"content": " draft note "}}]},
                )
            else:
                self._send(404, {"error": {"message": "not found"}})

    HTTPServer((_arg("--host"), int(_arg("--port"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
