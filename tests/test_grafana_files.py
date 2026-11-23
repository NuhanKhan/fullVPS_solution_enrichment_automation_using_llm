import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema

REPO_ROOT = Path(__file__).resolve().parent.parent
GRAFANA_DIR = REPO_ROOT / "grafana"
DASHBOARDS_DIR = GRAFANA_DIR / "dashboards"
DATASOURCE_FILE = GRAFANA_DIR / "provisioning" / "datasources" / "postgres.yml"
ENTRYPOINT_FILE = GRAFANA_DIR / "entrypoint.sh"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
ENV_EXAMPLE_FILE = REPO_ROOT / ".env.example"

DASHBOARD_FILES = {"now.json", "run.json", "complaint.json", "trends.json"}

PROVISIONED_UID = "enrichment"

VIEWS = {"v_runs", "v_jobs", "v_steps"}

PINNED_IMAGE = "grafana/grafana:13.2.6"

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS job_steps, jobs, runs, ocr_texts, extracts CASCADE"

PASSWORD_LINE = re.compile(r"(?i)\bpassword\s*:\s*(\S.*)$")

URL_WITH_PASSWORD = re.compile(r"postgres(?:ql)?://[^/\s]+:[^@\s]+@")


def load_dashboards() -> dict[str, dict]:
    dashboards = {}
    for path in sorted(DASHBOARDS_DIR.glob("*.json")):
        dashboards[path.name] = json.loads(path.read_text(encoding="utf-8"))
    return dashboards


def iter_panels(panel_list: list[dict]):
    for panel in panel_list:
        yield panel
        yield from iter_panels(panel.get("panels", []))


def all_panels(dashboard: dict) -> list[dict]:
    return list(iter_panels(dashboard.get("panels", [])))


def all_queries(dashboard: dict) -> list[str]:
    """Every SQL string in the dashboard: panel targets and template variable queries."""

    queries = []
    for panel in all_panels(dashboard):
        for target in panel.get("targets", []):
            if target.get("rawSql"):
                queries.append(target["rawSql"])
    for variable in dashboard.get("templating", {}).get("list", []):
        if variable.get("type") != "query":
            continue
        query = variable.get("query")
        if isinstance(query, dict):
            query = query.get("query")
        if isinstance(query, str) and query.strip():
            queries.append(query)
    return queries


def service_block(compose_text: str, service: str) -> str:
    """The text of one service in docker-compose.yml, without a YAML parser."""

    lines = compose_text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line == f"  {service}:":
            start = index
            break
    if start is None:
        return ""

    block = []
    for line in lines[start + 1:]:
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        if re.match(r"^  [A-Za-z_][\w-]*:$", line):
            break
        block.append(line)
    return "\n".join(block)


def substituted_sql(query: str) -> str:
    """A dashboard query with Grafana macros and variables replaced by sample values."""

    sql = re.sub(r"\$__timeFilter\(([^()]*)\)", r"(\1 >= now() - interval '1 day')", query)
    sql = sql.replace("$__timeFrom()", "now() - interval '1 day'")
    sql = sql.replace("$__timeTo()", "now()")
    sql = re.sub(r"\$\{\w+:sqlstring\}", "'sample'", sql)
    sql = re.sub(r"\$\{\w+\}", "0", sql)
    sql = re.sub(r"\$\w+", "0", sql)
    return sql


class TestDashboardJson(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dashboards = load_dashboards()

    def test_the_four_planned_dashboards_exist(self):
        self.assertEqual(set(self.dashboards), DASHBOARD_FILES)

    def test_every_dashboard_is_valid_json_with_a_uid_and_title(self):
        for name, dashboard in self.dashboards.items():
            self.assertTrue(dashboard.get("uid"), f"{name} has no uid")
            self.assertTrue(dashboard.get("title"), f"{name} has no title")
            self.assertTrue(all_panels(dashboard), f"{name} has no panels")

    def test_every_panel_uses_the_provisioned_data_source(self):
        datasource_text = DATASOURCE_FILE.read_text(encoding="utf-8")
        uid_match = re.search(r"^\s*uid:\s*(\S+)\s*$", datasource_text, re.MULTILINE)
        self.assertIsNotNone(uid_match, "the datasource has no uid")
        self.assertEqual(uid_match.group(1), PROVISIONED_UID)

        for name, dashboard in self.dashboards.items():
            for panel in all_panels(dashboard):
                datasource = panel.get("datasource")
                self.assertIsInstance(datasource, dict, f"{name}: panel {panel.get('title')!r} has no datasource")
                self.assertEqual(datasource.get("uid"), PROVISIONED_UID)
                self.assertEqual(datasource.get("type"), "postgres")
                for target in panel.get("targets", []):
                    target_source = target.get("datasource")
                    self.assertIsInstance(target_source, dict, f"{name}: target has no datasource")
                    self.assertEqual(target_source.get("uid"), PROVISIONED_UID)
            for variable in dashboard.get("templating", {}).get("list", []):
                if variable.get("type") != "query":
                    continue
                variable_source = variable.get("datasource")
                self.assertIsInstance(variable_source, dict, f"{name}: variable has no datasource")
                self.assertEqual(variable_source.get("uid"), PROVISIONED_UID)

    def test_every_query_reads_only_the_views(self):
        for name, dashboard in self.dashboards.items():
            queries = all_queries(dashboard)
            self.assertTrue(queries, f"{name} has no queries")
            for query in queries:
                identifiers = re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", query, re.IGNORECASE)
                self.assertTrue(identifiers, f"{name}: no FROM in {query!r}")
                for identifier in identifiers:
                    self.assertIn(identifier, VIEWS, f"{name}: query reads {identifier}")


class TestDashboardQueries(unittest.TestCase):

    @unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
    def test_every_query_runs_on_the_test_database(self):
        pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        pool.open()
        pool.wait()
        self.addCleanup(pool.close)
        with pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

        dashboards = load_dashboards()
        with pool.connection() as conn:
            for name, dashboard in dashboards.items():
                for query in all_queries(dashboard):
                    sql = substituted_sql(query)
                    try:
                        conn.execute(sql).fetchall()
                    except psycopg.Error as exc:
                        self.fail(f"{name}: {exc}\nSQL: {sql}")


class TestCompose(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
        cls.grafana = service_block(cls.compose_text, "grafana")

    def test_compose_has_a_grafana_service_behind_a_profile(self):
        self.assertTrue(self.grafana, "docker-compose.yml has no grafana service")
        self.assertIn("profiles:", self.grafana)
        self.assertIn('"grafana"', self.grafana)

    def test_compose_publishes_grafana_on_localhost_only(self):
        ports = [line.strip() for line in self.grafana.splitlines() if ":3000:3000" in line]

        self.assertEqual(ports, ['- "127.0.0.1:3000:3000"'])

    def test_image_version_is_pinned(self):
        self.assertIn(f"image: {PINNED_IMAGE}", self.grafana)
        self.assertNotIn("latest", self.grafana)

    def test_compose_mounts_the_provisioning_and_dashboards_read_only(self):
        self.assertIn("./grafana/provisioning:/etc/grafana/provisioning:ro", self.grafana)
        self.assertIn("./grafana/dashboards:/var/lib/grafana/dashboards:ro", self.grafana)
        self.assertIn("./grafana/entrypoint.sh:/etc/grafana/entrypoint-check.sh:ro", self.grafana)
        self.assertIn('entrypoint: ["/bin/sh", "/etc/grafana/entrypoint-check.sh"]', self.grafana)
        self.assertIn("grafana_data", self.grafana)


class TestNoSecretsInFiles(unittest.TestCase):

    def files(self) -> list[Path]:
        files = [COMPOSE_FILE]
        if GRAFANA_DIR.exists():
            for path in GRAFANA_DIR.rglob("*"):
                if path.is_file():
                    files.append(path)
        return files

    def test_no_secret_is_written_in_the_files(self):
        for path in self.files():
            text = path.read_text(encoding="utf-8")
            for match in URL_WITH_PASSWORD.finditer(text):
                self.assertIn("$", match.group(0),
                              f"{path} holds a database URL with a literal password")
            for line in text.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                match = PASSWORD_LINE.search(line)
                if match is None:
                    continue
                value = match.group(1).strip()
                self.assertTrue(value.startswith("$"), f"{path} holds a literal password: {line.strip()}")

    def test_the_env_example_lists_the_two_grafana_keys_empty(self):
        text = ENV_EXAMPLE_FILE.read_text(encoding="utf-8")

        self.assertIn("GRAFANA_DB_PASSWORD=\n", text)
        self.assertIn("GRAFANA_ADMIN_PASSWORD=\n", text)


class TestGrafanaEntrypoint(unittest.TestCase):

    def run_entrypoint(self, environment: dict) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        env.update(environment)
        return subprocess.run(
            ["sh", str(ENTRYPOINT_FILE)], capture_output=True, text=True, env=env, check=False)

    def test_grafana_refuses_to_start_without_passwords(self):
        missing = self.run_entrypoint({})
        empty = self.run_entrypoint({"GRAFANA_ADMIN_PASSWORD": "", "GRAFANA_DB_PASSWORD": ""})
        no_database_password = self.run_entrypoint({"GRAFANA_ADMIN_PASSWORD": "an-admin-password"})

        for result in (missing, empty):
            self.assertEqual(result.returncode, 1)
            self.assertIn("GRAFANA_ADMIN_PASSWORD", result.stderr)
        self.assertEqual(no_database_password.returncode, 1)
        self.assertIn("GRAFANA_DB_PASSWORD", no_database_password.stderr)


class TestComposeWarnings(unittest.TestCase):

    @unittest.skipUnless(shutil.which("docker"), "docker is not installed")
    def test_compose_config_has_no_warning_without_the_keys(self):
        env = {key: value for key, value in os.environ.items()
               if key not in ("GRAFANA_ADMIN_PASSWORD", "GRAFANA_DB_PASSWORD")}
        with tempfile.NamedTemporaryFile("w", suffix=".env") as env_file:
            env_file.write("POSTGRES_USER=user\nPOSTGRES_PASSWORD=password\nPOSTGRES_DB=database\n")
            env_file.flush()
            result = subprocess.run(
                ["docker", "compose", "--env-file", env_file.name, "--profile", "grafana", "config"],
                cwd=REPO_ROOT, capture_output=True, text=True, env=env, check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("not set", result.stderr.lower())
        self.assertNotIn("defaulting", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
