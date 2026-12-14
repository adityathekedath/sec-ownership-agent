# A plain-language guide to the SEC Ownership Agent

This guide is for someone who is not a programmer. It explains:

- what the program does;
- how it was built, step by step;
- how to run it on your computer;
- how to work with Muse, the AI assistant, to finish it.

You don't need to understand the code. You need to know what each piece is for, how to
start it, and how to check that it did the right thing.

---

## 1. What the program does

Every US public company must file reports with the government's securities regulator, the
**SEC**. The reports are free to read on the SEC's website (called **EDGAR**). Buried in
them are answers to questions like:

- Who owns 5% or more of Apple, and how much?
- How many shares do Coca-Cola's directors own?
- What companies does Walmart own, and in which countries are they registered?
- Which companies does Vanguard own more than 5% of?
- How did any of this change from last year?

Finding these by hand means opening long documents one at a time. This program does it
automatically, for as many companies as you like, every night. It stores the answers in a
small database, with a link back to the exact SEC document each answer came from.

---

## 2. Words you will see

| Word | Meaning |
| --- | --- |
| **SEC / EDGAR** | The US securities regulator / its free public website of company reports. |
| **Filing** | One report a company (or an investor) sends to the SEC. |
| **10-K** | A company's annual report. **Exhibit 21** inside it lists the company's subsidiaries. |
| **Proxy statement (DEF 14A)** | The yearly document sent to shareholders before the annual meeting. It has a table of the biggest owners and of what each director owns. |
| **Schedule 13D / 13G** | A short form an investor must file when they own more than 5% of a company. |
| **Ticker** | The short trading symbol, like AAPL for Apple. |
| **CIK** | The SEC's permanent ID number for a company. The program uses this, never names, because names and tickers change. |
| **Subsidiary** | A company owned by another company. |
| **Database** | A file that stores information in neat tables, like a set of spreadsheets the program can search quickly. Ours is `data/secagent.db`. |
| **Terminal** | The window where you type commands to your computer (on a Mac: Applications → Utilities → Terminal). |
| **Command** | One line you type into the Terminal and press Enter, like `.venv/bin/python -m secagent.cli stats`. |
| **AI model / LLM** | A program that reads text and answers, like Muse or Claude. Ours reads one table per proxy statement. |
| **API key** | A password-like code that lets the program use an online service (and bills you for it). Treat it like a credit card number. |
| **Tests** | Small automatic checks that the code still works. Running them takes a few seconds and needs no internet. |
| **API (for the search part)** | A web address the program answers questions on, like `http://127.0.0.1:8000/search?q=vanguard`. |

---

## 3. How it works: an assembly line

It costs nothing to run: the SEC's data is free, and everything runs on your own computer.

Think of a factory line with four stations. Each station picks up only the work waiting for it,
does its job, and marks the item as done. If the power goes out, nothing is lost: next time,
each station carries on with whatever is still waiting.

1. **Discover.** It asks the SEC: "What new reports did these companies file?" Each new report
   goes on the to-do list.
2. **Download.** It fetches only the documents we need from each report and saves them in
   `data/raw/`. Saving first means that if we improve the reading step later, we can re-read
   the saved files without downloading them again.
3. **Extract.** It reads each saved document and writes the facts into the database:
   - **Subsidiary lists** are read by ordinary code.
   - **13D/13G forms** are read by ordinary code. The newer ones are in a tidy computer format.
   - **Proxy ownership tables** look different at every company. Ordinary code reads these
     too, for free. It first finds the right page, then works out which column holds the
     shares and which the percent. It skips footnote marks, page headers and unrelated
     tables. Then it checks its own answer: percentages must be between 0 and 100, and
     there should be an "all directors as a group" line. If the answer looks wrong, the
     filing is marked **review** for a person to look at.

     As an option, an AI model (Muse or Claude) can read these tables instead. It costs money,
     but it can also tell directors and officers apart when the table doesn't say. The program
     works fully without it.
4. **Search.** You ask a question, like "Vanguard", and get the answer from the database,
   with a link to the source document for every line. Small typos are fine: "vangard" works.

Good habits built into the design, worth remembering:

- **It is polite to the SEC.** At most 8 requests per second, with your name and email
  attached, as the SEC requires. Going faster gets your internet address blocked for a while.
- **It never overwrites history.** Each fact is a separate row, tagged with the report it came
  from and its date. That is how "what changed since last year" can be answered.
- **Plain code first.** Code is free, fast and predictable. The program runs entirely without
  AI. AI is an optional add-on, and its answers would go through the same checks.

---

## 4. How it was built: one milestone at a time

The project was built in small stages, called milestones. Each one had to work, and be tested
on real SEC documents, before the next one started. This is the most important lesson for
finishing the project: **small steps, each one checked.**

| # | Milestone | What it means | Status |
| --- | --- | --- | --- |
| 1 | Skeleton | Settings, a polite SEC downloader, the empty database | ✅ done |
| 2 | Discover and download | Found 876 reports for 10 companies (since 2023) and kept the 173 we need | ✅ done |
| 3 | Subsidiaries | Read 40 annual reports: 3,918 subsidiaries | ✅ done |
| 4 | 13D/13G | Read 90 forms: 193 holdings by 66 investors | ✅ done |
| 5 | Proxy ownership tables | Read by free code: all 38 proxies (plus 4 amended annual reports) read with no AI. Three checked line by line against the filings: every number matched | ✅ done |
| 6 | Search | Matching names ("Vanguard" vs "The Vanguard Group, Inc.", even with typos) and the search web address. Tested with real questions | ✅ done |
| 7 | Scale up | The nightly automatic run and the "needs review" list are built and tested on the live SEC site. Following all ~8,000 companies is now a matter of disk space and download time | ✅ built |
| 8 | Ask in plain English | Optional: let an AI assistant use the search to answer questions | ⬜ to do |

The 10 test companies are Apple, Microsoft, Nvidia, JPMorgan, ExxonMobil, Coca-Cola, Pfizer,
Walmart, Disney and Tesla.

What real documents taught us along the way. These are good examples of why each step is
tested on real data:

- **ExxonMobil changed its company ID.** The ticker XOM now points to a new holding company,
  but its old reports are filed under the old ID (34088). Both are followed.
- **Some 13G forms list the wrong company.** One ExxonMobil form was actually about a different
  company (Imperial Oil). The program noticed the names didn't match and put it in the
  "review" pile instead of saving wrong data.
- **Every proxy names the ownership section differently.** "Stock Ownership", "Securities
  Ownership", "Principal Shareholders"... The finder learned each of them. It also learned to
  skip the table of contents, which mentions the same heading.
- **ExxonMobil gives the directors' total in a sentence, not in the table.** The reader looks
  for that sentence when the table has no group line.
- **Running free meant teaching code to read tables.** Each company's table looks a little
  different. Microsoft puts footnote numbers in their own boxes, JPMorgan has two "Total"
  columns, and Walmart has unrelated tables in the same section. Each of these is now a saved
  example in the tests, so a later change can't quietly break them.

---

## 5. Setting it up on your computer (one time)

The program lives on GitHub, a website for sharing program code:
https://github.com/adityathekedath/sec-ownership-agent

Follow **[SETUP.md](../SETUP.md)** step by step. It covers installing Python, downloading the
program and the data for the first 10 companies, entering your name and email, checking that
everything works, asking your first questions, and scheduling the nightly update. It takes
about 20 minutes and costs nothing.

**(Optional, costs money) Use an AI model instead of the free reader.** Skip this unless the
free mode isn't good enough for you. To use Muse:
   1. Sign up at https://dev.meta.ai, add a payment method, and create an API key.
   2. In `.env`, set `LLM_PROVIDER=muse` and paste the key after `MODEL_API_KEY=`.

   Never paste a key into a chat, an email, or a document you share, and never upload `.env`
   anywhere. If a key leaks, delete it on the website and make a new one. Cost: roughly
   2 cents per proxy statement with Muse Spark, so about $1 for the test companies, or
   $100–150 a year for every US company. Check current prices on Meta's site.

---

## 6. Running it

Each line below is one command. Run them in this order the first time:

```bash
.venv/bin/python -m secagent.cli init-db
.venv/bin/python -m secagent.cli load-companies
.venv/bin/python -m secagent.cli track AAPL MSFT NVDA JPM XOM KO PFE WMT DIS TSLA 34088
.venv/bin/python -m secagent.cli discover --since 2023-01-01
.venv/bin/python -m secagent.cli download
.venv/bin/python -m secagent.cli extract
.venv/bin/python -m secagent.cli stats
```

| Command | What it does | Roughly how long |
| --- | --- | --- |
| `init-db` | creates the empty database | instant |
| `load-companies` | gets the SEC's list of all ~8,000 companies | seconds |
| `track ...` | chooses which companies to follow | instant |
| `discover --since 2023-01-01` | lists their reports since that date | about a minute |
| `download` | saves the documents we need | several minutes |
| `extract` | turns documents into database rows | a few minutes |
| `stats` | shows how many reports are at each stage | instant |

Reading the `stats` output. Each report has a status:

- **downloaded**: waiting to be read. (Only in the optional AI mode: proxies stay here if the AI key is missing or out of credit.)
- **extracted**: done, facts saved.
- **review**: saved, but something looked off. A person should check it.
- **failed**: something went wrong. The reason is recorded.
- **skipped**: not needed, for example a 13G about a company we don't follow.

**Important:** run only one of these commands at a time. Two at once could exceed the SEC's
speed limit.

**Shortcut: the ready-made data.** If you followed Step 6 of SETUP.md, the first five
commands are already done for the 10 test companies, and everything has been read. Check with
`stats`. The download holds the database and every SEC document fetched so far (23 MB
zipped, about 315 MB unzipped).

---

### Asking questions

The easiest way is to type the question as a command:

```bash
.venv/bin/python -m secagent.cli search "AAPL" --kind holders --min-percent 5
.venv/bin/python -m secagent.cli search "vanguard" --kind holdings
.venv/bin/python -m secagent.cli search "XOM" --kind subsidiaries
```

| You want to know | Type after `search` |
| --- | --- |
| Who owns 5% or more of a company | `"AAPL" --kind holders --min-percent 5` |
| What the directors and officers own | `"AAPL" --kind holders` |
| Which companies an investor owns 5%+ of | `"vanguard" --kind holdings --min-percent 5` |
| A company's subsidiaries | `"XOM" --kind subsidiaries` |
| Which company owns a subsidiary | `"Braeburn"` |
| How it changed over the years | add `--as-of all`, or a year like `--as-of 2024` |

Or use the web page. Run this command and leave the Terminal window open:

```bash
.venv/bin/python -m secagent.cli serve
```

Then open http://127.0.0.1:8000/docs in your browser, click **GET /search**, then
**Try it out**. Fill in `q` and press **Execute**. Press Ctrl+C in the Terminal to stop it.

How to read an answer. Each line is one fact:
- **owner** and **role**: who holds the shares, and in what capacity. `holder_5pct` and
  `reporting_person` are big investors. `director_or_officer` means the table didn't say which.
- **shares** and **percent**: as printed in the filing. When the filing shows `*` (under 1%),
  `percent` is empty and `under_1pct` is true.
- **as_of_date**: the date the numbers were true.
- **source**: the link to the filing on sec.gov, so you can check it yourself.

The same investor can appear under two names. Since 2026, Vanguard has reported through
"Vanguard Capital Management", and "The Vanguard Group" shows 0%. Both are correct; that is what
the filings say.

---

### Keeping it up to date every night

One command does the whole job: find new reports, download them, read them.

```bash
.venv/bin/python -m secagent.cli run
```

It takes seconds to minutes. You can run it by hand whenever you like, but it is meant to run
by itself every night. It looks after itself:

- **If the computer was off** for a few nights, it catches up on the days it missed (up to 30).
- **If the SEC website has a bad night**, it tries again the next night.
- **If one report can't be read**, it notes it and carries on with the rest.
- **If it is already running**, a second copy stops at once, so the SEC limit is never broken.

**Making it run every night (Mac).** The computer must be on (or asleep, not shut down) at
that time.

1. Open Terminal and type `crontab -e`, then press Return. A text editor opens in the Terminal.
2. Press `i` to start typing, then type this line. Replace the folder with your project
   folder; drag the folder onto the Terminal window to paste its exact location:

   ```
   30 2 * * * cd "/Users/you/sec-ownership-agent" && .venv/bin/python -m secagent.cli run > /dev/null 2>&1
   ```

   That means "at 2:30 every night".
3. Press Esc, then type `:wq` and press Return to save and quit.
4. Check it was saved: `crontab -l` shows the line.

The first time, your Mac may ask whether Terminal or "cron" may access the folder: allow it.
If nothing seems to happen, open System Settings → Privacy & Security → Full Disk Access and
add `/usr/sbin/cron`.

**Checking on it.** Once a week, run:

```bash
.venv/bin/python -m secagent.cli review
```

It lists the reports that need a person, each with the reason and a link to the report on the
SEC website. "Nothing needs attention." is the normal answer. The file
`data/logs/last_run.json` shows what the last night's run did, and `"ok": true` means all went
well.

**Disk space.** Downloads are saved compressed. The 10 test companies take about 50 MB a year.
Following all ~8,000 US companies takes tens of GB, so check your free space first.

---

## 7. Working with Muse to finish the project

Here "Muse" means **Muse the assistant**: the chat you talk to, which helps you write the
remaining code. (The program itself doesn't need Muse or any AI. It reads everything with
free code. An AI model can optionally read the proxy tables; see section 5.)

### How to hand the project to Muse the assistant

At the start of a conversation, give Muse these files, in this order:

1. `docs/HANDOFF_FOR_MUSE.md`: written for Muse. It says exactly what is done, what is left,
   and the rules to follow.
2. `CLAUDE.md`: the original full specification. Its name comes from the tool that started
   the project; Muse can read it like any document.
3. The code files Muse asks for, or the whole folder if Muse can open a zip.

Then send a message like this:

> Please read HANDOFF_FOR_MUSE.md and CLAUDE.md. We are finishing this project one milestone at a
> time. Start with the next unfinished step in the handoff. Explain in
> plain words what you will change before changing anything, give me complete files (not
> fragments), and tell me exactly which commands to run to test it.

### The working loop (repeat for each milestone)

1. **Back up first.** Copy the whole project folder and name the copy with the date, e.g.
   `sec-agent backup 2026-12-20`. If something goes badly wrong, you can go back.
2. **Ask Muse for one milestone only.** Never "finish everything".
3. **Ask for complete files** and save each one over the old file at exactly the path Muse names
   (for example `secagent/search.py`).
4. **Run the tests:** `.venv/bin/python -m pytest -q`. All must pass. If something fails, copy
   the whole error text from the Terminal and paste it to Muse.
5. **Run the milestone's real check** (the handoff document lists one per milestone), and look at
   the result yourself. For example, open the SEC link for one answer and confirm the number
   matches the document.
6. Only then move to the next milestone.

### Good questions to ask Muse along the way

- "Explain what this file does in plain English."
- "What could go wrong with this change, and how would I notice?"
- "Show me how to check one result against the SEC website."
- "The tests failed with this message: ... What does it mean and how do we fix it?"

### Things never to do (and never to let Muse do)

- Don't paste API keys, passwords or the `.env` file into the chat.
- Don't remove the speed limit, or run two downloads at once.
- Don't delete the `data` folder unless you mean to start over. It holds everything downloaded.
- Don't accept "the tests are failing but it's fine". Ask for a fix.

---

## 8. When something goes wrong

| You see | What it means | What to do |
| --- | --- | --- |
| `SEC_USER_AGENT must be set` | `.env` is missing your name and email | Fill in `SEC_USER_AGENT` (SETUP.md, Step 4) |
| Many proxies end up in `review` | The free reader met a table layout it doesn't know | Ask Muse the assistant to add that layout (give it the filing), or try the optional AI mode |
| (AI mode only) Proxies stay `downloaded` with "waiting for LLM credentials" | No AI key | Add `MODEL_API_KEY` to `.env`, or set `LLM_PROVIDER=rules` |
| (AI mode only) Error mentioning `402` or `billing` | No credit on the AI account | Add credit, or set `LLM_PROVIDER=rules` |
| (AI mode only) Error mentioning `401` | Wrong or deleted AI key | Make a new key and replace it in `.env` |
| Error mentioning `403` or `429` from sec.gov | Too many SEC requests | Wait 10 minutes, then run one command at a time |
| `command not found: python3` | Python isn't installed | Install it (SETUP.md, Step 1) |
| `No such file or directory: .venv/bin/python` | The Terminal isn't in the project folder, or setup step 3 was skipped | `cd` into the folder (step 2), then redo step 3 |
| Tests say `failed` | Something in the code broke | Paste the full message to Muse; don't continue until fixed |

Nothing in this program deletes SEC data or sends anything except polite requests to the SEC
(plus, only in the optional AI mode, the proxy table text to the AI service). Running a step twice is safe. It replaces that report's rows,
never duplicates them.
