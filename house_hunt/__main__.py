"""python -m house_hunt scrape | condition | rescore | schools | surroundings | email | dashboard"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import condition, dashboard, db, floorplans, market, pipeline, report, schools, settings, sold, surroundings

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(prog="house_hunt", description="Track and rate Chester houses on Rightmove.")
    parser.add_argument("--config", default=ROOT / "config.yaml", type=Path)
    parser.add_argument("--env", default=ROOT / ".env", type=Path)
    parser.add_argument("--db", default=ROOT / "data" / "properties.db", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    p_scrape = sub.add_parser("scrape", help="fetch listings, then score, rank and export them")
    p_scrape.add_argument("--max-details", type=int, default=None,
                          help="cap on property pages fetched per channel (the rest wait for the next run)")
    sub.add_parser("rescore", help="re-score and re-export without fetching (after editing .env, config.yaml or notes.csv)")
    p_condition = sub.add_parser("condition", help="rate the condition and land of houses for sale from their photos, and read missing floor areas off their plans, with Claude, then re-score")
    p_condition.add_argument("--limit", type=int, default=None, help="rate at most this many, best ranked first")
    p_condition.add_argument("--only", choices=("buy", "land"), help="just one of the two searches")
    p_condition.add_argument("--dry-run", action="store_true", help="say what would be rated, without calling Claude")
    p_condition.add_argument("--check", action="store_true", help="only test that Claude can be reached and is logged in")
    p_condition.add_argument("--redo", action="store_true", help="rate again even if the photos have not changed")
    sub.add_parser("sold", help="refresh Land Registry sold prices now, then re-score")
    sub.add_parser("market", help="refresh mortgage rates and the house price index now, then re-score")
    sub.add_parser("schools", help="refresh school catchments, results and Ofsted now, then re-export")
    sub.add_parser("surroundings", help="look up flood risk, noise and travel times for houses without them, then re-export")
    sub.add_parser("dashboard", help="build reports/dashboard.html, a self-contained page of the latest data")
    p_email = sub.add_parser("email", help="build the weekly digest and send it")
    p_email.add_argument("--dry-run", action="store_true", help="write the HTML to reports/ but do not send")
    args = parser.parse_args()

    try:
        cfg = settings.load(args.config, args.env)
    except settings.SettingsError as error:
        raise SystemExit(str(error)) from None
    for channel in (*pipeline.CHANNELS, "land"):
        total = sum(cfg[channel]["weights"].values())
        if abs(total - 1) > 0.001:
            parser.error(f"{channel} weights add up to {total:g}, not 1")
    limit = cfg["buy"].get("max_walk")
    if limit and limit["to"] not in [p["name"] for p in cfg["travel"]["places"]]:
        parser.error(f"buy: max_walk is to {limit['to']!r}, which is not a place under travel")
    for setting, levels, _ in pipeline.SURROUNDINGS_RULES.values():
        if cfg["buy"].get(setting) not in (None, *levels):
            parser.error(f"buy: {setting} must be one of {', '.join(levels)}")
    notes = pipeline.load_notes(ROOT / "notes.csv")
    today = pipeline.today_uk()
    if args.command == "dashboard":
        print(f"Built {dashboard.build(args.db.parent, ROOT / 'reports' / 'dashboard.html', today)}")
        return
    if args.command == "condition" and args.check:
        try:
            condition.check_login(cfg["condition"].get("model", condition.DEFAULT_MODEL))
        except (condition.StopRating, condition.RatingError) as error:
            raise SystemExit(f"Claude could not be reached, so no house can be rated: {error}") from None
        print("Claude login works")
        return
    conn = db.connect(args.db)
    stopped = None

    if args.command == "condition" and args.dry_run:
        todo = condition.to_rate(conn, args.redo, args.only)
        print(f"{len(todo)} houses to rate; this run would do {len(todo[:args.limit])}, one Claude call each")
        print(f"{len(floorplans.to_read(conn))} floor plans to read, one short Claude call each")
        return

    if args.command in ("scrape", "condition", "rescore", "sold", "market", "schools", "surroundings"):
        if args.command == "scrape":
            pipeline.scrape(conn, cfg, today, args.max_details, args.db.parent)
        elif args.command == "condition":
            summary = condition.rate(conn, cfg, today.isoformat(), args.limit, args.redo, args.only)
            stopped = summary.get("stopped")
            print(f"[condition] {summary}")
            if not stopped:
                summary = floorplans.read(conn, cfg, args.limit)
                stopped = summary.get("stopped")
                print(f"[floorplans] {summary}")
        elif args.command == "sold":
            print(f"Loaded {sold.refresh(conn, cfg, today, force=True)} Land Registry sales")
            print(f"Matched {sold.match_sales(conn, today)} tracked houses to their sale")
        elif args.command == "market":
            print(f"Loaded {market.refresh(conn, cfg, today, force=True)} rate and price-index points")
        elif args.command == "schools":
            print(f"Loaded {schools.refresh(conn, cfg, args.db.parent, today, force=True)} schools")
        elif args.command == "surroundings":
            print(f"Looked up {surroundings.refresh(conn, cfg)}")
        pipeline.place_schools(conn, args.db.parent)
        pipeline.rescore(conn, cfg, today, notes)
        report.export_csv(conn, notes, args.db.parent)
        report.export_land_csv(conn, notes, cfg["land"]["min_score"], args.db.parent)
        report.export_sold_csv(conn, sold.load_sales(conn, cfg), args.db.parent)
        report.export_map_csv(args.db.parent, ROOT / "dashboard" / "basemap.csv")
        assessment = market.assess(conn, cfg, today)
        report.export_market_csv(conn, assessment, args.db.parent)
        print(f"Wrote buy.csv, rent.csv, land.csv, sold.csv, map.csv, market.csv and market_series.csv to {args.db.parent}")
        print(f"Market: {assessment['verdict']} ({assessment['for_buyers']} good for buyers, "
              f"{assessment['for_sellers']} bad, {assessment['neutral']} neutral)")
        if stopped:  # after the export, so what was rated is kept
            raise SystemExit(f"Rating stopped early: {stopped}")
    else:
        subject, html = report.render(report.build_digest(conn, cfg, notes, today, market.assess(conn, cfg, today)))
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
