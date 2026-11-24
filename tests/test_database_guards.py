"""Tests that use a database drop its tables, so they must never run without a test database.

Without TEST_DATABASE_URL a pool falls back to whatever database libpq finds, waits 30 s for it when
there is none, and would drop tables in it when there is one.
"""

import ast
import unittest
from pathlib import Path

from enrichment import config

TESTS_DIR = Path(__file__).resolve().parent


def uses_database(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            names = [getattr(child.func, "id", ""), getattr(child.func, "attr", "")]
            if "ConnectionPool" in names or "acquire_run_lock" in names:
                for argument in child.args:
                    if isinstance(argument, ast.Name) and argument.id == "TEST_DATABASE_URL":
                        return True
    return False


def is_guarded(node: ast.ClassDef | ast.FunctionDef) -> bool:
    for decorator in node.decorator_list:
        if "skipUnless" in ast.unparse(decorator) and "TEST_DATABASE_URL" in ast.unparse(decorator):
            return True
    return False


class TestDatabaseGuards(unittest.TestCase):

    def test_every_database_test_is_skipped_without_a_test_database(self):
        unguarded = []
        for path in sorted(TESTS_DIR.glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            guarded_classes = set()
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                # A class inherits the skip of a guarded base class
                bases = {getattr(base, "id", "") for base in node.bases}
                if is_guarded(node) or bases & guarded_classes:
                    guarded_classes.add(node.name)
                    continue
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and uses_database(item) and not is_guarded(item):
                        unguarded.append(f"{path.name}: {node.name}.{item.name}")
        self.assertEqual(unguarded, [])


if __name__ == "__main__":
    unittest.main()


class TestTestsCannotReachAnythingReal(unittest.TestCase):

    def test_no_test_can_open_the_real_database_or_pay(self):
        # A test that forgot to replace get_db_pool read the development database on 2026-11-24
        self.assertEqual(config.DATABASE_URL, "postgresql://nobody:nothing@127.0.0.1:1/nothing")
        for key in (config.OPENROUTER_API_KEY, config.MISTRAL_API_KEY):
            self.assertTrue(key.startswith("test-"), "a real key is loaded in the tests")
        self.assertFalse(config.SMARTLEAD_API_KEY)

