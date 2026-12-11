"""Thin client for the public Fantasy Premier League API.

Every response is stashed in the ``snapshots`` table as raw JSON, so a fetch
can be replayed into the database later without touching the network. That
matters because the FPL endpoints send no CORS headers and are sometimes
firewalled; ingest and modelling stay usable offline once you have one good
fetch.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import requests

BASE = "https://fantasy.premierleague.com/api"

# The API 403s a bare python-requests user agent often enough to be annoying.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class FplError(RuntimeError):
    pass


class FplApi:
    """Fetches FPL endpoints, with retries and optional cookie auth.

    ``cookie`` is only needed for :meth:`my_team`, which is the one endpoint
    that exposes real selling prices and your free-transfer count. Everything
    else is public.
    """

    def __init__(self, cookie: str | None = None, timeout: int = 20, retries: int = 3):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        if cookie:
            self.session.headers["Cookie"] = cookie
        self.timeout = timeout
        self.retries = retries

    def get(self, path: str):
        url = f"{BASE}/{path.lstrip('/')}"
        last = None
        for attempt in range(self.retries):
            try:
                resp = self.session.get(url, timeout=self.timeout)
                if resp.status_code == 200:
                    return resp.json()
                # 404 on picks just means the gameweek hasn't happened yet.
                if resp.status_code == 404:
                    raise FplError(f"{url} -> 404 (not available yet?)")
                last = FplError(f"{url} -> HTTP {resp.status_code}")
            except requests.RequestException as exc:
                last = FplError(f"{url} -> {exc}")
            if attempt < self.retries - 1:
                time.sleep(2 ** attempt)
        raise last or FplError(f"{url} failed")

    # -- endpoints ---------------------------------------------------------
    def bootstrap(self):
        """Players, teams, gameweeks, positions. The main payload."""
        return self.get("bootstrap-static/")

    def fixtures(self):
        """Every fixture in the season, with FDR ratings."""
        return self.get("fixtures/")

    def entry(self, entry_id: int):
        """Manager summary: name, overall points/rank, squad value, bank."""
        return self.get(f"entry/{entry_id}/")

    def entry_history(self, entry_id: int):
        return self.get(f"entry/{entry_id}/history/")

    def entry_picks(self, entry_id: int, event: int):
        """Public squad snapshot for a finished/current gameweek."""
        return self.get(f"entry/{entry_id}/event/{event}/picks/")

    def my_team(self, entry_id: int):
        """Authenticated squad view — includes selling prices and transfers.

        Requires a logged-in ``Cookie`` header (see README).
        """
        return self.get(f"my-team/{entry_id}/")

    def element_summary(self, element_id: int):
        return self.get(f"element-summary/{element_id}/")


def save_snapshot(conn, endpoint: str, payload) -> None:
    conn.execute(
        "INSERT INTO snapshots(endpoint, fetched_at, payload) VALUES(?, ?, ?) "
        "ON CONFLICT(endpoint) DO UPDATE SET "
        "fetched_at = excluded.fetched_at, payload = excluded.payload",
        (endpoint, datetime.now(timezone.utc).isoformat(), json.dumps(payload)),
    )


def load_snapshot(conn, endpoint: str):
    row = conn.execute(
        "SELECT payload FROM snapshots WHERE endpoint = ?", (endpoint,)
    ).fetchone()
    return json.loads(row["payload"]) if row else None
