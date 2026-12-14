"""The nightly job (`run`) and the review list (`review`).

run = daily index -> download -> extract, built to need no manual help:
- a lock file stops two runs from overlapping (together they could break the SEC speed limit);
- it catches up after missed nights: it scans every day since the last good scan (at least 3
  days, at most 30), not a fixed 3;
- downloads that failed for a temporary reason (SEC 5xx/403/429, timeouts) are retried on
  later nights, up to MAX_DOWNLOAD_ATTEMPTS;
- one bad filing or one bad day never stops the run;
- each run writes a log file and a summary to data/logs/, and data/state.json remembers the
  last good scan.
"""

from __future__ import annotations

import fcntl
import json
import logging
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import Engine, select, update

from secagent import db, discover, download, pipeline
from secagent.config import get_settings
from secagent.sec_client import SecClient

log = logging.getLogger(__name__)

MIN_DAYS = 3
MAX_DAYS = 30
MAX_DOWNLOAD_ATTEMPTS = 3
KEEP_LOGS_DAYS = 60
# Errors worth retrying later: the SEC was busy or down, or the network dropped.
_TRANSIENT_RE = re.compile(
    r"HTTP (403|429|5\d\d)|after \d+ attempts|timed? ?out|Timeout|ConnectionError|"
    r"Connection (reset|aborted|refused)|RemoteDisconnected|ChunkedEncodingError",
    re.I,
)


class AlreadyRunning(RuntimeError):
    pass


def data_dir() -> Path:
    """Where state.json, the lock and logs/ live: the folder holding RAW_DIR (data/)."""
    return Path(get_settings().raw_dir).resolve().parent


# ---------------------------------------------------------------- lock and state


@contextmanager
def run_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on `path` for the duration, or raise AlreadyRunning.
    The OS releases it if the process dies, so a crash never leaves a stale lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunning(f"another run holds {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_state(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def days_to_scan(last_scanned: str | None, today: date) -> int:
    """Days of daily index to read so nothing is missed since the last good scan."""
    if not last_scanned:
        return MIN_DAYS
    gap = (today - date.fromisoformat(last_scanned)).days + 1
    return max(MIN_DAYS, min(MAX_DAYS, gap))


# ---------------------------------------------------------------- retries


def is_transient(error: str | None) -> bool:
    return bool(error and _TRANSIENT_RE.search(error))


def requeue_failed_downloads(engine: Engine, max_attempts: int = MAX_DOWNLOAD_ATTEMPTS) -> int:
    """Put download failures with a temporary cause back to `new`, up to max_attempts tries."""
    f = db.filings.c
    with engine.begin() as conn:
        rows = conn.execute(
            select(f.accession_no, f.error, f.notes).where(f.status == "failed", f.raw_dir.is_(None))
        ).all()
        again = [
            r.accession_no for r in rows
            if is_transient(r.error)
            and int(json.loads(r.notes or "{}").get("download_attempts", 1)) < max_attempts
        ]
        if again:
            conn.execute(update(db.filings).where(f.accession_no.in_(again)).values(status="new"))
    return len(again)


# ---------------------------------------------------------------- the run


def _stage(summary: dict[str, Any], name: str, fn) -> Any:
    """Run one stage; record its result or its error, never raise."""
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - a nightly job must carry on
        log.exception("stage %s failed", name)
        summary["errors"].append(f"{name}: {type(exc).__name__}: {exc}"[:500])
        return None
    summary[name] = result
    return result


def run_nightly(
    engine: Engine,
    client: SecClient | None = None,
    today: date | None = None,
    folder: Path | None = None,
) -> dict[str, Any]:
    """The nightly job. Returns a summary dict (also saved to logs/last_run.json)."""
    folder = folder or data_dir()
    today = today or date.today()
    state_path = folder / "state.json"
    with run_lock(folder / "run.lock"):
        state = load_state(state_path)
        days = days_to_scan(state.get("last_scanned_day"), today)
        started = datetime.now(timezone.utc)
        summary: dict[str, Any] = {"started": started.isoformat(), "days_scanned": days, "errors": []}
        client = client or SecClient()

        daily = _stage(summary, "daily", lambda: discover.discover_daily(engine, client, days, today))
        if daily is not None and daily.get("days_failed", 0) == 0:
            # Today's index may not be published yet; the 3-day minimum covers it next time.
            state["last_scanned_day"] = (today - timedelta(days=1)).isoformat()
        elif daily is not None:
            summary["errors"].append(
                f"daily: {daily['days_failed']} day(s) could not be read; they are rescanned next run"
            )
        _stage(summary, "requeued_downloads", lambda: requeue_failed_downloads(engine))
        _stage(summary, "download", lambda: download.download_pending(engine, client))
        _stage(summary, "extract", lambda: pipeline.extract_pending(engine))
        _stage(summary, "needs_attention", lambda: attention_counts(engine))

        summary["finished"] = datetime.now(timezone.utc).isoformat()
        summary["ok"] = not summary["errors"]
        state["last_run"] = summary
        save_state(state_path, state)
        logs = folder / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "last_run.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        prune_logs(logs)
        return summary


def prune_logs(logs: Path, keep_days: int = KEEP_LOGS_DAYS) -> None:
    cutoff = datetime.now().timestamp() - keep_days * 86400
    for p in logs.glob("run-*.log"):
        if p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------- review list


def attention_counts(engine: Engine) -> dict[str, int]:
    f = db.filings.c
    with engine.connect() as conn:
        rows = conn.execute(select(f.status).where(f.status.in_(("review", "failed")))).scalars().all()
    return {"review": rows.count("review"), "failed": rows.count("failed")}


def _problems(notes: dict[str, Any]) -> list[str]:
    """The human-readable reasons stored in a filing's notes by the extractors."""
    out: list[str] = []
    for key in ("problems", "item12_problems"):
        out += [str(p) for p in notes.get(key) or []]
    out += [str(p) for p in notes.get("crosscheck") or []]
    if notes.get("confidence") is not None:
        out.insert(0, f"confidence {notes['confidence']}")
    return out


def review_list(
    engine: Engine, statuses: tuple[str, ...] = ("review", "failed"), form: str | None = None,
    limit: int | None = 100,
) -> list[dict[str, Any]]:
    """Filings that need a person: what, where, why, and a link to the filing."""
    f, c = db.filings.c, db.companies.c
    q = (
        select(f.accession_no, f.cik, f.form_type, f.filing_date, f.status, f.error, f.notes,
               f.raw_dir, c.ticker, c.name)
        .join(db.companies, f.cik == c.cik)
        .where(f.status.in_(statuses))
        .order_by(f.status, f.filing_date.desc())
    )
    if form:
        q = q.where(f.form_type == form)
    if limit:
        q = q.limit(limit)
    with engine.connect() as conn:
        rows = conn.execute(q).all()
    out = []
    for r in rows:
        notes = json.loads(r.notes or "{}")
        out.append({
            "status": r.status,
            "company": r.name,
            "ticker": r.ticker,
            "form": r.form_type,
            "filed": r.filing_date.isoformat() if r.filing_date else None,
            "accession": r.accession_no,
            "error": r.error,
            "problems": _problems(notes),
            "retry": "automatic (temporary SEC/network error)"
            if r.status == "failed" and r.raw_dir is None and is_transient(r.error)
            else None,
            "source": f"https://www.sec.gov/Archives/edgar/data/{r.cik}/"
            f"{r.accession_no.replace('-', '')}/{r.accession_no}-index.htm",
        })
    return out
