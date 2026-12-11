"""Expected-points projection model.

The chain is:

1.  **Team ratings.** FPL's published attack/defence strengths give a prior;
    observed season xG (summed over a club's players) and xG conceded (taken
    from the club's most-used keeper) update it. The blend weight grows with
    matches played, so the model works in preseason and improves by December.
2.  **Fixture expected goals.** Those ratings turn each upcoming fixture into
    an xGF/xGA pair for both sides. This is what makes a run of fixtures good
    or bad, and it is strictly more granular than FPL's 1-5 FDR.
3.  **Player rates.** Per-90 goal, assist, save, bonus and defensive-
    contribution rates, shrunk toward positional priors so a player with 120
    minutes does not outrank a proven starter on a fluke.
4.  **Minutes.** Start probability and availability (injury/suspension flags),
    with a recovery ramp across the horizon.
5.  **Points.** Current scoring rules, including the defensive-contribution
    points introduced in 2025/26.

Every constant that encodes a judgement call is named and grouped at the top
so it can be argued with.
"""
from __future__ import annotations

import math

# --- league baselines -------------------------------------------------------
LEAGUE_GOALS_HOME = 1.55   # goals per match scored by the home side
LEAGUE_GOALS_AWAY = 1.25

# FPL strength ratings are compressed relative to reality; this spreads them.
STRENGTH_EXPONENT = 1.75
# Keep a single fixture's expected goals inside plausible bounds.
XG_FLOOR, XG_CEIL = 0.35, 3.60

# Matches of observed data needed before it outweighs the strength prior.
TEAM_SHRINK_MATCHES = 8.0
# Nineties of player data needed before observed rates outweigh the prior.
PLAYER_SHRINK_NINETIES = 6.0
# Matches needed before observed start rate outweighs the minutes-share prior.
START_SHRINK_MATCHES = 3.0

# --- scoring rules ----------------------------------------------------------
GOAL_POINTS = {"GKP": 6, "DEF": 6, "MID": 5, "FWD": 4}
ASSIST_POINTS = 3
CLEAN_SHEET_POINTS = {"GKP": 4, "DEF": 4, "MID": 1, "FWD": 0}
SAVES_PER_POINT = 3
# 2025/26: DEF need 10 CBIT, MID/FWD need 12 CBIRT, both worth 2 points.
DC_POINTS = 2
DC_THRESHOLD = {"GKP": None, "DEF": 10, "MID": 12, "FWD": 12}

# --- minutes ----------------------------------------------------------------
# A player who starts finishes 60 minutes most of the time, but not always.
P60_GIVEN_START = 0.85
# Weight on actual goals vs expected goals. xG predicts better; actual goals
# carry finishing skill and penalty duty.
XG_WEIGHT = 0.75
# Small durable edge for the nominated penalty taker, on top of their xG.
PEN_TAKER_XG90_BONUS = 0.03
# Per-gameweek recovery for flagged players across the horizon.
RECOVERY_PER_GW = {"d": 0.15, "i": 0.15, "s": 0.34, "u": 0.0, "n": 0.0}
# Assumed availability when a player is flagged but FPL gives no percentage.
DEFAULT_DOUBT = {"d": 0.75, "i": 0.25, "s": 0.0, "u": 0.0, "n": 0.0}

# --- per-90 priors by position ---------------------------------------------
PRIORS = {
    "GKP": {"xg": 0.005, "xa": 0.010, "bonus": 0.12, "saves": 2.70,
            "yellow": 0.05, "red": 0.004, "dc": 0.00},
    "DEF": {"xg": 0.045, "xa": 0.055, "bonus": 0.16, "saves": 0.0,
            "yellow": 0.16, "red": 0.010, "dc": 0.55},
    "MID": {"xg": 0.110, "xa": 0.120, "bonus": 0.18, "saves": 0.0,
            "yellow": 0.15, "red": 0.006, "dc": 0.30},
    "FWD": {"xg": 0.300, "xa": 0.110, "bonus": 0.22, "saves": 0.0,
            "yellow": 0.12, "red": 0.005, "dc": 0.12},
}

# Above this, `defensive_contribution` is read as raw CBIT/CBIRT events per 90
# rather than as points already earned. See `_dc_points_per_90`.
DC_POINTS_SCALE_MAX = 2.5


# --- small maths helpers ----------------------------------------------------
def poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def poisson_sf(threshold: int, lam: float) -> float:
    """P(X >= threshold)."""
    if threshold <= 0:
        return 1.0
    cdf = sum(poisson_pmf(k, lam) for k in range(threshold))
    return max(0.0, 1.0 - cdf)


def expected_conceded_penalty(xga: float, max_goals: int = 12) -> float:
    """Expected value of floor(goals_conceded / 2), the -1-per-2 deduction."""
    return sum(poisson_pmf(k, xga) * (k // 2) for k in range(max_goals + 1))


def shrink(total: float, sample: float, prior_rate: float, k: float) -> float:
    """Empirical-Bayes shrink of ``total/sample`` toward ``prior_rate``."""
    return (total + prior_rate * k) / (sample + k)


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


# --- team ratings -----------------------------------------------------------
def team_ratings(conn) -> dict:
    """Attack and defence indices per team, home and away. 1.0 = league average.

    A higher defence index means a *better* defence (concedes less).
    """
    teams = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM teams")}
    if not teams:
        return {}

    def mean(key):
        vals = [t[key] or 0 for t in teams.values()]
        return sum(vals) / len(vals) if vals else 1.0

    means = {k: mean(k) or 1.0 for k in (
        "strength_attack_home", "strength_attack_away",
        "strength_defence_home", "strength_defence_away")}

    # Observed season form, where we have any.
    observed = _observed_team_form(conn)
    obs_att = [v["xgf_per_match"] for v in observed.values() if v["matches"] > 0]
    obs_def = [v["xga_per_match"] for v in observed.values() if v["matches"] > 0]
    league_xgf = sum(obs_att) / len(obs_att) if obs_att else None
    league_xga = sum(obs_def) / len(obs_def) if obs_def else None

    ratings = {}
    for tid, t in teams.items():
        prior = {
            "att_home": (t["strength_attack_home"] or means["strength_attack_home"]) / means["strength_attack_home"],
            "att_away": (t["strength_attack_away"] or means["strength_attack_away"]) / means["strength_attack_away"],
            "def_home": (t["strength_defence_home"] or means["strength_defence_home"]) / means["strength_defence_home"],
            "def_away": (t["strength_defence_away"] or means["strength_defence_away"]) / means["strength_defence_away"],
        }
        obs = observed.get(tid, {"matches": 0, "xgf_per_match": 0, "xga_per_match": 0})
        matches = obs["matches"]
        w = matches / (matches + TEAM_SHRINK_MATCHES) if matches else 0.0

        if w > 0 and league_xgf and league_xga and obs["xga_per_match"] > 0:
            obs_att_idx = obs["xgf_per_match"] / league_xgf
            # Invert: conceding less than average is an index above 1.
            obs_def_idx = league_xga / obs["xga_per_match"]
        else:
            w, obs_att_idx, obs_def_idx = 0.0, 1.0, 1.0

        ratings[tid] = {
            "att_home": (1 - w) * prior["att_home"] + w * obs_att_idx,
            "att_away": (1 - w) * prior["att_away"] + w * obs_att_idx,
            "def_home": (1 - w) * prior["def_home"] + w * obs_def_idx,
            "def_away": (1 - w) * prior["def_away"] + w * obs_def_idx,
            "matches": matches,
            "obs_weight": w,
        }
    return ratings


def _observed_team_form(conn) -> dict:
    """Season xG for and against per team, from player-level data.

    Summing every player's ``expected_goals`` reconstructs the team's xG,
    because each shot is attributed to exactly one player. For xG conceded we
    use the club's most-used goalkeeper: their ``expected_goals_conceded`` is
    the team's, for as long as they were on the pitch.
    """
    out = {}
    matches = dict(conn.execute("""
        SELECT t.id, (
            SELECT COUNT(*) FROM fixtures f
            WHERE f.finished = 1 AND (f.team_h = t.id OR f.team_a = t.id)
        ) FROM teams t
    """).fetchall())

    xgf = dict(conn.execute("""
        SELECT team_id, COALESCE(SUM(expected_goals), 0) FROM players GROUP BY team_id
    """).fetchall())

    keepers = conn.execute("""
        SELECT team_id, expected_goals_conceded, minutes
        FROM players WHERE position = 'GKP' AND minutes > 0
    """).fetchall()
    best = {}
    for row in keepers:
        cur = best.get(row["team_id"])
        if cur is None or row["minutes"] > cur["minutes"]:
            best[row["team_id"]] = row

    for tid, played in matches.items():
        keeper = best.get(tid)
        if played > 0 and keeper and keeper["minutes"] > 0:
            xga_per_match = keeper["expected_goals_conceded"] / (keeper["minutes"] / 90.0)
        else:
            xga_per_match = 0.0
        out[tid] = {
            "matches": played,
            "xgf_per_match": (xgf.get(tid, 0.0) / played) if played else 0.0,
            "xga_per_match": xga_per_match,
        }
    return out


def fixture_expected_goals(ratings: dict, home_id: int, away_id: int):
    """Return ``(xg_home, xg_away)`` for one fixture."""
    h, a = ratings.get(home_id), ratings.get(away_id)
    if not h or not a:
        return LEAGUE_GOALS_HOME, LEAGUE_GOALS_AWAY
    xg_h = LEAGUE_GOALS_HOME * (h["att_home"] / a["def_away"]) ** STRENGTH_EXPONENT
    xg_a = LEAGUE_GOALS_AWAY * (a["att_away"] / h["def_home"]) ** STRENGTH_EXPONENT
    return clamp(xg_h, XG_FLOOR, XG_CEIL), clamp(xg_a, XG_FLOOR, XG_CEIL)


def team_baseline(ratings: dict, team_id: int):
    """A team's average xGF/xGA across a notional balanced season.

    Used to express one fixture as 'easier or harder than this team's normal',
    which is what scales a player's baseline scoring rate.
    """
    others = [t for t in ratings if t != team_id]
    if not others:
        return LEAGUE_GOALS_HOME, LEAGUE_GOALS_AWAY
    gf, ga = [], []
    for opp in others:
        h_gf, h_ga = fixture_expected_goals(ratings, team_id, opp)
        a_ga, a_gf = fixture_expected_goals(ratings, opp, team_id)
        gf += [h_gf, a_gf]
        ga += [h_ga, a_ga]
    return sum(gf) / len(gf), sum(ga) / len(ga)


# --- player rates -----------------------------------------------------------
START_MINUTES = 72.0   # average minutes for a player who starts
CAMEO_MINUTES = 22.0   # average minutes for a player brought off the bench
NEUTRAL_START_PROB = 0.5   # used in preseason, when nobody has played yet


def player_rates(player, team_matches: int) -> dict:
    """Per-90 scoring rates and a minutes model for one player.

    Rates are shrunk toward the positional prior, so a hot 90 minutes does not
    project like a season of evidence.
    """
    pos = player["position"]
    prior = PRIORS.get(pos, PRIORS["MID"])
    minutes = player["minutes"] or 0
    nineties = minutes / 90.0
    starts = player["starts"] or 0
    k = PLAYER_SHRINK_NINETIES

    xg90 = shrink(player["expected_goals"] or 0.0, nineties, prior["xg"], k)
    xa90 = shrink(player["expected_assists"] or 0.0, nineties, prior["xa"], k)
    g90_actual = shrink(player["goals_scored"] or 0, nineties, prior["xg"], k)
    a90_actual = shrink(player["assists"] or 0, nineties, prior["xa"], k)

    g90 = XG_WEIGHT * xg90 + (1 - XG_WEIGHT) * g90_actual
    a90 = XG_WEIGHT * xa90 + (1 - XG_WEIGHT) * a90_actual
    if player["penalties_order"] == 1:
        g90 += PEN_TAKER_XG90_BONUS

    # Minutes. Start rate is evidence; minutes share is the prior it shrinks to.
    if team_matches > 0:
        mins_share = clamp(minutes / (team_matches * 90.0), 0.0, 1.0)
        p_start = clamp(
            shrink(starts, team_matches, mins_share, START_SHRINK_MATCHES), 0.0, 1.0
        )
        # Minutes not explained by starts imply substitute appearances.
        residual = max(0.0, minutes - starts * START_MINUTES)
        bench_games = max(1.0, team_matches - starts)
        p_sub = clamp((residual / CAMEO_MINUTES) / bench_games, 0.0, 1.0 - p_start)
    else:
        p_start, p_sub = NEUTRAL_START_PROB, 0.0

    return {
        "g90": g90,
        "a90": a90,
        "saves90": shrink(player["saves"] or 0, nineties, prior["saves"], k),
        "bonus90": shrink(player["bonus"] or 0, nineties, prior["bonus"], k),
        "dc90": shrink(player["defensive_contribution"] or 0.0, nineties, prior["dc"], k),
        "yellow90": shrink(player["yellow_cards"] or 0, nineties, prior["yellow"], k),
        "red90": shrink(player["red_cards"] or 0, nineties, prior["red"], k),
        "p_start": p_start,
        "p_appear": clamp(p_start + p_sub, 0.0, 1.0),
        "exp_minutes": p_start * START_MINUTES + p_sub * CAMEO_MINUTES,
    }


def availability(status: str, chance, gw_offset: int) -> float:
    """Probability the player is available, ``gw_offset`` gameweeks from now.

    Flagged players are assumed to recover gradually across the horizon; a
    knock that rules someone out of the next match usually does not rule them
    out of the one after next.
    """
    if status == "a":
        return 1.0
    base = (chance / 100.0) if chance is not None else DEFAULT_DOUBT.get(status, 0.5)
    return clamp(base + RECOVERY_PER_GW.get(status, 0.0) * gw_offset, 0.0, 1.0)


def dc_points_per_90(position: str, dc90: float) -> float:
    """Expected defensive-contribution points per 90.

    The API's ``defensive_contribution`` field has been published both as
    points already earned and as a raw count of qualifying actions. Values
    small enough to be points are taken at face value; larger ones are treated
    as an action rate and run through the positional threshold.
    """
    threshold = DC_THRESHOLD.get(position)
    if not threshold or dc90 <= 0:
        return 0.0
    if dc90 <= DC_POINTS_SCALE_MAX:
        return dc90
    return DC_POINTS * poisson_sf(threshold, dc90)


def expected_points(player, rates, xgf, xga, team_gf_avg, team_ga_avg,
                    gw_offset=0) -> float:
    """Expected FPL points for one player in one fixture."""
    pos = player["position"]
    att_factor = (xgf / team_gf_avg) if team_gf_avg else 1.0
    def_factor = (xga / team_ga_avg) if team_ga_avg else 1.0

    avail = availability(player["status"], player["chance_of_playing_next_round"],
                         gw_offset)
    if avail <= 0:
        return 0.0

    nineties = avail * rates["exp_minutes"] / 90.0
    p60 = avail * rates["p_start"] * P60_GIVEN_START
    p_play = avail * rates["p_appear"]

    ep = 2.0 * p60 + 1.0 * max(0.0, p_play - p60)                 # appearance
    ep += rates["g90"] * nineties * att_factor * GOAL_POINTS[pos]  # goals
    ep += rates["a90"] * nineties * att_factor * ASSIST_POINTS     # assists

    cs_points = CLEAN_SHEET_POINTS.get(pos, 0)
    if cs_points:
        ep += math.exp(-xga) * p60 * cs_points
    if pos in ("GKP", "DEF"):
        ep -= expected_conceded_penalty(xga) * p60
    if pos == "GKP":
        ep += rates["saves90"] * nineties * def_factor / SAVES_PER_POINT

    ep += dc_points_per_90(pos, rates["dc90"]) * nineties
    # Bonus tracks team performance, but only partly.
    ep += rates["bonus90"] * nineties * (0.5 + 0.5 * att_factor)
    ep -= (rates["yellow90"] + 3.0 * rates["red90"]) * nineties
    return ep


# --- driver -----------------------------------------------------------------
def next_event(conn) -> int | None:
    row = conn.execute(
        "SELECT id FROM gameweeks WHERE is_next = 1 ORDER BY id LIMIT 1"
    ).fetchone()
    if row:
        return row["id"]
    row = conn.execute(
        "SELECT id FROM gameweeks WHERE finished = 0 ORDER BY id LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def project(conn, horizon: int = 5, start_event: int | None = None) -> int:
    """Populate the ``projections`` table for the next ``horizon`` gameweeks.

    Blanks and double gameweeks fall out for free: the model iterates fixtures,
    not gameweeks, so a club with no fixture contributes nothing and a club
    with two contributes twice.
    """
    start = start_event if start_event is not None else next_event(conn)
    if start is None:
        return 0
    end = start + horizon - 1

    ratings = team_ratings(conn)
    baselines = {tid: team_baseline(ratings, tid) for tid in ratings}
    team_matches = dict(conn.execute("""
        SELECT t.id, (
            SELECT COUNT(*) FROM fixtures f
            WHERE f.finished = 1 AND (f.team_h = t.id OR f.team_a = t.id)
        ) FROM teams t
    """).fetchall())

    fixtures = conn.execute(
        "SELECT * FROM fixtures WHERE event BETWEEN ? AND ? AND finished = 0 "
        "ORDER BY event, id", (start, end)
    ).fetchall()
    by_team: dict[int, list] = {}
    for f in fixtures:
        by_team.setdefault(f["team_h"], []).append((f, True))
        by_team.setdefault(f["team_a"], []).append((f, False))

    players = conn.execute("SELECT * FROM players").fetchall()
    rows = []
    for p in players:
        tid = p["team_id"]
        if tid not in by_team:
            continue
        rates = player_rates(p, team_matches.get(tid, 0))
        gf_avg, ga_avg = baselines.get(tid, (LEAGUE_GOALS_HOME, LEAGUE_GOALS_AWAY))
        for fixture, is_home in by_team[tid]:
            xg_h, xg_a = fixture_expected_goals(
                ratings, fixture["team_h"], fixture["team_a"])
            xgf, xga = (xg_h, xg_a) if is_home else (xg_a, xg_h)
            opponent = fixture["team_a"] if is_home else fixture["team_h"]
            offset = (fixture["event"] or start) - start
            ep = expected_points(p, rates, xgf, xga, gf_avg, ga_avg, offset)
            avail = availability(
                p["status"], p["chance_of_playing_next_round"], offset)
            rows.append((
                p["id"], fixture["id"], fixture["event"], opponent, int(is_home),
                xgf, xga, rates["p_start"] * avail,
                rates["exp_minutes"] * avail, ep,
            ))

    conn.execute("DELETE FROM projections")
    conn.executemany(
        "INSERT INTO projections(element, fixture, event, opponent, is_home, "
        "xgf, xga, p_start, exp_minutes, ep) VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    from . import db as _db
    _db.set_meta(conn, "projection_start_event", start)
    _db.set_meta(conn, "projection_horizon", horizon)
    conn.commit()
    return len(rows)


def totals(conn) -> dict:
    """Total projected points per player over the whole projected horizon."""
    return {
        r["element"]: r["ep"]
        for r in conn.execute(
            "SELECT element, SUM(ep) AS ep FROM projections GROUP BY element")
    }
