# fpl-model

A Fantasy Premier League transfer model. It pulls the official FPL API into a
SQLite database, projects every player's expected points over the next N
gameweeks, and tells you which transfers actually gain you points.

Everything lives in one `fpl.db` file. No server, no web app — a CLI and a
database you can query directly.

> **Note on where this lives.** This is parked in the `book-catalogue` repo
> only because the GitHub app in the session that built it could not create a
> new repository. It shares nothing with the library app and is entirely
> self-contained in this directory, so it lifts out cleanly:
> `git subtree split -P fpl-model -b fpl-model` (or just copy the folder) into
> its own repo whenever you want.

```
$ python -m fpl recommend

Test XI — GW11 · £0.7m ITB · 1 FT · projections over the next 5 gameweeks

Squad problems
Player      Team  Issue           Detail
----------  ----  --------------  -----------------------------
Gordon      NEW   doubtful        Knock - 75% chance of playing
Muric       IPS   low projection  1.8 pts over the horizon

Best single transfers
Out       EP    In      Team  Price   EP    Gain   ITB    Fixtures
--------  ----  ------  ----  ------  ----  -----  -----  ----------------------------------
Muric     1.8   Saka    ARS   £10.3m  28.9  +11.2  £0.0m  IPS(H) FUL(H) EVE(H) CRY(H) CHE(a)

Verdict: the single transfer is better — don't take the hit
```

## Quick start

```bash
cd fpl-model
pip install -r requirements.txt

python -m fpl fetch --entry 1234567   # your FPL team id
python -m fpl recommend
```

Your **entry id** is the number in the URL when you view your team on the FPL
site: `fantasy.premierleague.com/entry/1234567/event/11` → `1234567`. It is
saved after the first fetch, so later commands do not need it.

## Commands

| Command | What it does |
| --- | --- |
| `fetch --entry ID` | Pull the API into the database and project |
| `recommend` | Squad problems, best single transfers, best pairs, hit verdict |
| `squad` | Your 15 with projections and selling prices |
| `xi` | Highest-projected legal starting XI and captain for the next gameweek |
| `captain` | Ranked captain options |
| `players --pos MID --max-price 8.5` | Ranked player search |
| `fixtures --horizon 5` | Fixture grid with modelled xG for and against |
| `project --horizon 8` | Re-project over a different horizon |
| `sql "SELECT ..."` | Query the database directly |
| `reload` | Rebuild from stored snapshots, no network needed |

All commands take `--db PATH` (default `fpl.db`).

### Selling prices and free transfers

The public API does not expose what your players are worth to *you* — only
their current price. If you sign in on the FPL website, copy the `Cookie`
header from any `fantasy.premierleague.com` request in your browser's network
tab and pass it:

```bash
python -m fpl fetch --entry 1234567 --cookie "pl_profile=...; sessionid=..."
```

That switches the fetch to the authenticated `my-team/` endpoint, which
carries real selling prices and your true free-transfer count. Without it,
selling prices are estimated at current cost (so any price rises you have
banked are ignored, making the model slightly pessimistic about your budget)
and free transfers default to 1. You can set that by hand:

```bash
python -m fpl team --free-transfers 2
```

## How the model works

The chain runs: **team ratings → fixture expected goals → player per-90 rates
→ minutes → points.**

**1. Team ratings.** FPL publishes attack and defence strengths, split by home
and away. Those give a prior. Observed season data then updates it: a club's
xG for is the sum of its players' `expected_goals` (each shot is attributed to
exactly one player), and its xG against comes from its most-used goalkeeper,
whose `expected_goals_conceded` *is* the team's for as long as he is on the
pitch. The blend weight is `matches / (matches + 8)`, so the model works in
preseason on strength alone and is mostly data-driven by the new year.

**2. Fixture expected goals.** Each upcoming fixture becomes an xGF/xGA pair
for both sides, from the attacking side's attack index over the defending
side's defence index, with a home-advantage baseline. This is strictly more
granular than FPL's 1–5 FDR: "Arsenal at home to Ipswich" resolves to
something like 2.5 xGF and 0.9 xGA rather than "difficulty 2".

**3. Player rates.** Per-90 rates for goals, assists, saves, bonus, defensive
contribution and cards, each shrunk toward a positional prior using
`(total + prior × k) / (nineties + k)` with `k = 6`. Without this, a player
with 120 good minutes outranks a proven starter on noise. Goal and assist
rates are 75% expected (xG/xA) and 25% actual, so finishing skill counts for
something but does not dominate.

**4. Minutes.** Start probability comes from starts per team match, shrunk
toward the player's minutes share. Minutes not explained by starts imply
substitute appearances. Availability multiplies through: `status` and
`chance_of_playing_next_round` set a baseline, and flagged players recover
gradually across the horizon — a knock that rules someone out of the next
match usually does not rule them out of the one after.

**5. Points.** Current scoring rules, including the defensive-contribution
points added in 2025/26 (defenders need 10 CBIT, midfielders and forwards 12
CBIRT, both worth 2). Clean sheets are `exp(-xGA)` conditional on 60 minutes;
the goals-conceded deduction is the Poisson expectation of `floor(GC / 2)`;
saves scale with how much a keeper's side is expected to concede.

**Blanks and doubles** need no special handling: the model iterates fixtures
rather than gameweeks, so a club with no fixture contributes nothing and a
club with two contributes twice.

### Transfers

For every player you own and every player you do not, in the same position,
the model checks the swap is legal — affordable from your selling price plus
your bank, and not a fourth player from one club — and ranks by the change in
projected points over the horizon. Pairs of transfers are built from the
strongest singles and charged a 4-point hit if you do not have two free
transfers, then compared against the best single so the verdict is honest
about whether the hit is worth taking.

### Assumptions worth arguing with

Every judgement call is a named constant at the top of `fpl/model.py`.

- `STRENGTH_EXPONENT = 1.75` spreads FPL's compressed strength ratings. Raise
  it to trust fixture swings more.
- `PLAYER_SHRINK_NINETIES = 6.0` — how much evidence before a player's own
  rates outweigh the positional prior.
- `XG_WEIGHT = 0.75` — expected vs actual goals.
- `RECOVERY_PER_GW` — how fast flagged players are assumed to recover.
- `PRIORS` — the per-90 baseline for each position.

Two known limitations. The `defensive_contribution` field has been published
both as points already earned and as a raw count of qualifying actions;
`dc_points_per_90` detects which by magnitude and falls back to a Poisson
threshold model, but check it against a player you know. And rotation risk is
modelled only through past starts — the model does not know a manager has said
someone is rested for a cup run.

## Querying the database

```bash
python -m fpl sql "SELECT * FROM v_projections WHERE team='ARS' ORDER BY ep DESC LIMIT 10"
python -m fpl sql "SELECT position, ROUND(AVG(ep),2) FROM v_projections GROUP BY position" --json
```

Views: `v_players`, `v_projections`, `v_squad`. Tables: `teams`, `players`,
`fixtures`, `gameweeks`, `entry`, `squad`, `projections`, `snapshots`, `meta`.

`sql` refuses anything but `SELECT` unless you pass `--write`.

### Using this from a Claude Code session

A sandboxed session usually cannot reach `fantasy.premierleague.com`. Two ways
round it:

1. **Commit the database.** Run `python -m fpl fetch` on your own machine,
   then `git add fpl-model/fpl.db && git commit && git push`. Any session that
   clones the repo can then run `recommend`, `sql` and everything else
   offline — `fpl.db` carries the raw API snapshots too, so `reload` can
   re-derive everything without the network.
2. **Allow the host.** If the environment's network policy permits
   `fantasy.premierleague.com`, `fetch` works in-session and nothing needs
   committing.

## Tests

```bash
python -m unittest discover -s tests -t .
```

75 tests, no network required. They run against a generated season in
`tests/synthetic.py` — 20 teams, a full double round-robin, and the API's
habit of returning numbers as strings — covering ingest, the maths, fixture
difficulty, availability, blank and double gameweeks, squad legality, budget
and club limits, and every CLI command.
