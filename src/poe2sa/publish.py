"""Hourly data job: fetch, score strategies, write the static site.

    python -m poe2sa.publish --config publisher.toml --site site --strategies strategies

Everything the job needs to remember between runs (Currency Exchange cursor,
circuit-breaker state, price history) lives in site/data/, which is published
to GitHub Pages and checked out again at the start of the next run. No server,
no database outside the run.

Files written to site/data/:
  snapshot.json    latest prices + strategies scored for momentum (what the app reads)
  trends.json      value index per mechanic (Trends page)
  history.json     hourly price points for the last history_days
  cx_volume.json   GGG Currency Exchange hourly volume per currency
  state.json       job state (cursor, breaker); not used by the app
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import logging
import shutil
import sys
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx

from . import __version__
from .collectors import cx, ninja
from .config import Config, ConfigError, load_config
from .db import connect, init_db, set_state
from .http import SafeClient, SourceUnavailable
from .momentum import PriceBook, mechanic_indexes, rank, score_strategy, summarise
from .strategies import load_dir, unknown_items

log = logging.getLogger("poe2sa.publish")

SCHEMA = 2
DISCLAIMER = "This product isn't affiliated with or endorsed by Grinding Gear Games in any way."


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


# ---------------------------------------------------------------- state

def restore_state(conn, state: dict) -> None:
    for key, value in (state.get("collector_state") or {}).items():
        set_state(conn, key, str(value), 0)
    for row in state.get("source_health") or []:
        conn.execute(
            "INSERT OR REPLACE INTO source_health(host, consecutive_errors, open_until, "
            "last_error, last_ok_at) VALUES(?,?,?,?,?)",
            (row["host"], row.get("consecutive_errors", 0), row.get("open_until", 0),
             row.get("last_error"), row.get("last_ok_at")),
        )
    conn.commit()


def dump_state(conn) -> dict:
    return {
        "collector_state": {r["key"]: r["value"] for r in conn.execute("SELECT * FROM collector_state")},
        "source_health": [dict(r) for r in conn.execute("SELECT * FROM source_health")],
    }


# ---------------------------------------------------------------- prices

_LINK = re.compile(r"\[([^\]|]+)\|([^\]]+)\]")
_TAG = re.compile(r"\[([^\]]+)\]")


def clean_mod(text: str) -> str:
    """'+(10-20) to [Strength|Strength]' -> '+(10-20) to Strength'."""
    return _TAG.sub(r"\1", _LINK.sub(r"\2", text or "")).replace("\r", "")


def current_prices(conn) -> tuple[dict, str | None, str | None, dict]:
    """Latest poe.ninja prices from this run, keyed by display name, plus unique-item details."""
    prices: dict[str, dict] = {}
    details: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT e.league, e.type, e.item_id, e.primary_value, e.volume_primary_value, "
        "e.sparkline_json, r.name, r.icon, r.details_id FROM ninja_exchange e "
        "LEFT JOIN ninja_item_ref r ON r.league = e.league AND r.item_id = e.item_id"
    ):
        if r["primary_value"] is None:
            continue
        name = r["name"] or r["item_id"]
        prices[name] = {
            "value": r["primary_value"], "category": r["type"], "kind": "exchange",
            "volume": r["volume_primary_value"], "icon": r["icon"], "id": r["details_id"] or r["item_id"],
            "spark": json.loads(r["sparkline_json"]) if r["sparkline_json"] else None,
        }
    for r in conn.execute("SELECT * FROM ninja_items"):
        if r["primary_value"] is None or not r["name"]:
            continue
        name = r["name"] if not r["variant"] else f"{r['name']} ({r['variant']})"
        prev = prices.get(name)
        if prev and (prev.get("listings") or 0) >= (r["listing_count"] or 0):
            continue  # keep the better-supported price for duplicate names
        prices[name] = {
            "value": r["primary_value"], "category": r["type"], "kind": "item",
            "listings": r["listing_count"], "icon": r["icon"], "id": r["details_id"],
            "spark": json.loads(r["sparkline_json"]) if r["sparkline_json"] else None,
        }
        details[name] = {
            "base": r["base_type"], "class": r["category"], "level": r["level"],
            "corrupted": bool(r["corrupted"]),
            "implicit": [clean_mod(t) for t in json.loads(r["implicit_json"] or "[]")],
            "explicit": [clean_mod(t) for t in json.loads(r["explicit_json"] or "[]")],
            "flavour": (r["flavour"] or "").replace("\r", "").strip() or None,
        }

    league = primary = None
    row = conn.execute(
        "SELECT key, body FROM raw_snapshots WHERE source='ninja' AND key LIKE 'exchange:%' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row:
        league = row["key"].split(":")[1]
        try:
            primary = (json.loads(row["body"]).get("core") or {}).get("primary")
        except json.JSONDecodeError:
            pass
    return prices, league, primary, details


def icon_path(url: str) -> str:
    ext = Path(urlsplit(url).path).suffix.lower()
    ext = ext if ext in {".png", ".webp", ".jpg", ".jpeg", ".gif"} else ".png"
    return f"img/{hashlib.sha1(url.encode()).hexdigest()[:16]}{ext}"


PRIORITY_ICONS = {"divine orb", "exalted orb", "chaos orb"}


def attach_icons(client: SafeClient, site: Path, prices: dict, budget: int,
                 priority: set[str] | None = None) -> dict:
    """Set prices[name]["img"].

    GGG's own image CDN (web.poecdn.com) is linked directly: that is what it is for.
    poe.ninja's asset server is downloaded once per icon into site/img/, so visitors
    never load images from poe.ninja. New icons are capped per run; the rest fill in
    on later runs, most valuable first.
    """
    stats = {"cached": 0, "downloaded": 0, "pending": 0, "linked": 0}
    todo = []
    for name, p in prices.items():
        url = p.get("icon")
        if not url:
            continue
        host = urlsplit(url).hostname or ""
        if host == "web.poecdn.com":
            p["img"] = url
            stats["linked"] += 1
        elif host == "assets.poe.ninja":
            rel = icon_path(url)
            if (site / rel).exists():
                p["img"] = rel
                stats["cached"] += 1
            else:
                first = _norm(name) in (priority or set()) or _norm(name) in PRIORITY_ICONS
                todo.append((first, p.get("value") or 0, name, url, rel))
    # Reference currencies and items used by strategies first, then most valuable.
    todo.sort(reverse=True)
    for _, _, name, url, rel in todo:
        if budget <= 0 or client.breaker_open("assets.poe.ninja"):
            stats["pending"] += 1
            continue
        try:
            data = client.get_bytes(url)
        except SourceUnavailable:
            stats["pending"] += 1
            continue
        budget -= 1
        if data and len(data) < 2_000_000:
            (site / rel).parent.mkdir(parents=True, exist_ok=True)
            (site / rel).write_bytes(data)
            prices[name]["img"] = rel
            stats["downloaded"] += 1
    for p in prices.values():
        p.pop("icon", None)  # the page only needs the resolved "img"
    return stats


def update_history(history: dict, prices: dict, now: int, keep_days: int) -> dict:
    series = history.setdefault("series", {})
    hour = now - now % 3600
    for name, p in prices.items():
        points = series.setdefault(name, [])
        vol = p.get("volume") if p.get("kind") == "exchange" else p.get("listings")
        point = [hour, p["value"]] if vol is None else [hour, p["value"], round(float(vol), 2)]
        if points and points[-1][0] == hour:
            points[-1] = point
        else:
            points.append(point)
    cutoff = now - keep_days * 86400
    for name in list(series):
        series[name] = [pt for pt in series[name] if pt[0] >= cutoff]
        if not series[name]:
            del series[name]
    history["updated"] = now
    return history


def prices_at(history: dict, when: int, tolerance: int = 12 * 3600) -> dict[str, float]:
    """Price per item closest to `when` (within tolerance)."""
    out = {}
    for name, points in (history.get("series") or {}).items():
        best = min(points, key=lambda pt: abs(pt[0] - when), default=None)
        if best and abs(best[0] - when) <= tolerance:
            out[_norm(name)] = best[1]
    return out


def update_cx_volume(cx_hist: dict, conn, now: int, keep_days: int) -> dict:
    series = cx_hist.setdefault("series", {})
    for r in conn.execute(
        "SELECT currency, hour_ts, SUM(volume_traded) AS vol FROM cx_hourly "
        "GROUP BY currency, hour_ts ORDER BY hour_ts"
    ):
        points = series.setdefault(r["currency"], [])
        if not points or points[-1][0] < r["hour_ts"]:
            points.append([r["hour_ts"], r["vol"] or 0])
    cutoff = now - keep_days * 86400
    for key in list(series):
        series[key] = [pt for pt in series[key] if pt[0] >= cutoff]
        if not series[key]:
            del series[key]
    cx_hist["updated"] = now
    return cx_hist


# ---------------------------------------------------------------- run

def run(cfg: Config, site: Path, strategies_dir: Path, now: float | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        template_dir: Path | None = Path("site_template")) -> dict:
    now = clock() if now is None else now
    ts = int(now)
    data = site / "data"
    data.mkdir(parents=True, exist_ok=True)

    conn = connect(":memory:")
    init_db(conn)
    restore_state(conn, _read_json(data / "state.json", {}))
    client = SafeClient(conn, cfg.user_agent, cfg.safety,
                        min_intervals={"web.poecdn.com": cfg.cx.min_interval_seconds,
                                       "poe.ninja": cfg.ninja.min_interval_seconds,
                                       "assets.poe.ninja": cfg.publish.icon_interval_seconds},
                        transport=transport, clock=clock, sleep=sleep)

    sources: dict[str, dict] = {}
    if cfg.cx.enabled:
        try:
            sources["currency_exchange"] = {"ok": True, **cx.collect(client, conn, cfg.cx, now)}
        except SourceUnavailable as exc:
            sources["currency_exchange"] = {"ok": False, "error": str(exc)}
    if cfg.ninja.enabled:
        try:
            out = ninja.collect(client, conn, cfg.ninja, now)
            sources["poe_ninja"] = {"ok": not out["failed"], **out}
        except SourceUnavailable as exc:
            sources["poe_ninja"] = {"ok": False, "error": str(exc)}

    previous = _read_json(data / "snapshot.json", {})
    prices, league, primary, details = current_prices(conn)
    for p in prices.values():
        p["as_of"] = ts
    strategies, errors = load_dir(strategies_dir)
    wanted = {_norm(i) for st in strategies for i in st.all_items()}
    icons = attach_icons(client, site, prices, cfg.publish.icon_budget, wanted) if prices else {}
    client.close()
    stale = False
    if not prices and previous.get("prices"):
        # Whole source down: show the last snapshot, marked stale (each price keeps its as_of).
        prices = previous["prices"]
        league = league or previous.get("league")
        primary = primary or previous.get("primary_currency")
        stale = True
    elif prices and previous.get("prices"):
        # Only a category that failed THIS run keeps its last known prices, and
        # only for a day; anything else that disappeared upstream is dropped.
        failed = {f.split(":", 1)[1] for f in (sources.get("poe_ninja") or {}).get("failed", [])}
        for name, p in previous["prices"].items():
            if p.get("category") in failed and ts - p.get("as_of", 0) < 86400:
                prices.setdefault(name, {**p, "stale": True})

    history = _read_json(data / "history.json", {})
    if not stale:
        fresh = {n: p for n, p in prices.items() if not p.get("stale")}
        history = update_history(history, fresh, ts, cfg.publish.history_days)
    cx_hist = update_cx_volume(_read_json(data / "cx_volume.json", {}), conn, ts,
                               cfg.publish.history_days)

    book = PriceBook(prices, history, ts)
    market = book.set_market(prices)
    ranked = rank([score_strategy(s, book, prices) for s in strategies])
    problems = unknown_items(strategies, prices) if prices else []
    trends = {"generated_at": ts, "league": league, "market": market,
              "mechanics": mechanic_indexes(prices, book)}

    requests = conn.execute(
        "SELECT host, COUNT(*) n, SUM(from_cache) cached FROM request_log GROUP BY host"
    ).fetchall()
    snapshot = {
        "schema": SCHEMA, "generator": f"poe2-strat-tool {__version__}",
        "generated_at": ts, "league": league, "primary_currency": primary, "stale": stale,
        "sources": sources,
        "requests_this_run": {r["host"]: r["n"] for r in requests},
        "icons": icons,
        "prices": prices, "strategies": ranked, "strategy_errors": errors,
        "catalog_problems": problems, "signals": summarise(ranked), "market": market,
        "disclaimer": DISCLAIMER,
    }
    _write_json(data / "snapshot.json", snapshot)
    _write_json(data / "history.json", history)
    _write_json(data / "trends.json", trends)
    if details or not (data / "items.json").exists():
        _write_json(data / "items.json", {"updated": ts, "items": details})
    _write_json(data / "cx_volume.json", cx_hist)
    _write_json(data / "state.json", dump_state(conn))

    if template_dir and template_dir.exists():
        for f in template_dir.rglob("*"):
            if f.is_file():
                dest = site / f.relative_to(template_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
    (site / ".nojekyll").write_text("", encoding="utf-8")

    summary = {
        "league": league, "prices": len(prices), "stale": stale,
        "strategies": len(ranked), "strategy_errors": len(errors),
        "unknown_item_names": sum(len(p["items"]) for p in problems),
        "sources": {k: v.get("ok") for k, v in sources.items()},
        "requests": snapshot["requests_this_run"], "icons": icons,
    }
    log.info("published: %s", summary)
    return summary


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Run the hourly data job once")
    p.add_argument("--config", default="publisher.toml")
    p.add_argument("--site", default="site")
    p.add_argument("--strategies", default="strategies")
    p.add_argument("--template", default="site_template", help="static page files to copy")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        return 2
    summary = run(cfg, Path(args.site), Path(args.strategies), template_dir=Path(args.template))
    print(json.dumps(summary, indent=2))
    # Source outages are reported in the snapshot, not as a failed job:
    # the page still publishes with last known prices marked stale.
    return 0


if __name__ == "__main__":
    sys.exit(main())
