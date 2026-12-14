# SEC Ownership Agent

> **New here? Start with [SETUP.md](SETUP.md)**: step-by-step setup on a Mac, no programming needed.

Finds who owns US public companies, using the SEC's free EDGAR filings:

- **Big shareholders**: everyone with 5% or more of a company, from Schedule 13D/13G and proxy statements.
- **Insiders**: how many shares each director and top officer holds, and the "all directors and officers as a group" total.
- **Subsidiaries**: the companies a company owns and where they are incorporated (Exhibit 21 of the 10-K).

It runs as a pipeline. Each step saves its work, so a crash or restart carries on where it stopped:

```
discover → download → extract → search (`GET /search`, or the `search` command)
 find new     save the     turn documents
 filings      documents    into database rows
```

**It runs for free.** Everything is plain code, including the proxy ownership tables, which a
rule-based reader handles (`LLM_PROVIDER=rules`, the default). As an option, an AI model can
read those tables instead (Muse via the Meta Model API, or Claude). It costs money, but it can
tell directors from officers where tables don't say. See
[docs/LLM_PROVIDERS.md](docs/LLM_PROVIDERS.md).

| Document | For |
| --- | --- |
| [SETUP.md](SETUP.md) | Step-by-step setup on a Mac, from download to the nightly schedule |
| [docs/GUIDE_FOR_UNCLE.md](docs/GUIDE_FOR_UNCLE.md) | Plain-language guide: what this is, how it was built, how to run it, how to work with Muse |
| [docs/HANDOFF_FOR_MUSE.md](docs/HANDOFF_FOR_MUSE.md) | Technical handoff for the AI (or engineer) finishing the project |
| [CLAUDE.md](CLAUDE.md) | The original project brief: the full specification |
| [docs/LLM_PROVIDERS.md](docs/LLM_PROVIDERS.md) | How the proxy table is read (free reader or AI) and how to switch |

## Status

| Milestone | State |
| --- | --- |
| 1. Skeleton: settings, SEC client, database | done |
| 2. Discover + download for 10 companies | done |
| 3. Subsidiaries from Exhibit 21 | done |
| 4. Schedule 13D/13G positions | done |
| 5. Proxy ownership table | done with the free reader: 38 proxies + 4 10-K/A extracted, 3 checked line by line; AI providers optional (Muse adapter not yet run live) |
| 6. Name matching + the `/search` API | done; both acceptance queries checked on the live API |
| 7. Scale to all companies, nightly `run`, `review` list | built: `run` and `review` tested on the live SEC; proxy reader tried on 60 more large companies (47 clean, 13 sent to review, none failed). Following all companies is now a matter of disk space and time; the "week of nightly runs" check is still to do on the real machine |
| 8. Optional: let an AI assistant call `/search` | to do |

## Setup (macOS or Linux)

Requires Python 3.11 or newer (`python3 --version`). Windows is not supported: the nightly
job uses cron and a Unix file lock.

```bash
git clone https://github.com/adityathekedath/sec-ownership-agent.git && cd sec-ownership-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Then edit `.env`:

- **`SEC_USER_AGENT`** (required): your name and email, e.g. `"Jane Doe jane@example.com"`. The
  SEC requires it on every request, and the program refuses to run without it.
- **`LLM_PROVIDER`**: leave as `rules` (free, no AI). Optional paid alternatives: `muse` (set
  `MODEL_API_KEY`, from https://dev.meta.ai) or `anthropic` (set `ANTHROPIC_API_KEY`).

Run the tests (no internet needed):

```bash
.venv/bin/python -m pytest -q
```

## First run: 10 companies

Shortcut: download the data for these 10 companies, already extracted, from the latest
[release](https://github.com/adityathekedath/sec-ownership-agent/releases/latest) and unzip it
in the project root (it creates `data/`), then just run `stats`:

```bash
curl -L -o data.zip https://github.com/adityathekedath/sec-ownership-agent/releases/latest/download/sec-ownership-data.zip && unzip -q data.zip && rm data.zip
```

Otherwise, download it all yourself:

```bash
.venv/bin/python -m secagent.cli init-db
.venv/bin/python -m secagent.cli load-companies
.venv/bin/python -m secagent.cli track AAPL MSFT NVDA JPM XOM KO PFE WMT DIS TSLA 34088
.venv/bin/python -m secagent.cli discover --since 2023-01-01
.venv/bin/python -m secagent.cli download
.venv/bin/python -m secagent.cli extract
.venv/bin/python -m secagent.cli stats
```

`34088` is ExxonMobil's original company number (CIK). Its 10-Ks and proxies are filed there,
while the XOM ticker now points to a newer holding company. The `download` step takes several
minutes for 10 companies, because the SEC allows at most 10 requests a second and the program
uses 8.

All commands:

| Command | Does |
| --- | --- |
| `init-db` | create the database tables |
| `load-companies` | load the SEC's list of all tickers (not followed yet) |
| `track AAPL 789019 ...` | follow these companies (tickers or CIK numbers) |
| `track-all` | follow every company |
| `discover --since 2022-01-01 [--limit N]` | find filings for followed companies |
| `daily [--days 3]` | find filings from the SEC's daily lists |
| `download [--limit N]` | download new filings |
| `extract [--limit N] [--retry-failed]` | turn downloaded filings into rows |
| `stats` | counts by status and form |
| `run` | the nightly job: daily index → download → extract (see "Nightly schedule") |
| `review [--status review\|failed\|all] [--form "DEF 14A"] [--json]` | filings that need a person, with the reason and a link |
| `search "vanguard" --kind holdings` | answer a question, printed as JSON (same as `GET /search`) |
| `serve [--port 8000]` | start the web API |


Run only one command that talks to the SEC at a time. The speed limit is kept inside one
program, and two at once could go over it and get your connection blocked for a while.

## Asking questions: the search API

Start the API, then open http://127.0.0.1:8000/docs to try it in a browser:

```bash
.venv/bin/python -m secagent.cli serve
```

`GET /search` parameters:

| Param | Values | Default |
| --- | --- | --- |
| `q` | ticker, CIK, company, person, investor or subsidiary name (typos allowed) | required |
| `kind` | `auto`, `holders` (who owns company q), `holdings` (what investor q owns), `subsidiaries` | `auto` |
| `min_percent` | 0–100 | none |
| `as_of` | `latest`, a year like `2025`, or `all` (full history) | `latest` |
| `role` | `holder_5pct`, `reporting_person`, `director`, `officer`, `director_and_officer`, `director_or_officer`, `all_directors_officers_group` | none |

Examples:

| Question | URL |
| --- | --- |
| Who owns 5% or more of Apple? | `/search?q=AAPL&kind=holders&min_percent=5` |
| What do Apple's directors and officers hold? | `/search?q=AAPL&kind=holders` (insider roles; group total in `all_directors_officers_group`) |
| Where does Vanguard hold over 5%? | `/search?q=vanguard&kind=holdings&min_percent=5` |
| Exxon's subsidiaries, and where they're incorporated | `/search?q=XOM&kind=subsidiaries` |
| Which company owns "Braeburn Capital"? | `/search?q=Braeburn` |
| How did Tesla's insiders change over the years? | `/search?q=TSLA&kind=holders&role=all_directors_officers_group&as_of=all` |

Every row has a `source` link to the filing on sec.gov. Unknown names return 404; a bad
`kind`, `as_of`, `role` or `min_percent` returns 400. `GET /health` gives row counts.

How `latest` works:
- **Directors, officers, group total:** taken from the company's newest proxy.
- **5% holders:** the newest row per owner and share class, from proxies and 13D/13G alike.
- **Older rows drop out:** a row older than the newest proxy is left out, because that proxy
  lists every 5% holder as of its date.

## Where the data goes

- `data/secagent.db`: the SQLite database. Tables `companies`, `filings` (also the work
  queue), `owners`, `ownership_positions`, `subsidiaries`.
- `data/raw/{cik}/{accession}/`: every downloaded document, plus `manifest.json`.
  Documents are saved gzip-compressed (`name.htm.gz`, about 85% smaller); older plain files
  still work. Re-extracting reads these files and never downloads again.
- `data/state.json`: the last day the nightly job scanned fully. `data/logs/`: one log per
  run (kept 60 days) and `last_run.json`, the summary of the latest run.

Rough sizes per company per year: about 10 filings and 1–5 MB of compressed raw files.
Every US company (~8,000) since 2023 is therefore tens of GB. Check free disk space before
`track-all`.

### Switching to PostgreSQL

Install a driver (`.venv/bin/pip install "psycopg[binary]"`) and change one line in `.env`:

```
DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/secagent
```

Then run `init-db`. The code uses only portable SQLAlchemy Core, so nothing else changes.

## Nightly schedule

`run` reads the SEC's daily index for new filings of tracked companies, downloads them and
extracts them. It is safe to run any time, and it needs no manual help:

| Situation | What `run` does |
| --- | --- |
| The computer was off for a few nights | scans every day since the last full scan (at least 3, at most 30 days; use `discover --since` for longer gaps) |
| The SEC was down or slow | that day is rescanned next run; failed downloads with a temporary cause are retried on up to 3 nights |
| One filing or one stage breaks | it is recorded, and the rest of the run carries on |
| A previous run is still going | exits at once (code 3); two runs at once could break the SEC speed limit |

Exit code: 0 = fine, 1 = something needs a look (see `data/logs/`), 3 = another run was going.

Schedule it with cron: `crontab -e`, then add this line (2:30 every night; the SEC's daily
index for the previous day is complete by then):

```
30 2 * * * cd /path/to/project && .venv/bin/python -m secagent.cli run > /dev/null 2>&1
```

Logs are written to `data/logs/` by the program itself. Each morning, or once a week,
`review` lists anything that needs a person.

To follow newly listed companies too (only if you use `track-all`), add a weekly refresh:

```
0 1 * * 0 cd /path/to/project && .venv/bin/python -m secagent.cli load-companies && .venv/bin/python -m secagent.cli track-all
```

**SEC change, December 2026.** From 2026-12-07 the SEC publishes only `company.idx` and
`index.json` in the daily index, no longer `master.idx` (which the original brief names).
Each 13D/13G is now listed once, sometimes under the investor instead of the company it is
about. `run` reads `index.json` (falling back to `master.idx` for old days). For a 13D/13G
listed under an untracked CIK, it reads the filing's index page to find the subject
company, which is about 50–100 extra requests a night.

## Project layout

```
secagent/
  config.py          settings (.env) and form-type lists
  sec_client.py      polite SEC downloader: speed limit, retries, User-Agent
  db.py              tables and save helpers
  names.py           name normalization ("The Vanguard Group, Inc." -> "vanguard group")
  discover.py        find filings (submissions API, daily index)
  download.py        read a filing's index page, pick and save the documents
  pipeline.py        extraction stage: runs each filing through the right extractor
  extract/
    html_text.py     HTML to text (tables become "cell | cell" lines)
    exhibit21.py     subsidiaries
    schedule13.py    13D/13G (XML and old text)
    item12.py        10-K Item 12
    proxy.py         finds the ownership section; output schema, checks, AI prompt
    proxy_rules.py   the free rule-based ownership table reader (default)
  search.py          search logic (company / owner / subsidiary matching, latest / year / all)
  api.py             the web API: GET /search, GET /health
  llm/
    base.py          the interface every provider meets + output validation
    rules_provider.py the free reader as a provider (default)
    muse_provider.py Meta Muse (optional, paid)
    anthropic_provider.py Claude (optional, paid)
  cli.py             the commands above
tests/               unit tests with saved real filings in tests/fixtures/ (no network)
```
