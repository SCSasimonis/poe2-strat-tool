"""Offline tests: every HTTP call goes to a fake server, nothing touches the network."""
import json

import httpx
import pytest

from poe2sa.collectors import cx, ninja
from poe2sa.config import CxConfig, NinjaConfig, SafetyConfig
from poe2sa.db import connect, init_db
from poe2sa.http import SafeClient, SourceUnavailable, rate_limit_wait

UA = "poe2-strat-analyzer/0.1 (contact: test@example.org)"


class FakeTime:
    def __init__(self, start=1_800_000_000.0):
        self.t = start
        self.slept = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_db(c)
    return c


def make_client(conn, handler, ft=None, **safety):
    ft = ft or FakeTime()
    client = SafeClient(
        conn, UA, SafetyConfig(**safety),
        min_intervals={"web.poecdn.com": 5, "poe.ninja": 5},
        transport=httpx.MockTransport(handler), clock=ft.clock, sleep=ft.sleep,
    )
    return client, ft


# ---------------------------------------------------------------- safety

def test_user_agent_is_sent(conn):
    seen = {}

    def handler(req):
        seen["ua"] = req.headers["user-agent"]
        return httpx.Response(200, json={})

    client, _ = make_client(conn, handler)
    client.get("https://poe.ninja/poe2/api/economy/leagues")
    assert seen["ua"] == UA


def test_refuses_unlisted_hosts_and_http(conn):
    client, _ = make_client(conn, lambda r: httpx.Response(200))
    with pytest.raises(ValueError):
        client.get("https://www.pathofexile.com/api/trade2/search/x")
    with pytest.raises(ValueError):
        client.get("http://poe.ninja/poe2/api/economy/leagues")


def test_user_agent_requires_contact(conn):
    with pytest.raises(ValueError):
        SafeClient(conn, "bot/1.0", SafetyConfig(), {})


def test_min_interval_between_calls(conn):
    client, ft = make_client(conn, lambda r: httpx.Response(200, json={}))
    for _ in range(3):
        client.get("https://poe.ninja/poe2/api/economy/leagues", params={"n": _})
    assert ft.slept.count(5) == 2  # first call immediate, then 5s gaps


def test_etag_conditional_request_uses_cache(conn):
    calls = []

    def handler(req):
        calls.append(req.headers.get("if-none-match"))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json={"a": 1}, headers={"ETag": '"v1"'})

    client, _ = make_client(conn, handler)
    url = "https://poe.ninja/poe2/api/economy/leagues"
    first = client.get(url)
    second = client.get(url)
    assert calls == [None, '"v1"']
    assert not first.from_cache and second.from_cache
    assert second.json() == {"a": 1}


def test_429_waits_retry_after_then_succeeds(conn):
    state = {"n": 0}

    def handler(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json={"ok": True})

    client, ft = make_client(conn, handler)
    assert client.get("https://poe.ninja/poe2/api/economy/leagues").json() == {"ok": True}
    assert sum(ft.slept) >= 60 + 30  # Retry-After plus our own backoff


def test_other_4xx_not_retried_and_breaker_trips(conn):
    hits = {"n": 0}

    def handler(req):
        hits["n"] += 1
        return httpx.Response(404)

    client, _ = make_client(conn, handler, max_consecutive_errors=3)
    for i in range(3):
        with pytest.raises(SourceUnavailable):
            client.get("https://poe.ninja/poe2/api/economy/leagues", params={"i": i})
    assert hits["n"] == 3  # one request each, no retries
    assert client.breaker_open("poe.ninja")
    with pytest.raises(SourceUnavailable):
        client.get("https://poe.ninja/poe2/api/economy/leagues")
    assert hits["n"] == 3  # breaker open: no request sent at all


def test_breaker_resets_after_success(conn):
    seq = iter([httpx.Response(500)] * 4 + [httpx.Response(200, json={})])
    client, _ = make_client(conn, lambda r: next(seq), max_retries=3, max_consecutive_errors=3)
    with pytest.raises(SourceUnavailable):
        client.get("https://poe.ninja/x")
    client.get("https://poe.ninja/y")
    row = conn.execute("SELECT * FROM source_health WHERE host='poe.ninja'").fetchone()
    assert row["consecutive_errors"] == 0


def test_rate_limit_headers_slow_us_down():
    h = httpx.Headers({
        "X-Rate-Limit-Rules": "Ip",
        "X-Rate-Limit-Ip": "10:60:120",
        "X-Rate-Limit-Ip-State": "6:60:0",
    })
    assert rate_limit_wait(h) == 60  # past 50% of the window: sit it out
    h2 = httpx.Headers({
        "X-Rate-Limit-Rules": "Ip",
        "X-Rate-Limit-Ip": "10:60:120",
        "X-Rate-Limit-Ip-State": "1:60:0",
    })
    assert rate_limit_wait(h2) == 0
    h3 = httpx.Headers({
        "X-Rate-Limit-Rules": "Ip",
        "X-Rate-Limit-Ip": "10:60:120",
        "X-Rate-Limit-Ip-State": "11:60:90",
    })
    assert rate_limit_wait(h3) == 90  # active restriction


def test_rate_limit_header_delays_next_call(conn):
    def handler(req):
        return httpx.Response(200, json={}, headers={
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "4:30:60",
            "X-Rate-Limit-Ip-State": "3:30:0",
        })

    client, ft = make_client(conn, handler)
    client.get("https://web.poecdn.com/api/currency-exchange/poe2/1")
    client.get("https://web.poecdn.com/api/currency-exchange/poe2/2")
    assert max(ft.slept) >= 29


# ---------------------------------------------------------------- collectors

def test_cx_pagination_stores_rows_and_stops_at_end(conn):
    ft = FakeTime(start=1_800_003_700.0)
    start = cx.starting_id(ft.t, backfill_hours=2)
    pages = {
        start: {"next_change_id": start + 3600, "markets": [{
            "league": "Test League",
            "market_id": "Metadata/Items/Currency/A|Metadata/Items/Currency/B",
            "market_pair": ["Metadata/Items/Currency/A", "Metadata/Items/Currency/B"],
            "volume_traded": {"Metadata/Items/Currency/A": 120, "Metadata/Items/Currency/B": 30},
            "lowest_stock": {"Metadata/Items/Currency/A": 5},
            "highest_stock": {"Metadata/Items/Currency/A": 900},
            "lowest_ratio": {"Metadata/Items/Currency/A": 3},
            "highest_ratio": {"Metadata/Items/Currency/A": 5},
        }]},
        start + 3600: {"next_change_id": start + 7200, "markets": []},
        start + 7200: {"next_change_id": start + 7200, "markets": []},
    }
    requested = []

    def handler(req):
        cid = int(req.url.path.rsplit("/", 1)[-1])
        requested.append(cid)
        assert req.url.path.startswith("/api/currency-exchange/poe2/")
        return httpx.Response(200, json=pages[cid])

    client, _ = make_client(conn, handler, ft=ft)
    result = cx.collect(client, conn, CxConfig(backfill_hours=2), ft.t)
    # The current (unfinished) hour is never requested: GGG answers 404 for it.
    assert result["caught_up"] and result["pages"] == 2
    assert requested == [start, start + 3600]
    assert conn.execute("SELECT COUNT(*) FROM cx_hourly").fetchone()[0] == 2
    row = conn.execute(
        "SELECT * FROM cx_hourly WHERE currency='Metadata/Items/Currency/A'"
    ).fetchone()
    assert row["volume_traded"] == 120 and row["highest_ratio"] == 5

    # Same hour again: nothing new to ask for, so no request at all.
    requested.clear()
    cx.collect(client, conn, CxConfig(backfill_hours=2), ft.t)
    assert requested == []

    # An hour later the next digest is finished: resume from the saved cursor.
    ft.t += 3600
    cx.collect(client, conn, CxConfig(backfill_hours=2), ft.t)
    assert requested == [start + 7200]


def test_ninja_collect_stores_exchange_and_items(conn):
    def handler(req):
        path = req.url.path
        if path.endswith("/leagues"):
            return httpx.Response(200, json=[{"id": "Test League", "name": "Test League"}])
        typ = req.url.params["type"]
        assert req.url.params["league"] == "Test League"
        if "exchange" in path:
            return httpx.Response(200, json={
                "core": {"primary": "divine", "items": [{"id": "exalted", "name": "Exalted Orb"}]},
                # Real responses keep non-reference item names in a top-level list.
                "items": [{"id": "breach-splinter", "name": "Breach Splinter"}],
                "lines": [{"id": "exalted", "primaryValue": 0.004, "volumePrimaryValue": 1200.0,
                           "maxVolumeCurrency": "divine", "maxVolumeRate": 250.0,
                           "sparkline": {"data": [1, 2, 3]}},
                          {"id": "breach-splinter", "primaryValue": 0.01}],
            }, headers={"ETag": f'"{typ}"'})
        return httpx.Response(200, json={"lines": [
            {"id": 1, "name": "Some Tablet", "baseType": "Tablet", "primaryValue": 2.5,
             "listingCount": 40, "sparkLine": {"data": []}}]})

    client, _ = make_client(conn, handler)
    cfg = NinjaConfig(exchange_types=["Currency"], item_types=["PrecursorTablets"])
    out = ninja.collect(client, conn, cfg, 1_800_000_000)
    assert out["league"] == "Test League"
    assert out["exchange_rows"] == 2 and out["item_rows"] == 1
    names = {r[0] for r in conn.execute("SELECT name FROM ninja_item_ref")}
    assert names == {"Exalted Orb", "Breach Splinter"}
    spark = conn.execute("SELECT sparkline_json FROM ninja_exchange WHERE item_id='exalted'").fetchone()[0]
    assert json.loads(spark) == {"data": [1, 2, 3]}
