# SEC Ownership Agent: project brief for Claude Code

Put this file at the root of the repo as `CLAUDE.md`. Claude Code reads it at the start of every session.

## 1. What we are building

A Python pipeline plus API that:

1. Finds new SEC EDGAR filings for thousands of public companies, every night.
2. Downloads only the documents we need.
3. Extracts ownership data into clean database rows:
   - **Beneficial owners and management:** every 5%+ holder, each director and named officer, and the "all directors and officers as a group" row, with shares and percent.
   - **Subsidiaries:** name, jurisdiction, and percent owned if given.
4. Answers questions through **one API call**: `GET /search`.

Questions the API must answer:

- Who owns 5% or more of company X, and how much?
- How many shares do X's directors and officers hold?
- What subsidiaries does X have, and where are they incorporated?
- Which companies does investor Y (for example, Vanguard) hold more than 5% of?
- How did these answers change from one year to the next?

Guiding principles:

- **No web scraping.** Use the SEC's official JSON APIs and the EDGAR file archive.
- **Plain code first, LLM only where needed.** Only the proxy ownership table goes to an LLM.
- **Save raw files first, then extract.** A better parser can re-run on saved files without downloading again.
- **One row per fact, linked to its source filing. Never overwrite history.**

## 2. Where the data lives (verified facts)

| Source | What it gives | Format | Extraction |
| --- | --- | --- | --- |
| **DEF 14A** (proxy statement), section "Security Ownership of Certain Beneficial Owners and Management" | 5%+ holders, directors, named officers, group total: shares + percent | HTML table with footnotes, layout varies by company | Section finder (code) + LLM with a forced JSON schema |
| **10-K Item 12** | Usually only says it is *incorporated by reference* from the proxy. Sometimes holds the actual table. | HTML | Detect "incorporated by reference" and record it. If a real table is there, use the same LLM extractor. |
| **10-K Exhibit 21** (document type `EX-21`, `EX-21.1`, ...) | Subsidiary list | Separate HTML/text file inside the 10-K filing | Plain code (table rows or text lines). No LLM. |
| **Schedule 13D / 13G** | Each investor crossing 5% files one | Structured XML required since December 18, 2024; older ones are text/HTML | XML: read fields directly. Old text: best-effort regex on cover-page rows (1), (9), (11). |

Form type names to filter for:

- 10-K: `10-K`, `10-K/A`, `10-K405`
- Proxy: `DEF 14A` only. Skip `PRE 14A` (a draft) and `DEFA14A` (extra material, no table).
- 13D/13G: **both** the old names `SC 13D`, `SC 13D/A`, `SC 13G`, `SC 13G/A` **and** the new XML-era names `SCHEDULE 13D`, `SCHEDULE 13D/A`, `SCHEDULE 13G`, `SCHEDULE 13G/A`.

### SEC access rules (must follow)

- At most **10 requests per second** in total, across all machines. Use 8 to be safe. Going over gets the IP blocked for a while.
- Every request must send a `User-Agent` header with a name and email, e.g. `"Jane Doe jane@example.com"`. Read it from the env var `SEC_USER_AGENT` and refuse to run without it.
- Send `Accept-Encoding: gzip, deflate`.
- On 403, 429 or 5xx: back off exponentially (5s, 10s, 20s, ...) and retry.

### Endpoints

| Purpose | URL |
| --- | --- |
| All tickers → CIK | `https://www.sec.gov/files/company_tickers.json` (dict of `{cik_str, ticker, title}`) |
| A company's filing history | `https://data.sec.gov/submissions/CIK{cik:010d}.json`. `filings.recent` holds parallel arrays: `accessionNumber`, `filingDate`, `reportDate`, `form`, `primaryDocument`. `filings.files` lists older pages, fetched from `https://data.sec.gov/submissions/{name}`. Also has `name`, `tickers`, `stateOfIncorporation`, `fiscalYearEnd`. |
| Everything filed on one day | `https://www.sec.gov/Archives/edgar/daily-index/{YYYY}/QTR{q}/master.{YYYYMMDD}.idx`. Pipe-separated: `CIK\|Company Name\|Form Type\|Date Filed\|Filename`; the accession number is the filename without `.txt`. Accept the date as either `YYYYMMDD` or `YYYY-MM-DD`. Weekends and holidays return 404. |
| A filing's folder | `https://www.sec.gov/Archives/edgar/data/{cik}/{accession_without_dashes}/` |
| A filing's document list | `{folder}{accession}-index.htm`. Parse `<table class="tableFile">` with columns Seq / Description / Document / Type / Size. **Use the Type column** to find `EX-21*`, the main `10-K` / `DEF 14A` document and `.xml` files. Take the file name from the link *text*: some hrefs point to `/ix?doc=...` (inline XBRL viewer). |

### Schedule 13G XML (checked on a real filing)

```
edgarSubmission
  headerData > submissionType                       e.g. "SCHEDULE 13G"
  formData
    coverPageHeader
      securitiesClassTitle
      eventDateRequiresFilingThisStatement          MM/DD/YYYY
      issuerInfo > issuerCik, issuerName, issuerCusip
    coverPageHeaderReportingPersonDetails           repeats once per reporting person
      reportingPersonName
      citizenshipOrOrganization
      soleVotingPower, sharedVotingPower, soleDispositivePower, sharedDispositivePower
      reportingPersonBeneficiallyOwnedAggregateNumberOfShares
      classPercent
      typeOfReportingPerson                         IN = individual; IA, OO, PN, CO ... = entities
```

**Schedule 13D tag names were not verified.** Match tags by pattern, not exact path, ignoring XML namespaces:

- name: `reportingPersonName` or `nameOfReportingPerson`
- shares: any tag matching `aggregate.*(amount|number|shares)`
- percent: any tag matching `classPercent` or `percentOfClass`

For each person-name element, climb from its parent until the block also contains a share-count tag, without taking in a second person. Verify these patterns against a real 13D in Milestone 4.

## 3. Tech stack

- Python 3.11+
- `requests`, `beautifulsoup4`, `lxml`, `pandas` (optional), `sqlalchemy` 2.x, `python-dotenv`
- `anthropic` SDK for the LLM step
- `fastapi` + `uvicorn` for the API
- `pytest` with saved sample files in `tests/fixtures/`
- **SQLite by default** (`sqlite:///data/secagent.db`). PostgreSQL must work by changing only `DATABASE_URL`, so use SQLAlchemy Core and no SQLite-only SQL.

Config (env vars / `.env`):

```
SEC_USER_AGENT="Your Name you@example.com"     # required
SEC_REQUESTS_PER_SECOND=8
DATABASE_URL=sqlite:///data/secagent.db
RAW_DIR=data/raw
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-haiku-5-5               # cheap model for bulk
ANTHROPIC_FALLBACK_MODEL=claude-sonnet-5-5     # retry when checks fail
```

## 4. Project layout

```
secagent/
  config.py          settings + form type sets
  sec_client.py      rate-limited, retrying HTTP client (thread-safe)
  db.py              tables + helpers (add_filing_if_new, set_filing_status, get_or_create_owner,
                     replace_positions, replace_subsidiaries)
  names.py           normalize_name(), looks_like_institution(), ALIASES
  discover.py        load_company_list, track, discover_company (submissions API), discover_daily (daily index)
  download.py        parse_index_page, choose_documents, download_filing, download_pending
  extract/
    html_text.py     html_to_text (tables -> 'cell | cell' lines), parse_number
    exhibit21.py     parse_exhibit21
    schedule13.py    parse_schedule13_xml, parse_schedule13_text
    item12.py        find_item12
    proxy.py         find_ownership_section, extract_with_llm, check_result
  pipeline.py        extract_filing, extract_pending, crosscheck_with_schedule13
  search.py          search logic (company/owner resolution, holders/holdings/subsidiaries)
  api.py             FastAPI: GET /search, GET /health
  cli.py             command line (section 9)
tests/
  fixtures/          sample EX-21 (table + text), 13G XML, old SC 13G text, proxy HTML, 10-K Item 12 snippets,
                     filing index page
  test_*.py
data/                (gitignored) database + raw files
```

## 5. Database schema

Raw files: `{RAW_DIR}/{cik}/{accession}/{file}`, plus a `manifest.json` listing the chosen documents and their types.

```
companies
  cik BIGINT PK, ticker, name NOT NULL, state_of_inc, fiscal_year_end,
  tracked INT DEFAULT 1 (0 = known but not followed), last_checked

filings                                         -- doubles as the work queue
  accession_no PK ('0000320193-25-000079'), cik FK, form_type, filing_date, report_date,
  primary_document, raw_dir,
  status: new | downloaded | extracted | review | failed | skipped,
  error, notes (JSON text), parser_version, updated_at

owners
  owner_id PK, display_name, norm_name UNIQUE, owner_type (person|institution|group), owner_cik

ownership_positions                             -- one holder's stake in one company on one date
  id PK, issuer_cik FK, owner_id FK,
  role: holder_5pct | director | officer | director_and_officer | all_directors_officers_group | reporting_person,
  share_class, shares NUMERIC, percent FLOAT, under_1pct INT (table showed '*'),
  as_of_date, footnote, source_form, source_accession FK, method (xml|text|llm), confidence FLOAT

subsidiaries
  id PK, parent_cik FK, name, norm_name, jurisdiction, percent_owned, fiscal_year, source_accession FK,
  UNIQUE(source_accession, norm_name, jurisdiction)
```

Rules:

- Re-extracting a filing **replaces** that filing's rows (delete by `source_accession`, then insert). Never duplicate.
- Never update rows from older filings. History comes from as-of dates.
- `"*"` in a percent column means less than 1%: store `percent = NULL, under_1pct = 1`. Never invent 0.5.
- Subsidiary `fiscal_year` = the 10-K's `report_date.year`, else `filing_date.year - 1`.

## 6. Extraction details

### HTML to text
Replace each `<table>` with one line per row: non-empty cell texts joined by `" | "`. Glue a lone `%` or `)` cell onto the cell before it, and a lone `$` or `(` cell onto the cell after it (filings split "8.1" and "%" into separate cells). Drop elements with `display:none`. Collapse whitespace, including non-breaking spaces. Text-only (old) filings pass through unchanged.

### 10-K
- **Item 12:** find headings matching `item\s*12 ... security\s+ownership`. Skip the table of contents by keeping the match with the **longest** body before the next `item 13 ... certain relationships`. It counts as incorporated by reference if the first ~3000 characters match `incorporated (herein )?by reference` / `will be set forth|included in ... proxy` **and** there is no real table (fewer than 3 `%` and 5 table rows). Store `item12_incorporated_by_reference` in `filings.notes`. If not incorporated, run the proxy LLM extractor on the section.
- **Exhibit 21:** for table rows: first cell = name, second = jurisdiction, any later cell with a value from 0 to 100 (or a `%`) = percent owned. Skip header rows (name / jurisdiction / subsidiary / state / country ...). Text layouts to support:
  - `Name (Delaware)`
  - `Name, a Delaware corporation` (also LLC, limited partnership, trust ...)
  - `Name ...... Delaware`, tab-separated, or columns of 3+ spaces
  - a bare name containing a legal suffix (Inc, LLC, Ltd, GmbH ...) with no jurisdiction

  Strip trailing `*` and `(1)` footnote marks, and leading bullets. If Exhibit 21 exists but nothing was read, set status `review`.

### DEF 14A (the LLM step)
1. **Find the section** with code. Heading patterns, case-insensitive:
   - security ownership of certain beneficial owners
   - security ownership of management / directors / principal
   - stock ownership of (certain beneficial owners | directors | management | principal | executive)
   - beneficial ownership of (our) common stock / securities / shares
   - principal stockholders / shareholders
   - stock ownership information
   - ownership of (our) common stock

   Score each match on the next 8,000 characters: 5 × (table rows containing `%` or a lone `*` cell) + (table rows) + min(count of "beneficial|shares|%", 40). Take the best match; reject it if the score is under 15. Window: 30,000 characters, cut at the next major heading (equity compensation plan information, certain relationships, related person transactions, executive compensation, delinquent section 16, proposal N, audit committee report, director compensation, other matters), looking only after the first 1,500 characters.
2. **Call Claude with a forced tool call** (`tool_choice={"type":"tool","name":"save_ownership_rows"}`, `temperature=0`). Tool input schema:
   - `as_of_date` (YYYY-MM-DD or null), `shares_outstanding` (number or null)
   - `rows[]`: `owner_name`, `owner_type` (person|institution|group), `role` (holder_5pct|director|officer|director_and_officer|all_directors_officers_group), `share_class`, `shares`, `percent` (null if `*`), `under_1pct` (bool), `footnote` (short summary)

   Prompt rules: copy names and numbers exactly, never compute or guess, one row per owner per share class, skip headers and subtotals.
3. **Check before saving** (`check_result` → confidence 0..1 and a list of problems):
   - no rows → confidence 0, status `failed`
   - any percent outside 0–100 or negative shares → −0.5
   - no `all_directors_officers_group` row → −0.1
   - if `shares_outstanding` is given: for rows with percent ≥ 1, compare shares ÷ outstanding × 100 with percent (allowed gap: max(0.6, 20% of percent)). More than 30% of rows off → −0.3
4. If confidence is under 0.7, retry with the fallback model and keep the better result. Save it, with status `review` if it is still under 0.7.
5. **Cross-check with 13D/13G:** for each `holder_5pct` row, find the same owner's own 13D/13G position in the same company from the previous ~18 months. If the percents differ by more than 2 points, lower that row's confidence to 0.6 and record a note.
6. If `ANTHROPIC_API_KEY` is missing, leave the filing as `downloaded` with error "waiting for ANTHROPIC_API_KEY" (don't mark it failed), so it is picked up later.

### Extraction order
Within a run, extract 13D/13G filings before proxies, so the cross-check has data to compare against.

### Name normalization (`normalize_name`)
Lowercase; ASCII-fold; remove `(...)` footnote marks; `&` → `and`; strip punctuation; drop filler words (the, inc, incorporated, corp, corporation, co, company, llc, lp, llp, ltd, limited, plc, sa, ag, nv, bv, gmbh, na). **Keep "group".** Then map through a small `ALIASES` dict (vanguard → vanguard group, blackrock fund advisors → blackrock, state street global advisors → state street, fidelity management research → fmr ...). The owner key is `norm_name`.

## 7. The search API

`GET /search` with parameters:

| Param | Values | Default |
| --- | --- | --- |
| `q` | ticker, CIK, company, person, investor or subsidiary name (fuzzy) | required |
| `kind` | `auto` \| `holders` \| `holdings` \| `subsidiaries` | `auto` |
| `min_percent` | 0–100 | none |
| `as_of` | `latest` \| a year like `2025` \| `all` | `latest` |
| `role` | one of the roles | none |

Behavior:

- **Resolve a company:** all digits → CIK; else exact ticker; else name `ILIKE %q%`, preferring tracked companies and exact normalized matches.
- **Resolve an owner:** exact `norm_name`; else every word longer than 2 letters `LIKE`; else `difflib.get_close_matches` with cutoff 0.75 (catches typos like "vangard").
- `holders`: positions for the company. For `latest`, keep the newest row per (owner, share class) across proxy and 13D/13G rows. Sort by percent, highest first; nulls last.
- `holdings`: positions for the matched owner(s), newest per (issuer, share class).
- `subsidiaries`: if `q` is a company, list its subsidiaries from the latest fiscal year (or the year asked, or all) plus `fiscal_years_available`. Otherwise search subsidiary names and return the parent companies.
- `auto`: a company match returns holders + subsidiaries; otherwise owner holdings; otherwise subsidiary → parents.
- Every row has a `source` link: `https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{accession}-index.htm`.
- No match → 404 with a message. Bad `kind` or `as_of` → 400.

Also `GET /health`: row counts per table.

Keep the search logic in `search.py` (testable without HTTP). `api.py` is a thin layer. Use a FastAPI `lifespan` handler (not the deprecated `on_event`) to create tables at startup.

## 8. Pipeline flow

```
discover  ->  filings.status = new
download  ->  downloaded   (or failed, with error)
extract   ->  extracted | review | failed | skipped
```

Every stage only picks up rows in its input status, so a crash or restart just carries on. One DB transaction per filing.

## 9. CLI (`python -m secagent.cli ...`)

| Command | Does |
| --- | --- |
| `init-db` | create tables |
| `load-companies` | load company_tickers.json (tracked = 0) |
| `track AAPL MSFT 789019 ...` | mark companies tracked |
| `track-all` | track every company |
| `discover --since 2022-01-01 [--limit N]` | submissions API for each tracked company |
| `daily [--days 3]` | daily index for the last N days |
| `download [--limit N]` | download `new` filings |
| `extract [--limit N] [--retry-failed]` | extract `downloaded` (and optionally `failed`) filings |
| `run` | the nightly job: `daily --days 3` → `download` → `extract` |
| `review` | list filings in `review` / `failed` with their problems |
| `search "vanguard" --kind holdings` | same as the API, printed as JSON |
| `serve [--port 8000]` | start uvicorn |
| `stats` | counts by status and form |

Nightly scheduling: a cron line calling `python -m secagent.cli run`. Document it in the README.

## 10. Milestones (build in this order; each must pass before moving on)

1. **Skeleton:** config, SEC client, DB layer, `init-db`. Done when: unit tests pass and tables are created in SQLite.
2. **Discover + download, 10 companies** (AAPL, MSFT, NVDA, JPM, XOM, KO, PFE, WMT, DIS, TSLA): `load-companies`, `track`, `discover --since 2023-01-01`, `download`. Done when: raw folders exist and every filing is `downloaded` or has a clear error.
3. **Exhibit 21.** Done when: every 10-K with an EX-21 yields subsidiaries, with spot checks against the exhibits.
4. **13D/13G.** Done when: XML 13Gs give name, shares and percent for each reporting person. Open one real 13D XML and confirm the tag patterns match.
5. **Proxy ownership with the LLM.** Done when: all 10 proxies are extracted, and 3 are checked line by line against the filing.
6. **Names + `/search`.** Done when: `/search?q=vanguard&kind=holdings` lists the tracked companies where Vanguard has a 13G or proxy row, and `/search?q=AAPL&kind=holders&min_percent=5` returns the 5% holders.
7. **Scale:** 500 companies, then all. The nightly `run` and the `review` list work. Done when: a week of nightly runs needs no manual help.
8. **Optional:** expose `/search` to Claude as a tool (or an MCP server), so questions can be asked in plain English.

## 11. Testing rules

- Unit tests use saved fixtures and never touch the network. Mock the LLM with a fake client whose `messages.create` returns an object with `.content = [obj(type="tool_use", input={...})]`.
- Fixtures to create: an EX-21 HTML table (with a `%` column and footnote marks), an EX-21 in text ("Name, a Delaware corporation" and dotted leaders), a 13G XML with 2 reporting persons (using the tags in section 2), an old text SC 13G, a proxy HTML with a table of contents entry **and** the real section (the finder must pick the real one, with `%` in its own cell and `*` rows), a 10-K Item 12 that is incorporated by reference, and a filing index page with a `tableFile` table.
- Also test: idempotent re-extraction (no duplicate rows), `latest` versus a year versus `all`, fuzzy owner search, subsidiary → parent search, and the 400/404 responses.
- Before scaling, run milestones 2–6 live on the 10 companies and fix what real filings break.

## 12. Pitfalls to handle

- Key everything on **CIK**, never on name or ticker.
- Match each 10-K to the proxy filed after it, normally within ~120 days.
- Don't sum the ownership table: the same shares can be counted for several people, and options exercisable within 60 days are included. Store rows as printed and keep the footnote.
- Several share classes (Class A/B) have separate percents: store the class on every row.
- Foreign issuers file 20-F and no DEF 14A; record "not available" instead of failing.
- Exhibit 21 may leave out small subsidiaries, or point back to an older exhibit.
- Never send a whole filing to the LLM: only the section found by code (≤ 30,000 characters).
- For a 13D/13G, the filing folder can be reached under the subject company's CIK. Confirm this in Milestone 2; if not, use the filer CIK from the index page.

## 13. Working style for Claude Code

- Build one milestone at a time. Run the tests and the milestone's live check before starting the next.
- Keep functions small and typed. No extra features beyond this brief unless asked.
- Fix real-filing parsing failures by adding a fixture that reproduces them, then fixing the parser.
- Write a README for a newcomer: setup (`.env`), the first-run commands for 10 companies, how to start the API, how to schedule `run` nightly, and how to switch to PostgreSQL.
