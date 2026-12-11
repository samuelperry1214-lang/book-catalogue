import unittest

from fpl import recommend as rec
from tests.helpers import ENTRY_ID, build_db


class RecommendBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.bootstrap, _ = build_db()
        cls.players = rec.load_players(cls.conn)
        cls.picks, cls.meta = rec.load_squad(cls.conn, ENTRY_ID)
        cls.squad = rec.attach_squad(cls.players, cls.picks)
        cls.bank = cls.meta["bank"]


class TestLoading(RecommendBase):
    def test_squad_is_fifteen_players(self):
        self.assertEqual(len(self.squad), 15)

    def test_squad_shape_is_legal(self):
        shape = {}
        for p in self.squad:
            shape[p.position] = shape.get(p.position, 0) + 1
        self.assertEqual(shape, rec.SQUAD_LIMITS)

    def test_ep_total_equals_sum_of_fixture_projections(self):
        for player in list(self.players.values())[:50]:
            self.assertAlmostEqual(player.ep_total,
                                   sum(f["ep"] for f in player.fixtures),
                                   places=9)

    def test_owned_players_carry_a_selling_price(self):
        self.assertTrue(all(p.sell_price is not None for p in self.squad))


class TestSingleTransfers(RecommendBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.moves = rec.single_transfers(cls.players, cls.squad, cls.bank,
                                         limit=50)

    def test_produces_suggestions(self):
        self.assertTrue(self.moves)

    def test_never_suggests_a_player_you_already_own(self):
        owned = {p.id for p in self.squad}
        for m in self.moves:
            self.assertNotIn(m["in"].id, owned)

    def test_positions_always_match(self):
        for m in self.moves:
            self.assertEqual(m["in"].position, m["out"].position)

    def test_every_move_is_affordable(self):
        for m in self.moves:
            budget = m["out"].budget_value + self.bank
            self.assertLessEqual(m["in"].price, budget + 1e-9)
            self.assertAlmostEqual(m["bank_after"],
                                   budget - m["in"].price, places=9)
            self.assertGreaterEqual(m["bank_after"], -1e-9)

    def test_club_limit_is_respected(self):
        counts = rec.club_counts(self.squad)
        for m in self.moves:
            after = dict(counts)
            after[m["out"].team_id] -= 1
            after[m["in"].team_id] = after.get(m["in"].team_id, 0) + 1
            self.assertLessEqual(after[m["in"].team_id], rec.MAX_PER_CLUB)

    def test_results_are_ordered_by_gain(self):
        gains = [m["gain"] for m in self.moves]
        self.assertEqual(gains, sorted(gains, reverse=True))

    def test_gain_is_the_projection_difference(self):
        for m in self.moves:
            self.assertAlmostEqual(m["gain"],
                                   m["in"].ep_total - m["out"].ep_total,
                                   places=9)

    def test_bench_fodder_is_filtered_out(self):
        """Players projected for almost no minutes are not worth suggesting."""
        for m in self.moves:
            avg_minutes = (sum(f["exp_minutes"] for f in m["in"].fixtures)
                           / len(m["in"].fixtures))
            self.assertGreaterEqual(avg_minutes, 25.0)

    def test_unavailable_players_are_never_suggested(self):
        for m in self.moves:
            self.assertNotIn(m["in"].status, ("u", "n"))


class TestDoubleTransfers(RecommendBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pairs = rec.double_transfers(cls.players, cls.squad, cls.bank,
                                         limit=20)

    def test_produces_pairs(self):
        self.assertTrue(self.pairs)

    def test_pairs_are_jointly_affordable(self):
        for pair in self.pairs:
            a, b = pair["moves"]
            budget = a["out"].budget_value + b["out"].budget_value + self.bank
            self.assertLessEqual(a["in"].price + b["in"].price, budget + 1e-9)
            self.assertGreaterEqual(pair["bank_after"], -1e-9)

    def test_pairs_never_move_the_same_player_twice(self):
        for pair in self.pairs:
            a, b = pair["moves"]
            self.assertNotEqual(a["out"].id, b["out"].id)
            self.assertNotEqual(a["in"].id, b["in"].id)

    def test_pairs_respect_the_club_limit(self):
        counts = rec.club_counts(self.squad)
        for pair in self.pairs:
            after = dict(counts)
            for m in pair["moves"]:
                after[m["out"].team_id] = after.get(m["out"].team_id, 0) - 1
            for m in pair["moves"]:
                after[m["in"].team_id] = after.get(m["in"].team_id, 0) + 1
            self.assertTrue(all(v <= rec.MAX_PER_CLUB for v in after.values()))


class TestRecommendation(RecommendBase):
    def test_hit_is_charged_for_the_second_transfer_on_one_free(self):
        result = rec.recommend(self.conn, ENTRY_ID, max_transfers=2)
        self.assertEqual(result["meta"]["free_transfers"], 1)
        for pair in result["pairs"]:
            self.assertEqual(pair["hit"], rec.HIT_COST)
            self.assertAlmostEqual(pair["net_gain"],
                                   pair["gain"] - rec.HIT_COST, places=9)

    def test_no_hit_when_two_transfers_are_free(self):
        self.conn.execute("UPDATE entry SET free_transfers = 2 WHERE id = ?",
                          (ENTRY_ID,))
        self.conn.commit()
        try:
            result = rec.recommend(self.conn, ENTRY_ID, max_transfers=2)
            for pair in result["pairs"]:
                self.assertEqual(pair["hit"], 0)
        finally:
            self.conn.execute("UPDATE entry SET free_transfers = 1 WHERE id = ?",
                              (ENTRY_ID,))
            self.conn.commit()

    def test_flags_pick_up_injured_and_doubtful_players(self):
        flags = rec.squad_flags(self.squad)
        kinds = {f["kind"] for f in flags}
        self.assertTrue(kinds.issubset(
            {"unavailable", "doubtful", "low projection"}))
        for f in flags:
            if f["kind"] == "doubtful":
                self.assertEqual(f["player"].status, "d")

    def test_missing_squad_reports_an_error(self):
        conn, _, _ = build_db(with_squad=False)
        result = rec.recommend(conn, 999999)
        self.assertIn("error", result)


class TestBestXI(RecommendBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.result = rec.best_xi(cls.conn, ENTRY_ID)

    def test_eleven_players_and_four_on_the_bench(self):
        self.assertEqual(len(self.result["xi"]), 11)
        self.assertEqual(len(self.result["bench"]), 4)

    def test_exactly_one_goalkeeper_starts(self):
        keepers = [p for p in self.result["xi"] if p.position == "GKP"]
        self.assertEqual(len(keepers), 1)

    def test_formation_is_legal(self):
        shape = {}
        for p in self.result["xi"]:
            shape[p.position] = shape.get(p.position, 0) + 1
        for position, (lo, hi) in rec.FORMATION_BOUNDS.items():
            self.assertGreaterEqual(shape.get(position, 0), lo)
            self.assertLessEqual(shape.get(position, 0), hi)

    def test_xi_and_bench_are_disjoint_and_cover_the_squad(self):
        ids = {p.id for p in self.result["xi"]} | {p.id for p in self.result["bench"]}
        self.assertEqual(ids, {p.id for p in self.squad})

    def test_captain_is_the_highest_projected_starter(self):
        event = self.result["event"]
        best = max(self.result["xi"], key=lambda p: p.ep_next(event))
        self.assertEqual(self.result["captain"].id, best.id)

    def test_no_bench_player_outprojects_a_starter_in_the_same_position(self):
        event = self.result["event"]
        for benched in self.result["bench"]:
            starters = [p for p in self.result["xi"]
                        if p.position == benched.position]
            if len(starters) > rec.FORMATION_BOUNDS.get(benched.position, (1, 1))[0]:
                worst = min(starters, key=lambda p: p.ep_next(event))
                self.assertGreaterEqual(worst.ep_next(event) + 1e-9,
                                        benched.ep_next(event))


class TestCaptain(RecommendBase):
    def test_options_come_from_your_own_squad(self):
        result = rec.captain_options(self.conn, ENTRY_ID, top=5)
        owned = {p.id for p in self.squad}
        self.assertEqual(len(result["options"]), 5)
        for p in result["options"]:
            self.assertIn(p.id, owned)

    def test_options_are_ranked_for_the_next_gameweek(self):
        result = rec.captain_options(self.conn, ENTRY_ID, top=5)
        eps = [p.ep_next(result["event"]) for p in result["options"]]
        self.assertEqual(eps, sorted(eps, reverse=True))


if __name__ == "__main__":
    unittest.main()
