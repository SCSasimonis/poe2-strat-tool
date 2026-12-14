"""Command line: poe2sa init | collect | run | status | reset-breaker"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone

from . import __version__
from .collectors import cx, ninja
from .config import ConfigError, load_config
from .db import connect, init_db
from .http import SafeClient, SourceUnavailable

log = logging.getLogger("poe2sa")


def _client(cfg, conn) -> SafeClient:
    return SafeClient(
        conn,
        cfg.user_agent,
        cfg.safety,
        min_intervals={
            "web.poecdn.com": cfg.cx.min_interval_seconds,
            "poe.ninja": cfg.ninja.min_interval_seconds,
        },
    )


def collect_once(cfg, conn) -> None:
    client = _client(cfg, conn)
    try:
        now = time.time()
        if cfg.cx.enabled:
            try:
                print("Currency Exchange:", cx.collect(client, conn, cfg.cx, now))
            except SourceUnavailable as exc:
                print(f"Currency Exchange skipped: {exc}")
        if cfg.ninja.enabled:
            try:
                print("poe.ninja:", ninja.collect(client, conn, cfg.ninja, now))
            except SourceUnavailable as exc:
                print(f"poe.ninja skipped: {exc}")
    finally:
        client.close()


def seconds_until_next_run(now: float, run_minute: int) -> float:
    hour_start = int(now // 3600) * 3600
    target = hour_start + run_minute * 60
    if target <= now:
        target += 3600
    return target - now


def run_forever(cfg, conn) -> None:
    print(f"Collecting every hour at :{cfg.run_minute:02d}. Ctrl+C to stop.")
    collect_once(cfg, conn)
    while True:
        wait = seconds_until_next_run(time.time(), cfg.run_minute)
        nxt = datetime.fromtimestamp(time.time() + wait).strftime("%H:%M")
        print(f"Next run at {nxt}")
        time.sleep(wait)
        collect_once(cfg, conn)


def status(conn) -> None:
    def one(sql, *args):
        row = conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def fmt(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "never"

    print("Currency Exchange rows:", one("SELECT COUNT(*) FROM cx_hourly"))
    print("  hours covered:", one("SELECT COUNT(DISTINCT hour_ts) FROM cx_hourly"),
          "| latest hour:", fmt(one("SELECT MAX(hour_ts) FROM cx_hourly")))
    print("poe.ninja exchange rows:", one("SELECT COUNT(*) FROM ninja_exchange"),
          "| item rows:", one("SELECT COUNT(*) FROM ninja_items"),
          "| latest:", fmt(one("SELECT MAX(fetched_at) FROM ninja_exchange")))
    day_ago = int(time.time()) - 86400
    print("\nRequests in last 24h (by host):")
    for row in conn.execute(
        "SELECT host, COUNT(*) n, SUM(from_cache) cached, "
        "SUM(CASE WHEN status=429 THEN 1 ELSE 0 END) limited, "
        "SUM(CASE WHEN status>=400 AND status<>429 THEN 1 ELSE 0 END) errors "
        "FROM request_log WHERE ts>=? GROUP BY host", (day_ago,)
    ):
        print(f"  {row['host']}: {row['n']} calls, {row['cached']} unchanged (304), "
              f"{row['limited']} rate-limited, {row['errors']} errors")
    print("\nSource health:")
    for row in conn.execute("SELECT * FROM source_health"):
        state = "PAUSED until " + fmt(row["open_until"]) if row["open_until"] > time.time() else "ok"
        print(f"  {row['host']}: {state}, consecutive errors {row['consecutive_errors']}"
              + (f", last error: {row['last_error']}" if row["last_error"] else ""))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="poe2sa", description=f"PoE2 strat analyzer {__version__}")
    p.add_argument("--config", default="config.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the database")
    sub.add_parser("collect", help="run every collector once")
    sub.add_parser("run", help="collect now, then every hour")
    sub.add_parser("status", help="show data coverage, request volume and source health")
    rb = sub.add_parser("reset-breaker", help="un-pause a host after fixing the cause")
    rb.add_argument("host", choices=["web.poecdn.com", "poe.ninja"])
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        return 2

    conn = connect(cfg.db_path)
    init_db(conn)
    if args.cmd == "init":
        print(f"Database ready at {cfg.db_path}")
    elif args.cmd == "collect":
        collect_once(cfg, conn)
    elif args.cmd == "run":
        try:
            run_forever(cfg, conn)
        except KeyboardInterrupt:
            print("\nStopped.")
    elif args.cmd == "status":
        status(conn)
    elif args.cmd == "reset-breaker":
        client = _client(cfg, conn)
        client.reset_breaker(args.host)
        client.close()
        print(f"{args.host} un-paused.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
