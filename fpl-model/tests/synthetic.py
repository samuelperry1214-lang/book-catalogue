"""Deterministic stand-in for the FPL API.

The sandbox this was written in cannot reach fantasy.premierleague.com, so the
test suite runs against a generated season that mimics the real payloads
closely: 20 teams, a full double round-robin, and the API's habit of returning
numbers as strings and "no data" as null.
"""
from __future__ import annotations

import random

TEAM_NAMES = [
    ("Arsenal", "ARS"), ("Aston Villa", "AVL"), ("Bournemouth", "BOU"),
    ("Brentford", "BRE"), ("Brighton", "BHA"), ("Chelsea", "CHE"),
    ("Crystal Palace", "CRY"), ("Everton", "EVE"), ("Fulham", "FUL"),
    ("Ipswich", "IPS"), ("Leicester", "LEI"), ("Liverpool", "LIV"),
    ("Man City", "MCI"), ("Man Utd", "MUN"), ("Newcastle", "NEW"),
    ("Nott'm Forest", "NFO"), ("Southampton", "SOU"), ("Spurs", "TOT"),
    ("West Ham", "WHU"), ("Wolves", "WOL"),
]

# Squad shape per club, and the element_type each position maps to.
SQUAD_SHAPE = [(1, 3), (2, 8), (3, 9), (4, 5)]
POSITION_OF = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}


def round_robin(n: int):
    """Circle-method pairings: n-1 rounds, every team playing once per round."""
    order = list(range(n))
    rounds = []
    for _ in range(n - 1):
        rounds.append([(order[i], order[n - 1 - i]) for i in range(n // 2)])
        order = [order[0], order[-1]] + order[1:-1]
    return rounds


def build_season(seed: int = 7, finished_gws: int = 10):
    """Return ``(bootstrap_payload, fixtures_payload)``."""
    rng = random.Random(seed)
    teams, strength = _build_teams(rng)
    fixtures = _build_fixtures(teams, finished_gws, rng)
    events = _build_events(finished_gws)
    elements = _build_elements(teams, strength, finished_gws, rng)
    bootstrap = {
        "events": events,
        "teams": teams,
        "elements": elements,
        "element_types": [
            {"id": 1, "singular_name_short": "GKP", "squad_select": 2},
            {"id": 2, "singular_name_short": "DEF", "squad_select": 5},
            {"id": 3, "singular_name_short": "MID", "squad_select": 5},
            {"id": 4, "singular_name_short": "FWD", "squad_select": 3},
        ],
    }
    return bootstrap, fixtures


def _build_teams(rng):
    teams, strength = [], {}
    for i, (name, short) in enumerate(TEAM_NAMES, start=1):
        # Rank 1 is strongest; spread ratings the way FPL does (roughly 1000-1400).
        quality = 1.0 - (i - 1) / (len(TEAM_NAMES) - 1)   # 1.0 down to 0.0
        att = 1000 + quality * 350 + rng.uniform(-40, 40)
        dfn = 1000 + quality * 330 + rng.uniform(-40, 40)
        teams.append({
            "id": i, "code": 100 + i, "name": name, "short_name": short,
            "strength": 2 + round(quality * 3),
            "strength_overall_home": int(att + 30),
            "strength_overall_away": int(att),
            "strength_attack_home": int(att + 35),
            "strength_attack_away": int(att),
            "strength_defence_home": int(dfn + 30),
            "strength_defence_away": int(dfn),
        })
        strength[i] = quality
    return teams, strength


def _build_fixtures(teams, finished_gws, rng):
    ids = [t["id"] for t in teams]
    rounds = round_robin(len(ids))

    # The circle method fixes which teams meet, not who is at home. Choosing
    # orientation greedily — preferring to alternate each team's venue — avoids
    # the degenerate schedule where a club is away for nineteen games straight.
    last_venue: dict[int, str] = {}
    home_count: dict[int, int] = {}
    oriented = []
    for r, pairs in enumerate(rounds):
        round_fixtures = []
        for a, b in pairs:
            x, y = ids[a], ids[b]

            def cost(home, away):
                """Lower is better: penalise repeating a venue, then imbalance."""
                repeat = ((last_venue.get(home) == "H")
                          + (last_venue.get(away) == "a"))
                skew = abs(home_count.get(home, 0) + 1 - home_count.get(away, 0))
                return repeat * 10 + skew

            home, away = (x, y) if cost(x, y) <= cost(y, x) else (y, x)
            last_venue[home], last_venue[away] = "H", "a"
            home_count[home] = home_count.get(home, 0) + 1
            round_fixtures.append((home, away))
        oriented.append(round_fixtures)

    fixtures, fid = [], 1
    for half in range(2):
        for r, round_fixtures in enumerate(oriented):
            event = half * len(oriented) + r + 1
            for home, away in round_fixtures:
                if half:                      # reverse fixture
                    home, away = away, home
                finished = event <= finished_gws
                fixtures.append({
                    "id": fid, "event": event,
                    "kickoff_time": f"2026-08-{(event % 28) + 1:02d}T14:00:00Z",
                    "team_h": home, "team_a": away,
                    "team_h_score": rng.randint(0, 3) if finished else None,
                    "team_a_score": rng.randint(0, 3) if finished else None,
                    "team_h_difficulty": rng.randint(2, 5),
                    "team_a_difficulty": rng.randint(2, 5),
                    "finished": finished, "started": finished,
                })
                fid += 1
    return fixtures


def _build_events(finished_gws):
    events = []
    for gw in range(1, 39):
        events.append({
            "id": gw, "name": f"Gameweek {gw}",
            "deadline_time": f"2026-08-{(gw % 28) + 1:02d}T11:00:00Z",
            "is_current": gw == finished_gws,
            "is_next": gw == finished_gws + 1,
            "is_previous": gw == finished_gws - 1,
            "finished": gw <= finished_gws,
            "average_entry_score": 50 if gw <= finished_gws else 0,
            "highest_score": 120 if gw <= finished_gws else 0,
        })
    return events


def _price(position: str, quality: float, nailed: float, rng) -> int:
    """Cost in tenths of a million, in the same range as the real game."""
    floor, spread = {
        "GKP": (40, 20), "DEF": (40, 30), "MID": (45, 90), "FWD": (45, 105),
    }[position]
    value = floor + spread * (0.55 * quality + 0.45 * nailed) ** 1.6
    return int(round(value + rng.uniform(-2, 2)))


def _build_elements(teams, strength, finished_gws, rng):
    """Players whose stats are consistent with their club and their role."""
    elements, eid = [], 1
    for team in teams:
        quality = strength[team["id"]]
        for element_type, count in SQUAD_SHAPE:
            position = POSITION_OF[element_type]
            for slot in range(count):
                # Slot 0 is the nailed starter; later slots are squad filler.
                nailed = max(0.05, 1.0 - slot * (0.9 / max(1, count - 1)))
                starts = int(round(finished_gws * nailed))
                minutes = int(starts * 78 + rng.randint(0, 60) * (nailed > 0.4))
                nineties = max(minutes / 90.0, 0.01)
                base_xg = {"GKP": 0.0, "DEF": 0.05, "MID": 0.13, "FWD": 0.33}[position]
                base_xa = {"GKP": 0.01, "DEF": 0.06, "MID": 0.15, "FWD": 0.12}[position]
                skill = 0.5 + quality + nailed * 0.5
                xg = base_xg * skill * nineties * rng.uniform(0.7, 1.4)
                xa = base_xa * skill * nineties * rng.uniform(0.7, 1.4)
                xgc = (1.6 - quality * 0.8) * nineties * rng.uniform(0.85, 1.15)

                price = _price(position, quality, nailed, rng)
                goals = int(xg * rng.uniform(0.6, 1.4))
                assists = int(xa * rng.uniform(0.6, 1.4))
                points = int(minutes / 90 * 2 + goals * 5 + assists * 3)
                # A handful of players carry injury flags, as in the real data.
                flagged = eid % 37 == 0
                elements.append({
                    "id": eid, "code": 5000 + eid,
                    "first_name": f"Player{eid}", "second_name": team["short_name"],
                    "web_name": f"{team['short_name']}-{position}{slot + 1}",
                    "team": team["id"], "element_type": element_type,
                    "now_cost": price,
                    "status": "d" if flagged else "a",
                    "news": "Knock - 75% chance of playing" if flagged else "",
                    "chance_of_playing_next_round": 75 if flagged else None,
                    "minutes": minutes, "starts": starts,
                    "total_points": points,
                    "goals_scored": goals, "assists": assists,
                    "clean_sheets": int(nineties * 0.3),
                    "goals_conceded": int(xgc),
                    "own_goals": 0, "penalties_saved": 0, "penalties_missed": 0,
                    "yellow_cards": int(nineties * 0.15),
                    "red_cards": 0,
                    "saves": int(nineties * 2.8) if position == "GKP" else 0,
                    "bonus": int(nineties * 0.2 * skill),
                    "bps": int(nineties * 18 * skill),
                    # The real API returns these as strings.
                    "expected_goals": f"{xg:.2f}",
                    "expected_assists": f"{xa:.2f}",
                    "expected_goal_involvements": f"{xg + xa:.2f}",
                    "expected_goals_conceded": f"{xgc:.2f}",
                    "defensive_contribution": (
                        int(nineties * {"GKP": 0, "DEF": 1.1, "MID": 0.6,
                                        "FWD": 0.2}[position] * 2)),
                    "form": f"{points / max(1, finished_gws):.1f}",
                    "points_per_game": f"{points / max(1, starts or 1):.1f}",
                    "selected_by_percent": f"{max(0.1, nailed * quality * 40):.1f}",
                    "ep_next": f"{2 + quality * 3:.1f}",
                    "penalties_order": 1 if (position == "FWD" and slot == 0
                                             and quality > 0.5) else None,
                    "corners_and_indirect_freekicks_order": None,
                    "direct_freekicks_order": None,
                    "transfers_in_event": rng.randint(0, 50000),
                    "transfers_out_event": rng.randint(0, 50000),
                })
                eid += 1
    return elements


def build_picks(bootstrap, entry_id=1234567, event=11, bank=7, seed=3):
    """A legal 15-man squad: 2/5/5/3, at most 3 per club, inside the budget.

    Fills the most expensive slot it can still afford while leaving enough to
    complete the squad, so the result actually spends close to £100m and puts
    real budget pressure on the transfer search.
    """
    by_pos: dict[int, list] = {}
    for el in bootstrap["elements"]:
        by_pos.setdefault(el["element_type"], []).append(el)
    for pool in by_pos.values():
        pool.sort(key=lambda e: -e["now_cost"])

    need = {1: 2, 2: 5, 3: 5, 4: 3}
    cheapest = {pos: sorted(e["now_cost"] for e in pool)
                for pos, pool in by_pos.items()}

    def floor_cost(remaining):
        """Cheapest possible way to fill the slots still outstanding."""
        return sum(sum(cheapest[pos][:n]) for pos, n in remaining.items() if n)

    budget = 1000 - bank
    remaining = dict(need)
    counts: dict[int, int] = {}
    taken: set[int] = set()
    chosen = []

    for pos in (1, 2, 3, 4):
        for _ in range(need[pos]):
            remaining[pos] -= 1
            ceiling = budget - floor_cost(remaining)
            pick = next(
                (e for e in by_pos[pos]
                 if e["id"] not in taken
                 and counts.get(e["team"], 0) < 3
                 and e["now_cost"] <= ceiling),
                None,
            )
            if pick is None:   # cannot happen with a well-formed pool
                raise RuntimeError(f"no affordable player for position {pos}")
            taken.add(pick["id"])
            counts[pick["team"]] = counts.get(pick["team"], 0) + 1
            budget -= pick["now_cost"]
            chosen.append(pick)

    picks = [
        {"element": el["id"], "position": order,
         "multiplier": 1 if order <= 11 else 0,
         "is_captain": order == 1, "is_vice_captain": order == 2}
        for order, el in enumerate(chosen, start=1)
    ]
    return {
        "picks": picks,
        "entry_history": {"event": event, "bank": budget + bank,
                          "value": 1000 - bank, "points": 60},
    }


def build_entry(entry_id=1234567, event=10, bank=7):
    return {
        "id": entry_id, "name": "Test XI",
        "player_first_name": "Sam", "player_last_name": "Perry",
        "summary_overall_points": 620, "summary_overall_rank": 250_000,
        "last_deadline_bank": bank, "last_deadline_value": 1003,
        "current_event": event,
    }
