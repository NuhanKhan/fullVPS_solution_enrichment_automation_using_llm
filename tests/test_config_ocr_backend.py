import os
import subprocess
import sys
import unittest
from pathlib import Path

from enrichment.config import OCR_BACKEND

REPO_ROOT = Path(__file__).resolve().parent.parent
READ_BACKEND = "import enrichment.config as c; print(c.OCR_BACKEND)"


def run_config(ocr_backend: str | None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("OCR_BACKEND", None)
    if ocr_backend is not None:
        env["OCR_BACKEND"] = ocr_backend
    return subprocess.run(
        [sys.executable, "-c", READ_BACKEND],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30, check=False,
    )


class TestOcrBackendFromTheEnvironment(unittest.TestCase):

    def test_backend_is_mistral_when_the_environment_does_not_set_it(self):
        result = run_config(None)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "mistral")

    def test_a_blank_backend_line_means_mistral(self):
        result = run_config("")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "mistral")

    def test_backend_is_local_when_the_environment_says_local(self):
        result = run_config("local")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "local")

    def test_an_unknown_backend_stops_at_startup_and_names_the_setting(self):
        result = run_config("gpu")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OCR_BACKEND", result.stderr)
        self.assertIn("gpu", result.stderr)



class TestTheSuiteIgnoresTheMachinesBackend(unittest.TestCase):

    def test_the_test_package_pins_the_backend_to_mistral(self):
        # A server with OCR_BACKEND=local in its .env must not change what the tests see.
        self.assertEqual(OCR_BACKEND, "mistral")

if __name__ == "__main__":
    unittest.main()
