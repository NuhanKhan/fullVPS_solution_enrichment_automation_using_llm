import io
import json
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from enrichment.native_text import extract_native_text
from enrichment.native_text_runner import child_env
from enrichment.native_text_worker import main as worker_main
from tests.pdf_fixtures import break_xref, make_cyrillic_pdf, make_pdf

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_COMMAND = [sys.executable, "-m", "enrichment.native_text_worker"]
CHILD_TIMEOUT = 60
NICE_INCREMENT = 10
FAKE_SECRET = "fake-secret-for-this-test"


def run_child(pdf_bytes: bytes, env: dict | None = None) -> subprocess.CompletedProcess:
    if env is None:
        env = os.environ.copy()
    return subprocess.run(
        WORKER_COMMAND, input=pdf_bytes, capture_output=True, cwd=REPO_ROOT, env=env, timeout=CHILD_TIMEOUT,
        check=False,
    )


class TestNativeTextWorkerChild(unittest.TestCase):

    def test_child_returns_the_same_text_and_pages_as_the_function(self):
        cases = {
            "one page": make_pdf([["first page line", "second line"]]),
            "several pages": make_pdf([["page one"], ["page two"], ["page three"]]),
            "empty page": make_pdf([None]),
            "non latin characters": make_cyrillic_pdf(),
        }

        for name, pdf_bytes in cases.items():
            with self.subTest(name):
                expected_text, expected_pages, expected_error = extract_native_text(pdf_bytes)
                done = run_child(pdf_bytes)

                self.assertEqual(done.returncode, 0, done.stderr)
                reply = json.loads(done.stdout)
                self.assertEqual(reply["text"], expected_text)
                self.assertEqual(reply["pages"], expected_pages)
                self.assertEqual(reply["error"], expected_error)

        cyrillic = json.loads(run_child(make_cyrillic_pdf()).stdout)
        self.assertEqual(cyrillic["text"].strip(), "АБВГД")

    def test_broken_pdf_gives_the_same_error_as_the_function(self):
        pdf_bytes = b"%PDF-1.7\nthis is not a real pdf"
        expected_text, expected_pages, expected_error = extract_native_text(pdf_bytes)
        self.assertIsNone(expected_text)
        self.assertTrue(expected_error)

        reply = json.loads(run_child(pdf_bytes).stdout)

        self.assertIsNone(reply["text"])
        self.assertEqual(reply["pages"], expected_pages)
        self.assertEqual(reply["error"], expected_error)

    def test_warnings_do_not_reach_stdout(self):
        pdf_bytes = break_xref(make_pdf())

        done = run_child(pdf_bytes)

        self.assertEqual(done.returncode, 0, done.stderr)
        reply = json.loads(done.stdout)
        self.assertEqual(reply["text"].strip(), "hello world")
        self.assertIsNone(reply["error"])
        self.assertIn(b"incorrect startxref pointer", done.stderr)

    def test_child_does_not_import_config_or_see_secrets(self):
        probe = (
            "import os, sys\n"
            "import enrichment.native_text_worker\n"
            "print(os.environ.get('MISTRAL_API_KEY', 'absent'))\n"
            "print('enrichment.config' in sys.modules)\n"
        )
        with patch.dict(os.environ, {"MISTRAL_API_KEY": FAKE_SECRET}):
            env = child_env()

        done = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, cwd=REPO_ROOT, env=env,
            timeout=CHILD_TIMEOUT, check=False,
        )

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), ["absent", "False"])

    def test_child_has_lower_priority(self):
        output = io.StringIO()
        stdin = SimpleNamespace(buffer=io.BytesIO(make_pdf()))
        with patch("enrichment.native_text_worker.os.nice") as nice, \
                patch("enrichment.native_text_worker.set_memory_limit") as memory_limit, \
                patch("sys.stdin", stdin), patch("sys.stdout", output):
            worker_main()

        nice.assert_called_once_with(NICE_INCREMENT)
        memory_limit.assert_called_once()
        reply = json.loads(output.getvalue())
        self.assertEqual(reply["text"], extract_native_text(make_pdf())[0])


if __name__ == "__main__":
    unittest.main()
