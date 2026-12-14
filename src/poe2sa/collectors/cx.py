"""GGG Currency Exchange collector (public, documented API).

GET https://web.poecdn.com/api/currency-exchange/poe2/<id>
Each response is one hourly digest. Pass next_change_id as the next id.
When next_change_id equals the id we sent, we've reached the end; the
current hour is never available, so we wait for the next hourly run.
"""
from __future__ import annotations

import logging
import sqlite3

from ..config import CxConfig
from ..db import get_state, set_state
from ..http import SafeClient

log = logging.getLogger(__name__)

HOUR = 3600


def cursor_key(realm: str) -> str:
    return f"cx:{realm}:next_change_id"


def starting_id(now: float, backfill_hours: int) -> int:
    this_hour = int(now // HOUR) * HOUR
    return this_hour - max(1, backfill_hours) * HOUR


def store_digest(conn: sqlite3.Connection, realm: str, hour_ts: int, markets: list[dict]) -> int:
    rows = []
    for m in markets:
        league = m.get("league") or ""
        market_id = m.get("market_id") or "|".join(m.get("market_pair") or [])
        volume = m.get("volume_traded") or {}
        lo_s, hi_s = m.get("lowest_stock") or {}, m.get("highest_stock") or {}
        lo_r, hi_r = m.get("lowest_ratio") or {}, m.get("highest_ratio") or {}
        currencies = set(volume) | set(lo_s) | set(hi_s) | set(lo_r) | set(hi_r)
        for cur in currencies:
            rows.append((realm, hour_ts, league, market_id, cur,
                         volume.get(cur), lo_s.get(cur), hi_s.get(cur),
                         lo_r.get(cur), hi_r.get(cur)))
    conn.executemany(
        "INSERT OR REPLACE INTO cx_hourly(realm, hour_ts, league, market_id, currency, "
        "volume_traded, lowest_stock, highest_stock, lowest_ratio, highest_ratio) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return len(rows)


def collect(client: SafeClient, conn: sqlite3.Connection, cfg: CxConfig, now: float) -> dict:
    """Pull every finished hourly digest we don't have yet (capped per run)."""
    key = cursor_key(cfg.realm)
    saved = get_state(conn, key)
    current = int(saved) if saved else starting_id(now, cfg.backfill_hours)

    pages = rows = 0
    reached_end = False
    while pages < cfg.max_pages_per_run:
        # A digest covers [id, id+1h). GGG only publishes it once that hour has
        # ended, and asking early returns 404, so never ask for an unfinished hour.
        if current + HOUR > now:
            reached_end = True
            break
        url = f"{cfg.base_url}/{cfg.realm}/{current}"
        data = client.get(url).json()
        next_id = int(data.get("next_change_id", current))
        markets = data.get("markets") or []
        if markets:
            rows += store_digest(conn, cfg.realm, current, markets)
        pages += 1
        if next_id <= current:
            reached_end = True
            break
        current = next_id
        set_state(conn, key, str(current), int(now))

    log.info("CX: %d pages, %d rows, caught up=%s", pages, rows, reached_end)
    return {"pages": pages, "rows": rows, "caught_up": reached_end, "cursor": current}
