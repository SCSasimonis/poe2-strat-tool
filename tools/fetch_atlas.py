"""Download the Atlas passive tree once per patch and save it in the repo.

    python tools/fetch_atlas.py --version 1.0

GGG doesn't publish PoE2 Atlas tree data (its official export is the character tree only),
so this takes PoE2DB's copy of the live tree. It makes ONE request, identifies itself with
the contact email, and is only run by hand (Actions > Update Atlas tree > Run workflow) after
a patch. The site serves the saved copy; visitors never load anything from PoE2DB.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

SOURCE = "https://poe2db.tw/data/atlas-skill-tree/{version}/data_us.json"


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--version", required=True, help="tree version in PoE2DB's URL, e.g. 1.0")
    p.add_argument("--out", default="atlas")
    args = p.parse_args(argv)
    contact = (os.environ.get("POE2SA_CONTACT") or "").strip()
    if "@" not in contact:
        print("Set POE2SA_CONTACT so the request identifies who is asking.", file=sys.stderr)
        return 2
    url = SOURCE.format(version=args.version)
    r = httpx.get(url, headers={"User-Agent": f"poe2-strat-tool/atlas-fetch (contact: {contact})"},
                  timeout=60, follow_redirects=False)
    if r.status_code != 200:
        print(f"{url} answered {r.status_code}; not retrying.", file=sys.stderr)
        return 1
    data = r.json()
    nodes = data.get("nodes") or {}
    if data.get("tree") != "Atlas" or len(nodes) < 100:
        print("That doesn't look like an Atlas tree; nothing saved.", file=sys.stderr)
        return 1
    out = Path(args.out) / f"source-{args.version}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"saved {out} ({len(nodes)} nodes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
