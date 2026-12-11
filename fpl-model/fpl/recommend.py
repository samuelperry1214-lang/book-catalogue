"""Turn projections into decisions: transfers, captaincy, starting XI."""
from __future__ import annotations

from dataclasses import dataclass, field

SQUAD_LIMITS = {"GKP": 2, "DEF": 5, "MID": 5, "FWD": 3}
MAX_PER_CLUB = 3
HIT_COST = 4.0

# Valid starting XI shapes: 1 keeper plus these outfield splits.
FORMATION_BOUNDS = {"DEF": (3, 5), "MID": (2, 5), "FWD": (1, 3)}


@dataclass
class Player:
    id: int
    name: str
    position: str
    team_id: int
    team: str
    price: float            # current cost, in millions
    ep_total: float         # projected points over the whole horizon
    ep_by_event: dict = field(default_factory=dict)
    status: str = "a"
    news: str = ""
    selected_by: float = 0.0
    sell_price: float | None = None   # only set for players you own
    fixtures: list = field(default_factory=list)

    @property
    def budget_value(self) -> float:
        """What selling this player frees up."""
        return self.sell_price if self.sell_price is not None else self.price

    def ep_next(self, event: int | None) -> float:
        if event is None:
            return self.ep_total
        return self.ep_by_event.get(event, 0.0)


def load_players(conn) -> dict[int, Player]:
    """All projected players, keyed by element id."""
    rows = conn.execute("""
        SELECT p.id, p.web_name, p.position, p.team_id, t.short_name AS team,
               p.now_cost, p.status, p.news, p.selected_by_percent
        FROM players p JOIN teams t ON t.id = p.team_id
    """).fetchall()
    players = {
        r["id"]: Player(
            id=r["id"], name=r["web_name"], position=r["position"],
            team_id=r["team_id"], team=r["team"], price=r["now_cost"] / 10.0,
            ep_total=0.0, status=r["status"], news=r["news"] or "",
            selected_by=r["selected_by_percent"] or 0.0,
        )
        for r in rows
    }

    for r in conn.execute("""
        SELECT pr.element, pr.event, pr.ep, pr.is_home, o.short_name AS opp,
               pr.xgf, pr.xga, pr.exp_minutes
        FROM projections pr JOIN teams o ON o.id = pr.opponent
        ORDER BY pr.event
    """):
        p = players.get(r["element"])
        if p is None:
            continue
        p.ep_total += r["ep"]
        p.ep_by_event[r["event"]] = p.ep_by_event.get(r["event"], 0.0) + r["ep"]
        p.fixtures.append({
            "event": r["event"],
            "opponent": r["opp"] + ("(H)" if r["is_home"] else "(a)"),
            "ep": r["ep"], "xgf": r["xgf"], "xga": r["xga"],
            "exp_minutes": r["exp_minutes"],
        })
    return players


def load_squad(conn, entry_id: int, event: int | None = None):
    """Your 15, plus bank and free transfers. Returns ``(picks, meta)``."""
    if event is None:
        row = conn.execute(
            "SELECT MAX(event) AS e FROM squad WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        event = row["e"] if row else None
    if event is None:
        return [], {}

    picks = conn.execute(
        "SELECT * FROM squad WHERE entry_id = ? AND event = ? ORDER BY position",
        (entry_id, event)
    ).fetchall()
    entry = conn.execute("SELECT * FROM entry WHERE id = ?", (entry_id,)).fetchone()
    meta = {
        "event": event,
        "bank": (entry["bank"] or 0) / 10.0 if entry else 0.0,
        "value": (entry["value"] or 0) / 10.0 if entry else 0.0,
        "free_transfers": (entry["free_transfers"] if entry and
                           entry["free_transfers"] is not None else 1),
        "name": entry["name"] if entry else None,
    }
    return picks, meta


def attach_squad(players: dict[int, Player], picks) -> list[Player]:
    """Mark owned players with their selling price and return the squad."""
    squad = []
    for pick in picks:
        p = players.get(pick["element"])
        if p is None:
            continue
        if pick["selling_price"] is not None:
            p.sell_price = pick["selling_price"] / 10.0
        squad.append(p)
    return squad


def club_counts(squad: list[Player]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for p in squad:
        counts[p.team_id] = counts.get(p.team_id, 0) + 1
    return counts


def _is_signable(p: Player, min_minutes: float) -> bool:
    """Filter out players nobody should be transferring in."""
    if p.status in ("u", "n"):
        return False
    if not p.ep_by_event:
        return False
    projected_minutes = sum(f["exp_minutes"] for f in p.fixtures) / len(p.fixtures)
    return projected_minutes >= min_minutes


def single_transfers(players, squad, bank, limit=20, min_minutes=25.0):
    """Every legal one-for-one swap, best projected gain first."""
    owned = {p.id for p in squad}
    counts = club_counts(squad)
    candidates = [p for p in players.values()
                  if p.id not in owned and _is_signable(p, min_minutes)]

    moves = []
    for out in squad:
        budget = out.budget_value + bank
        for inc in candidates:
            if inc.position != out.position or inc.price > budget + 1e-9:
                continue
            # Club limit, evaluated after the swap.
            if inc.team_id != out.team_id and counts.get(inc.team_id, 0) >= MAX_PER_CLUB:
                continue
            moves.append({
                "out": out, "in": inc,
                "gain": inc.ep_total - out.ep_total,
                "spend": inc.price - out.budget_value,
                "bank_after": budget - inc.price,
            })
    moves.sort(key=lambda m: m["gain"], reverse=True)
    return moves[:limit]


def double_transfers(players, squad, bank, pool=25, limit=10, min_minutes=25.0):
    """Best pair of transfers, built from the strongest single moves.

    Exhaustive search over all pairs is ~10^7 combinations; pairing the top
    singles finds the same answer in practice at a fraction of the cost.
    """
    singles = single_transfers(players, squad, bank, limit=pool,
                               min_minutes=min_minutes)
    counts = club_counts(squad)
    pairs = []
    for i, a in enumerate(singles):
        for b in singles[i + 1:]:
            if a["out"].id == b["out"].id or a["in"].id == b["in"].id:
                continue
            budget = (a["out"].budget_value + b["out"].budget_value + bank)
            if a["in"].price + b["in"].price > budget + 1e-9:
                continue
            # Recheck club limits with both moves applied at once.
            after = dict(counts)
            for mv in (a, b):
                after[mv["out"].team_id] = after.get(mv["out"].team_id, 0) - 1
            ok = True
            for mv in (a, b):
                after[mv["in"].team_id] = after.get(mv["in"].team_id, 0) + 1
                if after[mv["in"].team_id] > MAX_PER_CLUB:
                    ok = False
            if not ok:
                continue
            pairs.append({
                "moves": [a, b],
                "gain": a["gain"] + b["gain"],
                "bank_after": budget - a["in"].price - b["in"].price,
            })
    pairs.sort(key=lambda p: p["gain"], reverse=True)
    return pairs[:limit]


def recommend(conn, entry_id, event=None, max_transfers=2, limit=10,
              min_minutes=25.0):
    """Full recommendation: flags, best singles, best pair, hit verdicts."""
    players = load_players(conn)
    picks, meta = load_squad(conn, entry_id, event)
    squad = attach_squad(players, picks)
    if not squad:
        return {"error": "No squad loaded. Run `fpl fetch --entry <id>` first.",
                "meta": meta}

    bank = meta["bank"]
    free = meta["free_transfers"]

    singles = single_transfers(players, squad, bank, limit, min_minutes)
    result = {
        "meta": meta,
        "squad": sorted(squad, key=lambda p: (-p.ep_total,)),
        "flags": squad_flags(squad),
        "singles": singles,
        "pairs": [],
    }
    for move in singles:
        move["net_gain"] = move["gain"] - (0 if free >= 1 else HIT_COST)

    if max_transfers >= 2:
        pairs = double_transfers(players, squad, bank, limit=limit,
                                 min_minutes=min_minutes)
        for pair in pairs:
            hits = max(0, 2 - free)
            pair["hit"] = hits * HIT_COST
            pair["net_gain"] = pair["gain"] - pair["hit"]
        result["pairs"] = pairs
    return result


def squad_flags(squad: list[Player], bad_ep: float = 2.0) -> list[dict]:
    """Problems worth looking at: injuries, doubts, and dead weight."""
    flags = []
    for p in squad:
        if p.status in ("i", "s", "u", "n"):
            flags.append({"player": p, "kind": "unavailable",
                          "detail": p.news or f"status '{p.status}'"})
        elif p.status == "d":
            flags.append({"player": p, "kind": "doubtful",
                          "detail": p.news or "flagged"})
        elif p.ep_total < bad_ep:
            flags.append({"player": p, "kind": "low projection",
                          "detail": f"{p.ep_total:.1f} pts over the horizon"})
    return flags


def captain_options(conn, entry_id, event=None, top=5):
    """Best captain picks for a single gameweek, by projected points."""
    players = load_players(conn)
    picks, meta = load_squad(conn, entry_id, event)
    squad = attach_squad(players, picks)
    target = _first_projected_event(conn)
    ranked = sorted(squad, key=lambda p: -p.ep_next(target))
    return {"event": target, "options": ranked[:top]}


def _first_projected_event(conn):
    row = conn.execute("SELECT MIN(event) AS e FROM projections").fetchone()
    return row["e"] if row else None


def best_xi(conn, entry_id, event=None):
    """Highest-projected legal starting XI for a single gameweek."""
    players = load_players(conn)
    picks, meta = load_squad(conn, entry_id, event)
    squad = attach_squad(players, picks)
    target = _first_projected_event(conn)
    if not squad:
        return {"error": "No squad loaded.", "xi": [], "bench": []}

    by_pos: dict[str, list[Player]] = {}
    for p in squad:
        by_pos.setdefault(p.position, []).append(p)
    for group in by_pos.values():
        group.sort(key=lambda p: -p.ep_next(target))

    best, best_score = None, float("-inf")
    lo_d, hi_d = FORMATION_BOUNDS["DEF"]
    lo_m, hi_m = FORMATION_BOUNDS["MID"]
    lo_f, hi_f = FORMATION_BOUNDS["FWD"]
    for d in range(lo_d, hi_d + 1):
        for m in range(lo_m, hi_m + 1):
            f = 10 - d - m
            if not lo_f <= f <= hi_f:
                continue
            picked = (by_pos.get("GKP", [])[:1] + by_pos.get("DEF", [])[:d]
                      + by_pos.get("MID", [])[:m] + by_pos.get("FWD", [])[:f])
            if len(picked) != 11:
                continue
            score = sum(p.ep_next(target) for p in picked)
            if score > best_score:
                best, best_score = picked, score

    if best is None:
        return {"error": "Could not build a legal XI.", "xi": [], "bench": []}
    chosen = {p.id for p in best}
    bench = sorted((p for p in squad if p.id not in chosen),
                   key=lambda p: -p.ep_next(target))
    captain = max(best, key=lambda p: p.ep_next(target))
    return {"event": target, "xi": best, "bench": bench, "captain": captain,
            "projected": best_score + captain.ep_next(target)}
