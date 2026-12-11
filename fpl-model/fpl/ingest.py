"""Turn raw FPL API payloads into database rows."""
from __future__ import annotations

from . import db

POSITIONS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}

TEAM_COLS = [
    "id", "code", "name", "short_name", "strength",
    "strength_overall_home", "strength_overall_away",
    "strength_attack_home", "strength_attack_away",
    "strength_defence_home", "strength_defence_away",
]

GW_COLS = [
    "id", "name", "deadline_time", "is_current", "is_next", "is_previous",
    "finished", "average_entry_score", "highest_score",
]

PLAYER_COLS = [
    "id", "code", "web_name", "first_name", "second_name", "team_id", "position",
    "now_cost", "status", "news", "chance_of_playing_next_round",
    "minutes", "starts", "total_points", "goals_scored", "assists",
    "clean_sheets", "goals_conceded", "own_goals", "penalties_saved",
    "penalties_missed", "yellow_cards", "red_cards", "saves", "bonus", "bps",
    "expected_goals", "expected_assists", "expected_goal_involvements",
    "expected_goals_conceded", "defensive_contribution",
    "form", "points_per_game", "selected_by_percent", "ep_next",
    "penalties_order", "corners_and_indirect_freekicks_order",
    "direct_freekicks_order", "transfers_in_event", "transfers_out_event",
]

FIXTURE_COLS = [
    "id", "event", "kickoff_time", "team_h", "team_a",
    "team_h_score", "team_a_score", "team_h_difficulty", "team_a_difficulty",
    "finished", "started",
]


def _num(value, default=0.0):
    """FPL returns most numeric fields as strings, and nulls for 'no data'."""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _player_row(el: dict) -> dict:
    row = {
        "id": el["id"],
        "code": el.get("code"),
        "web_name": el.get("web_name"),
        "first_name": el.get("first_name"),
        "second_name": el.get("second_name"),
        "team_id": el.get("team"),
        "position": POSITIONS.get(el.get("element_type"), "UNK"),
        "now_cost": el.get("now_cost"),
        "status": el.get("status"),
        "news": el.get("news") or "",
        # null here means "no doubt has been flagged", i.e. fully available.
        "chance_of_playing_next_round": el.get("chance_of_playing_next_round"),
    }
    for key in (
        "minutes", "starts", "total_points", "goals_scored", "assists",
        "clean_sheets", "goals_conceded", "own_goals", "penalties_saved",
        "penalties_missed", "yellow_cards", "red_cards", "saves", "bonus", "bps",
        "transfers_in_event", "transfers_out_event",
    ):
        row[key] = int(_num(el.get(key)))
    for key in (
        "expected_goals", "expected_assists", "expected_goal_involvements",
        "expected_goals_conceded", "defensive_contribution",
        "form", "points_per_game", "selected_by_percent", "ep_next",
    ):
        row[key] = _num(el.get(key))
    for key in (
        "penalties_order", "corners_and_indirect_freekicks_order",
        "direct_freekicks_order",
    ):
        value = el.get(key)
        row[key] = int(value) if value is not None else None
    return row


def load_bootstrap(conn, payload: dict) -> dict:
    """Load teams, gameweeks and players. Returns row counts."""
    teams = [{c: t.get(c) for c in TEAM_COLS} for t in payload["teams"]]
    gws = [{c: int(_num(g.get(c))) if c not in ("name", "deadline_time")
            else g.get(c) for c in GW_COLS} for g in payload["events"]]
    players = [_player_row(e) for e in payload["elements"]]

    counts = {
        "teams": db.upsert(conn, "teams", teams, TEAM_COLS),
        "gameweeks": db.upsert(conn, "gameweeks", gws, GW_COLS),
        "players": db.upsert(conn, "players", players, PLAYER_COLS),
    }
    current = next((g["id"] for g in payload["events"] if g.get("is_current")), None)
    nxt = next((g["id"] for g in payload["events"] if g.get("is_next")), None)
    db.set_meta(conn, "current_event", current)
    db.set_meta(conn, "next_event", nxt)
    conn.commit()
    return counts


def load_fixtures(conn, payload: list) -> int:
    rows = [{c: f.get(c) for c in FIXTURE_COLS} for f in payload]
    n = db.upsert(conn, "fixtures", rows, FIXTURE_COLS)
    conn.commit()
    return n


def load_entry(conn, entry_payload: dict, event: int | None = None,
               free_transfers: int | None = None) -> None:
    row = {
        "id": entry_payload["id"],
        "name": entry_payload.get("name"),
        "player_name": " ".join(
            filter(None, [entry_payload.get("player_first_name"),
                          entry_payload.get("player_last_name")])
        ),
        "summary_overall_points": entry_payload.get("summary_overall_points"),
        "summary_overall_rank": entry_payload.get("summary_overall_rank"),
        "bank": entry_payload.get("last_deadline_bank"),
        "value": entry_payload.get("last_deadline_value"),
        "event": event if event is not None else entry_payload.get("current_event"),
        "free_transfers": free_transfers,
    }
    db.upsert(conn, "entry", [row], list(row.keys()))
    db.set_meta(conn, "entry_id", entry_payload["id"])
    conn.commit()


def load_picks(conn, entry_id: int, event: int, payload: dict) -> int:
    """Load a squad snapshot from either ``entry/../picks/`` or ``my-team/``.

    Only ``my-team/`` carries purchase and selling prices; for the public
    endpoint we fall back to the player's current price, which is what you
    would pay to buy them back.
    """
    picks = payload.get("picks", [])
    rows = []
    for p in picks:
        rows.append({
            "entry_id": entry_id,
            "event": event,
            "element": p["element"],
            "position": p.get("position"),
            "multiplier": p.get("multiplier", 1),
            "is_captain": int(bool(p.get("is_captain"))),
            "is_vice_captain": int(bool(p.get("is_vice_captain"))),
            "purchase_price": p.get("purchase_price"),
            "selling_price": p.get("selling_price"),
        })

    # Fill missing selling prices from current cost.
    missing = [r["element"] for r in rows if r["selling_price"] is None]
    if missing:
        qmarks = ",".join("?" for _ in missing)
        costs = dict(conn.execute(
            f"SELECT id, now_cost FROM players WHERE id IN ({qmarks})", missing
        ).fetchall())
        for r in rows:
            if r["selling_price"] is None:
                r["selling_price"] = costs.get(r["element"])

    cols = ["entry_id", "event", "element", "position", "multiplier",
            "is_captain", "is_vice_captain", "purchase_price", "selling_price"]
    conn.execute("DELETE FROM squad WHERE entry_id = ? AND event = ?", (entry_id, event))
    n = db.upsert(conn, "squad", rows, cols)

    # my-team/ also tells us the bank and how many free transfers we have.
    transfers = payload.get("transfers") or {}
    history = payload.get("entry_history") or {}
    bank = transfers.get("bank", history.get("bank"))
    value = transfers.get("value", history.get("value"))
    limit = transfers.get("limit")
    if bank is not None:
        conn.execute("UPDATE entry SET bank = ?, event = ? WHERE id = ?",
                     (bank, event, entry_id))
    if value is not None:
        conn.execute("UPDATE entry SET value = ? WHERE id = ?", (value, entry_id))
    if limit is not None:
        conn.execute("UPDATE entry SET free_transfers = ? WHERE id = ?",
                     (limit, entry_id))
    conn.commit()
    return n
