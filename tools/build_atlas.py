"""Turn the saved Atlas tree source into the compact file the site draws from.

    python tools/build_atlas.py atlas/source-1.0.json site_template/data/atlas.json

Positions come from the same layout rules as GGG's passive tree exports: each node sits
on an orbit (ring) around its group's centre, at an even angle step for that orbit.
"""
from __future__ import annotations

import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

TREES = {  # start node id -> our key and label
    "AtlasGenericStart": ("core", "Core"),
    "AtlasAbyssStart": ("abyss", "Abyss"),
    "AtlasBreachStart": ("breach", "Breach"),
    "AtlasDeliriumStart": ("delirium", "Delirium"),
    "AtlasExpeditionStart": ("expedition", "Expedition"),
    "AtlasRitualStart": ("ritual", "Ritual"),
    "AtlasIncursionStart": ("temple", "Fate of the Vaal"),
}
_LINK = re.compile(r"\[([^\]|]+)\|([^\]]+)\]")
_TAG = re.compile(r"\[([^\]]+)\]")
_HTML = re.compile(r"<[^>]+>")


def clean(text: str) -> str:
    """'[ContainsRitual|Ritual Altars] <span>20</span>%' -> 'Ritual Altars 20%'."""
    return _HTML.sub("", _TAG.sub(r"\1", _LINK.sub(r"\2", text or ""))).replace("\r", "").strip()


def position(node: dict, groups: dict, radii: list, per_orbit: list) -> tuple[float, float]:
    g = groups[str(node["group"])]
    r = radii[node["orbit"]]
    a = 2 * math.pi * node["orbitIndex"] / per_orbit[node["orbit"]]
    return g["x"] + r * math.sin(a), g["y"] - r * math.cos(a)


def build(src: dict, version: str) -> dict:
    nodes, groups, k = src["nodes"], src["groups"], src["constants"]
    radii, per_orbit = k["orbitRadii"], k["skillsPerOrbit"]
    adj = defaultdict(set)
    arcs = {}
    for nid, n in nodes.items():
        if nid == "root":
            continue
        for c in n.get("connections") or []:
            a, b = sorted([nid, c["id"]])
            adj[a].add(b)
            adj[b].add(a)
            o = c.get("orbit", 0)
            # a curved edge follows an orbit ring; the sign says which way it bends
            arcs[(a, b)] = 0 if not o or abs(o) >= len(radii) else (radii[abs(o)] * (1 if o > 0 else -1) * (1 if a == nid else -1))
    tree_of = {}
    for start in nodes["root"]["out"]:
        key = next((v for p, v in TREES.items() if nodes[start]["id"].startswith(p)), None)
        if not key:
            raise SystemExit(f"unknown tree start {nodes[start]['id']}")
        stack, seen = [start], {start}
        while stack:
            u = stack.pop()
            tree_of[u] = key[0]
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
    out_nodes = {}
    for nid, n in nodes.items():
        if nid == "root":
            continue
        x, y = position(n, groups, radii, per_orbit)
        kind = ("start" if n["id"].endswith(("Start", "Start_")) else
                "keystone" if n.get("isKeystone") else "notable" if n.get("isNotable") else "small")
        out_nodes[nid] = {
            "name": n["name"], "x": round(x, 1), "y": round(y, 1), "kind": kind, "tree": tree_of[nid],
            "stats": [clean(s) for s in n.get("stats") or []],
            **({"choices": [" ".join(clean(s) for s in v["stats"]) for v in n["variantEffects"]]}
               if n.get("variantEffects") else {}),
        }
    edges = [[a, b, round(r, 1)] if r else [a, b] for (a, b), r in arcs.items()]
    trees = []
    for p, (key, label) in TREES.items():
        members = [v for v in out_nodes.values() if v["tree"] == key]
        xs, ys = [v["x"] for v in members], [v["y"] for v in members]
        start = next(i for i, v in out_nodes.items() if v["tree"] == key and v["kind"] == "start")
        trees.append({"key": key, "label": label, "start": start,
                      "points": sum(1 for v in members if v["kind"] != "start"),
                      "box": [min(xs), min(ys), max(xs), max(ys)]})
    return {"version": version, "source": "PoE2DB (poe2db.tw), from the game's own tree data",
            "trees": trees, "nodes": out_nodes, "edges": edges}


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    src, dest = Path(argv[0]), Path(argv[1])
    version = re.search(r"source-(.+)\.json$", src.name).group(1)
    data = build(json.loads(src.read_text(encoding="utf-8")), version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{dest}: {len(data['nodes'])} nodes, " + ", ".join(f"{t['label']} {t['points']}" for t in data["trees"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
