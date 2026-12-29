"""python -m house_hunt scrape | email | rescore"""
from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from . import db, pipeline, report

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(prog="house_hunt", description="Track and rate Chester houses on Rightmove.")
    parser.add_argument("--config", default=ROOT / "config.yaml", type=Path)
    parser.add_argument("--db", default=ROOT / "data" / "properties.db", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    p_scrape = sub.add_parser("scrape", help="fetch listings, then score, rank and export them")
    p_scrape.add_argument("--max-details", type=int, default=None,
                          help="cap on property pages fetched per channel (the rest wait for the next run)")
    sub.add_parser("rescore", help="re-score and re-export without fetching (after editing config.yaml)")
    p_email = sub.add_parser("email", help="build the weekly digest and send it")
    p_email.add_argument("--dry-run", action="store_true", help="write the HTML to reports/ but do not send")
    args = parser.parse_args()

    cfg = yaml.safe_load(args.config.read_text())
    for channel in pipeline.CHANNELS:
        total = sum(cfg[channel]["weights"].values())
        if abs(total - 1) > 0.001:
            parser.error(f"{channel} weights add up to {total:g}, not 1")
    notes = pipeline.load_notes(ROOT / "notes.csv")
    today = pipeline.today_uk()
    conn = db.connect(args.db)

    if args.command in ("scrape", "rescore"):
        if args.command == "scrape":
            pipeline.scrape(conn, cfg, today, args.max_details)
        pipeline.rescore(conn, cfg, today, notes)
        report.export_csv(conn, notes, args.db.parent)
        print(f"Wrote {args.db.parent / 'buy.csv'} and rent.csv")
    else:
        subject, html = report.render(report.build_digest(conn, cfg, notes, today))
        out = ROOT / "reports" / f"{today.isoformat()}.html"
        out.parent.mkdir(exist_ok=True)
        out.write_text(html)
        print(f"{subject}\nSaved {out}")
        if args.dry_run:
            print("Dry run: not sent")
        elif report.send(subject, html):
            print("Sent")
        else:
            raise SystemExit("Not sent: set SMTP_USER, SMTP_PASSWORD and EMAIL_TO")


if __name__ == "__main__":
    main()
