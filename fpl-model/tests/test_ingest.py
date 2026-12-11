import unittest

from tests.helpers import build_db


class TestIngest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.bootstrap, cls.fixtures = build_db()

    def test_row_counts(self):
        counts = {
            t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("teams", "players", "fixtures", "gameweeks")
        }
        self.assertEqual(counts["teams"], 20)
        self.assertEqual(counts["players"], len(self.bootstrap["elements"]))
        self.assertEqual(counts["fixtures"], 380)
        self.assertEqual(counts["gameweeks"], 38)

    def test_positions_are_mapped(self):
        positions = {r[0] for r in
                     self.conn.execute("SELECT DISTINCT position FROM players")}
        self.assertEqual(positions, {"GKP", "DEF", "MID", "FWD"})

    def test_string_numerics_are_coerced(self):
        row = self.conn.execute(
            "SELECT expected_goals, form, selected_by_percent FROM players "
            "WHERE minutes > 500 LIMIT 1").fetchone()
        for value in row:
            self.assertIsInstance(value, float)

    def test_null_chance_of_playing_is_preserved(self):
        """A null here means 'no doubt flagged', which is not the same as 0%."""
        healthy = self.conn.execute(
            "SELECT chance_of_playing_next_round FROM players "
            "WHERE status = 'a' LIMIT 1").fetchone()[0]
        self.assertIsNone(healthy)
        flagged = self.conn.execute(
            "SELECT chance_of_playing_next_round FROM players "
            "WHERE status = 'd' LIMIT 1").fetchone()[0]
        self.assertEqual(flagged, 75)

    def test_current_and_next_event_recorded(self):
        from fpl import db as _db
        self.assertEqual(_db.get_meta(self.conn, "current_event"), 10)
        self.assertEqual(_db.get_meta(self.conn, "next_event"), 11)

    def test_squad_loaded_with_selling_prices(self):
        rows = self.conn.execute("SELECT * FROM squad").fetchall()
        self.assertEqual(len(rows), 15)
        # The public picks endpoint carries no prices, so ingest fills them in
        # from current cost.
        self.assertTrue(all(r["selling_price"] is not None for r in rows))

    def test_ingest_is_idempotent(self):
        from fpl import ingest
        before = self.conn.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        ingest.load_bootstrap(self.conn, self.bootstrap)
        ingest.load_fixtures(self.conn, self.fixtures)
        after = self.conn.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
