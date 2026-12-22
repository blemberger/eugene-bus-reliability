"""Command line: python -m eugene_bus_reliability <command>."""

from __future__ import annotations

import argparse
import logging
import sys

from eugene_bus_reliability.config import Settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m eugene_bus_reliability")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("load-static", help="download the static GTFS zip and load it if new")
    p.add_argument("--url", help="override GTFS_STATIC_URL")
    p.add_argument("--file", help="load a local zip instead of downloading")

    p = sub.add_parser("poll", help="poll the realtime feeds continuously")
    p.add_argument("--cycles", type=int, help="stop after N cycles (default: run forever)")

    sub.add_parser("report", help="print what has been collected so far")
    p = sub.add_parser(
        "visitors",
        help="the visitor report, laid out like WordPress stats (with the web server's access "
        "log on stdin when --log is given)",
    )
    p.add_argument("--html", help="also write the page with the charts to this file")
    p.add_argument("--log", action="store_true", help="read the access log on stdin")

    p = sub.add_parser(
        "loads",
        help="how long visits took to load, step by step (the web server's access log on stdin)",
    )
    p.add_argument("--bots", action="store_true", help="include bots and test browsers")

    p = sub.add_parser(
        "dump", help="diagnostic snapshot: collection health, feed shape, analysis layer"
    )
    p.add_argument("--raw", action="store_true", help="also print the newest raw feed messages")
    p.add_argument(
        "--deep",
        action="store_true",
        help="also check the data and the methods: about ten minutes of heavy reading, during "
        "which the site is slow",
    )

    p = sub.add_parser("replay", help="store any archived feed messages missing from the database")
    p.add_argument(
        "--since",
        help="only messages at/after this time, e.g. 2026-09-19T21:00:00 (UTC unless an offset is given)",
    )
    p.add_argument(
        "--rebuild", action="store_true", help="EMPTY all rt.* tables first, then replay everything"
    )

    p = sub.add_parser(
        "schedule", help="run the dbt build (every 15 min) and daily maintenance loop forever"
    )
    p.add_argument("--once", action="store_true", help="run dbt build once and exit (for testing)")

    p = sub.add_parser(
        "static-site", help="write the plain report pages, sitemap and robots.txt (STATIC_SITE_DIR)"
    )
    p.add_argument("--out", help="write here instead of STATIC_SITE_DIR (default /site)")

    p = sub.add_parser(
        "wait-ready",
        help="watch the first update since the scheduler (re)started; ends with READY or what happened instead",
    )
    p.add_argument("--timeout", type=int, default=45, help="stop watching after this many minutes")

    sub.add_parser(
        "status",
        help="where things stand: the last update, what is running now, anything stuck, update times",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    settings = Settings.from_env()

    if args.cmd == "load-static":
        import psycopg

        from eugene_bus_reliability import gtfs_static

        with psycopg.connect(settings.database_url) as conn:
            if args.file:
                with open(args.file, "rb") as f:
                    gtfs_static.load_zip(conn, f.read(), f"file://{args.file}")
            else:
                gtfs_static.load_from_url(conn, args.url or settings.gtfs_static_url)

    elif args.cmd == "poll":
        from eugene_bus_reliability.poller import Poller

        Poller(settings).run(max_cycles=args.cycles)

    elif args.cmd == "visitors":
        from eugene_bus_reliability import visitors

        visitors.main(settings.database_url, args.html, args.log)

    elif args.cmd == "loads":
        from eugene_bus_reliability import loads

        loads.main(settings.database_url, sys.stdin, args.bots)

    elif args.cmd == "report":
        from eugene_bus_reliability import report

        report.run(settings.database_url)

    elif args.cmd == "dump":
        from eugene_bus_reliability import dump

        dump.main(settings, raw=args.raw, deep=args.deep)

    elif args.cmd == "replay":
        from datetime import UTC, datetime

        from eugene_bus_reliability import replay

        since = None
        if args.since:
            since = datetime.fromisoformat(args.since)
            # a bare time means UTC; a time with an offset is converted, not overwritten
            since = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
        replay.main(settings, since=since, rebuild=args.rebuild)

    elif args.cmd == "schedule":
        from eugene_bus_reliability import scheduler

        if args.once:
            scheduler.run_dbt_build(settings)
        else:
            scheduler.main(settings)
    elif args.cmd == "static-site":
        from pathlib import Path

        from eugene_bus_reliability import static_site

        static_site.build(settings.database_url, Path(args.out) if args.out else None)
    elif args.cmd == "wait-ready":
        from eugene_bus_reliability import scheduler

        sys.exit(scheduler.wait_ready(settings, timeout_minutes=args.timeout))
    elif args.cmd == "status":
        from eugene_bus_reliability import status

        print(status.report(settings))
