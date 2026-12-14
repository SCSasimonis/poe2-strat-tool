"""Offline tests for the strategy catalog, momentum scoring and the hourly publish job."""
import json
from pathlib import Path

import httpx
import pytest

from poe2sa.config import config_from_dict
from poe2sa.momentum import PriceBook, basket, mechanic_indexes, rank, score_strategy, signal
from poe2sa.publish import run
from poe2sa.strategies import StrategyError, load_dir, parse, unknown_items

REPO = Path(__file__).resolve().parents[1]
DAY = 86400
NOW = 1_800_000_000


def strat(**over):
    base = {
        "id": "test-strat", "name": "Test", "mechanic": "breach", "tier": "B",
        "drops": [{"item": "Sac", "weight": 3}, {"label": "Cats", "items": ["Cat A", "Cat B"], "weight": 1}],
        "inputs": [{"item": "Tablet", "weight": 1}],
        "cost_share": 0.2,
        "lottery": ["Big Ring"],
    }
    base.update(over)
    return base


def hist(*pairs):
    """name -> [(days_ago, value, volume)] -> history.json shape."""
    return {"series": {n: [[NOW - d * DAY, v, vol] for d, v, vol in pts] for n, pts in pairs}}


def px(**vals):
    return {n.replace("_", " "): {"value": v, "kind": "exchange", "volume": 100, "category": "Breach"}
            for n, v in vals.items()}


# ---------------------------------------------------------------- catalog

def test_repo_strategy_files_are_valid():
    strategies, errors = load_dir(REPO / "strategies")
    assert errors == []
    assert len(strategies) == 10
    for s in strategies:  # weights are shares
        assert sum(e.weight for e in s.drops) == pytest.approx(1)


@pytest.mark.parametrize("bad,msg", [
    ({"tier": "Z"}, "tier"),
    ({"drops": []}, "drops"),
    ({"drops": [{"item": "X"}]}, "weight"),
    ({"drops": [{"items": ["X", "Y"], "weight": 1}]}, "label"),
    ({"id": "a"}, "id"),
    ({"coverage": "most"}, "coverage"),
    ({"per_map": {}}, "v1"),
])
def test_invalid_strategies_rejected(bad, msg):
    with pytest.raises(StrategyError, match=msg):
        parse(strat(**bad))


def test_unknown_item_names_reported():
    s = parse(strat())
    bad = unknown_items([s], ["sac", "Cat A", "Tablet", "Big Ring"])
    assert bad == [{"file": "", "id": "test-strat", "items": ["Cat B"]}]


# ---------------------------------------------------------------- momentum

def test_basket_uses_history_and_weights():
    s = parse(strat())
    prices = px(Sac=1.2, Cat_A=0.2, Cat_B=0.1, Tablet=1.0)
    h = hist(("Sac", [(7, 1.0, 100)]), ("Cat A", [(7, 0.1, 100)]), ("Cat B", [(7, 0.1, 100)]),
             ("Tablet", [(7, 1.0, 100)]))
    book = PriceBook(prices, h, NOW)
    o = basket(book, s.drops, "7d")
    # Sac +20% at 0.75; cats group: mean(2.0, 1.0) - 1 = +50% at 0.25
    assert o["pct"] == pytest.approx(0.75 * 20 + 0.25 * 50)
    assert o["priced"] == pytest.approx(1) and o["sources"] == ["history"]
    r = score_strategy(s, book, prices)["windows"]["7d"]
    assert r["momentum"] == pytest.approx(27.5) and r["signal"] == "rising"
    assert r["confidence"] == "high"


def test_missing_prices_are_renormalised_not_zero():
    s = parse(strat())
    prices = px(Sac=1.2, Tablet=1.0)          # no catalysts priced at all
    book = PriceBook(prices, hist(("Sac", [(7, 1.0, 100)])), NOW)
    o = basket(book, s.drops, "7d")
    assert o["pct"] == pytest.approx(20) and o["priced"] == pytest.approx(0.75)
    w = score_strategy(s, book, prices)["windows"]["7d"]
    assert w["confidence"] == "medium"


def test_thin_basket_gets_no_signal():
    s = parse(strat(drops=[{"item": "Sac", "weight": 1}, {"item": "Other", "weight": 3}]))
    prices = px(Sac=2.0)
    book = PriceBook(prices, hist(("Sac", [(7, 1.0, 100)])), NOW)
    w = score_strategy(s, book, prices)["windows"]["7d"]
    assert w["signal"] == "thin" and w["confidence"] == "low"


def test_ninja_sparkline_fallback():
    prices = px(Sac=1.0)
    # league started 3 days ago: baseline 0, now +25% -> price then = 1.0 / 1.25
    prices["Sac"]["spark"] = {"data": [None, None, None, 0, 10, 20, 25]}
    book = PriceBook(prices, {}, NOW)
    old, src, _, days = book.then("Sac", "7d")
    assert src == "ninja" and days == 3 and old == pytest.approx(0.8)
    assert book.change("Sac", "1d") == pytest.approx((1.25 / 1.20 - 1) * 100)
    assert book.then("Sac", "14d")[0] is None   # no 14-day data until our history has it


@pytest.mark.parametrize("o,c,m,vol,expected", [
    (12, 0, 12, None, "rising"),
    (12, 0, 12, -30, "steady"),     # value up but nobody is trading it
    (-8, 0, -8, 40, "crowding"),
    (-12, 0, -12, -5, "cooling"),
    (5, 20, 1, None, "squeeze"),
    (2, 0, 2, 0, "steady"),
    (None, None, None, None, "thin"),
])
def test_signal_rules(o, c, m, vol, expected):
    assert signal(o, c, m, vol, "7d") == expected


def test_shorter_window_has_lower_bar():
    assert signal(6, 0, 6, None, "1d") == "rising"
    assert signal(6, 0, 6, None, "7d") == "steady"


def test_partial_coverage_and_lottery_kept_out():
    s = parse(strat(coverage="partial"))
    prices = px(Sac=1.2, Cat_A=0.2, Cat_B=0.1, Tablet=1.0, Big_Ring=500)
    h = hist(("Sac", [(7, 1.0, 100)]), ("Big Ring", [(7, 50, 1)]))
    r = score_strategy(s, PriceBook(prices, h, NOW), prices)
    assert r["windows"]["7d"]["signal"] == "partial"
    assert r["windows"]["7d"]["drops"] == pytest.approx(20)   # the 10x ring doesn't count
    assert r["lottery"][0]["change"]["7d"] == pytest.approx(900)


def test_rank_puts_rising_first():
    def res(i, sig, m):
        return {"id": i, "windows": {"7d": {"signal": sig, "momentum": m}}}
    out = rank([res("a", "steady", 3), res("b", "cooling", -20), res("c", "rising", 15), res("d", "rising", 30)])
    assert [r["id"] for r in out] == ["d", "c", "a", "b"]


def test_mechanic_index():
    prices = {f"Cat {i}": {"value": 1.0, "kind": "exchange", "volume": 100, "category": "Breach",
                           "spark": {"data": [None, None, None, None, 0, 5, 10]}} for i in range(4)}
    prices["Divine Orb"] = {"value": 1, "kind": "exchange", "volume": 1e6, "category": "Currency"}
    out = mechanic_indexes(prices, PriceBook(prices, {}, NOW))
    breach = next(m for m in out if m["key"] == "breach")
    assert breach["changes"]["7d"]["pct"] == pytest.approx(10)
    assert breach["daily"][-3:] == [100, 105, 110]
    assert not any(m["key"] == "currency" for m in out)   # divine alone is excluded


# ---------------------------------------------------------------- publish job

class FakeTime:
    def __init__(self, t):
        self.t = t

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s


def fake_server(fail_ninja=False):
    def handler(req: httpx.Request):
        host, path = req.url.host, req.url.path
        if host == "web.poecdn.com":
            cid = int(path.rsplit("/", 1)[-1])
            # Every requested hour returns one market; the "end" is the current hour.
            end = int(FAKE_NOW["t"] // 3600) * 3600 - 3600
            nxt = min(cid + 3600, end)
            return httpx.Response(200, json={"next_change_id": nxt, "markets": [{
                "league": "Test League", "market_id": "A|B", "market_pair": ["A", "B"],
                "volume_traded": {"A": 10, "B": 5}}]})
        if host == "assets.poe.ninja":
            ICON_HITS.append(path)
            return httpx.Response(200, content=b"RIFF....WEBPfake")
        if fail_ninja:
            return httpx.Response(503)
        if path.endswith("/leagues"):
            return httpx.Response(200, json=[{"id": "Test League", "name": "Test League"}])
        typ = req.url.params["type"]
        if "exchange" in path:
            items = {"Currency": [("exalted", "Exalted Orb", 0.5)],
                     "Breach": [("breachlord-sac", "Breachlord Sac", 0.01)]}.get(typ, [])
            ref = [{"id": i, "name": n, "image": f"https://assets.poe.ninja/poe2/items/{i}.webp"}
                   for i, n, _ in items]
            return httpx.Response(200, json={
                "core": {"primary": "divine", "items": [r for r in ref if r["id"] == "exalted"]},
                "items": [r for r in ref if r["id"] != "exalted"],
                "lines": [{"id": i, "primaryValue": v, "volumePrimaryValue": 100,
                           "sparkline": {"totalChange": 4.2, "data": [1, 2]}} for i, _, v in items]})
        if typ == "UniqueTablets":
            return httpx.Response(200, json={"lines": [{
                "id": 7, "name": "Test Tablet", "baseType": "Precursor Tablet", "category": "Tablet",
                "primaryValue": 3.0, "listingCount": 12, "levelRequired": 65, "detailsId": "test-tablet",
                "icon": "https://web.poecdn.com/gen/image/abc/Tablet.png",
                "implicitModifiers": [{"text": "Has (1-2) [Charm] Slots"}],
                "explicitModifiers": [{"text": "+(10-20) to [Strength|Strength]"}],
                "flavourText": "Old words\r\nnew lines"}]})
        return httpx.Response(200, json={"lines": []})
    return handler


ICON_HITS = []


FAKE_NOW = {"t": 0}


def make_cfg():
    return config_from_dict({
        "general": {"contact": "test@example.org"},
        "safety": {"max_retries": 0},
        "cx": {"backfill_hours": 3},
        "ninja": {"exchange_types": ["Currency", "Breach"], "item_types": ["UniqueTablets"]},
    })


def test_publish_end_to_end(tmp_path):
    site = tmp_path / "site"
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    summary = run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(fake_server()),
                  clock=ft.clock, sleep=ft.sleep, template_dir=REPO / "site_template")

    snap = json.loads((site / "data" / "snapshot.json").read_text())
    assert snap["league"] == "Test League" and snap["primary_currency"] == "divine"
    assert snap["prices"]["Exalted Orb"]["value"] == 0.5
    assert not snap["stale"]
    breach = next(s for s in snap["strategies"] if s["id"] == "breach")
    w1 = breach["windows"]["1d"]
    # Only the sac is priced (0.45 of the basket): sparkline 1 -> 2 gives about +1%
    assert w1["drops"] == pytest.approx((1.02 / 1.01 - 1) * 100, abs=0.01)
    assert w1["priced"] == pytest.approx(0.45) and w1["signal"] == "thin"
    assert breach["drops"][0]["items"][0]["name"] == "Breachlord Sac"
    assert any(p["id"] == "breach" for p in snap["catalog_problems"])  # catalysts unknown here
    trends = json.loads((site / "data" / "trends.json").read_text())
    assert trends["league"] == "Test League" and "mechanics" in trends
    assert (site / "index.html").exists() and (site / ".nojekyll").exists()
    assert summary["sources"] == {"currency_exchange": True, "poe_ninja": True}

    state = json.loads((site / "data" / "state.json").read_text())
    cursor = int(state["collector_state"]["cx:poe2:next_change_id"])
    cx_vol = json.loads((site / "data" / "cx_volume.json").read_text())
    assert cx_vol["series"]["A"]

    # ---- second run, one hour later: resumes CX from the saved cursor
    ft.t += 3600
    FAKE_NOW["t"] = ft.t
    seen = []
    base = fake_server()

    def spy(req):
        if req.url.host == "web.poecdn.com":
            seen.append(int(req.url.path.rsplit("/", 1)[-1]))
        return base(req)

    run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(spy),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    assert seen[0] == cursor
    hist = json.loads((site / "data" / "history.json").read_text())
    assert len(hist["series"]["Exalted Orb"]) == 2
    assert hist["series"]["Exalted Orb"][-1][2] == 100   # volume kept for the crowding signal

    # ---- third run: poe.ninja down -> last prices kept, marked stale, page still published
    ft.t += 3600
    FAKE_NOW["t"] = ft.t
    run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(fake_server(fail_ninja=True)),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    snap3 = json.loads((site / "data" / "snapshot.json").read_text())
    assert snap3["stale"] is True
    assert snap3["prices"]["Exalted Orb"]["value"] == 0.5
    assert snap3["sources"]["poe_ninja"]["ok"] is False
    state3 = json.loads((site / "data" / "state.json").read_text())
    ninja_health = next(r for r in state3["source_health"] if r["host"] == "poe.ninja")
    assert ninja_health["consecutive_errors"] == 1  # persisted for the next run's breaker


def test_old_names_are_not_carried_forward(tmp_path):
    """A price that vanished upstream (e.g. a renamed item) must not live on forever."""
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "data" / "snapshot.json").write_text(json.dumps({"prices": {
        "old-slug-name": {"value": 1.0, "category": "Currency", "as_of": 1},
    }}))
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    snap = json.loads((site / "data" / "snapshot.json").read_text())
    assert "old-slug-name" not in snap["prices"]
    assert snap["prices"]["Exalted Orb"]["as_of"] > 0


def test_icons_and_item_details(tmp_path):
    site = tmp_path / "site"
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    ICON_HITS.clear()
    run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    snap = json.loads((site / "data" / "snapshot.json").read_text())
    ex = snap["prices"]["Exalted Orb"]
    # poe.ninja asset icons are downloaded into the site and served locally
    assert ex["img"].startswith("img/") and (site / ex["img"]).exists()
    assert "icon" not in ex
    # GGG's CDN is linked directly, never downloaded
    assert snap["prices"]["Test Tablet"]["img"].startswith("https://web.poecdn.com/")
    assert len(ICON_HITS) == 2  # exalted + splinter

    items = json.loads((site / "data" / "items.json").read_text())["items"]
    t = items["Test Tablet"]
    assert t["implicit"] == ["Has (1-2) Charm Slots"]
    assert t["explicit"] == ["+(10-20) to Strength"]
    assert t["level"] == 65 and t["base"] == "Precursor Tablet"
    assert "\r" not in t["flavour"]

    # next run: icons already cached, nothing re-downloaded
    ICON_HITS.clear()
    ft.t += 3600
    FAKE_NOW["t"] = ft.t
    run(make_cfg(), site, REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    assert ICON_HITS == []


def test_icon_budget_caps_downloads(tmp_path):
    cfg = make_cfg()
    cfg.publish.icon_budget = 1
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    ICON_HITS.clear()
    run(cfg, tmp_path / "site", REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    snap = json.loads((tmp_path / "site" / "data" / "snapshot.json").read_text())
    assert len(ICON_HITS) == 1
    assert snap["icons"]["downloaded"] == 1 and snap["icons"]["pending"] == 1
    # most valuable item gets its icon first
    assert snap["prices"]["Exalted Orb"].get("img") and not snap["prices"]["Breachlord Sac"].get("img")


def test_strategy_items_get_icons_first(tmp_path):
    """Cheap items used by strategies jump the queue ahead of expensive ones."""
    cfg = make_cfg()
    cfg.publish.icon_budget = 1
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    ICON_HITS.clear()
    run(cfg, tmp_path / "site", REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    # Exalted Orb is a reference currency AND used by strategies: it goes first.
    assert ICON_HITS == ["/poe2/items/exalted.webp"]


def test_window_longer_than_history_is_too_early():
    s = parse(strat())
    prices = px(Sac=1.2, Cat_A=0.2, Cat_B=0.1, Tablet=1.0)
    h = hist(("Sac", [(7, 1.0, 100)]), ("Cat A", [(7, 0.1, 100)]))
    r = score_strategy(s, PriceBook(prices, h, NOW), prices)
    assert r["windows"]["14d"]["signal"] == "early"
    assert r["windows"]["7d"]["signal"] != "early"


def test_scores_are_relative_to_the_whole_market():
    """If the divine falls and everything doubles in divine, no strategy is 'rising'."""
    names = [f"Thing {i}" for i in range(12)] + ["Sac", "Cat A", "Cat B", "Tablet"]
    prices = {n: {"value": 2.0, "kind": "exchange", "volume": 100, "category": "Currency"} for n in names}
    h = {"series": {n: [[NOW - 7 * DAY, 1.0, 100]] for n in names}}
    book = PriceBook(prices, h, NOW)
    market = book.set_market(prices)
    assert market["7d"] == pytest.approx(100)
    r = score_strategy(parse(strat()), book, prices)
    w = r["windows"]["7d"]
    assert w["drops"] == pytest.approx(0) and w["momentum"] == pytest.approx(0)
    assert w["signal"] == "steady" and w["market"] == pytest.approx(100)
    # one drop doubling again on top of the market shows up as +100% against it
    prices["Sac"]["value"] = 4.0
    book = PriceBook(prices, h, NOW)
    book.set_market(prices)
    assert score_strategy(parse(strat()), book, prices)["drops"][0]["change"]["7d"] > 50


def test_materials_cost_per_map():
    s = parse(strat(materials=[
        {"item": "Tablet", "qty": 2, "uses": 10},
        {"item": "Sac", "qty": 1, "optional": True},
        {"item": "Waystone", "priced": False, "note": "self-sustained"},
    ], how_to_run=["Run it"], setup={"tablets": "Two"}))
    prices = px(Sac=1.2, Tablet=1.0)
    r = score_strategy(s, PriceBook(prices, {}, NOW), prices)
    assert r["cost_per_map"] == pytest.approx(0.2)          # optional sac left out
    tab, sac, way = r["materials"]
    assert tab["cost"] == pytest.approx(0.2) and sac["cost"] == pytest.approx(1.2)
    assert way["unit"] is None and way["change"] is None
    assert r["how_to_run"] == ["Run it"] and r["setup"]["tablets"] == "Two"
    assert unknown_items([s], ["sac", "cat a", "cat b", "tablet", "big ring"]) == []  # unpriced not checked


@pytest.mark.parametrize("bad,msg", [
    ({"materials": [{"qty": 1}]}, "item"),
    ({"materials": [{"item": "X", "uses": 0}]}, "uses"),
    ({"how_to_run": "do it"}, "how_to_run"),
    ({"setup": {"tablet": "x"}}, "setup"),
])
def test_invalid_run_sheet_rejected(bad, msg):
    with pytest.raises(StrategyError, match=msg):
        parse(strat(**bad))


def test_atlas_picks_match_the_tree():
    from poe2sa.strategies import unknown_atlas
    atlas = json.loads((REPO / "site_template" / "data" / "atlas.json").read_text())
    strategies, _ = load_dir(REPO / "strategies")
    assert unknown_atlas(strategies, atlas) == []
    assert sum(1 for s in strategies if s.atlas_picks) >= 6


def test_atlas_data_is_sane():
    atlas = json.loads((REPO / "site_template" / "data" / "atlas.json").read_text())
    sizes = {t["key"]: t["points"] for t in atlas["trees"]}
    # published 1.0 sizes for the league trees
    assert sizes == {"core": 80, "abyss": 35, "breach": 32, "delirium": 31, "expedition": 24,
                     "ritual": 36, "temple": 36}
    nodes = atlas["nodes"]
    assert all(a in nodes and b in nodes for a, b, *_ in atlas["edges"])


def test_bad_atlas_pick_reported():
    from poe2sa.strategies import unknown_atlas
    atlas = {"nodes": {"1": {"name": "Lord of the Pit", "choices": ["for each closed Pit"]}}}
    s = parse(strat(atlas_picks=["Lord of the Pit", "Nope", {"node": "Lord of the Pit", "choice": "zzz"}]))
    assert unknown_atlas([s], atlas)[0]["atlas"] == ["Nope", "Lord of the Pit (no option matches 'zzz')"]
