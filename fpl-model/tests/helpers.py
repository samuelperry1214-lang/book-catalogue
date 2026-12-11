"""Shared fixtures: a fully populated in-memory database."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fpl import api, db, ingest, model            # noqa: E402
from tests import synthetic                        # noqa: E402

ENTRY_ID = 1234567


def build_db(path=":memory:", finished_gws=10, horizon=5, with_squad=True):
    """A database loaded with a synthetic season, projections included."""
    bootstrap, fixtures = synthetic.build_season(finished_gws=finished_gws)
    conn = db.connect(path)
    ingest.load_bootstrap(conn, bootstrap)
    ingest.load_fixtures(conn, fixtures)
    api.save_snapshot(conn, "bootstrap-static", bootstrap)
    api.save_snapshot(conn, "fixtures", fixtures)

    if with_squad:
        entry = synthetic.build_entry(ENTRY_ID, event=finished_gws,
                                      bank=7)
        ingest.load_entry(conn, entry, event=finished_gws, free_transfers=1)
        picks = synthetic.build_picks(bootstrap, ENTRY_ID,
                                      event=finished_gws + 1, bank=7)
        ingest.load_picks(conn, ENTRY_ID, finished_gws + 1, picks)
    model.project(conn, horizon=horizon)
    conn.commit()
    return conn, bootstrap, fixtures


def temp_db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(path)
    return path
