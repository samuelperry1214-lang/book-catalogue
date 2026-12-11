"""Command line interface.

    python -m fpl fetch --entry 1234567     # pull the API into fpl.db
    python -m fpl recommend                 # what to do this week
    python -m fpl sql "SELECT ..."          # poke at the data yourself
"""
from __future__ import annotations

import argparse
import json
import sys

from . import api, db, ingest, model, recommend as rec


# --- output helpers ---------------------------------------------------------
def table(rows, headers) -> str:
    if not rows:
        return "  (nothing to show)"
    rows = [[("" if c is None else str(c)) for c in row] for row in rows]
    widths = [max(len(str(h)), *(len(r[i]) for r in rows))
              for i, h in enumerate(headers)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    sep = "  ".join("-" * w for w in widths)
    body = "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)) for r in rows)
    return f"{line}\n{sep}\n{body}"


def money(value) -> str:
    return f"£{value:.1f}m"


def fixture_summary(player, limit=5) -> str:
    return " ".join(f["opponent"] for f in player.fixtures[:limit])


# --- commands ---------------------------------------------------------------
def cmd_fetch(args, conn):
    client = api.FplApi(cookie=args.cookie)

    print("Fetching bootstrap-static…")
    boot = client.bootstrap()
    api.save_snapshot(conn, "bootstrap-static", boot)
    counts = ingest.load_bootstrap(conn, boot)
    print(f"  {counts['teams']} teams, {counts['players']} players, "
          f"{counts['gameweeks']} gameweeks")

    print("Fetching fixtures…")
    fixtures = client.fixtures()
    api.save_snapshot(conn, "fixtures", fixtures)
    print(f"  {ingest.load_fixtures(conn, fixtures)} fixtures")

    entry_id = args.entry or db.get_meta(conn, "entry_id")
    if entry_id:
        _fetch_squad(client, conn, int(entry_id), args.cookie)
    else:
        print("No entry id given — skipping squad. "
              "Pass --entry <id> to load your team.")

    n = model.project(conn, horizon=args.horizon)
    print(f"Projected {n} player-fixtures over the next {args.horizon} gameweeks.")


def _fetch_squad(client, conn, entry_id: int, cookie: str | None):
    print(f"Fetching entry {entry_id}…")
    entry = client.entry(entry_id)
    api.save_snapshot(conn, f"entry-{entry_id}", entry)
    ingest.load_entry(conn, entry)

    event = model.next_event(conn) or entry.get("current_event")
    if cookie:
        # The authenticated view is worth having: real selling prices and the
        # true free-transfer count, neither of which is public.
        try:
            team = client.my_team(entry_id)
            api.save_snapshot(conn, f"my-team-{entry_id}", team)
            n = ingest.load_picks(conn, entry_id, event, team)
            print(f"  {n} picks (authenticated: selling prices + free transfers)")
            return
        except api.FplError as exc:
            print(f"  my-team/ failed ({exc}); falling back to public picks.")

    source_event = (entry.get("current_event")
                    or (event - 1 if event else None))
    if not source_event:
        print("  No completed gameweek yet — squad not loaded.")
        return
    picks = client.entry_picks(entry_id, source_event)
    api.save_snapshot(conn, f"picks-{entry_id}-{source_event}", picks)
    n = ingest.load_picks(conn, entry_id, event or source_event, picks)
    print(f"  {n} picks from GW{source_event} "
          "(selling prices estimated at current cost)")


def cmd_reload(args, conn):
    """Rebuild the database from stored snapshots, without touching the network."""
    boot = api.load_snapshot(conn, "bootstrap-static")
    fixtures = api.load_snapshot(conn, "fixtures")
    if not boot or not fixtures:
        sys.exit("No snapshots stored. Run `fetch` at least once first.")
    ingest.load_bootstrap(conn, boot)
    ingest.load_fixtures(conn, fixtures)
    n = model.project(conn, horizon=args.horizon)
    print(f"Reloaded from snapshots; projected {n} player-fixtures.")


def cmd_project(args, conn):
    n = model.project(conn, horizon=args.horizon, start_event=args.start)
    start = db.get_meta(conn, "projection_start_event")
    print(f"Projected {n} player-fixtures from GW{start}, "
          f"horizon {args.horizon}.")


def cmd_players(args, conn):
    players = rec.load_players(conn)
    owned = {r["element"] for r in conn.execute("SELECT element FROM squad")}
    rows = []
    for p in sorted(players.values(), key=lambda x: -x.ep_total):
        if args.position and p.position != args.position.upper():
            continue
        if args.max_price and p.price > args.max_price:
            continue
        if args.team and p.team.upper() != args.team.upper():
            continue
        if args.exclude_owned and p.id in owned:
            continue
        if not p.fixtures:
            continue
        rows.append([
            p.name, p.position, p.team, money(p.price),
            f"{p.ep_total:.1f}", f"{p.ep_total / p.price:.2f}",
            f"{p.selected_by:.1f}%", p.status,
            fixture_summary(p),
        ])
        if len(rows) >= args.limit:
            break
    print(table(rows, ["Player", "Pos", "Team", "Price", "EP", "EP/£m",
                       "Owned", "St", "Fixtures"]))


def cmd_fixtures(args, conn):
    ratings = model.team_ratings(conn)
    start = db.get_meta(conn, "projection_start_event") or model.next_event(conn)
    if start is None:
        sys.exit("No upcoming gameweeks found.")
    end = start + args.horizon - 1
    teams = {r["id"]: r["short_name"] for r in conn.execute("SELECT * FROM teams")}

    rows = []
    for tid, short in sorted(teams.items(), key=lambda kv: kv[1]):
        cells, net = [], 0.0
        for event in range(start, end + 1):
            fixtures = conn.execute(
                "SELECT * FROM fixtures WHERE event = ? AND (team_h = ? OR team_a = ?)",
                (event, tid, tid)).fetchall()
            if not fixtures:
                cells.append("-")
                continue
            parts = []
            for f in fixtures:
                home = f["team_h"] == tid
                opp = f["team_a"] if home else f["team_h"]
                xg_h, xg_a = model.fixture_expected_goals(
                    ratings, f["team_h"], f["team_a"])
                xgf, xga = (xg_h, xg_a) if home else (xg_a, xg_h)
                net += xgf - xga
                label = teams[opp] + ("(H)" if home else "(a)")
                parts.append(f"{label} {xgf:.1f}-{xga:.1f}")
            cells.append(" + ".join(parts))
        rows.append([short] + cells + [f"{net:+.2f}"])

    rows.sort(key=lambda r: float(r[-1]), reverse=True)
    headers = ["Team"] + [f"GW{e}" for e in range(start, end + 1)] + ["Net xG"]
    print(table(rows, headers))


def cmd_squad(args, conn):
    entry_id = args.entry or db.get_meta(conn, "entry_id")
    if not entry_id:
        sys.exit("No entry id. Run `fetch --entry <id>` first.")
    players = rec.load_players(conn)
    picks, meta = rec.load_squad(conn, int(entry_id))
    squad = rec.attach_squad(players, picks)
    if not squad:
        sys.exit("No squad stored for that entry.")

    print(f"{meta.get('name') or 'Squad'} — GW{meta['event']} · "
          f"{money(meta['bank'])} in the bank · "
          f"{meta['free_transfers']} free transfer(s)\n")
    order = {"GKP": 0, "DEF": 1, "MID": 2, "FWD": 3}
    rows = [[p.name, p.position, p.team, money(p.price), money(p.budget_value),
             f"{p.ep_total:.1f}", p.status, fixture_summary(p)]
            for p in sorted(squad, key=lambda p: (order.get(p.position, 9),
                                                  -p.ep_total))]
    print(table(rows, ["Player", "Pos", "Team", "Price", "Sell", "EP",
                       "St", "Fixtures"]))
    print(f"\nSquad projected total: "
          f"{sum(p.ep_total for p in squad):.1f} pts over the horizon")


def cmd_recommend(args, conn):
    entry_id = args.entry or db.get_meta(conn, "entry_id")
    if not entry_id:
        sys.exit("No entry id. Run `fetch --entry <id>` first.")
    result = rec.recommend(conn, int(entry_id), max_transfers=args.transfers,
                           limit=args.limit, min_minutes=args.min_minutes)
    if "error" in result:
        sys.exit(result["error"])

    meta = result["meta"]
    horizon = db.get_meta(conn, "projection_horizon", 5)
    print(f"{meta.get('name') or 'Squad'} — GW{meta['event']} · "
          f"{money(meta['bank'])} ITB · {meta['free_transfers']} FT · "
          f"projections over the next {horizon} gameweeks\n")

    if result["flags"]:
        print("Squad problems")
        print(table([[f["player"].name, f["player"].team, f["kind"],
                      (f["detail"] or "")[:60]] for f in result["flags"]],
                    ["Player", "Team", "Issue", "Detail"]))
        print()

    print("Best single transfers")
    print(table([[
        m["out"].name, f"{m['out'].ep_total:.1f}",
        m["in"].name, m["in"].team, money(m["in"].price),
        f"{m['in'].ep_total:.1f}", f"{m['gain']:+.1f}",
        money(m["bank_after"]), fixture_summary(m["in"]),
    ] for m in result["singles"]],
        ["Out", "EP", "In", "Team", "Price", "EP", "Gain", "ITB", "Fixtures"]))

    if result["pairs"]:
        print("\nBest pairs of transfers")
        rows = []
        for pair in result["pairs"]:
            a, b = pair["moves"]
            rows.append([
                f"{a['out'].name} → {a['in'].name}",
                f"{b['out'].name} → {b['in'].name}",
                f"{pair['gain']:+.1f}",
                f"-{pair['hit']:.0f}" if pair["hit"] else "0",
                f"{pair['net_gain']:+.1f}",
                money(pair["bank_after"]),
            ])
        print(table(rows, ["Move 1", "Move 2", "Gain", "Hit", "Net", "ITB"]))
        best_single = result["singles"][0]["gain"] if result["singles"] else 0.0
        best_pair = result["pairs"][0]["net_gain"]
        verdict = ("taking the hit looks worth it"
                   if best_pair > best_single else
                   "the single transfer is better — don't take the hit")
        print(f"\nVerdict: {verdict} "
              f"(1 transfer {best_single:+.1f} vs 2 transfers {best_pair:+.1f} net)")


def cmd_captain(args, conn):
    entry_id = args.entry or db.get_meta(conn, "entry_id")
    if not entry_id:
        sys.exit("No entry id. Run `fetch --entry <id>` first.")
    result = rec.captain_options(conn, int(entry_id), top=args.limit)
    print(f"Captain options for GW{result['event']}\n")
    print(table([[p.name, p.team, f"{p.ep_next(result['event']):.2f}",
                  f"{p.ep_next(result['event']) * 2:.2f}",
                  fixture_summary(p, 1)] for p in result["options"]],
                ["Player", "Team", "EP", "EP (c)", "Fixture"]))


def cmd_xi(args, conn):
    entry_id = args.entry or db.get_meta(conn, "entry_id")
    if not entry_id:
        sys.exit("No entry id. Run `fetch --entry <id>` first.")
    result = rec.best_xi(conn, int(entry_id))
    if result.get("error"):
        sys.exit(result["error"])
    event = result["event"]
    shape = {}
    for p in result["xi"]:
        shape[p.position] = shape.get(p.position, 0) + 1
    formation = f"{shape.get('DEF', 0)}-{shape.get('MID', 0)}-{shape.get('FWD', 0)}"
    print(f"Best XI for GW{event} — {formation}, "
          f"captain {result['captain'].name}, "
          f"projected {result['projected']:.1f} pts\n")
    print(table([[p.name, p.position, p.team, f"{p.ep_next(event):.2f}",
                  "(C)" if p.id == result["captain"].id else "",
                  fixture_summary(p, 1)] for p in result["xi"]],
                ["Player", "Pos", "Team", "EP", "", "Fixture"]))
    print("\nBench")
    print(table([[p.name, p.position, p.team, f"{p.ep_next(event):.2f}"]
                 for p in result["bench"]], ["Player", "Pos", "Team", "EP"]))


def cmd_sql(args, conn):
    """Run a query. Read-only unless --write is passed."""
    lowered = args.query.strip().lower()
    if not args.write and not lowered.startswith(("select", "with", "explain",
                                                  "pragma")):
        sys.exit("Only SELECT queries by default. Pass --write if you mean it.")
    cur = conn.execute(args.query)
    rows = cur.fetchall()
    if not cur.description:
        conn.commit()
        print(f"OK ({cur.rowcount} rows affected)")
        return
    headers = [d[0] for d in cur.description]
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2, default=str))
    else:
        print(table([[r[h] for h in headers] for r in rows], headers))
        print(f"\n{len(rows)} row(s)")


def cmd_team(args, conn):
    if args.set_id:
        db.set_meta(conn, "entry_id", args.set_id)
        conn.commit()
        print(f"Saved entry id {args.set_id}.")
    if args.free_transfers is not None:
        entry_id = db.get_meta(conn, "entry_id")
        conn.execute("UPDATE entry SET free_transfers = ? WHERE id = ?",
                     (args.free_transfers, entry_id))
        conn.commit()
        print(f"Set free transfers to {args.free_transfers}.")
    entry_id = db.get_meta(conn, "entry_id")
    print(f"Current entry id: {entry_id or '(none set)'}")


# --- wiring -----------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fpl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="fpl.db", help="database file (default fpl.db)")
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("fetch", help="pull the FPL API into the database")
    f.add_argument("--entry", type=int, help="your FPL team (entry) id")
    f.add_argument("--cookie", help="logged-in Cookie header, for selling prices")
    f.add_argument("--horizon", type=int, default=5)
    f.set_defaults(func=cmd_fetch)

    r = sub.add_parser("reload", help="rebuild from stored snapshots, offline")
    r.add_argument("--horizon", type=int, default=5)
    r.set_defaults(func=cmd_reload)

    pr = sub.add_parser("project", help="recompute projections")
    pr.add_argument("--horizon", type=int, default=5)
    pr.add_argument("--start", type=int, help="first gameweek to project")
    pr.set_defaults(func=cmd_project)

    pl = sub.add_parser("players", help="ranked players by projected points")
    pl.add_argument("--position", "--pos", dest="position",
                    choices=["GKP", "DEF", "MID", "FWD", "gkp", "def", "mid", "fwd"])
    pl.add_argument("--max-price", type=float)
    pl.add_argument("--team", help="team short name, e.g. ARS")
    pl.add_argument("--exclude-owned", action="store_true")
    pl.add_argument("--limit", type=int, default=25)
    pl.set_defaults(func=cmd_players)

    fx = sub.add_parser("fixtures", help="fixture difficulty grid")
    fx.add_argument("--horizon", type=int, default=5)
    fx.set_defaults(func=cmd_fixtures)

    sq = sub.add_parser("squad", help="your squad with projections")
    sq.add_argument("--entry", type=int)
    sq.set_defaults(func=cmd_squad)

    rc = sub.add_parser("recommend", help="transfer recommendations")
    rc.add_argument("--entry", type=int)
    rc.add_argument("--transfers", type=int, default=2, choices=[1, 2])
    rc.add_argument("--limit", type=int, default=10)
    rc.add_argument("--min-minutes", type=float, default=25.0,
                    help="ignore players projected below this many minutes")
    rc.set_defaults(func=cmd_recommend)

    cp = sub.add_parser("captain", help="captain options for the next gameweek")
    cp.add_argument("--entry", type=int)
    cp.add_argument("--limit", type=int, default=5)
    cp.set_defaults(func=cmd_captain)

    xi = sub.add_parser("xi", help="best starting XI for the next gameweek")
    xi.add_argument("--entry", type=int)
    xi.set_defaults(func=cmd_xi)

    sl = sub.add_parser("sql", help="run a query against the database")
    sl.add_argument("query")
    sl.add_argument("--json", action="store_true")
    sl.add_argument("--write", action="store_true", help="allow non-SELECT")
    sl.set_defaults(func=cmd_sql)

    tm = sub.add_parser("team", help="get or set your entry id")
    tm.add_argument("--set-id", type=int)
    tm.add_argument("--free-transfers", type=int)
    tm.set_defaults(func=cmd_team)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    conn = db.connect(args.db)
    try:
        args.func(args, conn)
    except api.FplError as exc:
        print(f"FPL API error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0
