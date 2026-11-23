import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from enrichment.native_text import extract_native_text
from enrichment.native_text_runner import read_native_text
from tests.pdf_fixtures import make_pdf

WORKER_SETTING = "enrichment.native_text_runner.WORKER_MODULE"
SLOTS_SETTING = "enrichment.native_text_runner._SLOTS"
TIMEOUT_SETTING = "enrichment.native_text_runner.NATIVE_TEXT_TIMEOUT"
MEMORY_SETTING = "enrichment.native_text_runner.NATIVE_TEXT_MAX_MEMORY_MB"

SLEEPY_WORKER = "tests.native_text_sleepy_worker"
EXIT_WORKER = "tests.native_text_exit_worker"
GARBAGE_WORKER = "tests.native_text_garbage_worker"
EMPTY_WORKER = "tests.native_text_empty_worker"
MEMORY_WORKER = "tests.native_text_memory_worker"
OVERLAP_WORKER = "tests.native_text_overlap_worker"
ECHO_WORKER = "tests.native_text_echo_worker"

CHILD_TIMEOUT = 60
SHORT_TIMEOUT = 1
CHILD_EXIT_CODE = 7
TEST_MEMORY_MB = 1024
CONCURRENCY_LIMIT = 3
MANY_CALLS = 20

PIPELINE_TIMEOUT_ERROR = "timed out after 1 s"


class SlowSlots:
    """Stands in for the semaphore: acquiring it takes time, releasing it does nothing."""

    def __init__(self, wait_seconds: float):
        self.wait_seconds = wait_seconds

    def acquire(self) -> None:
        time.sleep(self.wait_seconds)

    def release(self) -> None:
        return None


def max_overlap(events: list[tuple[float, int]]) -> int:
    """The highest number of running children implied by start (+1) and end (-1) events."""

    running = 0
    highest = 0
    for _, delta in sorted(events, key=lambda event: (event[0], event[1])):
        running += delta
        highest = max(highest, running)
    return highest


def read_events(log_path: str) -> list[tuple[float, int]]:
    events = []
    with open(log_path, encoding="ascii") as log:
        for line in log:
            marker, timestamp = line.split()
            events.append((float(timestamp), 1 if marker == "S" else -1))
    return events


class TestNativeTextRunner(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)

    def path(self, name: str) -> str:
        return os.path.join(self.scratch.name, name)

    def test_timeout_kills_the_child_and_returns_an_error(self):
        pid_path = self.path("pid")

        with patch(WORKER_SETTING, SLEEPY_WORKER), patch(TIMEOUT_SETTING, SHORT_TIMEOUT):
            text, pages, error, _waited_ms, run_ms = read_native_text(pid_path.encode())

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertEqual(error, PIPELINE_TIMEOUT_ERROR)
        self.assertGreaterEqual(run_ms, SHORT_TIMEOUT * 1000 - 100)
        self.assertLess(run_ms, CHILD_TIMEOUT * 1000)

    def test_no_zombie_is_left(self):
        pid_path = self.path("pid")

        with patch(WORKER_SETTING, SLEEPY_WORKER), patch(TIMEOUT_SETTING, SHORT_TIMEOUT):
            _, _, error, _, _ = read_native_text(pid_path.encode())

        self.assertEqual(error, PIPELINE_TIMEOUT_ERROR)
        with open(pid_path, encoding="ascii") as pid_file:
            pid = pid_file.read().strip()
        self.assertFalse(os.path.exists(f"/proc/{pid}"), f"child {pid} is still there")

    def test_crashed_child_is_an_error_with_its_exit_code(self):
        with patch(WORKER_SETTING, EXIT_WORKER):
            text, pages, error, _waited_ms, _run_ms = read_native_text(b"ignored")

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertIsNotNone(error)
        self.assertIn(f"exited with code {CHILD_EXIT_CODE}", error)
        self.assertGreaterEqual(_run_ms, 0)

    def test_bad_output_is_an_error(self):
        with patch(WORKER_SETTING, GARBAGE_WORKER):
            text, pages, error, _waited_ms, _run_ms = read_native_text(b"ignored")

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertTrue(error.startswith("worker printed bad JSON"), error)

    def test_out_of_memory_child_is_an_error(self):
        with patch(WORKER_SETTING, MEMORY_WORKER), patch(MEMORY_SETTING, TEST_MEMORY_MB):
            text, pages, error, _waited_ms, _run_ms = read_native_text(b"ignored")

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertIsNotNone(error)
        self.assertIn("exited with code", error)

    def test_never_more_children_than_the_limit(self):
        log_path = self.path("overlap.log")
        slots = threading.BoundedSemaphore(CONCURRENCY_LIMIT)
        results = []

        with patch(WORKER_SETTING, OVERLAP_WORKER), patch(SLOTS_SETTING, slots):
            threads = []
            for _ in range(MANY_CALLS):
                thread = threading.Thread(target=lambda: results.append(read_native_text(log_path.encode())))
                threads.append(thread)
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=CHILD_TIMEOUT)

        self.assertEqual(len(results), MANY_CALLS)
        for text, pages, error, waited_ms, run_ms in results:
            self.assertEqual((text, pages, error), ("done", 1, None))
        events = read_events(log_path)
        self.assertEqual(len(events), MANY_CALLS * 2)
        self.assertLessEqual(max_overlap(events), CONCURRENCY_LIMIT)

    def test_slot_is_released_after_every_kind_of_failure(self):
        slots = threading.BoundedSemaphore(1)

        with patch(SLOTS_SETTING, slots):
            with patch(WORKER_SETTING, SLEEPY_WORKER), patch(TIMEOUT_SETTING, SHORT_TIMEOUT):
                read_native_text(self.path("pid").encode())
            self.assertEqual(slots._value, 1)

            with patch(WORKER_SETTING, EXIT_WORKER):
                read_native_text(b"ignored")
            self.assertEqual(slots._value, 1)

            with patch(WORKER_SETTING, GARBAGE_WORKER):
                read_native_text(b"ignored")
            self.assertEqual(slots._value, 1)

            with patch(WORKER_SETTING, EMPTY_WORKER):
                _, _, error, _, _ = read_native_text(b"ignored")
            self.assertEqual(slots._value, 1)
            self.assertEqual(error, "worker printed no text (exit code 0)")

    def test_waiting_time_is_reported_apart_from_run_time(self):
        slots = SlowSlots(SHORT_TIMEOUT)

        with patch(SLOTS_SETTING, slots), patch(WORKER_SETTING, ECHO_WORKER):
            text, pages, error, waited_ms, run_ms = read_native_text(b"ping")

        self.assertEqual((text, pages, error), ("ping", 1, None))
        self.assertGreaterEqual(waited_ms, SHORT_TIMEOUT * 1000 - 100)
        self.assertGreater(run_ms, 0)
        self.assertLess(run_ms, waited_ms)

    def test_large_pdf_does_not_deadlock(self):
        payload = b"x" * 1_500_000

        with patch(WORKER_SETTING, ECHO_WORKER):
            text, pages, error, _waited_ms, _run_ms = read_native_text(payload)

        self.assertEqual(error, None)
        self.assertEqual(pages, 1)
        self.assertEqual(len(text), len(payload))

    def test_works_from_another_working_directory(self):
        old_directory = os.getcwd()
        os.chdir(self.scratch.name)
        self.addCleanup(os.chdir, old_directory)

        pdf_bytes = make_pdf([["from another directory"]])
        expected_text, expected_pages, expected_error = extract_native_text(pdf_bytes)

        text, pages, error, _waited_ms, _run_ms = read_native_text(pdf_bytes)

        self.assertEqual((text, pages, error), (expected_text, expected_pages, expected_error))
        self.assertEqual(text.strip(), "from another directory")


if __name__ == "__main__":
    unittest.main()
