"""Command line: python -m secagent.cli <command>."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from secagent.config import ConfigError

from datetime import date, datetime

from sqlalchemy import func, select

from secagent import db, discover, download, pipeline
from secagent.sec_client import SecClient


def cmd_init_db(_args: argparse.Namespace) -> int:
    engine = db.make_engine()
    db.init_db(engine)
    with engine.connect() as conn:
        print(json.dumps({"database": str(engine.url), "tables": db.table_counts(conn)}, indent=2))
    return 0


def _engine():
    engine = db.make_engine()
    db.init_db(engine)
    return engine


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_load_companies(_args: argparse.Namespace) -> int:
    engine, client = _engine(), SecClient()
    with engine.begin() as conn:
        inserted, updated = discover.load_company_list(conn, client)
    _print({"inserted": inserted, "updated": updated})
    return 0


def cmd_track(args: argparse.Namespace) -> int:
    with _engine().begin() as conn:
        found, missing = discover.track(conn, args.ids)
    _print({"tracked": found, "not_found": missing})
    return 1 if missing else 0


def cmd_track_all(_args: argparse.Namespace) -> int:
    with _engine().begin() as conn:
        _print({"tracked": discover.track_all(conn)})
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    since = date.fromisoformat(args.since)
    _print(discover.discover_tracked(_engine(), SecClient(), since, args.limit))
    return 0


def cmd_daily(args: argparse.Namespace) -> int:
    _print(discover.discover_daily(_engine(), SecClient(), args.days))
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    _print(download.download_pending(_engine(), SecClient(), args.limit))
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    _print(pipeline.extract_pending(_engine(), args.limit, args.retry_failed))
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    f = db.filings.c
    with _engine().connect() as conn:
        rows = conn.execute(
            select(f.form_type, f.status, func.count()).group_by(f.form_type, f.status)
            .order_by(f.form_type, f.status)
        ).all()
        counts = db.table_counts(conn)
    by_status: dict[str, int] = {}
    by_form: dict[str, dict[str, int]] = {}
    for form, status, n in rows:
        by_status[status] = by_status.get(status, 0) + n
        by_form.setdefault(form, {})[status] = n
    _print({"tables": counts, "by_status": by_status, "by_form": by_form})
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    from secagent import search

    with _engine().connect() as conn:
        try:
            result = search.search(conn, args.q, args.kind, args.min_percent, args.as_of, args.role)
        except search.SearchError as exc:
            _print({"error": str(exc), "status": exc.status_code})
            return 1
    _print(result)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    _engine()  # create tables and check DATABASE_URL before starting
    uvicorn.run("secagent.api:app", host=args.host, port=args.port)
    return 0


def cmd_run(_args: argparse.Namespace) -> int:
    """The nightly job. Exit 0 = fine, 1 = a stage had an error, 3 = another run is going."""
    from secagent import nightly

    logs = nightly.data_dir() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(logs / f"run-{datetime.now():%Y%m%d-%H%M%S}.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        summary = nightly.run_nightly(_engine())
    except nightly.AlreadyRunning as exc:
        _print({"skipped": str(exc)})
        return 3
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
    _print(summary)
    return 0 if summary["ok"] else 1


def cmd_review(args: argparse.Namespace) -> int:
    from secagent import nightly

    statuses = ("review", "failed") if args.status == "all" else (args.status,)
    items = nightly.review_list(_engine(), statuses, args.form, args.limit)
    if args.json:
        _print(items)
        return 0
    if not items:
        print("Nothing needs attention.")
        return 0
    for i in items:
        print(f"[{i['status'].upper()}] {i['ticker'] or ''} {i['company']}  {i['form']}  filed {i['filed']}")
        if i["error"]:
            print(f"    why:    {i['error'][:300]}")
        for p in i["problems"][:5]:
            print(f"    note:   {p[:300]}")
        if i["retry"]:
            print(f"    retry:  {i['retry']}")
        print(f"    filing: {i['source']}")
    print(f"\n{len(items)} filing(s). Details: --json")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="secagent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="create tables").set_defaults(func=cmd_init_db)
    sub.add_parser("load-companies", help="load company_tickers.json").set_defaults(
        func=cmd_load_companies
    )
    p = sub.add_parser("track", help="mark companies tracked (tickers or CIKs)")
    p.add_argument("ids", nargs="+")
    p.set_defaults(func=cmd_track)
    sub.add_parser("track-all", help="track every company").set_defaults(func=cmd_track_all)
    p = sub.add_parser("discover", help="submissions API for each tracked company")
    p.add_argument("--since", required=True, help="YYYY-MM-DD")
    p.add_argument("--limit", type=int, help="max companies")
    p.set_defaults(func=cmd_discover)
    p = sub.add_parser("daily", help="daily index for the last N days")
    p.add_argument("--days", type=int, default=3)
    p.set_defaults(func=cmd_daily)
    p = sub.add_parser("download", help="download new filings")
    p.add_argument("--limit", type=int)
    p.set_defaults(func=cmd_download)
    p = sub.add_parser("extract", help="extract downloaded filings")
    p.add_argument("--limit", type=int)
    p.add_argument("--retry-failed", action="store_true")
    p.set_defaults(func=cmd_extract)
    sub.add_parser("stats", help="counts by status and form").set_defaults(func=cmd_stats)
    sub.add_parser("run", help="nightly job: daily -> download -> extract").set_defaults(func=cmd_run)
    p = sub.add_parser("review", help="filings in review / failed, with the reasons")
    p.add_argument("--status", choices=["review", "failed", "all"], default="all")
    p.add_argument("--form", help="e.g. 'DEF 14A'")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_review)
    p = sub.add_parser("search", help="same as GET /search, printed as JSON")
    p.add_argument("q")
    p.add_argument("--kind", default="auto", help="auto | holders | holdings | subsidiaries")
    p.add_argument("--min-percent", type=float)
    p.add_argument("--as-of", default="latest", help="latest | a year like 2025 | all")
    p.add_argument("--role")
    p.set_defaults(func=cmd_search)
    p = sub.add_parser("serve", help="start the web API")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--host", default="127.0.0.1")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:  # a settings problem: say so plainly, no Python traceback
        print(f"Settings problem: {exc}\nFix it in the .env file in the project folder (SETUP.md, Step 4).",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
