import json
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import requests

from ocr_service.server import make_server


class FakeReader:
    """Stands in for the PaddleOCR worker pool."""

    def __init__(self, pages=None, read_error=None, ready=True, delay=0.0):
        self.pages = pages if pages is not None else []
        self.read_error = read_error
        self.is_ready = ready
        self.delay = delay
        self.calls = 0
        self.workers = 3
        self.error = "pipeline is starting"

    def ready(self):
        return self.is_ready

    def read(self, pdf_bytes):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.read_error:
            return (None, self.read_error)
        return (self.pages, None)


class ServerTestCase(unittest.TestCase):

    def start(self, reader, max_bytes=1024 * 1024, max_waiting=64):
        server = make_server("127.0.0.1", 0, reader, max_bytes=max_bytes,
                             max_waiting=max_waiting)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"


class TestHealth(ServerTestCase):

    def test_health_is_200_when_reader_is_ready_and_503_when_not(self):
        reader = FakeReader(ready=True)
        base = self.start(reader)

        response = requests.get(f"{base}/health", timeout=5)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "workers": 3})

        reader.is_ready = False
        response = requests.get(f"{base}/health", timeout=5)

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        self.assertIn("starting", response.json()["error"])


class TestOcrEndpoint(ServerTestCase):

    def test_post_pdf_returns_pages_from_the_reader_cleaned(self):
        reader = FakeReader(pages=["<div>plain</div>", "and the People " * 15])
        base = self.start(reader)

        response = requests.post(f"{base}/ocr", data=b"%PDF-1.7 body",
                                 headers={"Content-Type": "application/pdf"}, timeout=5)

        self.assertEqual(response.status_code, 200)
        reply = response.json()
        self.assertEqual(reply["page_count"], 2)
        self.assertEqual(reply["looped_pages"], 1)
        self.assertEqual(reply["pages"], ["plain", "and the People "])
        self.assertGreaterEqual(reply["seconds"], 0.0)
        self.assertEqual(reader.calls, 1)

    def test_post_non_pdf_is_400_and_reader_is_not_called(self):
        reader = FakeReader()
        base = self.start(reader)

        response = requests.post(f"{base}/ocr", data=b"hello", timeout=5)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "not a pdf")
        self.assertEqual(reader.calls, 0)

    def test_post_over_the_limit_is_413(self):
        reader = FakeReader()
        base = self.start(reader, max_bytes=50)

        response = requests.post(f"{base}/ocr", data=b"%PDF-" + b"x" * 100, timeout=5)

        self.assertEqual(response.status_code, 413)
        self.assertTrue(response.json()["error"].startswith("too large: "))
        self.assertEqual(reader.calls, 0)

    def test_requests_over_max_waiting_get_503_busy(self):
        reader = FakeReader(pages=["a page"], delay=0.5)
        base = self.start(reader, max_waiting=1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(
                lambda _: requests.post(f"{base}/ocr", data=b"%PDF-1.7 body", timeout=5),
                range(3),
            ))

        statuses = [response.status_code for response in responses]
        self.assertIn(200, statuses)
        busy = [response for response in responses if response.status_code == 503]
        self.assertEqual(len(busy), 2)
        self.assertEqual(busy[0].json()["error"], "busy")
        self.assertEqual(reader.calls, 1)

    def test_reader_error_is_500_with_the_error_text(self):
        reader = FakeReader(read_error="worker 1: read failed: boom")
        base = self.start(reader)

        response = requests.post(f"{base}/ocr", data=b"%PDF-1.7 body", timeout=5)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["error"], "worker 1: read failed: boom")

    def test_a_finished_request_gives_its_waiting_slot_back(self):
        reader = FakeReader(pages=["a page"])
        base = self.start(reader, max_waiting=1)

        for attempt in range(3):
            with self.subTest(attempt=attempt):
                response = requests.post(f"{base}/ocr", data=b"%PDF-1.7 body", timeout=5)
                self.assertEqual(response.status_code, 200)

        self.assertEqual(reader.calls, 3)


class TestContentLength(ServerTestCase):
    """The size is refused from the header, before the body is read into memory."""

    def raw_post(self, base: str, content_length: str | None, body: bytes):
        host, port = base.replace("http://", "").split(":")
        lines = [
            "POST /ocr HTTP/1.1",
            f"Host: {host}:{port}",
            "Content-Type: application/pdf",
            "Connection: close",
        ]
        if content_length is not None:
            lines.append(f"Content-Length: {content_length}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            sock.sendall(raw)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        response = b"".join(chunks)
        status = int(response.split(b" ", 2)[1])
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        return status, payload

    def test_missing_content_length_is_400_and_the_reader_is_not_called(self):
        reader = FakeReader()
        base = self.start(reader)

        status, payload = self.raw_post(base, None, b"%PDF-1.7 body")

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "bad content length")
        self.assertEqual(reader.calls, 0)

    def test_non_numeric_content_length_is_400_and_the_reader_is_not_called(self):
        reader = FakeReader()
        base = self.start(reader)

        status, payload = self.raw_post(base, "abc", b"%PDF-1.7 body")

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "bad content length")
        self.assertEqual(reader.calls, 0)

    def test_negative_content_length_is_400_and_the_reader_is_not_called(self):
        reader = FakeReader()
        base = self.start(reader)

        status, payload = self.raw_post(base, "-1", b"%PDF-1.7 body")

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "bad content length")
        self.assertEqual(reader.calls, 0)

    def test_content_length_over_the_limit_is_413_without_the_reader_being_called(self):
        reader = FakeReader()
        base = self.start(reader, max_bytes=50)

        status, payload = self.raw_post(base, "100", b"%PDF-" + b"x" * 95)

        self.assertEqual(status, 413)
        self.assertTrue(payload["error"].startswith("too large: "), payload)
        self.assertEqual(reader.calls, 0)



class TestSizeIsCheckedBeforeTheBody(ServerTestCase):

    def test_a_declared_size_over_the_limit_is_refused_without_waiting_for_the_body(self):
        reader = FakeReader(pages=["page"])
        base = self.start(reader, max_bytes=100)
        port = int(base.rsplit(":", 1)[1])

        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(b"POST /ocr HTTP/1.1\r\nHost: x\r\nContent-Length: 101\r\n\r\n")
            reply = conn.recv(4096).decode("latin-1")

        self.assertTrue(reply.startswith(("HTTP/1.0 413", "HTTP/1.1 413")), reply)
        self.assertEqual(reader.calls, 0)

if __name__ == "__main__":
    unittest.main()
