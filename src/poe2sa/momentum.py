"""Momentum scoring: is a strategy's basket gaining or losing value?

For each strategy and window (1, 7 and 14 days):

    O = sum of w_i * (p_now / p_then - 1) over the signature drops   (drop value change)
    C = the same over the inputs                                     (cost change)
    M = O - k * C                                                    (momentum; k = cost share)

Weights are re-normalised over the lines that have a price at both ends, and the
share of weight that was priced is reported, so missing prices never read as
"no change". Lottery drops are kept out of the score.

Past prices come from our own hourly history when it reaches back far enough,
otherwise from poe.ninja's 7-point daily sparkline (1 and 7 days only).
Volume change needs our own history (poe.ninja's overview only gives today's).
"""
from __future__ import annotations

import math
import re
from statistics import median

from .strategies import Entry, Strategy

DAY = 86400
WINDOWS = {"1d": 1, "7d": 7, "14d": 14}
# Thresholds are written for 7 days; shorter windows need smaller moves to count.
SCALE = {"1d": 0.5, "7d": 1.0, "14d": 1.3}
TH = {"rising_m": 10.0, "rising_vol_floor": -10.0, "crowd_vol": 25.0, "crowd_o": -5.0,
      "cool_o": -10.0, "squeeze_c": 15.0, "squeeze_gap": 10.0}

SIGNALS = {
    "rising": "Rising", "crowding": "Crowding", "cooling": "Cooling",
    "squeeze": "Cost squeeze", "steady": "Steady",
    "partial": "Partial data", "thin": "Not enough prices", "early": "Too early to tell",
}


def _norm(name: str) -> str:
    return " ".join(str(name).lower().split())


class PriceBook:
    """Current prices plus the ways of looking a price up in the past."""

    def __init__(self, prices: dict, history: dict, now: int):
        self.now = now
        self.cur = {_norm(n): p for n, p in prices.items()}
        self.names = {_norm(n): n for n in prices}
        self.hist = {_norm(n): pts for n, pts in (history.get("series") or {}).items()}
        self.market: dict[str, float | None] = {w: None for w in WINDOWS}   # set by set_market()

    def set_market(self, prices: dict) -> dict:
        """Whole-market move per window: how much the divine itself moved against everything.

        Early in a league the divine swings hard, so raw divine prices make every strategy look
        like it's rising or falling together. Strategy scores divide by this factor and so
        measure each basket against the market as a whole.
        """
        w = _index_weights(prices, None, None)
        entries = [Entry(n, [n], wt) for n, wt in w.items()]
        out = {"daily": _daily_series(prices, w) if len(w) >= 10 else []}
        for win in WINDOWS:
            b = basket(self, entries, win) if len(entries) >= 10 else {"pct": None}
            self.market[win] = None if b["pct"] is None else 1 + b["pct"] / 100
            out[win] = b["pct"]
        return out

    def value(self, name: str) -> float | None:
        p = self.cur.get(_norm(name))
        return p.get("value") if p else None

    def volume(self, name: str) -> float | None:
        p = self.cur.get(_norm(name))
        if not p:
            return None
        v = p.get("volume") if p.get("kind") == "exchange" else p.get("listings")
        return float(v) if v is not None else None

    def then(self, name: str, window: str) -> tuple[float | None, str | None, float | None, float]:
        """(price then, source, volume then, days actually covered)."""
        key = _norm(name)
        now_p = self.value(name)
        if not now_p:
            return None, None, None, 0.0
        days = WINDOWS[window]
        target = self.now - days * DAY
        pts = self.hist.get(key) or []
        if pts and pts[0][0] <= target + max(3 * 3600, days * DAY * 0.1):
            best = min(pts, key=lambda pt: abs(pt[0] - target))
            if best[1]:
                vol = best[2] if len(best) > 2 else None
                return best[1], "history", vol, (self.now - best[0]) / DAY
        if window == "14d":
            return None, None, None, 0.0
        spark = (self.cur.get(key) or {}).get("spark") or {}
        data = spark.get("data") or []
        if len(data) < 2 or data[-1] is None:
            return None, None, None, 0.0
        if window == "1d":
            then_d, covered = data[-2], 1.0
        else:
            idx = next((i for i, d in enumerate(data) if d is not None), None)
            then_d = data[idx] if idx is not None else None
            covered = float(len(data) - 1 - idx) if idx is not None else 0.0
        if then_d is None or covered < 1:
            return None, None, None, 0.0
        denom = 1 + data[-1] / 100
        if denom <= 0 or 1 + then_d / 100 <= 0:
            return None, None, None, 0.0
        return now_p * (1 + then_d / 100) / denom, "ninja", None, covered

    def change(self, name: str, window: str, relative: bool = False) -> float | None:
        old, _, _, _ = self.then(name, window)
        now_p = self.value(name)
        if not old or not now_p:
            return None
        mkt = (self.market.get(window) if relative else None) or 1.0
        return (now_p / old / mkt - 1) * 100


def _entry_change(book: PriceBook, e: Entry, window: str, relative: bool = False) -> dict:
    ratios, sources, days, vol_now, vol_then = [], [], [], 0.0, 0.0
    for name in e.items:
        old, src, vol_old, covered = book.then(name, window)
        now_p = book.value(name)
        if not old or not now_p:
            continue
        ratios.append(now_p / old)
        sources.append(src)
        days.append(covered)
        vn = book.volume(name)
        if vol_old and vn is not None:
            vol_now += vn
            vol_then += vol_old
    if not ratios:
        return {"priced": False}
    mkt = book.market.get(window) if relative else None
    return {"priced": True, "ratio": sum(ratios) / len(ratios) / (mkt or 1.0), "sources": sources,
            "days": min(days), "vol_now": vol_now, "vol_then": vol_then}


def basket(book: PriceBook, entries: list[Entry], window: str, relative: bool = False) -> dict:
    """Weighted value change of a basket over a window (optionally against the whole market)."""
    priced_w = acc = vn = vt = 0.0
    sources, days = set(), []
    for e in entries:
        c = _entry_change(book, e, window, relative)
        if not c["priced"]:
            continue
        priced_w += e.weight
        acc += e.weight * (c["ratio"] - 1)
        sources.update(c["sources"])
        days.append(c["days"])
        vn += c["vol_now"]
        vt += c["vol_then"]
    if priced_w <= 0:
        return {"pct": None, "priced": 0.0, "sources": [], "days": 0, "vol_pct": None}
    return {
        "pct": round(acc / priced_w * 100, 2), "priced": round(priced_w, 3),
        "sources": sorted(sources), "days": round(min(days), 1),
        "vol_pct": round((vn / vt - 1) * 100, 1) if vt > 0 else None,
    }


def signal(o: float | None, c: float | None, m: float | None, vol: float | None,
           window: str = "7d") -> str:
    if o is None or m is None:
        return "thin"
    s = SCALE[window]
    c = c or 0.0
    if vol is not None and vol >= TH["crowd_vol"] * s and o <= TH["crowd_o"] * s:
        return "crowding"
    if o <= TH["cool_o"] * s and (vol is None or vol < 0):
        return "cooling"
    if c >= TH["squeeze_c"] * s and c - o >= TH["squeeze_gap"] * s:
        return "squeeze"
    if m >= TH["rising_m"] * s and (vol is None or vol >= TH["rising_vol_floor"] * s):
        return "rising"
    return "steady"


def confidence(priced: float, sources: list[str], days: float, window: str) -> str:
    if priced < 0.6:
        return "low"
    if priced >= 0.8 and sources == ["history"] and days >= WINDOWS[window] * 0.9:
        return "high"
    return "medium"


def _item_rows(book: PriceBook, entries: list[Entry], prices: dict) -> list[dict]:
    rows = []
    for e in entries:
        items = []
        for name in e.items:
            real = book.names.get(_norm(name), name)
            p = prices.get(real) or {}
            items.append({"name": real, "value": p.get("value"), "img": p.get("img"),
                          "change": {w: _r(book.change(name, w, True)) for w in WINDOWS}})
        change = {}
        for w in WINDOWS:
            c = _entry_change(book, e, w, relative=True)
            change[w] = round((c["ratio"] - 1) * 100, 1) if c["priced"] else None
        rows.append({"label": e.label, "weight": round(e.weight, 3), "items": items,
                     "change": change})
    return rows


def _r(x, nd=1):
    return None if x is None else round(x, nd)


def score_strategy(s: Strategy, book: PriceBook, prices: dict) -> dict:
    windows = {}
    for w in WINDOWS:
        o = basket(book, s.drops, w, relative=True)
        c = basket(book, s.inputs, w, relative=True) if s.inputs else {"pct": None, "priced": 0.0, "sources": []}
        m = None if o["pct"] is None else round(o["pct"] - s.cost_share * (c["pct"] or 0.0), 2)
        sig = signal(o["pct"], c["pct"], m, o["vol_pct"], w)
        if s.coverage == "partial":
            sig = "partial"
        elif o["pct"] is None:
            sig = "early"      # no price this far back yet (e.g. 14 days into a 3-day-old league)
        elif o["priced"] < 0.6:
            sig = "thin"
        windows[w] = {
            "drops": o["pct"], "costs": c["pct"], "momentum": m, "volume": o["vol_pct"],
            "signal": sig, "confidence": confidence(o["priced"], o["sources"], o["days"], w),
            "priced": o["priced"], "source": "/".join(o["sources"]) or None,
            "days": o["days"],
            "market": None if book.market.get(w) is None else round((book.market[w] - 1) * 100, 2),
        }
    lottery = []
    for name in s.lottery:
        real = book.names.get(_norm(name), name)
        p = prices.get(real) or {}
        lottery.append({"name": real, "value": p.get("value"), "img": p.get("img"),
                        "change": {w: _r(book.change(name, w, True)) for w in WINDOWS}})
    materials, total, missing = [], 0.0, []
    for m in s.materials:
        real = book.names.get(_norm(m.item), m.item)
        p = prices.get(real) or {}
        unit = m.price if m.price is not None else (p.get("value") if m.priced else None)
        cost = None if unit is None else unit * m.per_map
        if cost is not None and not m.optional:
            total += cost
        elif cost is None and m.priced and not m.optional:
            missing.append(m.item)
        materials.append({"item": real, "qty": m.qty, "uses": m.uses, "per_map": round(m.per_map, 4),
                          "optional": m.optional, "priced": m.priced, "unit": unit, "cost": cost,
                          "img": p.get("img"), "note": m.note,
                          "change": {w: _r(book.change(m.item, w)) for w in WINDOWS} if m.priced else None})
    return {
        "id": s.id, "name": s.name, "mechanic": s.mechanic, "tier": s.tier,
        "setup": s.setup, "atlas_picks": s.atlas_picks, "how_to_run": s.how_to_run, "pick_up": s.pick_up, "skip": s.skip,
        "mistakes": s.mistakes, "returns": s.returns, "run_unit": s.run_unit,
        "materials": materials, "cost_per_map": round(total, 5), "cost_missing": missing,
        "daily": {"drops": _daily_series(prices, _flat_weights(s.drops, book, prices)),
                  "costs": _daily_series(prices, _flat_weights(s.inputs, book, prices))},
        "summary": s.summary, "coverage": s.coverage, "coverage_note": s.coverage_note,
        "investment": s.investment, "build_needs": s.build_needs, "cost_share": s.cost_share,
        "backers": s.backers, "youtube_query": s.youtube_query, "guides": s.guides,
        "atlas": s.atlas, "notes": s.notes, "file": s.file,
        "windows": windows,
        "drops": _item_rows(book, s.drops, prices),
        "inputs": _item_rows(book, s.inputs, prices),
        "lottery": lottery,
    }


def _flat_weights(entries: list[Entry], book: PriceBook, prices: dict) -> dict[str, float]:
    """Entry weights spread over their items, keyed by the display name in prices."""
    out = {}
    for e in entries:
        names = [book.names[_norm(n)] for n in e.items if _norm(n) in book.names]
        for n in names:
            out[n] = out.get(n, 0.0) + e.weight / len(names)
    return out


SIGNAL_ORDER = {"rising": 0, "squeeze": 1, "crowding": 2, "steady": 3, "cooling": 4,
                "thin": 5, "early": 6, "partial": 7}


def rank(results: list[dict], window: str = "7d") -> list[dict]:
    def key(r):
        w = r["windows"][window]
        return (SIGNAL_ORDER.get(w["signal"], 9), -(w["momentum"] if w["momentum"] is not None else -1e9))
    return sorted(results, key=key)


# ------------------------------------------------------------ mechanic indexes

MECHANICS = [
    ("abyss", "Abyss", {"Abyss"}, None),
    ("breach", "Breach", {"Breach"}, None),
    ("delirium", "Delirium", {"Delirium"}, None),
    ("ritual", "Ritual omens", {"Ritual"}, re.compile(r"^Omen of")),
    ("expedition", "Expedition", {"Expedition"}, None),
    ("bossing", "Boss fragments", {"Fragments"}, re.compile(r"Crisis Fragment|^Origin ")),
    ("tablets", "Precursor tablets", {"PrecursorTablets"}, None),
    ("lineage", "Lineage supports", {"LineageSupportGems"}, None),
    ("essences", "Essences", {"Essences"}, None),
    ("soulcores", "Soul cores", {"SoulCores"}, None),
    ("runes", "Runes", {"Runes"}, None),
    ("gems", "Uncut gems", {"UncutGems"}, None),
    ("currency", "Currency", {"Currency"}, None),
]
WEIGHT_CAP = 0.2       # no single item may carry more than this share of an index
EXCLUDE = {"divine orb"}  # the unit of account can't move against itself


def _index_weights(prices: dict, cats: set | None, pattern) -> dict[str, float]:
    raw = {}
    for name, p in prices.items():
        if cats is None and p.get("kind") != "exchange":
            continue
        if (cats is not None and p.get("category") not in cats) or _norm(name) in EXCLUDE or p.get("stale"):
            continue
        if pattern and not pattern.search(name):
            continue
        vol = p.get("volume") if p.get("kind") == "exchange" else p.get("listings")
        if not vol or not p.get("value"):
            continue
        raw[name] = math.sqrt(p["value"] * vol)   # traded value, softened
    total = sum(raw.values())
    if not total:
        return {}
    w = {n: v / total for n, v in raw.items()}
    for _ in range(5):  # cap and redistribute
        over = {n for n, v in w.items() if v > WEIGHT_CAP}
        if not over or len(w) * WEIGHT_CAP < 1:
            break
        spare = sum(w[n] - WEIGHT_CAP for n in over)
        rest = sum(v for n, v in w.items() if n not in over)
        for n in w:
            w[n] = WEIGHT_CAP if n in over else w[n] + spare * w[n] / rest
    return w


def _daily_series(prices: dict, weights: dict) -> list[float | None]:
    """Index level for each of poe.ninja's 7 sparkline days, first available day = 100."""
    num, den = [0.0] * 7, [0.0] * 7
    for name, w in weights.items():
        data = ((prices[name].get("spark") or {}).get("data") or [])[-7:]
        data = [None] * (7 - len(data)) + list(data)
        for i, d in enumerate(data):
            if d is not None and 1 + d / 100 > 0:
                num[i] += w * (1 + d / 100)
                den[i] += w
    levels = [num[i] / den[i] if den[i] else None for i in range(7)]
    base = next((v for v in levels if v), None)
    return [None if v is None else round(v / base * 100, 2) for v in levels] if base else [None] * 7


def _hourly_series(book: PriceBook, weights: dict, max_points: int = 14 * 24) -> list[list]:
    """Index from our own hourly history: [[hour, level], ...], first hour = 100."""
    series = {n: {pt[0]: pt[1] for pt in book.hist.get(_norm(n), [])} for n in weights}
    hours = sorted({h for s in series.values() for h in s})[-max_points:]
    if len(hours) < 2:
        return []
    first = hours[0]
    base_items = {n for n, s in series.items() if s.get(first)}
    out = []
    for h in hours:
        num = den = 0.0
        for n in base_items:
            v = series[n].get(h)
            if v:
                num += weights[n] * v / series[n][first]
                den += weights[n]
        if den:
            out.append([h, round(num / den * 100, 2)])
    return out


def mechanic_indexes(prices: dict, book: PriceBook) -> list[dict]:
    out = []
    for key, label, cats, pattern in MECHANICS:
        w = _index_weights(prices, cats, pattern)
        if len(w) < 3:
            continue
        entries = [Entry(n, [n], wt) for n, wt in w.items()]
        changes = {}
        for win in WINDOWS:
            b = basket(book, entries, win)
            changes[win] = {"pct": b["pct"], "priced": b["priced"], "days": b["days"],
                            "source": "/".join(b["sources"]) or None, "volume": b["vol_pct"]}
        drivers = []
        for n, wt in w.items():
            ch = book.change(n, "7d")
            if ch is not None:
                drivers.append({"name": n, "weight": round(wt, 3), "change": round(ch, 1),
                                "impact": round(wt * ch, 2), "value": prices[n]["value"],
                                "img": prices[n].get("img")})
        drivers.sort(key=lambda d: abs(d["impact"]), reverse=True)
        out.append({"key": key, "label": label, "items": len(w), "changes": changes,
                    "daily": _daily_series(prices, w), "hourly": _hourly_series(book, w),
                    "drivers": drivers[:6]})
    out.sort(key=lambda m: -(m["changes"]["7d"]["pct"] or -1e9))
    return out


def summarise(results: list[dict]) -> dict:
    """Small counts for the page header."""
    out = {}
    for w in WINDOWS:
        sig = [r["windows"][w]["signal"] for r in results]
        out[w] = {k: sig.count(k) for k in SIGNALS if sig.count(k)}
    ms = [r["windows"]["7d"]["momentum"] for r in results if r["windows"]["7d"]["momentum"] is not None]
    out["median_7d"] = round(median(ms), 2) if ms else None
    return out
