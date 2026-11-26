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
from enrichment.run_lock import acquire_run_lock, release_run_lock

REPO_ROOT = Path(__file__).resolve().parent.parent
GRAFANA_DIR = REPO_ROOT / "grafana"
DASHBOARDS_DIR = GRAFANA_DIR / "dashboards"
DATASOURCE_FILE = GRAFANA_DIR / "provisioning" / "datasources" / "postgres.yml"
ENTRYPOINT_FILE = GRAFANA_DIR / "entrypoint.sh"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
ENV_EXAMPLE_FILE = REPO_ROOT / ".env.example"

DASHBOARD_FILES = {"now.json", "run.json", "complaint.json", "trends.json"}

PROVISIONED_UID = "enrichment"

VIEWS = {"v_runs", "v_jobs", "v_steps", "v_spend", "v_job_experts", "v_month"}

PINNED_IMAGE = "grafana/grafana:13.2.6"

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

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


def variable_named(dashboard: dict, name: str) -> dict:
    for variable in dashboard["templating"]["list"]:
        if variable["name"] == name:
            return variable
    return {}


class TestDataSource(unittest.TestCase):

    def test_database_is_named_where_the_browser_looks_for_it(self):
        # The browser refuses to send any query when jsonData.database is missing, while the health
        # check and the query API still work: every panel says "No data" and no request is made.
        text = DATASOURCE_FILE.read_text(encoding="utf-8")
        json_data = text.split("jsonData:")[-1]
        self.assertIn("database: $__env{POSTGRES_DB}", json_data)


class TestDashboardDefaults(unittest.TestCase):
    """What a person sees on opening a screen, before choosing anything."""

    @classmethod
    def setUpClass(cls):
        cls.dashboards = load_dashboards()

    def test_choices_keep_the_order_of_their_query(self):
        # Grafana sorts as text when asked to sort: run 9 came before run 23, so a screen opened
        # on an old run without steps. Sort 0 keeps the order of the SQL.
        for name in ("run.json", "complaint.json"):
            for variable in self.dashboards[name]["templating"]["list"]:
                if variable["type"] == "query":
                    self.assertEqual(variable["sort"], 0, f"{name}: {variable['name']}")

    def test_run_choice_starts_with_the_newest_run_and_names_it(self):
        for name in ("run.json", "complaint.json"):
            query = variable_named(self.dashboards[name], "run")["query"]
            self.assertIn("ORDER BY run_id DESC", query)
            self.assertIn('"__text"', query)
            self.assertIn('"__value"', query)

    def test_choices_do_not_use_grafanas_own_all(self):
        # Grafana's "All" puts every value into the SQL ('a','b' = 'all'), which is a syntax error.
        # The queries have their own 'all'.
        for name, dashboard in self.dashboards.items():
            for variable in dashboard.get("templating", {}).get("list", []):
                self.assertFalse(variable.get("includeAll"), f"{name}: {variable['name']}")
                self.assertFalse(variable.get("multi"), f"{name}: {variable['name']}")

    def test_every_target_is_a_plain_sql_query(self):
        for name, dashboard in self.dashboards.items():
            for panel in all_panels(dashboard):
                for target in panel.get("targets", []):
                    self.assertIs(target.get("rawQuery"), True, f"{name}: {panel['title']}")
                    self.assertEqual(target.get("editorMode"), "code", f"{name}: {panel['title']}")

    def test_time_series_panels_ask_for_time_series(self):
        for name, dashboard in self.dashboards.items():
            for panel in all_panels(dashboard):
                if panel["type"] == "timeseries":
                    for target in panel["targets"]:
                        self.assertEqual(target["format"], "time_series", f"{name}: {panel['title']}")

    def test_lists_that_are_often_empty_say_so_in_words(self):
        for panel in all_panels(self.dashboards["now.json"]):
            if panel["type"] == "table" and panel["title"] != "Latest runs":
                self.assertTrue(panel["fieldConfig"]["defaults"].get("noValue"), panel["title"])

    def test_provider_table_lists_only_ai_calls(self):
        panel = [p for p in all_panels(self.dashboards["trends.json"]) if p["title"] == "AI providers"]
        self.assertIn("step IN ('extract', 'email_lookup')", panel[0]["targets"][0]["rawSql"])

    def test_cost_per_day_is_drawn_as_bars(self):
        # A line needs two days: with one day of data the chart was empty without saying so
        for panel in all_panels(self.dashboards["trends.json"]):
            if panel["type"] == "timeseries":
                self.assertEqual(panel["fieldConfig"]["defaults"]["custom"]["drawStyle"], "bars")

    def test_money_panels_of_the_first_screen_count_every_paid_call(self):
        queries = {panel["title"]: panel["targets"][0]["rawSql"] for panel in all_panels(self.dashboards["now.json"])}
        for title in ("Spent today (UTC)", "Last 60 min (falls)", "Last paid call"):
            with self.subTest(title=title):
                self.assertIn("FROM v_spend", queries[title])

    def test_the_hour_panel_says_that_it_falls_by_itself(self):
        titles = [panel["title"] for panel in all_panels(self.dashboards["now.json"])]
        self.assertIn("Last 60 min (falls)", titles)

    def test_titles_of_the_first_row_are_short_enough_to_read(self):
        # A title longer than this is cut off in a panel of this width on a normal screen
        for panel in all_panels(self.dashboards["now.json"]):
            if panel["gridPos"]["y"] == 0:
                self.assertLessEqual(len(panel["title"]), 19, panel["title"])

    def test_money_is_never_drawn_in_red(self):
        # Grafana's own default turns any number from 80 up red
        for name, dashboard in self.dashboards.items():
            for panel in all_panels(dashboard):
                defaults = panel.get("fieldConfig", {}).get("defaults", {})
                if panel["type"] == "stat" and defaults.get("unit") == "currencyUSD":
                    steps = defaults.get("thresholds", {}).get("steps")
                    self.assertEqual(steps, [{"color": "green", "value": None}], f"{name}: {panel['title']}")

    def test_panels_of_the_first_row_fill_it_without_overlap(self):
        row = sorted((p["gridPos"]["x"], p["gridPos"]["w"]) for p in all_panels(self.dashboards["now.json"])
                     if p["gridPos"]["y"] == 0)
        end = 0
        for x, width in row:
            self.assertEqual(x, end)
            end = x + width
        self.assertEqual(end, 24)

    def test_the_first_screen_lists_the_latest_runs_with_a_link(self):
        panels = [panel for panel in all_panels(self.dashboards["now.json"]) if panel["title"] == "Latest runs"]
        self.assertEqual(len(panels), 1)
        self.assertIn("ORDER BY run_id DESC", panels[0]["targets"][0]["rawSql"])
        self.assertIn("/d/run?var-run=", json.dumps(panels[0]))

    def panel_named(self, dashboard_name: str, title: str) -> dict:
        panels = [panel for panel in all_panels(self.dashboards[dashboard_name])
                  if panel["title"] == title]
        self.assertEqual(len(panels), 1, title)
        return panels[0]

    def test_run_screen_lists_the_experts_of_a_run(self):
        panel = self.panel_named("run.json", "Experts of this run")
        sql = panel["targets"][0]["rawSql"]

        self.assertIn("FROM v_job_experts", sql)
        self.assertIn("GROUP BY expert", sql)
        for part in ("complaints", "strong_fit", "possible_fit", "not_fit", "failed"):
            self.assertIn(part, sql)

    def test_complaint_screen_lists_the_experts_in_rank_order(self):
        panel = self.panel_named("complaint.json", "Experts asked")
        sql = panel["targets"][0]["rawSql"]

        self.assertIn("FROM v_job_experts", sql)
        self.assertIn("row_index = ${row}", sql)
        self.assertIn("ORDER BY", sql)
        self.assertIn("match_rank", sql)

    def test_trends_reads_fit_labels_from_the_expert_view(self):
        panel = self.panel_named("trends.json", "Fit labels per expert")
        sql = panel["targets"][0]["rawSql"]

        self.assertIn("FROM v_job_experts", sql)
        self.assertIn("expert_fit", sql)
        self.assertIn("expert <> ''", sql)

    def test_match_tables_say_what_an_empty_cell_means(self):
        sql = self.panel_named("complaint.json", "Experts asked")["targets"][0]["rawSql"]

        self.assertIn("'-'", sql)

    def test_complaint_steps_table_shows_provider_and_tokens(self):
        panel = next(panel for panel in all_panels(self.dashboards["complaint.json"])
                     if panel["title"] == "Steps")
        sql = panel["targets"][0]["rawSql"]

        for column in ("provider", "tokens_in", "tokens_out"):
            self.assertIn(column, sql)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestDashboardDefaultsOnData(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        _, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.dashboards = load_dashboards()

    def add_run(self, fit: str | None) -> int:
        with self.pool.connection() as conn:
            run_id = conn.execute("INSERT INTO runs (expert, status) VALUES ('expert-a', 'finished') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO jobs (run_id, row_index, status, output_rows, input_row) "
                         "VALUES (%s, 2, 'done', %s, '{}')",
                         (run_id, json.dumps([{"expert_fit": fit, "case_name_short": "A v B"}])))
        return run_id

    def add_step(self, run_id: int, step: str, status: str = "ok", provider: str = "",
                 cost: float = 0.0, duration_ms: int = 1000, tokens_out: int = 0,
                 minutes_ago: float = 0.0, detail: str = "") -> None:
        with self.pool.connection() as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE run_id = %s", (run_id,)).fetchone()[0]
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail, provider, tokens_out) "
                "VALUES (%s, %s, 1, %s, %s, now() - make_interval(secs => %s), %s, %s, %s, %s, %s)",
                (run_id, job_id, step, status, minutes_ago * 60, duration_ms, cost, detail, provider, tokens_out),
            )

    def rows(self, sql: str) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql).fetchall()

    def test_newest_run_comes_first_also_after_run_nine(self):
        for _ in range(11):
            last = self.add_run("strong_fit")
        query = variable_named(self.dashboards["run.json"], "run")["query"]
        self.assertEqual(self.rows(query)[0][0], last)
        self.assertEqual(last, 11)

    def test_fit_choice_starts_with_all_also_without_fit_labels(self):
        query = variable_named(self.dashboards["run.json"], "fit")["query"]
        with_fit = self.add_run("strong_fit")
        without_fit = self.add_run(None)
        self.assertEqual([row[0] for row in self.rows(query.replace("${run}", str(with_fit)))], ["all", "strong_fit"])
        self.assertEqual([row[0] for row in self.rows(query.replace("${run}", str(without_fit)))], ["all"])

    def test_default_choices_show_every_complaint_of_the_run(self):
        run_id = self.add_run(None)
        table = next(p for p in all_panels(self.dashboards["run.json"]) if p["type"] == "table")
        sql = table["targets"][0]["rawSql"].replace("${run}", str(run_id))
        sql = sql.replace("${status:sqlstring}", "'all'").replace("${fit:sqlstring}", "'all'")
        self.assertEqual(len(self.rows(sql)), 1)

    def test_stat_panels_with_text_show_all_fields(self):
        # An empty "fields" means numbers only, so a text value is drawn as "No data"
        with self.pool.connection() as conn:
            for name, dashboard in self.dashboards.items():
                for panel in all_panels(dashboard):
                    if panel["type"] != "stat":
                        continue
                    cursor = conn.execute(substituted_sql(panel["targets"][0]["rawSql"]))
                    if any(column.type_display in ("text", "varchar") for column in cursor.description):
                        self.assertEqual(panel["options"]["reduceOptions"]["fields"], "/.*/", f"{name}: {panel['title']}")

    def now_panel(self, title: str) -> str:
        panel = next(panel for panel in all_panels(self.dashboards["now.json"]) if panel["title"] == title)
        return substituted_sql(panel["targets"][0]["rawSql"])

    def test_last_paid_call_is_said_in_words(self):
        sql = self.now_panel("Last paid call")
        self.assertEqual(self.rows(sql), [("never",)])
        run_id = self.add_run("strong_fit")
        for minutes, words in ((60 * 72, "3 days ago"), (60 * 5, "5 hours ago"), (18, "18 minutes ago"),
                               (0, "just now")):
            with self.subTest(words=words):
                self.add_step(run_id, "extract", cost=0.01, duration_ms=0, minutes_ago=minutes)
                self.assertEqual(self.rows(sql), [(words,)])

    def test_free_steps_do_not_count_as_a_paid_call(self):
        run_id = self.add_run("strong_fit")
        self.add_step(run_id, "extract", cost=0.01, duration_ms=0, minutes_ago=30)
        self.add_step(run_id, "download", cost=0.0)

        self.assertEqual(self.rows(self.now_panel("Last paid call")), [("30 minutes ago",)])

    def test_long_call_counts_from_its_end(self):
        run_id = self.add_run("strong_fit")
        self.add_step(run_id, "extract", cost=0.01, duration_ms=10 * 60 * 1000, minutes_ago=30)

        self.assertEqual(self.rows(self.now_panel("Last paid call")), [("20 minutes ago",)])

    def test_tables_with_words_for_empty_have_no_empty_cells(self):
        # Grafana writes a table's "no value" words into every empty cell as well
        with self.pool.connection() as conn:
            for _ in range(2):
                run_id = conn.execute("INSERT INTO runs (expert, status) VALUES ('expert-a', 'running') "
                                      "RETURNING id").fetchone()[0]
                conn.execute("INSERT INTO jobs (run_id, row_index, status, input_row, started_at) "
                             "VALUES (%s, 2, 'working', '{}', now())", (run_id,))
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        for panel in all_panels(self.dashboards["now.json"]):
            if not panel.get("fieldConfig", {}).get("defaults", {}).get("noValue"):
                continue
            with self.subTest(panel=panel["title"]):
                rows = self.rows(substituted_sql(panel["targets"][0]["rawSql"]))
                self.assertEqual(len(rows), 1)
                self.assertNotIn(None, rows[0])
                self.assertNotIn("", rows[0])

    def test_links_that_are_no_pdf_are_not_shown_as_failures(self):
        run_id = self.add_run("strong_fit")
        self.add_step(run_id, "download", "failed", detail="strip: no %PDF marker found")
        self.add_step(run_id, "extract", "failed", detail="llm: empty reply")

        self.assertEqual(self.rows(self.now_panel("Failed, last 60 min")), [(1,)])

    def test_match_panels_count_each_expert_of_the_run(self):
        with self.pool.connection() as conn:
            run_id = conn.execute(
                "INSERT INTO runs (expert, status) VALUES ('match', 'finished') RETURNING id"
            ).fetchone()[0]
            first = [
                {"expert": "expert-a", "match_rank": "1", "match_percent": 92,
                 "expert_fit": "strong_fit", "extract_error": ""},
                {"expert": "expert-a", "match_rank": "1", "match_percent": 92,
                 "expert_fit": "strong_fit", "extract_error": ""},
                {"expert": "expert-b", "match_rank": "2", "match_percent": 61,
                 "expert_fit": "possible_fit", "extract_error": ""},
                {"expert": "expert-apart", "match_rank": "apart", "match_percent": 40,
                 "expert_fit": "not_fit", "extract_error": ""},
            ]
            second = [
                {"expert": "expert-a", "match_rank": "1", "match_percent": 90,
                 "expert_fit": "strong_fit", "extract_error": "validate: expert_fit is missing"},
            ]
            conn.execute("INSERT INTO jobs (run_id, row_index, status, output_rows, input_row) "
                         "VALUES (%s, 2, 'done', %s, '{}')", (run_id, json.dumps(first)))
            conn.execute("INSERT INTO jobs (run_id, row_index, status, output_rows, input_row) "
                         "VALUES (%s, 3, 'done', %s, '{}')", (run_id, json.dumps(second)))

        run_panel = next(panel for panel in all_panels(self.dashboards["run.json"])
                         if panel["title"] == "Experts of this run")
        run_rows = {row[0]: row[1:] for row in self.rows(
            substituted_sql(run_panel["targets"][0]["rawSql"]).replace("WHERE run_id = 0", f"WHERE run_id = {run_id}")
        )}
        complaint_panel = next(panel for panel in all_panels(self.dashboards["complaint.json"])
                               if panel["title"] == "Experts asked")
        complaint_sql = substituted_sql(complaint_panel["targets"][0]["rawSql"])
        complaint_sql = complaint_sql.replace("run_id = 0", f"run_id = {run_id}")
        complaint_sql = complaint_sql.replace("row_index = 0", "row_index = 2")
        asked = self.rows(complaint_sql)

        self.assertEqual(run_rows["expert-a"], (2, 2, 0, 0, 1))
        self.assertEqual(run_rows["expert-apart"], (1, 0, 0, 1, 0))
        self.assertEqual(run_rows["expert-b"], (1, 0, 1, 0, 0))
        self.assertEqual([row[1] for row in asked], ["expert-a", "expert-b", "expert-apart"])
        self.assertEqual([row[0] for row in asked], ["1", "2", "apart"])

    def test_provider_table_runs_and_groups(self):
        run_id = self.add_run("strong_fit")
        self.add_step(run_id, "extract", "ok", "CoreWeave", 0.02, 1000, 50)
        self.add_step(run_id, "extract", "failed", "CoreWeave", 0.01, 500, 0)
        self.add_step(run_id, "email_lookup", "ok", "Perplexity", 0.005, 2000, 20)
        self.add_step(run_id, "extract", "ok", "", 0.01, 900, 40)  # from before the provider was recorded
        self.add_step(run_id, "download", "ok", "", 0.0, 100, 0)  # not an AI call, not in the table
        panel = next(panel for panel in all_panels(self.dashboards["trends.json"])
                     if panel["title"] == "AI providers")

        rows = self.rows(substituted_sql(panel["targets"][0]["rawSql"]))

        self.assertEqual(rows[0][:4], ("CoreWeave", "extract", 2, 1))
        self.assertEqual({row[0] for row in rows}, {"CoreWeave", "Perplexity", "not recorded"})
        self.assertEqual({row[1] for row in rows}, {"extract", "email_lookup"})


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
