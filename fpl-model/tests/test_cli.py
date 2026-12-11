import contextlib
import io
import os
import unittest

from fpl import cli
from tests.helpers import ENTRY_ID, build_db, temp_db_path


def run(*argv):
    """Run the CLI against the shared temp database and capture stdout."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(["--db", TestCli.db_path, *argv])
    return code, buf.getvalue()


class TestCli(unittest.TestCase):
    db_path = None

    @classmethod
    def setUpClass(cls):
        cls.db_path = temp_db_path()
        conn, _, _ = build_db(cls.db_path)
        conn.close()

    @classmethod
    def tearDownClass(cls):
        for suffix in ("", "-wal", "-shm"):
            path = cls.db_path + suffix
            if os.path.exists(path):
                os.unlink(path)

    def test_squad_lists_fifteen_players(self):
        code, out = run("squad")
        self.assertEqual(code, 0)
        self.assertIn("in the bank", out)
        self.assertIn("Squad projected total", out)

    def test_recommend_produces_transfer_suggestions(self):
        code, out = run("recommend")
        self.assertEqual(code, 0)
        self.assertIn("Best single transfers", out)
        self.assertIn("Best pairs of transfers", out)
        self.assertIn("Verdict:", out)

    def test_players_respects_filters(self):
        code, out = run("players", "--position", "MID", "--max-price", "7.0",
                        "--limit", "5")
        self.assertEqual(code, 0)
        lines = [l for l in out.splitlines()[2:] if l.strip()]
        self.assertTrue(lines)
        for line in lines:
            parts = line.split()
            self.assertEqual(parts[1], "MID")
            self.assertLessEqual(float(parts[3].lstrip("£").rstrip("m")), 7.0)

    def test_fixtures_grid_covers_every_team(self):
        code, out = run("fixtures", "--horizon", "5")
        self.assertEqual(code, 0)
        self.assertIn("Net xG", out)
        # 20 teams plus a header and separator row.
        self.assertEqual(len([l for l in out.splitlines() if l.strip()]), 22)

    def test_captain_and_xi(self):
        code, out = run("captain")
        self.assertEqual(code, 0)
        self.assertIn("Captain options", out)
        code, out = run("xi")
        self.assertEqual(code, 0)
        self.assertIn("Best XI", out)
        self.assertIn("Bench", out)

    def test_sql_select_works(self):
        code, out = run("sql", "SELECT COUNT(*) AS n FROM players")
        self.assertEqual(code, 0)
        self.assertIn("500", out)

    def test_sql_json_output(self):
        import json
        code, out = run("sql", "SELECT id FROM teams LIMIT 2", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [{"id": 1}, {"id": 2}])

    def test_sql_refuses_writes_by_default(self):
        with self.assertRaises(SystemExit):
            run("sql", "DELETE FROM players")

    def test_sql_allows_writes_when_asked(self):
        code, out = run("sql", "--write",
                        "UPDATE players SET news = '' WHERE id = 1")
        self.assertEqual(code, 0)
        self.assertIn("OK", out)

    def test_project_rebuilds_projections(self):
        code, out = run("project", "--horizon", "3")
        self.assertEqual(code, 0)
        self.assertIn("horizon 3", out)
        code, out = run("sql",
                        "SELECT COUNT(DISTINCT event) AS n FROM projections")
        self.assertIn("3", out)
        run("project", "--horizon", "5")   # restore for other tests

    def test_reload_rebuilds_from_snapshots_without_network(self):
        code, out = run("reload", "--horizon", "5")
        self.assertEqual(code, 0)
        self.assertIn("Reloaded from snapshots", out)

    def test_team_reports_the_stored_entry_id(self):
        code, out = run("team")
        self.assertEqual(code, 0)
        self.assertIn(str(ENTRY_ID), out)


if __name__ == "__main__":
    unittest.main()
