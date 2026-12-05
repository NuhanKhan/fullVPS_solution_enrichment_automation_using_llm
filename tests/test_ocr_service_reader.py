import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ocr_service.reader import WorkerPool

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKER_ENV = "OCR_READER_TEST_MARKER"
VLM_URLS = ["http://127.0.0.1:8118/v1"]


def serve(tasks, results, ready, pages):
    ready.set()
    while True:
        task = tasks.get()
        if task is None:
            return
        results.put((list(pages), None))


def fake_ready_worker(index, vlm_urls, tasks, results, ready):
    serve(tasks, results, ready, ["fake page"])


def fake_exits_once_then_ready_worker(index, vlm_urls, tasks, results, ready):
    """One worker exits on its first start, every later start serves pages."""

    marker = os.environ[MARKER_ENV]
    try:
        handle = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        serve(tasks, results, ready, ["fake page"])
        return
    os.close(handle)


def fake_dies_on_first_read_worker(index, vlm_urls, tasks, results, ready):
    """The first request kills the worker; the restarted one answers fixed pages."""

    marker = os.environ[MARKER_ENV]
    if os.path.exists(marker):
        serve(tasks, results, ready, ["second page"])
        return
    Path(marker).write_text("started", encoding="utf-8")
    ready.set()
    tasks.get()
    return


def fake_never_ready_worker(index, vlm_urls, tasks, results, ready):
    """Stands for a pipeline that never finishes building and never reads its queue."""

    time.sleep(3600)


def wait_until(predicate, timeout=15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class ReaderTestCase(unittest.TestCase):

    def marker(self) -> str:
        directory = tempfile.mkdtemp(prefix="ocr-reader-test-")
        marker = os.path.join(directory, "marker")
        self.addCleanup(lambda: Path(directory).rmdir())
        self.addCleanup(lambda: Path(marker).unlink(missing_ok=True))
        return marker

    def pool(self, workers: int, target) -> WorkerPool:
        pool = WorkerPool(VLM_URLS, workers, target=target)
        self.addCleanup(pool.close)
        return pool


class TestWatcher(ReaderTestCase):

    def test_a_worker_that_exits_while_idle_is_started_again_by_the_watcher_and_ready_becomes_true(self):
        marker = self.marker()
        with patch.dict(os.environ, {MARKER_ENV: marker}), \
                patch("ocr_service.reader.WATCH_SECONDS", 0.1):
            pool = self.pool(2, fake_exits_once_then_ready_worker)
            self.assertTrue(wait_until(pool.ready), pool.error)

        self.assertTrue(pool.ready())
        self.assertEqual(len(pool._processes), 2)


class TestReadAfterRestart(ReaderTestCase):

    def test_a_request_that_lands_on_a_dead_worker_is_served_after_the_restart(self):
        pool = self.pool(1, fake_ready_worker)
        self.assertTrue(wait_until(pool.ready), pool.error)
        process = pool._processes[0]
        process.kill()
        process.join(timeout=5)
        self.assertFalse(process.is_alive())

        pages, error = pool.read(b"%PDF-1.7 body")

        self.assertIsNone(error)
        self.assertEqual(pages, ["fake page"])

    def test_a_worker_that_dies_while_reading_fails_that_request_and_the_next_is_served(self):
        marker = self.marker()
        with patch.dict(os.environ, {MARKER_ENV: marker}), \
                patch("ocr_service.reader.ALIVE_CHECK_SECONDS", 0.1):
            pool = self.pool(1, fake_dies_on_first_read_worker)
            self.assertTrue(wait_until(pool.ready), pool.error)

            started = time.monotonic()
            pages, error = pool.read(b"%PDF-1.7 body")
            elapsed = time.monotonic() - started

            self.assertIsNone(pages)
            self.assertIn("died", error)
            self.assertLess(elapsed, 5.0)

            pages, next_error = pool.read(b"%PDF-1.7 body")
            self.assertIsNone(next_error)
            self.assertEqual(pages, ["second page"])


class TestClose(ReaderTestCase):

    def test_close_stops_every_process(self):
        pool = WorkerPool(VLM_URLS, 2, target=fake_ready_worker)
        self.assertTrue(wait_until(pool.ready), pool.error)
        processes = list(pool._processes.values())

        pool.close()

        for process in processes:
            process.join(timeout=5)
            self.assertFalse(process.is_alive())


class TestReadyAndRecovery(ReaderTestCase):

    def test_ready_is_false_while_a_worker_is_dead(self):
        with patch("ocr_service.reader.WATCH_SECONDS", 3600):
            pool = self.pool(1, fake_ready_worker)
            self.assertTrue(wait_until(pool.ready), pool.error)
            process = pool._processes[0]
            process.kill()
            process.join(timeout=5)

            self.assertFalse(pool.ready())
            self.assertIn("worker 0", pool.error)

    def test_a_worker_that_died_mid_read_is_ready_again_without_another_request(self):
        marker = self.marker()
        with patch.dict(os.environ, {MARKER_ENV: marker}), \
                patch("ocr_service.reader.ALIVE_CHECK_SECONDS", 0.1), \
                patch("ocr_service.reader.WATCH_SECONDS", 3600):
            pool = self.pool(1, fake_dies_on_first_read_worker)
            self.assertTrue(wait_until(pool.ready), pool.error)

            pages, error = pool.read(b"%PDF-1.7 body")

            self.assertIsNone(pages)
            self.assertIn("died", error)
            self.assertTrue(wait_until(pool.ready), pool.error)


class TestCloseStopsEverything(ReaderTestCase):

    def test_close_stops_the_watcher_so_no_worker_is_started_again(self):
        with patch("ocr_service.reader.WATCH_SECONDS", 0.1):
            pool = WorkerPool(VLM_URLS, 1, target=fake_ready_worker)
            self.assertTrue(wait_until(pool.ready), pool.error)
            first = pool._processes[0]

            pool.close()
            pool._watcher.join(timeout=2)

            self.assertFalse(pool._watcher.is_alive())
            time.sleep(0.5)
            self.assertIs(pool._processes[0], first)

    def test_close_ends_a_worker_that_never_finished_starting(self):
        pool = WorkerPool(VLM_URLS, 1, target=fake_never_ready_worker)
        process = pool._processes[0]

        started = time.monotonic()
        pool.close()

        process.join(timeout=5)
        self.assertFalse(process.is_alive())
        self.assertLess(time.monotonic() - started, 15.0)


class TestPaddleIsNotImportedAtLoad(unittest.TestCase):

    def test_importing_the_reader_does_not_import_paddleocr(self):
        code = "import sys; import ocr_service.reader; print('paddleocr' in sys.modules)"
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=30, check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
