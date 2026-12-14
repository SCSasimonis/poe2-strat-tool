"""Strategy catalog (v2): load and validate strategy files.

Each strategy is a *basket*: the signature items it drops and the items it uses
up, each with a rough weight for its share of the strategy's value. The hourly
job (momentum.py) prices the basket now and in the past to decide whether the
strategy is rising, cooling or getting crowded.

    python -m poe2sa.strategies --check strategies
    python -m poe2sa.strategies --check strategies --prices site/data/snapshot.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

TIERS = {"S", "A", "B", "C", "D", "unrated"}
COVERAGE = {"full", "partial"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


@dataclass
class Entry:
    """One basket line: a single item, or a group of similar items sharing one weight."""
    label: str
    items: list[str]
    weight: float


@dataclass
class Material:
    """Something a map (or run) uses up, for the cost-per-map estimate."""
    item: str
    qty: float = 1.0          # how many go into one map
    uses: float = 1.0         # maps one item lasts (tablets: 10)
    optional: bool = False    # shown, but not in the cost total
    priced: bool = True       # False: not on poe.ninja (Waystones, Baryas); shown without a price
    price: float | None = None  # fixed price override, in divine
    note: str = ""

    @property
    def per_map(self) -> float:
        return self.qty / self.uses


@dataclass
class Strategy:
    id: str
    name: str
    mechanic: str
    tier: str
    summary: str
    drops: list[Entry]
    inputs: list[Entry]
    cost_share: float = 0.2
    coverage: str = "full"
    coverage_note: str = ""
    lottery: list[str] = field(default_factory=list)
    investment: str = ""
    build_needs: str = ""
    backers: list[dict] = field(default_factory=list)
    youtube_query: str = ""
    guides: list[dict] = field(default_factory=list)
    atlas: dict = field(default_factory=dict)
    notes: str = ""
    setup: dict = field(default_factory=dict)
    how_to_run: list[str] = field(default_factory=list)
    pick_up: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    mistakes: list[str] = field(default_factory=list)
    materials: list[Material] = field(default_factory=list)
    run_unit: str = "map"
    returns: str = ""
    atlas_picks: list = field(default_factory=list)
    file: str = ""

    def all_items(self) -> list[str]:
        out = [i for e in self.drops + self.inputs for i in e.items] + list(self.lottery)
        out += [m.item for m in self.materials if m.priced]
        return list(dict.fromkeys(out))


class StrategyError(Exception):
    pass


def _norm(name: str) -> str:
    return " ".join(str(name).lower().split())


def _entries(raw, where: str, required: bool) -> list[Entry]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise StrategyError(f"{where} must be a list")
    if required and not raw:
        raise StrategyError(f"{where} needs at least one line")
    out = []
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            raise StrategyError(f"{where}[{i}] must be a mapping")
        w = e.get("weight")
        if not isinstance(w, (int, float)) or w <= 0:
            raise StrategyError(f"{where}[{i}] needs a weight > 0")
        if "item" in e and "items" in e:
            raise StrategyError(f"{where}[{i}] has both 'item' and 'items'")
        if "item" in e:
            items = [str(e["item"]).strip()]
            label = str(e.get("label") or items[0])
        elif isinstance(e.get("items"), list) and e["items"]:
            items = [str(x).strip() for x in e["items"]]
            if not e.get("label"):
                raise StrategyError(f"{where}[{i}] is a group and needs a 'label'")
            label = str(e["label"])
        else:
            raise StrategyError(f"{where}[{i}] needs 'item' or a non-empty 'items' list")
        out.append(Entry(label, items, float(w)))
    total = sum(e.weight for e in out)
    for e in out:  # weights are shares, so they always add up to 1
        e.weight = e.weight / total
    return out


def _strings(raw, where: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise StrategyError(f"{where} must be a list of text lines")
    return [x.strip() for x in raw]


def _materials(raw) -> list[Material]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StrategyError("materials must be a list")
    out = []
    for i, m in enumerate(raw):
        if not isinstance(m, dict) or not m.get("item"):
            raise StrategyError(f"materials[{i}] needs an 'item'")
        qty, uses = m.get("qty", 1), m.get("uses", 1)
        if not isinstance(qty, (int, float)) or qty < 0:
            raise StrategyError(f"materials[{i}] qty must be a number >= 0")
        if not isinstance(uses, (int, float)) or uses <= 0:
            raise StrategyError(f"materials[{i}] uses must be a number > 0")
        price = m.get("price")
        if price is not None and (not isinstance(price, (int, float)) or price < 0):
            raise StrategyError(f"materials[{i}] price must be a number >= 0")
        out.append(Material(str(m["item"]).strip(), float(qty), float(uses), bool(m.get("optional", False)),
                            bool(m.get("priced", True)), None if price is None else float(price),
                            str(m.get("note", "")).strip()))
    return out


def parse(data: dict, file: str = "") -> Strategy:
    if not isinstance(data, dict):
        raise StrategyError("file must contain a mapping")
    if "per_map" in data:
        raise StrategyError("old v1 format (per_map); see strategies/README.md for the v2 format")
    for key in ("id", "name", "mechanic", "tier", "drops"):
        if key not in data:
            raise StrategyError(f"missing '{key}'")
    sid = str(data["id"])
    if not ID_RE.match(sid):
        raise StrategyError("id must be lowercase letters, digits and dashes (2-64 chars)")
    tier = str(data["tier"])
    if tier not in TIERS:
        raise StrategyError(f"tier must be one of {sorted(TIERS)}")
    coverage = str(data.get("coverage", "full"))
    if coverage not in COVERAGE:
        raise StrategyError("coverage must be 'full' or 'partial'")
    k = data.get("cost_share", 0.2)
    if not isinstance(k, (int, float)) or not 0 <= k <= 1:
        raise StrategyError("cost_share must be between 0 and 1")
    lottery = data.get("lottery") or []
    if not isinstance(lottery, list):
        raise StrategyError("lottery must be a list of item names")
    pop = data.get("popularity") or {}
    backers = pop.get("backers") or []
    if not isinstance(backers, list) or not all(isinstance(b, dict) and b.get("name") for b in backers):
        raise StrategyError("popularity.backers must be a list of {name, rating}")
    guides = data.get("guides") or []
    if not isinstance(guides, list) or not all(isinstance(g, dict) and g.get("url") for g in guides):
        raise StrategyError("guides must be a list of {site, title, url, updated}")
    return Strategy(
        id=sid, name=str(data["name"]), mechanic=str(data["mechanic"]).lower(), tier=tier,
        summary=str(data.get("summary", "")).strip(),
        drops=_entries(data.get("drops"), "drops", True),
        inputs=_entries(data.get("inputs"), "inputs", False),
        cost_share=float(k), coverage=coverage,
        coverage_note=str(data.get("coverage_note", "")).strip(),
        lottery=[str(x).strip() for x in lottery],
        investment=str(data.get("investment", "")), build_needs=str(data.get("build_needs", "")),
        backers=backers, youtube_query=str(pop.get("youtube_query", "")),
        guides=guides, atlas=data.get("atlas") or {}, notes=str(data.get("notes", "")).strip(),
        setup=_setup(data.get("setup")),
        how_to_run=_strings(data.get("how_to_run"), "how_to_run"),
        pick_up=_strings(data.get("pick_up"), "pick_up"), skip=_strings(data.get("skip"), "skip"),
        mistakes=_strings(data.get("mistakes"), "mistakes"),
        materials=_materials(data.get("materials")),
        run_unit=str(data.get("run_unit", "map")), returns=str(data.get("returns", "")).strip(),
        atlas_picks=_picks(data.get("atlas_picks")),
        file=file,
    )


def _picks(raw) -> list:
    """Atlas nodes: "Name" or {node: Name, choice: phrase from the option to pick}."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StrategyError("atlas_picks must be a list")
    out = []
    for i, p in enumerate(raw):
        if isinstance(p, str) and p.strip():
            out.append(p.strip())
        elif isinstance(p, dict) and isinstance(p.get("node"), str):
            if set(p) - {"node", "choice"}:
                raise StrategyError(f"atlas_picks[{i}] only takes 'node' and 'choice'")
            out.append({"node": p["node"].strip(), **({"choice": str(p["choice"])} if p.get("choice") else {})})
        else:
            raise StrategyError(f"atlas_picks[{i}] must be a node name or {{node, choice}}")
    return out


def unknown_atlas(strategies: list[Strategy], atlas: dict) -> list[dict]:
    """Atlas picks that aren't nodes in the tree, or choices no option matches."""
    def norm(s):
        return " ".join(str(s).lower().replace("\u2019", "'").split())
    nodes = list((atlas.get("nodes") or {}).values())
    out = []
    for s in strategies:
        bad = []
        for p in s.atlas_picks:
            name = p if isinstance(p, str) else p["node"]
            hits = [n for n in nodes if norm(n["name"]) == norm(name)]
            if not hits:
                bad.append(name)
            elif isinstance(p, dict) and p.get("choice") and not any(
                    norm(p["choice"]) in norm(c) for n in hits for c in n.get("choices", [])):
                bad.append(f"{name} (no option matches '{p['choice']}')")
        if bad:
            out.append({"file": s.file, "id": s.id, "atlas": bad})
    return out


SETUP_KEYS = {"atlas", "atlas_notes", "atlas_master", "tablets", "waystones", "other"}


def _setup(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise StrategyError("setup must be a mapping")
    unknown = set(raw) - SETUP_KEYS
    if unknown:
        raise StrategyError(f"unknown setup keys: {', '.join(sorted(unknown))}")
    if "atlas" in raw:
        _strings(raw["atlas"], "setup.atlas")
    return raw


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


def unknown_items(strategies: list[Strategy], price_names) -> list[dict]:
    """Item names in the catalog that poe.ninja doesn't list (typos or renamed items)."""
    known = {_norm(n) for n in price_names}
    out = []
    for s in strategies:
        missing = [i for i in s.all_items() if _norm(i) not in known]
        if missing:
            out.append({"file": s.file, "id": s.id, "items": missing})
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Validate strategy files")
    p.add_argument("--check", default="strategies", help="folder of strategy YAML files")
    p.add_argument("--prices", help="snapshot.json to check item names against")
    args = p.parse_args(argv)
    strategies, errors = load_dir(args.check)
    for s in strategies:
        print(f"ok    {s.file}: {s.name} [{s.tier}, {s.coverage}]")
    for e in errors:
        print(f"ERROR {e['file']}: {e['error']}")
    bad = []
    if args.prices:
        names = json.loads(Path(args.prices).read_text(encoding="utf-8")).get("prices", {})
        bad = unknown_items(strategies, names)
        for b in bad:
            print(f"NAME  {b['file']}: not on poe.ninja: {', '.join(b['items'])}")
    return 1 if errors or bad else 0


if __name__ == "__main__":
    sys.exit(main())
