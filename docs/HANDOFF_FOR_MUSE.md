# Handoff: finishing the SEC Ownership Agent

You are continuing a Python project that is about two-thirds built. The full specification is
`CLAUDE.md` in the project root, called "the brief" below. Read it first: it is authoritative
on behavior, schema, CLI and milestones. This document tells you:

- what exists;
- where the code deliberately differs from the brief, and why;
- what real SEC filings taught us;
- exactly what is left to do.

You are working with a non-engineer, who runs the commands and pastes back the output. So:

- Explain each change in plain words before making it.
- Deliver **complete files**, never fragments or diffs.
- Give the exact commands to test each change, and say what output to expect.
- Do one milestone at a time. Stop at its acceptance check and let the user confirm.
- Never ask for API keys or the `.env` file. Keys live only in `.env`.

---

## 1. Current state (as of 2026-12-14)

- **Unit tests.** 187 pass (`.venv/bin/python -m pytest -q`). They need no network.
  `tests/conftest.py` stops any test from reaching a real AI API.
- **Live data.** In `data/` (~315 MB, shipped separately as `sec-ownership-data.zip` on the GitHub release; unzip it in
  the project root; stored paths are relative, so run commands from the root):
  - 11 tracked companies: AAPL, MSFT, NVDA, JPM, XOM (new CIK 2115436), old Exxon CIK 34088,
    KO, PFE, WMT, DIS, TSLA;
  - 876 filings discovered since 2023-01-01.

| Form | Status | Count |
| --- | --- | --- |
| 10-K | extracted | 40 (3,918 subsidiary rows) |
| 10-K/A | extracted | 4 (Item 12 ownership tables, read by the free rules reader) |
| DEF 14A | extracted | 38 (read by the free rules reader, method `text`; 810 rows together with the 10-K/As) |
| 13D/13G | extracted | 90 (193 positions, 66 owners) |
| 13D/13G | review | 1 (EDGAR mislabeled subject; see §4) |
| 13D/13G | skipped | 703 (filed by a tracked company about an untracked issuer) |

| Milestone (brief §10) | State |
| --- | --- |
| 1 Skeleton | done |
| 2 Discover + download | done, live-checked |
| 3 Exhibit 21 | done; live-checked against AAPL, WMT, XOM exhibits |
| 4 13D/13G | done; all 151 text-parsed rows verified against source; Walmart 13D XML tag patterns confirmed |
| 5 Proxy ownership | done with the free rules reader (default); AAPL, WMT, JPM 2026 checked line by line, all values match. Muse/Claude providers optional; Muse adapter never run live |
| 6 Names + `/search` | done; acceptance queries checked on the live API |
| 7 Scale, `run`, `review` | built and live-tested; week-long nightly check and full scale still to do |
| 8 LLM tool / MCP | optional, not started |

---

## 2. Code map

| File | Key contents |
| --- | --- |
| `secagent/config.py` | `Settings` (frozen dataclass), `load_settings()` (reads `.env` without overriding real env vars), `get_settings()` (cached), form-type sets `FORMS_10K`, `FORMS_PROXY`, `FORMS_SCHEDULE13`, `WANTED_FORMS` |
| `secagent/sec_client.py` | `SecClient.get/get_json/get_text/get_bytes`; thread-safe `RateLimiter`; retries 403/429/5xx with 5·2ⁿ s backoff; raises `SecError` |
| `secagent/db.py` | SQLAlchemy Core tables per brief §5; helpers `add_filing_if_new`, `set_filing_status` (merges JSON notes, clears error unless given), `get_or_create_owner`, `replace_positions`, `replace_subsidiaries`, `table_counts`; constants `FILING_STATUSES`, `ROLES`, `METHODS` |
| `secagent/names.py` | `normalize_name`, `looks_like_institution`, `ALIASES` |
| `secagent/discover.py` | `load_company_list`, `track`, `track_all`, `discover_company`, `discover_tracked`, `parse_master_index`, `discover_daily` |
| `secagent/download.py` | `parse_index_page`, `choose_documents`, `download_filing`, `download_pending`, `manifest_of` |
| `secagent/extract/html_text.py` | `html_to_text`, `parse_number` |
| `secagent/extract/exhibit21.py` | `parse_exhibit21` |
| `secagent/extract/schedule13.py` | `parse_schedule13_xml`, `parse_schedule13_text`, `is_schedule13_xml` |
| `secagent/extract/item12.py` | `find_item12` |
| `secagent/extract/proxy.py` | `find_ownership_section`, `OUTPUT_SCHEMA`, `SYSTEM_PROMPT`, `check_result` |
| `secagent/llm/base.py` | `OwnershipLLM` protocol, `LLMError`, `LLMUnavailable`, `user_message`, `validate_output` |
| `secagent/llm/__init__.py` | `PROVIDERS` registry, `DEFAULT_MODELS`, `make_provider`, `models_for` |
| `secagent/llm/muse_provider.py` | Meta Model API adapter (**default**; never run live yet) |
| `secagent/llm/anthropic_provider.py` | Claude adapter |
| `secagent/pipeline.py` | `extract_10k`, `extract_schedule13`, `extract_proxy`, `OwnershipExtractor` (main model → fallback model if confidence < 0.7), `save_llm_rows`, `crosscheck_with_schedule13`, `extract_filing`, `extract_pending` (13D/G first, proxies last; one transaction per filing) |
| `secagent/cli.py` | `init-db load-companies track track-all discover daily download extract stats` |

Tests are in `tests/test_milestone{1..5}.py` and `tests/test_muse_provider.py`. Fixtures are in
`tests/fixtures/`. Most of them are real SEC files that once broke a parser.

---

## 3. Deliberate differences from the brief

0. **No LLM by default (user's decision: it must run for free).** `LLM_PROVIDER=rules` (the
   default) reads proxy tables with plain code: `secagent/extract/proxy_rules.py`, wrapped as a
   provider in `secagent/llm/rules_provider.py`. It returns the same OUTPUT_SCHEMA dict, so
   `validate_output`, `check_result`, `save_llm_rows` and the 13D/13G cross-check all apply.
   Rows are saved with `method = 'text'`. How it works:
   - it decides which tables are ownership tables from their header text;
   - it drops footnote-mark cells;
   - it picks the shares column by header ("total beneficial" / "aggregate" / "shares owned"),
     else the number just before the percent cell;
   - it sets roles from labels like "5% Shareholders", "NEOs", "Non-Employee Director".

   **New role `director_or_officer`** (added to `db.ROLES` and `ROW_ROLES`) is used when the
   table doesn't say who is a director and who is an officer; it doesn't guess. Its
   limitations:
   - `share_class` is NULL;
   - tables with several share classes raise a warning, giving −0.3 confidence and `review`;
   - footnotes are copied verbatim (truncated), not summarized.

   Regression fixtures are `tests/fixtures/proxy_section_*.txt` (real sections), tested in
   `tests/test_proxy_rules.py`.

1. **LLM call shape.** The brief asks for a forced tool call with `temperature=0`. Current
   models reject both: Claude 5.5 models return 400 on a forced `tool_choice` and on a
   non-default temperature, and Meta says Muse Spark should run at its default temperature.
   Instead, each adapter uses the provider's **JSON-schema structured output** with the
   brief's exact schema (`OUTPUT_SCHEMA`). The unit tests mock the provider, not a `tool_use`
   block.
2. **Provider-neutral layer** (`secagent/llm/`). Providers: `rules` (free, default), `muse`,
   `anthropic`.
   - Settings: `LLM_PROVIDER` (`rules` | `muse` | `anthropic`), `LLM_MODEL` and `LLM_FALLBACK_MODEL`
     (optional; defaults are in `DEFAULT_MODELS`), plus each provider's own key
     (`MODEL_API_KEY` for Muse). `ANTHROPIC_MODEL` and `ANTHROPIC_FALLBACK_MODEL` still work
     when the provider is anthropic.
   - Every provider's output passes `validate_output` before `check_result`. It turns numeric
     strings into numbers and drops malformed rows; any dropped row costs −0.3 confidence.
3. **Waiting states.** Missing credentials, or a provider raising `LLMUnavailable` (401, 402
   or 403 for Muse; auth or credit errors for Claude), leaves the filing `downloaded`. The
   error text is "waiting for LLM credentials ..." or the provider's message, and LLM calls
   stop for the rest of that run. This extends brief §6 step 6.
4. **10-K/A Item 12** with a real table goes through the same LLM extractor and
   `save_llm_rows`, keyed to the 10-K/A accession. A missing ownership section in a DEF 14A
   gives `review`, not `failed`.
5. **Section finder** (`find_ownership_section`) extends the brief's heading list with headings
   real proxies use:
   - stand-alone-line headings: "Stock Ownership", "Securities Ownership", "Ownership of
     Securities", "(Certain) Beneficial Owners";
   - "Director and Executive Officer Stock Ownership".

   It also skips table-of-contents lines (`heading | 75`), and doesn't end the section at a
   page header that contains a cell separator (JPM repeats "Executive compensation | Security
   ownership" at the top of each page). It now finds the right section in all 38 proxies.
6. **Prompt addition.** If the table has no group row but a sentence states the
   directors-and-officers group total, emit one group row from it. Exxon does this.
7. **`track` accepts an unknown numeric CIK.** It inserts a placeholder company. This was
   needed for old Exxon CIK 34088, which is missing from `company_tickers.json`.

---

## 4. Facts learned from real filings (keep these behaviors)

- **ExxonMobil:** ticker XOM maps to the new holding company CIK 2115436. The 10-Ks and proxies
  are under the old CIK 34088. Search must treat both as ExxonMobil (Milestone 6).
- **13D/13G filed by tracked companies about other issuers** (e.g. JPM's own 13Gs). The index
  page marks the subject with `(Subject)`. `download_filing` rekeys the filing to the subject
  CIK when the subject is tracked, and otherwise marks it `skipped`. Confirmed: 89 13D/Gs by
  other filers are reachable under the subject's CIK folder.
- **EDGAR mislabels subjects sometimes.** Accession 0001434592-24-000002 is marked as being
  about Exxon, but the document is Imperial Oil. The issuer-name/CIK check in
  `extract_schedule13` sends it to `review`. Keep that check.
- **Courtesy PDFs typed `DEF 14A`, and xsl-rendered `primary_doc.html`, are skipped** in
  `choose_documents`.
- **Text 13G layouts vary.** Row labels like "AGGREGATED", the "Item 9:" compact style (FMR),
  and the share class on the line above its label are all handled, with fixtures.
- **13D XML names inside `signatureInformation` are not reporting persons.** They are skipped.
- **Owner identity is not merged yet.** "S. Robson Walton" vs "WALTON S ROBSON", and "Vanguard
  Group" vs "Vanguard Capital Management", are separate owners. FMR text 13Gs have no event
  date, so `as_of` = filing date (`notes.as_of_from_filing_date`).

---

## 5. Remaining work, in order

Each step ends with a check that the user runs and confirms. Add fixtures and tests for anything
real filings break (brief §13).

### Step A (optional, only if the user decides to pay for an AI model): Muse live check

Milestone 5 is done with the free reader, so skip this unless the user asks for AI extraction.
`secagent/llm/muse_provider.py` was written from Meta's docs (https://dev.meta.ai/docs,
checked 2026-12-14) and unit-tested with a fake HTTP session. It has **never** called the real
API. What it assumes:

- `POST https://api.meta.ai/v1/chat/completions` with `Authorization: Bearer $MODEL_API_KEY`;
- `response_format = {"type": "json_schema", "json_schema": {"name": "ownership_table", "schema": OUTPUT_SCHEMA}}`;
- no `temperature`; the default `reasoning_effort`;
- the answer is in `choices[0].message.content`, and `finish_reason == "length"` means it was
  cut off;
- errors: 401, 402 and 403 → `LLMUnavailable`; 429 and 5xx → retry, honoring `Retry-After`,
  up to 4 tries; others → `LLMError`;
- default models `muse-spark-1.3`, with `muse-wonder-1.0` as the fallback (Wonder is listed
  as preview).

What to do:

1. The user sets `LLM_PROVIDER=muse` and adds `MODEL_API_KEY` to `.env`. To re-read proxies
   already extracted by the rules reader, set their status back to `downloaded` first
   (re-extraction replaces a filing's rows). Then run one proxy first:

   ```bash
   .venv/bin/python -m secagent.cli extract --limit 1
   ```

   Proxies are extracted last, so `--limit 1` may pick a 10-K/A first. That's fine.
   - If Meta rejects the schema (for example, the `["string","null"]` type arrays or
     `additionalProperties`), adjust **only the adapter** (e.g. convert the schema there).
     Keep `OUTPUT_SCHEMA` shared.
   - Confirm the model IDs are current on https://dev.meta.ai.
2. Run the rest with `.venv/bin/python -m secagent.cli extract`, then `stats`.
3. Expected: all 38 DEF 14A → `extracted` or `review`, and all 4 10-K/A → `extracted`.
4. **Acceptance (brief §10).** Check 3 proxies line by line against the filing, e.g. AAPL 2026,
   WMT 2026 and JPM 2026. Raw files are in `data/raw/{cik}/{accession}/`, and the `filings`
   table has `raw_dir`. For each, confirm:
   - every 5% holder;
   - every director and named officer;
   - the group row;
   - shares and percents as printed;
   - `*` → `percent NULL, under_1pct 1`.

   Look at `filings.notes` (attempts, confidence, problems, crosscheck) for any filing in
   `review`.

### Step B: Milestone 6, names and `/search`: DONE

Built and live-checked:
- `secagent/search.py` holds all the logic; `secagent/api.py` is a thin FastAPI layer
  (`create_app(engine)`, `lifespan` handler);
- CLI `search` and `serve`;
- tests in `tests/test_milestone6.py`: latest/year/all, fuzzy owners, subsidiary → parent,
  related CIKs, share classes, 400/404/422, `/health`, and the CLI.

The two acceptance queries were run against the real server.

Decisions to keep:
- **Related CIKs.** `search.RELATED_CIKS` maps 2115436 ↔ 34088 (ExxonMobil). Rows under the
  old CIK borrow the XOM ticker.
- **`latest`:**
  - insider roles come from the issuer's newest proxy only;
  - holder roles (`holder_5pct`, `reporting_person`) keep the newest row per (owner,
    share-class letter);
  - any holder row older than the newest proxy is dropped, because that proxy lists every 5%
    holder (Berkshire's old Apple rows disappear this way);
  - "Common Stock" and no class count as the same class.

  A year means the same picture as of December 31 of that year.
- **Owner matching order:**
  - exact `norm_name` together with all-words matches (whole words);
  - then whole-name `difflib` (0.75);
  - then word-by-word `difflib` against owner-name words ("vangard" → "vanguard").
  - `normalize_name(..., apply_aliases=False)` gives the plain words.
  - Groups are never owners.
- **`auto` order:**
  1. a tracked company;
  2. an owner (exact or all-words);
  3. a subsidiary name;
  4. an owner with typo matching;
  5. any company, even untracked.

  So "Braeburn" finds Apple's subsidiary rather than typo-matching the owner "Henrique Braun".
- **Vanguard realignment.** "Vanguard Capital Management" is a separate owner, not aliased
  to The Vanguard Group. The Group's 2026 13G/As show 0.0%, and that is what the filings say.

### Step C: Milestone 7, scale and nightly: BUILT

Built and tested (`tests/test_milestone7.py`):

- **`secagent/nightly.py`, `run`.** daily → requeue → download → extract.
  - An `fcntl` lock (`data/run.lock`) stops overlapping runs; a second copy exits with
    code 3.
  - Catch-up: it scans every day since `data/state.json` `last_scanned_day` (minimum 3,
    maximum 30 days).
  - Each stage is isolated: one failing stage doesn't stop the others.
  - Download failures with a temporary cause (5xx/403/429/timeouts) are requeued, up to 3
    attempts (`notes.download_attempts`).
  - Logs go to `data/logs/run-*.log` (kept 60 days), plus `last_run.json`. Exit code 0, or
    1 if a stage had an error.
- **`review`.** Filings in `review`/`failed`, with the reason, notes (confidence,
  cross-check) and a link. Use `--json` for machine-readable output.
- **Downloads.** Saved gzipped (`file.gz`); `download.read_document` reads both forms.
  Fetching uses `SEC_DOWNLOAD_WORKERS` threads (default 4), sharing one rate limiter. All DB
  writes stay on the main thread (`fetch_filing` / `apply_fetched`).
- **Search.** For a company with no proxy table at all (foreign filers, 20-F), the answer
  includes `directors_and_officers: "not available ..."` (brief §12).

**SEC change found live (December 2026), handled.** Brief §2 is out of date here.

- **New index format.** From 2026-12-07 the daily index has no `master.idx`, only
  `company.idx` and `index.{YYYYMMDD}.json`. `discover.daily_rows` reads the JSON first and
  falls back to `master.idx`.
- **Missing files.** A missing file returns 403 with S3 `AccessDenied` XML, not 404.
  `SecClient` treats that as not-found when `allow_404`. A real block (HTML 403) is still
  retried.
- **13D/13G listed once.** Each 13D/13G is listed once, about half the time under the
  *investor's* CIK. For those under an untracked CIK, `discover_day` reads the index page to
  find the subject (about 50–100 lookups a day, threaded).
  - If a lookup fails, the filing is queued under the investor, with a placeholder company,
    and download sorts it out.
  - Verified live: rescanning 2026-11-01..12-11 from the daily index found exactly the 14
    filings the submissions API had found.

**Scale test (60 more large companies, their latest DEF 14A, free reader).**
- 18 more were foreign (20-F, no proxy).
- 47 read cleanly; 13 go to `review`:
  - 7 multi-class tables (GOOGL, META, MA, CRWD, PLTR, BRK-B, DELL);
  - 5 with a split or unusual table (APH, DE, PG, PEP, RTX);
  - ADI, a borderline shares-outstanding check.
- Reader fixes from this test, each regression-checked against the original 38, which are
  unchanged:
  - new headings ("Security Ownership of Executive Officers…", "Ownership of Company Stock",
    "Information on Share Ownership");
  - non-overlapping extra sections, for when 5% holders and insiders sit under separate
    headings (CAT, LLY);
  - table-of-contents detection without a `|`, or with the page on the next line (NEE, PM);
  - names split over address lines (PM);
  - "Group (N persons)" counted as the group row;
  - role columns ("Director", "EVP and CFO");
  - "Total" rows don't start new tables (LIN);
  - repeated page footers ignored;
  - a person marked `*` is never a 5% holder (MU).
- **New review rules.** Any reader warning now caps confidence at 0.6, so it means review.
  The warnings: no group row, fewer than 5 insider rows, several share classes.
- **Not done:** line-by-line checks of the 47 clean ones. The scale test's saved proxies
  aren't part of the handover; re-run the test with a fresh scratch DB if needed.

**Still open for Milestone 7's acceptance:** a week of real nightly runs on the uncle's
machine (cron line in the README), then scaling from 10 companies to 500 and then all. Check
disk first: about 1–5 MB of compressed raw files per company per year. When a `review` item
is a new table layout, add its section text as a fixture in `tests/fixtures/` and fix
`proxy_rules.py` (brief §13). The multi-class split (Class A/B rows) is the largest gap
left in the free reader.

### Step D (optional): Milestone 8

Expose `/search` as a tool the user's assistant can call.

---

## 6. Rules (from the brief, still binding)

- No web scraping: only the SEC JSON APIs and the EDGAR archive. At most 8 requests per
  second, with `SEC_USER_AGENT`.
- Key on CIK, never name or ticker. One row per fact, linked to `source_accession`. Re-extract
  = delete that accession's rows, then insert. Never update rows from older filings.
- `*` → `percent NULL, under_1pct 1`. Never invent 0.5.
- Only the code-found section (≤ 30,000 chars) goes to the LLM, never a whole filing.
- SQLAlchemy Core only (PostgreSQL must work by changing `DATABASE_URL`).
- Small typed functions; no features beyond the brief unless the user asks.
- Unit tests never touch the network. A real-filing bug gets a fixture plus a test, then the fix.
