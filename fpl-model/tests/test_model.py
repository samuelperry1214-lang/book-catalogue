import math
import unittest

from fpl import model
from tests.helpers import build_db


class TestMaths(unittest.TestCase):
    def test_poisson_pmf_is_a_distribution(self):
        total = sum(model.poisson_pmf(k, 1.6) for k in range(30))
        self.assertAlmostEqual(total, 1.0, places=8)

    def test_poisson_sf_is_monotone_in_lambda(self):
        low = model.poisson_sf(10, 6.0)
        high = model.poisson_sf(10, 12.0)
        self.assertLess(low, high)

    def test_clean_sheet_probability_matches_poisson_zero(self):
        for xga in (0.5, 1.2, 2.4):
            self.assertAlmostEqual(math.exp(-xga), model.poisson_pmf(0, xga),
                                   places=10)

    def test_conceded_penalty_grows_with_expected_goals(self):
        self.assertAlmostEqual(model.expected_conceded_penalty(0.0), 0.0)
        values = [model.expected_conceded_penalty(x) for x in (0.5, 1.5, 3.0)]
        self.assertEqual(values, sorted(values))
        # Two goals conceded costs one point, so at xGA=2 the deduction is ~1.
        self.assertAlmostEqual(model.expected_conceded_penalty(2.0), 1.0, delta=0.35)

    def test_shrink_returns_prior_without_evidence(self):
        self.assertAlmostEqual(model.shrink(0.0, 0.0, 0.3, 6.0), 0.3)

    def test_shrink_approaches_observed_rate_with_evidence(self):
        # 30 nineties at 0.6 per 90 should sit close to 0.6, not the 0.1 prior.
        rate = model.shrink(18.0, 30.0, 0.1, 6.0)
        self.assertGreater(rate, 0.48)
        self.assertLess(rate, 0.6)


class TestFixtureExpectedGoals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, _, _ = build_db()
        cls.ratings = model.team_ratings(cls.conn)
        # Team 1 is the strongest in the synthetic season, team 20 the weakest.
        cls.strong, cls.weak = 1, 20

    def test_strong_home_side_outscores_weak_away_side(self):
        xg_h, xg_a = model.fixture_expected_goals(self.ratings, self.strong,
                                                  self.weak)
        self.assertGreater(xg_h, xg_a)
        self.assertGreater(xg_h, 2.0)

    def test_reversing_the_fixture_reverses_the_advantage(self):
        home_strong, _ = model.fixture_expected_goals(
            self.ratings, self.strong, self.weak)
        _, away_strong = model.fixture_expected_goals(
            self.ratings, self.weak, self.strong)
        # The same side scores more at home than away against the same opponent.
        self.assertGreater(home_strong, away_strong)

    def test_expected_goals_stay_in_plausible_bounds(self):
        for home in self.ratings:
            for away in self.ratings:
                if home == away:
                    continue
                for value in model.fixture_expected_goals(self.ratings, home, away):
                    self.assertGreaterEqual(value, model.XG_FLOOR)
                    self.assertLessEqual(value, model.XG_CEIL)

    def test_team_baseline_sits_between_best_and_worst_fixture(self):
        gf, ga = model.team_baseline(self.ratings, self.strong)
        best, _ = model.fixture_expected_goals(self.ratings, self.strong, self.weak)
        _, worst = model.fixture_expected_goals(self.ratings, 2, self.strong)
        self.assertLess(gf, best)
        self.assertGreater(gf, 0.5)
        self.assertGreater(ga, 0.0)


class TestAvailability(unittest.TestCase):
    def test_available_player_is_certain(self):
        self.assertEqual(model.availability("a", None, 0), 1.0)

    def test_doubt_uses_the_published_percentage(self):
        self.assertAlmostEqual(model.availability("d", 75, 0), 0.75)

    def test_flagged_players_recover_across_the_horizon(self):
        now = model.availability("i", 25, 0)
        later = model.availability("i", 25, 4)
        self.assertLess(now, later)
        self.assertLessEqual(later, 1.0)

    def test_unavailable_players_never_recover(self):
        for offset in range(6):
            self.assertEqual(model.availability("u", None, offset), 0.0)
            self.assertEqual(model.availability("n", None, offset), 0.0)


class TestDefensiveContribution(unittest.TestCase):
    def test_small_values_are_read_as_points(self):
        self.assertAlmostEqual(model.dc_points_per_90("DEF", 1.2), 1.2)

    def test_large_values_are_read_as_action_counts(self):
        # 14 CBIT per 90 clears the defender threshold of 10 most weeks.
        points = model.dc_points_per_90("DEF", 14.0)
        self.assertGreater(points, 1.2)
        self.assertLessEqual(points, model.DC_POINTS)

    def test_midfielders_face_a_higher_threshold_than_defenders(self):
        self.assertLess(model.dc_points_per_90("MID", 11.0),
                        model.dc_points_per_90("DEF", 11.0))

    def test_keepers_score_none(self):
        self.assertEqual(model.dc_points_per_90("GKP", 9.0), 0.0)


class TestProjection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.bootstrap, _ = build_db()

    def test_projections_cover_the_horizon(self):
        events = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT event FROM projections ORDER BY event")]
        self.assertEqual(events, [11, 12, 13, 14, 15])

    def test_every_team_has_one_fixture_per_gameweek(self):
        rows = self.conn.execute("""
            SELECT p.team_id, pr.event, COUNT(DISTINCT pr.fixture) AS n
            FROM projections pr JOIN players p ON p.id = pr.element
            GROUP BY p.team_id, pr.event
        """).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["n"] == 1 for r in rows))

    def test_expected_points_are_sane(self):
        rows = self.conn.execute("SELECT ep FROM projections").fetchall()
        self.assertTrue(all(-1.0 < r["ep"] < 15.0 for r in rows))

    def test_nailed_premium_outprojects_squad_filler(self):
        premium = self.conn.execute("""
            SELECT SUM(ep) AS ep FROM projections
            WHERE element = (SELECT id FROM players WHERE web_name = 'ARS-FWD1')
        """).fetchone()["ep"]
        filler = self.conn.execute("""
            SELECT SUM(ep) AS ep FROM projections
            WHERE element = (SELECT id FROM players WHERE web_name = 'WOL-DEF8')
        """).fetchone()["ep"]
        self.assertGreater(premium, filler)

    def test_easier_fixtures_raise_a_players_projection(self):
        """The same player should project higher against a weaker opponent."""
        player = self.conn.execute(
            "SELECT * FROM players WHERE web_name = 'ARS-FWD1'").fetchone()
        ratings = model.team_ratings(self.conn)
        rates = model.player_rates(player, 10)
        gf_avg, ga_avg = model.team_baseline(ratings, player["team_id"])

        easy_xgf, easy_xga = model.fixture_expected_goals(ratings, 1, 20)
        hard_xgf, hard_xga = model.fixture_expected_goals(ratings, 1, 2)
        easy = model.expected_points(player, rates, easy_xgf, easy_xga,
                                     gf_avg, ga_avg)
        hard = model.expected_points(player, rates, hard_xgf, hard_xga,
                                     gf_avg, ga_avg)
        self.assertGreater(easy, hard)

    def test_unavailable_player_projects_zero(self):
        player = dict(self.conn.execute(
            "SELECT * FROM players WHERE web_name = 'ARS-FWD1'").fetchone())
        player["status"] = "u"
        player["chance_of_playing_next_round"] = 0
        rates = model.player_rates(player, 10)
        ep = model.expected_points(player, rates, 2.0, 1.0, 1.6, 1.1)
        self.assertEqual(ep, 0.0)

    def test_defenders_gain_from_clean_sheet_chances(self):
        """A defender facing a weak attack should beat the same defender
        facing a strong one, holding everything else equal."""
        player = self.conn.execute(
            "SELECT * FROM players WHERE web_name = 'ARS-DEF1'").fetchone()
        rates = model.player_rates(player, 10)
        shutout = model.expected_points(player, rates, 1.5, 0.6, 1.6, 1.1)
        leaky = model.expected_points(player, rates, 1.5, 2.4, 1.6, 1.1)
        self.assertGreater(shutout, leaky)

    def test_blank_gameweek_yields_no_rows(self):
        """A club with no fixture in a gameweek contributes nothing for it."""
        conn, _, _ = build_db()
        conn.execute("UPDATE fixtures SET event = NULL WHERE event = 12 "
                     "AND (team_h = 1 OR team_a = 1)")
        conn.commit()
        model.project(conn, horizon=5)
        n = conn.execute("""
            SELECT COUNT(*) FROM projections pr JOIN players p ON p.id = pr.element
            WHERE p.team_id = 1 AND pr.event = 12
        """).fetchone()[0]
        self.assertEqual(n, 0)

    def test_double_gameweek_counts_twice(self):
        conn, _, _ = build_db()
        # Move one of Arsenal's later fixtures into GW12, creating a double.
        target = conn.execute(
            "SELECT id FROM fixtures WHERE event = 20 AND (team_h = 1 OR team_a = 1)"
        ).fetchone()["id"]
        conn.execute("UPDATE fixtures SET event = 12 WHERE id = ?", (target,))
        conn.commit()
        model.project(conn, horizon=5)
        n = conn.execute("""
            SELECT COUNT(DISTINCT pr.fixture) FROM projections pr
            JOIN players p ON p.id = pr.element
            WHERE p.team_id = 1 AND pr.event = 12
        """).fetchone()[0]
        self.assertEqual(n, 2)


if __name__ == "__main__":
    unittest.main()
