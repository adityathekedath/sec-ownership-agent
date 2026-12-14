# Setting up the SEC Ownership Agent (Mac)

Follow these steps in order. It takes about 20 minutes the first time, and costs nothing.
You need a Mac with an internet connection. No GitHub account is needed.

You will type commands into the **Terminal** app (press Cmd+Space, type `Terminal`, press
Return). Copy each grey box exactly, paste it into the Terminal, press Return, and wait until
it has finished: the line ending in `%` comes back. If a command prints an error, stop and
look at **When something goes wrong** at the end.

---

## Step 1. Install Python

Paste this into the Terminal:

```bash
python3 --version
```

- If it says `Python 3.11` or a higher number (3.12, 3.13 ...): good, go to Step 2.
- If it says 3.10 or lower, or `command not found`, or a window offers to install "command
  line developer tools": go to https://www.python.org/downloads/, click the big yellow
  **Download Python** button, open the downloaded file and click through the installer.
  Then **quit the Terminal (Cmd+Q), open it again**, and repeat this step.

## Step 2. Download the program

Paste these two lines. They make a folder `sec-ownership-agent` in your Documents folder and
download the program into it:

```bash
cd ~/Documents && curl -L -o sec-ownership-agent.zip https://github.com/adityathekedath/sec-ownership-agent/archive/refs/heads/main.zip
unzip -q sec-ownership-agent.zip && mv sec-ownership-agent-main sec-ownership-agent && rm sec-ownership-agent.zip && cd sec-ownership-agent
```

From now on, every command must be typed **inside this folder**. Whenever you open a new
Terminal window, first type:

```bash
cd ~/Documents/sec-ownership-agent
```

## Step 3. Install the program's building blocks

Only do this once Step 1 shows Python 3.11 or higher. It takes a minute or two and prints a lot
of text (a yellow `WARNING` about pip is normal):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && cp .env.example .env
```

## Step 4. Enter your name and email

The SEC asks every program that downloads its files to say who is running it, so it can
contact you if something goes wrong. Open the settings file:

```bash
open -e .env
```

A TextEdit window opens. Change the first line to your own name and email, keeping the quotes:

```
SEC_USER_AGENT="Your Name your@email.com"
```

Leave everything else as it is (`LLM_PROVIDER=rules` is the free mode). Save (Cmd+S) and
close the window.

## Step 5. Check that everything works

```bash
.venv/bin/python -m pytest -q
```

The last line should say something like `187 passed`. If it says `failed`, stop here and get
help (see the end).

## Step 6. Get the data for the first 10 companies

The program can download everything itself, but that takes about an hour. This shortcut
downloads the first 10 companies (Apple, Microsoft, Nvidia, JPMorgan, ExxonMobil, Coca-Cola,
Pfizer, Walmart, Disney, Tesla), already read and ready to search (23 MB):

```bash
curl -L -o data.zip https://github.com/adityathekedath/sec-ownership-agent/releases/latest/download/sec-ownership-data.zip && unzip -q data.zip && rm data.zip
```

Check it:

```bash
.venv/bin/python -m secagent.cli stats
```

You should see `"extracted": 172` among the numbers.

The download was made on December 14, 2026. Bring it up to date with anything filed since
(a few minutes):

```bash
.venv/bin/python -m secagent.cli discover --since 2026-12-01 && .venv/bin/python -m secagent.cli run
```

> Prefer to download it all yourself instead? Skip the shortcut and run the commands in
> section 6 of [docs/GUIDE_FOR_UNCLE.md](docs/GUIDE_FOR_UNCLE.md).

## Step 7. Ask your first questions

```bash
.venv/bin/python -m secagent.cli search "AAPL" --kind holders --min-percent 5
```

That lists everyone who owns 5% or more of Apple. A few more to try:

| You want to know | Type |
| --- | --- |
| What Apple's directors and officers own | `.venv/bin/python -m secagent.cli search "AAPL" --kind holders` |
| Which companies Vanguard owns 5%+ of | `.venv/bin/python -m secagent.cli search "vanguard" --kind holdings --min-percent 5` |
| ExxonMobil's subsidiaries | `.venv/bin/python -m secagent.cli search "XOM" --kind subsidiaries` |
| Which company owns "Braeburn Capital" | `.venv/bin/python -m secagent.cli search "Braeburn"` |
| How Tesla's insiders changed over the years | `.venv/bin/python -m secagent.cli search "TSLA" --kind holders --as-of all` |

**Prefer a web page?** Run:

```bash
.venv/bin/python -m secagent.cli serve
```

Leave that Terminal window open, then open http://127.0.0.1:8000/docs in Safari. Click
**GET /search**, then **Try it out**, type a name in `q`, and click **Execute**. To stop the
web page, click the Terminal window and press Ctrl+C.

How to read the answers is explained in section 6 of
[docs/GUIDE_FOR_UNCLE.md](docs/GUIDE_FOR_UNCLE.md) ("Asking questions").

## Step 8. Keep it up to date every night

This command fetches and reads any new SEC filings. It takes seconds to a few minutes:

```bash
.venv/bin/python -m secagent.cli run
```

To make it run by itself at 2:30 every night:

1. Paste this. It adds the nightly line for this folder, keeping anything already scheduled:

   ```bash
   (crontab -l 2>/dev/null; echo "30 2 * * * cd \"$PWD\" && .venv/bin/python -m secagent.cli run > /dev/null 2>&1") | crontab -
   ```

2. Check it was saved. You should see a line starting with `30 2 * * *`:

   ```bash
   crontab -l
   ```

3. Give the scheduler permission to read the folder: open **System Settings → Privacy &
   Security → Full Disk Access**, click **+**, press Cmd+Shift+G, type `/usr/sbin/cron`, press
   Return, click **Open**, and make sure the switch next to `cron` is on.

The Mac must be on or asleep at 2:30, not shut down. If it misses a few nights, the next run
catches up by itself.

## Step 9. Once a week, check for anything that needs a person

```bash
.venv/bin/python -m secagent.cli review
```

"Nothing needs attention." is the normal answer. Otherwise it lists each report it could not
read with confidence, with the reason and a link to the report on the SEC website.

---

## Following more companies

Start small and grow:

```bash
.venv/bin/python -m secagent.cli track HD COST LLY
.venv/bin/python -m secagent.cli discover --since 2025-01-01
.venv/bin/python -m secagent.cli download
.venv/bin/python -m secagent.cli extract
```

Use ticker symbols (or SEC CIK numbers). From then on, the nightly run keeps them up to date too.
Each company takes about 1 to 5 MB of disk space per year. Following every US company
(`track-all`) needs tens of GB and a day or more for the first download.

## Getting a newer version of the program later

Your data (the `data` folder) and your settings (`.env`) stay where they are; only the program
files are replaced:

```bash
cd ~/Documents && curl -L -o new.zip https://github.com/adityathekedath/sec-ownership-agent/archive/refs/heads/main.zip && unzip -q new.zip
rsync -a --exclude data --exclude .env --exclude .venv sec-ownership-agent-main/ sec-ownership-agent/ && rm -rf new.zip sec-ownership-agent-main
cd sec-ownership-agent && .venv/bin/pip install -q -r requirements.txt && .venv/bin/python -m pytest -q
```

## When something goes wrong

| You see | What to do |
| --- | --- |
| `No such file or directory: .venv/bin/python` | You are not in the project folder. Type `cd ~/Documents/sec-ownership-agent` and try again. If it still fails, redo Step 3. |
| `SEC_USER_AGENT must be set` | Redo Step 4: your name and email are missing from `.env`. |
| `command not found: python3` | Redo Step 1. |
| `This program needs Python 3.11 or newer` | The `.venv` folder was made with an old Python. Do Step 1, then type `rm -rf .venv` and redo Step 3. |
| Errors mentioning `403` or `429` from sec.gov | The SEC is asking you to slow down. Wait 10 minutes. Only run one command at a time. |
| `another run holds ...` | The nightly job is already running. Wait for it to finish. |
| Tests say `failed` | Something is broken. Copy the whole Terminal output and ask for help. |

More help: section 8 of [docs/GUIDE_FOR_UNCLE.md](docs/GUIDE_FOR_UNCLE.md). To work on the
program with an AI assistant, see section 7 of the same guide.
