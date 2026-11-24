import gzip
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBackupScript(unittest.TestCase):
    """Runs backup.sh with a stand-in for docker, so no database and no container is needed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backups = Path(self.tmp.name) / "backups"
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.fake_docker("printf 'CREATE TABLE a;'")

    def fake_docker(self, command: str) -> None:
        path = self.bin / "docker"
        path.write_text(f"#!/usr/bin/env bash\ncat > /dev/null < /dev/null\n{command}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def run_backup(self, *arguments: str, **settings: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "BACKUP_DIR": str(self.backups), **settings}
        return subprocess.run(["bash", str(REPO_ROOT / "backup.sh"), *arguments], env=env,
                              capture_output=True, text=True, check=False)

    def add_old(self, name: str, age_minutes: int) -> None:
        self.backups.mkdir(exist_ok=True)
        path = self.backups / name
        path.write_bytes(gzip.compress(b"old"))
        stamp = path.stat().st_mtime - age_minutes * 60
        os.utime(path, (stamp, stamp))

    def names(self, prefix: str) -> list[str]:
        return sorted(path.name for path in self.backups.glob(f"{prefix}*.sql.gz"))

    def test_nightly_backup_holds_the_dump(self):
        result = self.run_backup()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.names("enrichment_")), 1)
        content = gzip.decompress((self.backups / self.names("enrichment_")[0]).read_bytes())
        self.assertEqual(content, b"CREATE TABLE a;")

    def test_backup_with_a_label_has_its_own_name(self):
        result = self.run_backup("before-025")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.names("enrichment_"), [])
        self.assertEqual(len(self.names("manual_")), 1)
        self.assertIn("before-025", self.names("manual_")[0])

    def test_labelled_backups_never_push_out_the_nightly_ones(self):
        for day in range(1, 15):
            self.add_old(f"enrichment_2026-01-{day:02d}_031501.sql.gz", age_minutes=day * 1440)
        before = self.names("enrichment_")

        for _ in range(3):
            self.assertEqual(self.run_backup("deploy").returncode, 0)

        self.assertEqual(self.names("enrichment_"), before)

    def test_nightly_backups_never_push_out_the_labelled_ones(self):
        self.add_old("manual_2026-01-01_120000_deploy.sql.gz", age_minutes=90000)
        for day in range(1, 15):
            self.add_old(f"enrichment_2026-01-{day:02d}_031501.sql.gz", age_minutes=day * 1440)

        self.assertEqual(self.run_backup().returncode, 0)

        self.assertEqual(len(self.names("enrichment_")), 14)
        self.assertNotIn("enrichment_2026-01-14_031501.sql.gz", self.names("enrichment_"))
        self.assertEqual(len(self.names("manual_")), 1)

    def test_only_the_newest_five_labelled_ones_are_kept(self):
        for number in range(1, 7):
            self.add_old(f"manual_2026-01-{number:02d}_120000_deploy.sql.gz", age_minutes=number * 1440)

        self.assertEqual(self.run_backup("deploy").returncode, 0)

        self.assertEqual(len(self.names("manual_")), 5)
        self.assertNotIn("manual_2026-01-05_120000_deploy.sql.gz", self.names("manual_"))

    def test_odd_label_is_refused(self):
        for label in ("../elsewhere", "a b", "", "A;rm"):
            with self.subTest(label=label):
                self.assertNotEqual(self.run_backup(label).returncode, 0)
        self.assertEqual(self.names("manual_"), [])
        self.assertEqual(self.names("enrichment_"), [])

    def test_empty_dump_is_refused_and_removes_nothing(self):
        self.fake_docker("true")
        for day in range(1, 16):
            self.add_old(f"enrichment_2026-01-{day:02d}_031501.sql.gz", age_minutes=day * 1440)

        result = self.run_backup()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.names("enrichment_")), 15)

    def test_failed_dump_is_refused(self):
        self.fake_docker("printf 'half a dump'; exit 1")

        self.assertNotEqual(self.run_backup().returncode, 0)
        self.assertEqual(self.names("enrichment_"), [])
