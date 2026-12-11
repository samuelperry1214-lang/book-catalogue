"""SQLite storage for FPL data.

One file, one season. Everything the model needs lives here so that the
database can be copied around (or committed) and queried without network
access.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

DEFAULT_DB = Path("fpl.db")

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS teams (
    id                     INTEGER PRIMARY KEY,
    code                   INTEGER,
    name                   TEXT,
    short_name             TEXT,
    strength               INTEGER,
    strength_overall_home  INTEGER,
    strength_overall_away  INTEGER,
    strength_attack_home   INTEGER,
    strength_attack_away   INTEGER,
    strength_defence_home  INTEGER,
    strength_defence_away  INTEGER
);

CREATE TABLE IF NOT EXISTS gameweeks (
    id                  INTEGER PRIMARY KEY,
    name                TEXT,
    deadline_time       TEXT,
    is_current          INTEGER,
    is_next             INTEGER,
    is_previous         INTEGER,
    finished            INTEGER,
    average_entry_score INTEGER,
    highest_score       INTEGER
);

CREATE TABLE IF NOT EXISTS players (
    id            INTEGER PRIMARY KEY,
    code          INTEGER,
    web_name      TEXT,
    first_name    TEXT,
    second_name   TEXT,
    team_id       INTEGER REFERENCES teams(id),
    position      TEXT,          -- GKP / DEF / MID / FWD
    now_cost      INTEGER,       -- tenths of a million
    status        TEXT,          -- a=available d=doubtful i=injured s=susp u=unavailable n=not in squad
    news          TEXT,
    chance_of_playing_next_round INTEGER,

    minutes       INTEGER,
    starts        INTEGER,
    total_points  INTEGER,
    goals_scored  INTEGER,
    assists       INTEGER,
    clean_sheets  INTEGER,
    goals_conceded INTEGER,
    own_goals     INTEGER,
    penalties_saved   INTEGER,
    penalties_missed  INTEGER,
    yellow_cards  INTEGER,
    red_cards     INTEGER,
    saves         INTEGER,
    bonus         INTEGER,
    bps           INTEGER,

    expected_goals             REAL,
    expected_assists           REAL,
    expected_goal_involvements REAL,
    expected_goals_conceded    REAL,
    defensive_contribution     REAL,

    form                REAL,
    points_per_game     REAL,
    selected_by_percent REAL,
    ep_next             REAL,

    penalties_order                      INTEGER,
    corners_and_indirect_freekicks_order INTEGER,
    direct_freekicks_order               INTEGER,

    transfers_in_event  INTEGER,
    transfers_out_event INTEGER
);

CREATE INDEX IF NOT EXISTS players_team_idx ON players(team_id);
CREATE INDEX IF NOT EXISTS players_pos_idx  ON players(position);

CREATE TABLE IF NOT EXISTS fixtures (
    id                INTEGER PRIMARY KEY,
    event             INTEGER,
    kickoff_time      TEXT,
    team_h            INTEGER REFERENCES teams(id),
    team_a            INTEGER REFERENCES teams(id),
    team_h_score      INTEGER,
    team_a_score      INTEGER,
    team_h_difficulty INTEGER,
    team_a_difficulty INTEGER,
    finished          INTEGER,
    started           INTEGER
);

CREATE INDEX IF NOT EXISTS fixtures_event_idx ON fixtures(event);

CREATE TABLE IF NOT EXISTS entry (
    id                     INTEGER PRIMARY KEY,
    name                   TEXT,
    player_name            TEXT,
    summary_overall_points INTEGER,
    summary_overall_rank   INTEGER,
    bank                   INTEGER,   -- tenths of a million
    value                  INTEGER,
    event                  INTEGER,   -- gameweek the squad snapshot came from
    free_transfers         INTEGER
);

CREATE TABLE IF NOT EXISTS squad (
    entry_id       INTEGER,
    event          INTEGER,
    element        INTEGER REFERENCES players(id),
    position       INTEGER,   -- 1..15, 1..11 are the starting XI
    multiplier     INTEGER,
    is_captain     INTEGER,
    is_vice_captain INTEGER,
    purchase_price INTEGER,
    selling_price  INTEGER,
    PRIMARY KEY (entry_id, event, element)
);

CREATE TABLE IF NOT EXISTS projections (
    element   INTEGER REFERENCES players(id),
    fixture   INTEGER REFERENCES fixtures(id),
    event     INTEGER,
    opponent  INTEGER,
    is_home   INTEGER,
    xgf       REAL,   -- expected goals for the player's team in this fixture
    xga       REAL,   -- expected goals against
    p_start   REAL,
    exp_minutes REAL,
    ep        REAL,   -- expected FPL points from this fixture
    PRIMARY KEY (element, fixture)
);

CREATE TABLE IF NOT EXISTS snapshots (
    endpoint   TEXT PRIMARY KEY,
    fetched_at TEXT,
    payload    TEXT
);
"""

# Convenience views. Recreated on every connect so schema changes take effect.
VIEWS = """
DROP VIEW IF EXISTS v_players;
CREATE VIEW v_players AS
SELECT p.id, p.web_name, p.position, t.short_name AS team,
       p.now_cost / 10.0 AS price, p.status, p.total_points, p.form,
       p.points_per_game, p.selected_by_percent, p.minutes,
       p.expected_goals, p.expected_assists, p.news
FROM players p JOIN teams t ON t.id = p.team_id;

DROP VIEW IF EXISTS v_projections;
CREATE VIEW v_projections AS
SELECT pr.element, p.web_name, p.position, t.short_name AS team,
       p.now_cost / 10.0 AS price,
       pr.event, o.short_name AS opponent,
       CASE pr.is_home WHEN 1 THEN 'H' ELSE 'A' END AS venue,
       ROUND(pr.xgf, 2) AS xgf, ROUND(pr.xga, 2) AS xga,
       ROUND(pr.exp_minutes) AS exp_mins, ROUND(pr.ep, 2) AS ep
FROM projections pr
JOIN players p ON p.id = pr.element
JOIN teams   t ON t.id = p.team_id
JOIN teams   o ON o.id = pr.opponent;

DROP VIEW IF EXISTS v_squad;
CREATE VIEW v_squad AS
SELECT s.entry_id, s.event, s.position AS slot, p.web_name, p.position,
       t.short_name AS team, p.now_cost / 10.0 AS price,
       s.selling_price / 10.0 AS sell, s.is_captain, s.multiplier, p.status, p.news
FROM squad s
JOIN players p ON p.id = s.element
JOIN teams   t ON t.id = p.team_id;
"""


def connect(path=DEFAULT_DB) -> sqlite3.Connection:
    """Open (creating if needed) the FPL database."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    conn.executescript(VIEWS)
    return conn


def set_meta(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )


def get_meta(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def upsert(conn, table: str, rows, columns) -> int:
    """Insert-or-replace ``rows`` (dicts) into ``table`` for the given columns."""
    rows = list(rows)
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in columns)
    sql = (
        f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "
        f"VALUES ({placeholders})"
    )
    conn.executemany(sql, [[r.get(c) for c in columns] for r in rows])
    return len(rows)
