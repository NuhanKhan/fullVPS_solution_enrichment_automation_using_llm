import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"
COMPOSE = REPO_ROOT / "docker-compose.yml"

ENTRY_POINTS = sorted(path.name for path in REPO_ROOT.glob("*.py"))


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

    def test_image_copies_the_prompt_data_files(self):
        text = DOCKERFILE.read_text(encoding="utf-8")

        self.assertIn("COPY prompts/ ./prompts/", text)
        for data_file in ("claims_filters.json", "oneliner_fallbacks.json",
                          "email_lookup_rules.json", "campaign_experts.json"):
            with self.subTest(data_file=data_file):
                self.assertTrue((REPO_ROOT / "prompts" / data_file).is_file())

    def test_image_copies_the_retention_module_the_purge_command_needs(self):
        text = DOCKERFILE.read_text(encoding="utf-8")

        self.assertIn("COPY enrichment/ ./enrichment/", text)
        self.assertIn("db_tool.py", text)
        self.assertTrue((REPO_ROOT / "enrichment" / "retention.py").is_file())


class TestCompose(unittest.TestCase):

    def test_compose_app_can_reach_the_host(self):
        text = COMPOSE.read_text(encoding="utf-8")

        self.assertIn("extra_hosts:", text)
        self.assertIn('"host.docker.internal:host-gateway"', text)


if __name__ == "__main__":
    unittest.main()
