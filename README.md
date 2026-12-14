# PoE2 Strat Tool

Ranks Path of Exile 2 farming strategies by live market prices.

A free GitHub Actions job runs once an hour, fetches prices from poe.ninja and the
official Currency Exchange API, prices every strategy in `strategies/`, and publishes
a small website plus `data/snapshot.json` to GitHub Pages. The desktop app (next step)
will read that same file, so the game servers see one polite fetcher however many
people use it.

> This product isn't affiliated with or endorsed by Grinding Gear Games in any way.

## One-time setup (about 10 minutes, all in the browser)

1. **Create the repo.** On GitHub: **New repository** → name `poe2-strat-tool` → **Public**
   (free Actions minutes and free Pages need a public repo) → **Create repository**.
2. **Upload the files.** Easiest: install [GitHub Desktop](https://desktop.github.com),
   clone the empty repo, copy everything from this folder into it (including the
   `.github` folder), then **Commit to main** → **Push origin**.
   Or on the repo page: **uploading an existing file** → drag in the whole folder contents.
   Check that `.github/workflows/publish.yml` shows up on GitHub afterwards.
3. **Add your contact email.** Repo **Settings → Secrets and variables → Actions →
   Variables tab → New repository variable**: name `POE2SA_CONTACT`, value your email.
   It's sent in the User-Agent so GGG and poe.ninja can reach you instead of blocking the tool.
4. **Allow the job to publish.** **Settings → Actions → General → Workflow permissions →
   Read and write permissions → Save.**
5. **Run it once.** **Actions** tab → **Hourly data job** → **Run workflow**. The first run
   takes about 5 minutes (it pulls 48 hours of Currency Exchange history at one request
   every 5 seconds). It should finish green.
6. **Turn on the website.** **Settings → Pages → Build and deployment → Source: Deploy
   from a branch → Branch: `gh-pages`, folder `/ (root)` → Save.**
   A minute later the site is at `https://<your-username>.github.io/poe2-strat-tool/`.

After that it runs by itself every hour at about :17.

## Day-to-day

| You want to… | Do this |
| --- | --- |
| Add or edit a strategy | Edit or add a YAML file in `strategies/` (see `strategies/README.md`) and commit. The next hourly run picks it up. |
| See why a run failed | **Actions** tab → click the run → open the red step |
| Force an update now | **Actions** → **Hourly data job** → **Run workflow** |
| Pause everything | **Actions** → **Hourly data job** → **⋯** → **Disable workflow** |

The **Tests** workflow runs on every commit and checks your strategy files, so a typo
shows up as a red ✗ on the commit instead of breaking the site.

## Safety rules built in

The tool never touches the game. It calls two documented public sources only:

| Rule | How |
| --- | --- |
| Only documented endpoints | Hosts are hard-coded (`web.poecdn.com`, `poe.ninja`); anything else is refused |
| Identifies itself | User-Agent with your contact email; the job won't run without one |
| Slow | 5 s between calls to a host, one run per hour (~27 requests per run after the first) |
| Reads rate-limit headers | Slows down at 50% of any advertised limit |
| Respects 429 | Waits `Retry-After` plus extra backoff |
| No 4xx hammering | Client errors are never retried |
| Circuit breaker | 3 failed runs in a row pause that source for 24 h (kept across runs) |
| Fails safe | If a source is down, the site keeps the last prices and shows them as stale |

## What gets published

| File | Contents |
| --- | --- |
| `index.html` | Leaderboard and price search |
| `data/snapshot.json` | Latest prices and scored strategies (the app reads this) |
| `data/history.json` | Hourly prices for the last 14 days |
| `data/cx_volume.json` | Currency Exchange hourly volume per currency |
| `data/state.json` | The job's own memory between runs |

The `gh-pages` branch keeps only the latest version, so the repo doesn't grow.

## Running it on your own PC (optional)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
pytest                                     # offline tests
$env:POE2SA_CONTACT = "you@example.com"
python -m poe2sa.publish --site site       # one run; open site\index.html via a local server
```

## Layout

```
.github/workflows/publish.yml   hourly job
.github/workflows/ci.yml        tests on every commit
publisher.toml                  job settings
strategies/                     one YAML file per strategy
site_template/index.html        the website
src/poe2sa/http.py              SafeClient: the only way the tool talks to the internet
src/poe2sa/collectors/          GGG Currency Exchange and poe.ninja
src/poe2sa/strategies.py        strategy validation and profit model
src/poe2sa/publish.py           the hourly job
tests/                          offline tests (fake servers, no network)
```
