# Strategy catalog

One YAML file per strategy. Each strategy is a **basket**: the signature items it
drops and the items it uses up, each with a rough weight for its share of the
strategy's value. Every hour the job prices the basket now and 1, 7 and 14 days
ago and gives the strategy a signal: Rising, Crowding, Cooling, Cost squeeze or
Steady. Weights only need to be roughly right, because the score measures
direction, not total profit.

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | yes | lowercase-with-dashes, unique |
| `name` | yes | display name |
| `mechanic` | yes | abyss, breach, delirium, ritual, expedition, bossing, trials, temple, crafting… |
| `tier` | yes | `S`, `A`, `B`, `C`, `D` or `unrated`, from the tier list it came from |
| `drops` | yes | lines of `item` + `weight`, or a group: `label` + `items: [...]` + `weight` |
| `inputs` | no | same shape as drops; leave empty if the inputs aren't priced |
| `cost_share` | no | inputs' share of a map's value (default 0.2); scales how much cost changes count |
| `lottery` | no | chase drops shown separately and kept out of the score (one sale swings their price) |
| `coverage` | no | `full` (default) or `partial` when most of the income isn't priced; partial strategies get no signal |
| `coverage_note` | no | what isn't tracked and why |
| `summary`, `investment`, `build_needs` | no | shown in the strategy's detail |
| `popularity.backers` | no | list of `{name, rating}` for creators who recommend it |
| `popularity.youtube_query` | no | search phrase for the YouTube popularity job |
| `guides` | no | list of `{site, title, url, updated}`; link guides, don't copy them |
| `setup` | no | `atlas` (list of notables), `atlas_notes`, `atlas_master`, `tablets`, `waystones`, `other` |
| `how_to_run` | no | ordered list of steps for one map or run |
| `pick_up`, `skip`, `mistakes` | no | lists of short lines |
| `materials` | no | what a map uses up, for the cost table: `item`, `qty`, `uses` (maps one item lasts, e.g. 10 for a tablet), `optional`, `priced: false` for things poe.ninja doesn't list, `note` |
| `atlas_picks` | no | Atlas nodes the guide recommends, by exact in-game name: `- Lord of the Pit`, or `- {node: Balance of Power, choice: Amanamu}` where `choice` is a phrase from the option to pick. A name shared by several small nodes selects all of them. The site draws the tree with these picks and the shortest path to them; tests check every name against `site_template/data/atlas.json` |
| `run_unit` | no | `map` (default), `run` or `craft`: what the cost is "per" |
| `returns` | no | what guides report about earnings, with who said it |
| `atlas`, `notes` | no | free-form |

Each strategy gets its own page (`strategy.html?id=<id>`) built from these fields.
Write the run sheet in your own words from the guides you link; don't paste guide text.

Weights are shares: they're rescaled to add up to 1, so `3` and `1` mean 75% and 25%.
A group's items count equally inside the group's weight.

Item names must match poe.ninja's names (case doesn't matter). Unknown names are
listed under the strategy board after each hourly run. Check your files before pushing:

```
python -m poe2sa.strategies --check strategies
python -m poe2sa.strategies --check strategies --prices site/data/snapshot.json
```

The calculator page can write a starting file for you: enter a map's average drops,
then **Make strategy file** turns their values into weights.

## Where the catalog comes from

The first ten strategies are the
[ConquestCapped 1.0 farming tier list](https://conquestcapped.com/guides/path-of-exile-2/farming-tier-list/),
which combines the launch picks of Fubgun, Zilax, Pidzam and UncoveringExile.
Build sites like Maxroll and Mobalytics are used as sources by review, not scraping:
read the guide, then add or update the file by hand and link the guide in `guides`.
