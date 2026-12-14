# Strategy files

One YAML file per strategy. The hourly job prices every line with live data and
ranks the strategies by profit per hour.

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | yes | lowercase-with-dashes, unique |
| `name` | yes | display name |
| `mechanic` | yes | breach, delirium, ritual, expedition, abyss, bossing… |
| `status` | yes | `template` (placeholder numbers), `draft` (real numbers, unproven), `verified` (backed by your sessions) |
| `minutes_per_map` | yes | including hideout time |
| `per_map.inputs` / `per_map.outputs` | outputs yes | lines of `item` + `qty`; optional `price` fixes the price instead of using market data |
| `variance` | no | `steady`, `mixed` or `lottery` |
| `budget_min` | no | starting budget, in the primary currency |
| `build_gate` | no | what the build needs |
| `atlas` | no | `notables`, `points`, `planner_url` |
| `notes` | no | how to run it |
| `sources` | no | list of `{type, url, claim}` |

Item names must match poe.ninja's names (case doesn't matter). If a name doesn't
match, the strategy shows as incomplete with the missing item listed, so typos are
easy to spot on the leaderboard.

Check your files before pushing:

```
python -m poe2sa.strategies --check strategies
```
