"""Offline tests for strategy scoring and the hourly publish job."""
import json
from pathlib import Path

import httpx
import pytest

from poe2sa.config import config_from_dict
from poe2sa.publish import run
from poe2sa.strategies import StrategyError, load_dir, parse, rank, score

REPO = Path(__file__).resolve().parents[1]


def strat(**over):
    base = {
        "id": "test-strat", "name": "Test", "mechanic": "breach", "status": "draft",
        "minutes_per_map": 6,
        "per_map": {
            "inputs": [{"item": "Waystone", "qty": 1, "price": 0.5}],
            "outputs": [{"item": "Breach Splinter", "qty": 100}, {"item": "Exalted Orb", "qty": 2}],
        },
    }
    base.update(over)
    return base


# ---------------------------------------------------------------- strategies

def test_repo_strategy_files_are_valid():
    strategies, errors = load_dir(REPO / "strategies")
    assert errors == []
    assert len(strategies) >= 2


@pytest.mark.parametrize("bad, msg", [
    ({"status": "done"}, "status"),
    ({"minutes_per_map": 0}, "minutes_per_map"),
    ({"id": "Bad Id"}, "id"),
    ({"per_map": {"outputs": []}}, "outputs"),
    ({"per_map": {"outputs": [{"item": "X", "qty": -1}]}}, "qty"),
])
def test_invalid_strategies_rejected(bad, msg):
    with pytest.raises(StrategyError, match=msg):
        parse(strat(**bad))


def test_score_math_and_price_override():
    s = parse(strat())
    prices = {"breach splinter": 0.01, "exalted orb": 0.5}
    r = score(s, prices)
    # outputs 100*0.01 + 2*0.5 = 2.0 ; input 0.5 -> 1.5 per map ; 6 min -> 15 per hour
    assert r["output_value"] == pytest.approx(2.0)
    assert r["input_cost"] == pytest.approx(0.5)
    assert r["profit_per_map"] == pytest.approx(1.5)
    assert r["profit_per_hour"] == pytest.approx(15.0)
    assert r["complete"] and r["missing_prices"] == []


def test_missing_price_marks_incomplete_and_ranks_last():
    a = score(parse(strat(id="strat-a")), {"breach splinter": 0.01})          # exalted missing
    b = score(parse(strat(id="strat-b")), {"breach splinter": 0.001, "exalted orb": 0.01})
    assert not a["complete"] and a["missing_prices"] == ["Exalted Orb"]
    assert [r["id"] for r in rank([a, b])] == ["strat-b", "strat-a"]


def test_trend_against_older_prices():
    s = parse(strat())
    now = {"breach splinter": 0.01, "exalted orb": 0.5}     # 1.5 per map
    week_ago = {"breach splinter": 0.005, "exalted orb": 0.5}  # 1.0 per map
    assert score(s, now, week_ago)["trend_pct"] == pytest.approx(50.0)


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
                     "Breach": [("breach-splinter", "Breach Splinter", 0.01)]}.get(typ, [])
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
    breach = next(s for s in snap["strategies"] if s["id"] == "breach-splinters")
    assert breach["complete"]  # Waystone has a fixed price; splinter + exalt are priced
    assert breach["profit_per_hour"] == pytest.approx((100 * 0.01 + 2 * 0.5) * 60 / 5)
    delirium = next(s for s in snap["strategies"] if s["id"] == "delirium-splinters")
    assert "Simulacrum Splinter" in delirium["missing_prices"]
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
    assert snap["prices"]["Exalted Orb"].get("img") and not snap["prices"]["Breach Splinter"].get("img")


def test_strategy_items_get_icons_first(tmp_path):
    """Cheap items used by strategies jump the queue ahead of expensive ones."""
    cfg = make_cfg()
    cfg.publish.icon_budget = 1
    ft = FakeTime(1_800_000_000.0)
    FAKE_NOW["t"] = ft.t
    ICON_HITS.clear()
    run(cfg, tmp_path / "site", REPO / "strategies", transport=httpx.MockTransport(fake_server()),
        clock=ft.clock, sleep=ft.sleep, template_dir=None)
    # Exalted Orb is a reference currency AND used by the breach template: it goes first.
    assert ICON_HITS == ["/poe2/items/exalted.webp"]
