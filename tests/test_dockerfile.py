import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"

ENTRY_POINTS = ("main.py", "db_tool.py", "cache_tool.py", "smartlead_tool.py")


class TestDockerfile(unittest.TestCase):

    def test_image_copies_every_entry_point(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        code_copies = "\n".join(
            line for line in text.splitlines()
            if line.startswith("COPY ") and "enrichment/" not in line
        )

        for entry_point in ENTRY_POINTS:
            with self.subTest(entry_point=entry_point):
                self.assertIn(entry_point, code_copies)


if __name__ == "__main__":
    unittest.main()
