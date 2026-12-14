"""Strategy files: load, validate, and score them against live prices.

One YAML file per strategy in strategies/. Run `python -m poe2sa.strategies --check strategies`
to validate them (CI does this on every push).
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

STATUSES = {"template", "draft", "verified"}
VARIANCE = {"steady", "mixed", "lottery"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


@dataclass
class Line:
    item: str
    qty: float
    price: float | None = None   # fixed price override (in the snapshot's primary currency)
    note: str = ""


@dataclass
class Strategy:
    id: str
    name: str
    mechanic: str
    status: str
    minutes_per_map: float
    inputs: list[Line]
    outputs: list[Line]
    variance: str = "mixed"
    budget_min: float = 0.0
    build_gate: str = ""
    patch: str = ""
    atlas: dict = field(default_factory=dict)
    notes: str = ""
    sources: list[dict] = field(default_factory=list)
    file: str = ""


class StrategyError(Exception):
    pass


def _lines(raw, where: str) -> list[Line]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StrategyError(f"{where} must be a list")
    out = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict) or "item" not in entry or "qty" not in entry:
            raise StrategyError(f"{where}[{i}] needs 'item' and 'qty'")
        qty = entry["qty"]
        if not isinstance(qty, (int, float)) or qty < 0:
            raise StrategyError(f"{where}[{i}] qty must be a number >= 0")
        price = entry.get("price")
        if price is not None and (not isinstance(price, (int, float)) or price < 0):
            raise StrategyError(f"{where}[{i}] price must be a number >= 0")
        out.append(Line(str(entry["item"]).strip(), float(qty),
                        None if price is None else float(price), str(entry.get("note", ""))))
    return out


def parse(data: dict, file: str = "") -> Strategy:
    if not isinstance(data, dict):
        raise StrategyError("file must contain a mapping")
    for key in ("id", "name", "mechanic", "status", "minutes_per_map", "per_map"):
        if key not in data:
            raise StrategyError(f"missing '{key}'")
    sid = str(data["id"])
    if not ID_RE.match(sid):
        raise StrategyError("id must be lowercase letters, digits and dashes")
    if data["status"] not in STATUSES:
        raise StrategyError(f"status must be one of {sorted(STATUSES)}")
    variance = data.get("variance", "mixed")
    if variance not in VARIANCE:
        raise StrategyError(f"variance must be one of {sorted(VARIANCE)}")
    minutes = data["minutes_per_map"]
    if not isinstance(minutes, (int, float)) or minutes <= 0:
        raise StrategyError("minutes_per_map must be a number > 0")
    per_map = data["per_map"] or {}
    outputs = _lines(per_map.get("outputs"), "per_map.outputs")
    if not outputs:
        raise StrategyError("per_map.outputs needs at least one line")
    return Strategy(
        id=sid, name=str(data["name"]), mechanic=str(data["mechanic"]), status=data["status"],
        minutes_per_map=float(minutes), inputs=_lines(per_map.get("inputs"), "per_map.inputs"),
        outputs=outputs, variance=variance, budget_min=float(data.get("budget_min", 0) or 0),
        build_gate=str(data.get("build_gate", "")), patch=str(data.get("patch", "")),
        atlas=data.get("atlas") or {}, notes=str(data.get("notes", "")).strip(),
        sources=data.get("sources") or [], file=file,
    )


def load_dir(folder: str | Path) -> tuple[list[Strategy], list[dict]]:
    """Return (strategies, errors). A bad file is reported, never fatal."""
    strategies, errors, seen = [], [], set()
    for path in sorted(Path(folder).glob("*.y*ml")):
        try:
            s = parse(yaml.safe_load(path.read_text(encoding="utf-8")), path.name)
            if s.id in seen:
                raise StrategyError(f"duplicate id '{s.id}'")
            seen.add(s.id)
            strategies.append(s)
        except (StrategyError, yaml.YAMLError) as exc:
            errors.append({"file": path.name, "error": str(exc)})
    return strategies, errors


# ------------------------------------------------------------------ scoring

def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _value(line: Line, prices: dict[str, float]) -> float | None:
    if line.price is not None:
        return line.qty * line.price
    p = prices.get(_norm(line.item))
    return None if p is None else line.qty * p


def score(s: Strategy, prices: dict[str, float], old_prices: dict[str, float] | None = None) -> dict:
    """Expected value per map and per hour at the given prices.

    prices: lowercased item name -> price in the primary currency.
    old_prices: same, from trend_days ago, for the trend figure.
    """
    missing, in_cost, out_value = [], 0.0, 0.0
    for line in s.inputs:
        v = _value(line, prices)
        if v is None:
            missing.append(line.item)
        else:
            in_cost += v
    breakdown = []
    for line in s.outputs:
        v = _value(line, prices)
        if v is None:
            missing.append(line.item)
        else:
            out_value += v
        breakdown.append({"item": line.item, "qty": line.qty, "value": v})
    per_map = out_value - in_cost
    per_hour = per_map * 60.0 / s.minutes_per_map

    trend_pct = None
    if old_prices:
        old = 0.0
        comparable = True
        for line in s.inputs + s.outputs:
            if line.price is None and _norm(line.item) not in old_prices:
                comparable = False
                break
        if comparable and not missing:
            old_in = sum(_value(l, old_prices) or 0.0 for l in s.inputs)
            old_out = sum(_value(l, old_prices) or 0.0 for l in s.outputs)
            old = old_out - old_in
            if abs(old) > 1e-9:
                trend_pct = round((per_map - old) / abs(old) * 100, 1)

    # Top outputs by share of value (what the strategy actually lives on).
    breakdown.sort(key=lambda b: b["value"] or 0, reverse=True)
    return {
        "id": s.id, "name": s.name, "mechanic": s.mechanic, "status": s.status,
        "variance": s.variance, "budget_min": s.budget_min, "build_gate": s.build_gate,
        "patch": s.patch, "minutes_per_map": s.minutes_per_map,
        "input_cost": round(in_cost, 4), "output_value": round(out_value, 4),
        "profit_per_map": round(per_map, 4), "profit_per_hour": round(per_hour, 3),
        "complete": not missing, "missing_prices": sorted(set(missing)),
        "trend_pct": trend_pct, "outputs": breakdown,
        "inputs": [{"item": l.item, "qty": l.qty, "value": _value(l, prices)} for l in s.inputs],
        "atlas": s.atlas, "notes": s.notes, "sources": s.sources, "file": s.file,
    }


def rank(results: list[dict]) -> list[dict]:
    """Complete estimates first, then by profit per hour."""
    return sorted(results, key=lambda r: (not r["complete"], -r["profit_per_hour"]))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Validate strategy files")
    p.add_argument("--check", default="strategies", help="folder of strategy YAML files")
    args = p.parse_args(argv)
    strategies, errors = load_dir(args.check)
    for s in strategies:
        print(f"ok    {s.file}: {s.name} [{s.status}]")
    for e in errors:
        print(f"ERROR {e['file']}: {e['error']}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
