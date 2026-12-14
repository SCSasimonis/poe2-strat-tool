"""poe.ninja PoE2 economy collector, using only its documented endpoints.

  GET /poe2/api/economy/leagues
  GET /poe2/api/economy/exchange/current/overview?league=&type=
  GET /poe2/api/economy/stash/current/item/overview?league=&type=

poe.ninja refreshes PoE2 data about hourly, asks clients not to poll more
often than every few minutes, and caches responses with ETags. We run once
an hour and send conditional requests, so an unchanged overview is a 304.
"""
from __future__ import annotations

import json
import logging
import sqlite3

from ..config import NinjaConfig
from ..http import Response, SafeClient, SourceUnavailable

log = logging.getLogger(__name__)


def resolve_league(client: SafeClient, cfg: NinjaConfig) -> str:
    if cfg.league:
        return cfg.league
    leagues = client.get(f"{cfg.base_url}/leagues").json()
    if not leagues:
        raise SourceUnavailable("poe.ninja returned no leagues")
    # The first entry is the current temporary challenge league.
    return leagues[0]["id"]


def _raw(conn: sqlite3.Connection, key: str, now: int, resp: Response) -> None:
    if not resp.from_cache:
        conn.execute(
            "INSERT INTO raw_snapshots(source, key, fetched_at, body) VALUES('ninja', ?, ?, ?)",
            (key, now, resp.body),
        )


def store_exchange(conn: sqlite3.Connection, league: str, type_: str, now: int, data: dict) -> int:
    rows = [
        (now, league, type_, str(line.get("id")),
         line.get("primaryValue"), line.get("volumePrimaryValue"),
         line.get("maxVolumeCurrency"), line.get("maxVolumeRate"),
         json.dumps(line.get("sparkline")) if line.get("sparkline") is not None else None)
        for line in data.get("lines") or []
        if line.get("id") is not None
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO ninja_exchange(fetched_at, league, type, item_id, primary_value, "
        "volume_primary_value, max_volume_currency, max_volume_rate, sparkline_json) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        rows,
    )
    # Names live in two places: core.items holds the reference currencies
    # (divine, exalted, chaos); the top-level items list holds every other line.
    items = ((data.get("core") or {}).get("items") or []) + (data.get("items") or [])
    conn.executemany(
        "INSERT INTO ninja_item_ref(league, item_id, name, category, details_id, icon, updated_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(league, item_id) DO UPDATE SET name=excluded.name, "
        "category=excluded.category, details_id=excluded.details_id, icon=excluded.icon, "
        "updated_at=excluded.updated_at",
        [(league, str(it.get("id")), it.get("name"), it.get("category") or type_,
          it.get("detailsId"), it.get("image") or it.get("icon"), now)
         for it in items if it.get("id") is not None],
    )
    return len(rows)


def _mod_texts(mods) -> str | None:
    texts = [m.get("text") for m in (mods or []) if isinstance(m, dict) and m.get("text")]
    return json.dumps(texts) if texts else None


def store_items(conn: sqlite3.Connection, league: str, type_: str, now: int, data: dict) -> int:
    rows = [
        (now, league, type_, str(line.get("id")), line.get("name"), line.get("baseType"),
         line.get("variant"), line.get("primaryValue"), line.get("listingCount"),
         json.dumps(line.get("sparkLine")) if line.get("sparkLine") is not None else None,
         line.get("icon"), line.get("detailsId"), line.get("category"), line.get("levelRequired"),
         1 if line.get("corrupted") else 0,
         _mod_texts(line.get("implicitModifiers")), _mod_texts(line.get("explicitModifiers")),
         line.get("flavourText"))
        for line in data.get("lines") or []
        if line.get("id") is not None
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO ninja_items(fetched_at, league, type, item_id, name, base_type, "
        "variant, primary_value, listing_count, sparkline_json, icon, details_id, category, level, "
        "corrupted, implicit_json, explicit_json, flavour) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    return len(rows)


def collect(client: SafeClient, conn: sqlite3.Connection, cfg: NinjaConfig, now: float) -> dict:
    ts = int(now)
    league = resolve_league(client, cfg)
    summary = {"league": league, "exchange_rows": 0, "item_rows": 0, "unchanged": 0, "failed": []}

    jobs = [("exchange", t) for t in cfg.exchange_types] + [("items", t) for t in cfg.item_types]
    for kind, type_ in jobs:
        path = "exchange/current/overview" if kind == "exchange" else "stash/current/item/overview"
        try:
            resp = client.get(f"{cfg.base_url}/{path}", params={"league": league, "type": type_})
        except SourceUnavailable as exc:
            summary["failed"].append(f"{kind}:{type_}")
            log.warning("poe.ninja %s %s failed: %s", kind, type_, exc)
            if client.breaker_open("poe.ninja"):
                break  # stop the whole run; don't keep knocking
            continue
        if resp.from_cache:
            summary["unchanged"] += 1
            continue  # 304: nothing new, nothing to store
        data = resp.json()
        _raw(conn, f"{kind}:{league}:{type_}", ts, resp)
        if kind == "exchange":
            summary["exchange_rows"] += store_exchange(conn, league, type_, ts, data)
        else:
            summary["item_rows"] += store_items(conn, league, type_, ts, data)
        conn.commit()

    log.info("poe.ninja: %s", summary)
    return summary
