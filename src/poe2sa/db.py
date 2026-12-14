"""SQLite storage. All collectors write here; the dashboard only ever reads here."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Collector cursors and other small state (e.g. the CX next_change_id).
CREATE TABLE IF NOT EXISTS collector_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Conditional-request cache (ETag / Last-Modified) so repeat calls cost the server nothing.
CREATE TABLE IF NOT EXISTS http_cache (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT,
    body          TEXT NOT NULL,
    fetched_at    INTEGER NOT NULL
);

-- Circuit breaker per host.
CREATE TABLE IF NOT EXISTS source_health (
    host                TEXT PRIMARY KEY,
    consecutive_errors  INTEGER NOT NULL DEFAULT 0,
    open_until          INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    last_ok_at          INTEGER
);

-- Audit log of every outbound request (keeps us honest about volume).
CREATE TABLE IF NOT EXISTS request_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    host        TEXT NOT NULL,
    path        TEXT NOT NULL,
    status      INTEGER,
    from_cache  INTEGER NOT NULL DEFAULT 0,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS ix_request_log_ts ON request_log(ts);

-- GGG Currency Exchange hourly digests: one row per market, per currency key.
CREATE TABLE IF NOT EXISTS cx_hourly (
    realm         TEXT NOT NULL,
    hour_ts       INTEGER NOT NULL,
    league        TEXT NOT NULL,
    market_id     TEXT NOT NULL,
    currency      TEXT NOT NULL,
    volume_traded INTEGER,
    lowest_stock  INTEGER,
    highest_stock INTEGER,
    lowest_ratio  INTEGER,
    highest_ratio INTEGER,
    PRIMARY KEY (realm, hour_ts, league, market_id, currency)
);
CREATE INDEX IF NOT EXISTS ix_cx_league_hour ON cx_hourly(league, hour_ts);

-- poe.ninja exchange overview lines (currency-like items).
CREATE TABLE IF NOT EXISTS ninja_exchange (
    fetched_at            INTEGER NOT NULL,
    league                TEXT NOT NULL,
    type                  TEXT NOT NULL,
    item_id               TEXT NOT NULL,
    primary_value         REAL,
    volume_primary_value  REAL,
    max_volume_currency   TEXT,
    max_volume_rate       REAL,
    sparkline_json        TEXT,
    PRIMARY KEY (fetched_at, league, type, item_id)
);

-- poe.ninja stash item overview lines (uniques, tablets).
CREATE TABLE IF NOT EXISTS ninja_items (
    fetched_at     INTEGER NOT NULL,
    league         TEXT NOT NULL,
    type           TEXT NOT NULL,
    item_id        TEXT NOT NULL,
    name           TEXT,
    base_type      TEXT,
    variant        TEXT,
    primary_value  REAL,
    listing_count  INTEGER,
    sparkline_json TEXT,
    icon           TEXT,
    details_id     TEXT,
    category       TEXT,
    level          INTEGER,
    corrupted      INTEGER,
    implicit_json  TEXT,
    explicit_json  TEXT,
    flavour        TEXT,
    PRIMARY KEY (fetched_at, league, type, item_id)
);

-- Names, icons and reference currencies from the exchange 'core' block.
CREATE TABLE IF NOT EXISTS ninja_item_ref (
    league     TEXT NOT NULL,
    item_id    TEXT NOT NULL,
    name       TEXT,
    category   TEXT,
    details_id TEXT,
    icon       TEXT,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (league, item_id)
);

-- Raw responses, kept so a schema change upstream never loses data.
CREATE TABLE IF NOT EXISTS raw_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    key        TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    body       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_raw_source_key ON raw_snapshots(source, key, fetched_at);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM collector_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str, now: int) -> None:
    conn.execute(
        "INSERT INTO collector_state(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now),
    )
    conn.commit()
