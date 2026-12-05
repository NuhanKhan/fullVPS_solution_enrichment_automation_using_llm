"""HTTP front of the local PaddleOCR-VL reader. Standard library only.

The reading itself lives in reader.py, because only that file may import Paddle. The server takes
any object with `ready()` and `read(pdf_bytes) -> (page_texts, error)`, so tests use a fake reader.
"""

import argparse
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ocr_service.pages import build_reply, check_request

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8200
DEFAULT_WORKERS = 3
DEFAULT_VLM_URLS = "http://127.0.0.1:8118/v1,http://127.0.0.1:8119/v1"
DEFAULT_MAX_MB = 100
DEFAULT_MAX_WAITING = 64


class Waiting:
    """How many OCR requests are being served, with the limit that refuses the rest."""

    def __init__(self, limit: int):
        self.limit = limit
        self.count = 0
        self.lock = threading.Lock()

    def enter(self) -> bool:
        with self.lock:
            if self.count >= self.limit:
                return False
            self.count += 1
            return True

    def leave(self) -> None:
        with self.lock:
            self.count -= 1


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    reader = None
    max_bytes = DEFAULT_MAX_MB * 1024 * 1024
    waiting = None

    def log_message(self, *args) -> None:
        return None

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_json(404, {"error": "not found"})
            return
        if not self.reader.ready():
            error = getattr(self.reader, "error", "") or "not ready"
            self.send_json(503, {"ok": False, "error": error})
            return
        self.send_json(200, {"ok": True, "workers": getattr(self.reader, "workers", 0)})

    def do_POST(self) -> None:
        if self.path != "/ocr":
            self.send_json(404, {"error": "not found"})
            return
        # The declared size is checked before the body is read, so a huge upload never sits in memory.
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self.send_json(400, {"error": "bad content length"})
            return
        try:
            length = int(length_header)
        except ValueError:
            self.send_json(400, {"error": "bad content length"})
            return
        if length < 0:
            self.send_json(400, {"error": "bad content length"})
            return
        if length > self.max_bytes:
            self.send_json(
                413, {"error": f"too large: {length} bytes, limit {self.max_bytes}"}
            )
            return
        body = self.rfile.read(length)
        reason = check_request(body, self.max_bytes)
        if reason:
            status = 413 if reason.startswith("too large") else 400
            self.send_json(status, {"error": reason})
            return
        if not self.waiting.enter():
            self.send_json(503, {"error": "busy"})
            return
        started = time.monotonic()
        try:
            page_texts, error = self.reader.read(body)
        except Exception as exc:
            page_texts, error = None, f"reader failed: {exc}"
        finally:
            self.waiting.leave()
        if error:
            self.send_json(500, {"error": error})
            return
        self.send_json(200, build_reply(page_texts, time.monotonic() - started))


def make_server(host: str, port: int, reader, max_bytes: int = DEFAULT_MAX_MB * 1024 * 1024,
                max_waiting: int = DEFAULT_MAX_WAITING) -> ThreadingHTTPServer:
    """A ready to serve server around one reader, on any free port when port is 0."""

    handler = type("BoundHandler", (_Handler,), {
        "reader": reader,
        "max_bytes": max_bytes,
        "waiting": Waiting(max_waiting),
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Serve PaddleOCR-VL reading over HTTP.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--vlm-urls", default=DEFAULT_VLM_URLS,
                        help="comma separated vLLM recognition servers")
    parser.add_argument("--max-mb", type=int, default=DEFAULT_MAX_MB)
    parser.add_argument("--max-waiting", type=int, default=DEFAULT_MAX_WAITING)
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()
    vlm_urls = [url.strip() for url in args.vlm_urls.split(",") if url.strip()]
    # reader.py is the only file that imports Paddle, and Paddle is not in this environment, so it
    # is imported only when the service really starts.
    from ocr_service.reader import build_reader

    reader = build_reader(vlm_urls, args.workers)
    server = make_server(args.host, args.port, reader, args.max_mb * 1024 * 1024, args.max_waiting)
    logging.info(f"local OCR service on {args.host}:{args.port}, {args.workers} workers, "
                 f"reading from {', '.join(vlm_urls)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("local OCR service stopped")
    finally:
        server.server_close()
        reader.close()


if __name__ == "__main__":
    main()
