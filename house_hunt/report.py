"""The CSV comparison tables and the weekly email."""
from __future__ import annotations

import csv
import json
import os
import smtplib
import sqlite3
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import db, schools, surroundings

AROUND_COLUMNS = ["flood", "flood_rivers", "flood_surface", "noise", "noise_road", "noise_rail", "around"]

CSV_COLUMNS = [
    "id", "rank", "score", "status", "my_status", "address", "area", "postcode", "lat", "lon", "price", "price_qualifier",
    "bedrooms", "bathrooms", "property_type", "size_sqm", "size_from", "price_per_sqm", "value_vs_benchmark",
    "offer_price", "offer_vs_asking", "offer_why", "lisa_gap", "score_area", "score_value", "score_negotiability",
    "score_lisa", "score_preference", "score_condition", "score_space", "score_schools", "condition", "condition_why", "repair_cost", "epc_rating",
    "primary_school", "secondary_school", "primary_results",
    "secondary_results", "schools", "school_notes",
    *AROUND_COLUMNS,
    "score_extras", "tenure", "council_tax_band", "listed_on", "first_seen", "last_seen",
    "removed_on", "removed_reason", "first_price", "street_sales", "street_median", "area_sold_median",
    "sold_price", "sold_on", "sold_match", "signals", "my_note", "agent", "url",
]
RENT_SKIP = {"offer_price", "offer_vs_asking", "offer_why", "lisa_gap", "score_negotiability", "score_lisa", "score_preference",
             "score_condition", "score_space", "score_schools", "condition", "condition_why", "repair_cost", "epc_rating", "tenure",
             "street_sales", "street_median", "area_sold_median", "sold_price", "sold_on", "sold_match",
             "size_from", *db.SCHOOL_FIELDS, *AROUND_COLUMNS}
BUY_SKIP = {"score_extras"}


LAND_COLUMNS = [
    "id", "rank", "score", "status", "my_status", "address", "area", "miles", "postcode", "lat", "lon", "price", "price_qualifier",
    "bedrooms", "bathrooms", "property_type", "size_sqm", "size_from", "land", "land_acres", "land_why", "condition",
    "condition_why", "repair_cost", "epc_rating",
    "primary_school", "secondary_school", "primary_results",
    "secondary_results", "schools", "school_notes",
    *AROUND_COLUMNS,
    "offer_price", "offer_vs_asking", "offer_why", "lisa_gap",
    "score_preference", "tenure", "listed_on", "first_seen", "last_seen", "removed_on", "removed_reason",
    "first_price", "signals", "my_note", "agent", "url",
]


def _first_prices(conn: sqlite3.Connection) -> dict[int, int]:
    return {r["listing_id"]: r["price"] for r in conn.execute(
        "SELECT listing_id, price FROM price_history p WHERE seen_on = "
        "(SELECT MIN(seen_on) FROM price_history WHERE listing_id = p.listing_id)")}


def load(conn: sqlite3.Connection, channel: str, notes: dict[int, dict]) -> list[dict]:
    """Every tracked listing for a channel: active ones by rank, then the ones that have gone."""
    return _with_notes(conn, notes, conn.execute(
        "SELECT * FROM listings WHERE channel = ? AND excluded IS NULL "
        "ORDER BY status, rank IS NULL, rank, score DESC", (channel,)))


def load_land(conn: sqlite3.Connection, notes: dict[int, dict], min_score: float) -> list[dict]:
    """The farms and land list, from either search, with its own score, rank and reasons."""
    rows = [{**dict(r), "score": r["land_score"], "rank": r["land_rank"], "signals": r["land_signals"]}
            for r in conn.execute("SELECT * FROM listings WHERE land >= ? AND land_score IS NOT NULL AND excluded IS NULL "
                                  "ORDER BY status, land_rank IS NULL, land_rank, land_score DESC", (min_score,))]
    return _with_notes(conn, notes, rows)


def _with_notes(conn: sqlite3.Connection, notes: dict[int, dict], found) -> list[dict]:
    first = _first_prices(conn)
    rows = []
    for r in found:
        row = dict(r)
        note = notes.get(row["id"], {})
        row["my_status"] = (note.get("status") or "").strip().lower()
        row["my_note"] = (note.get("note") or "").strip()
        row["first_price"] = first.get(row["id"])
        row["signal_list"] = json.loads(row["signals"] or "[]")
        rows.append(row)
    return rows


def _flat(row: dict) -> dict:
    """The JSON lists as plain text."""
    return {**row, "signals": "; ".join(row["signal_list"]), "school_notes": " | ".join(json.loads(row["school_notes"] or "[]")),
            "around": " | ".join(surroundings.describe(row))}


def export_csv(conn: sqlite3.Connection, notes: dict[int, dict], out_dir: Path) -> None:
    for channel, skip in (("buy", BUY_SKIP), ("rent", RENT_SKIP)):
        columns = [c for c in CSV_COLUMNS if c not in skip]
        with (out_dir / f"{channel}.csv").open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for row in load(conn, channel, notes):
                writer.writerow(_flat(row))


def export_land_csv(conn: sqlite3.Connection, notes: dict[int, dict], min_score: float, out_dir: Path) -> None:
    with (out_dir / "land.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=LAND_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in load_land(conn, notes, min_score):
            writer.writerow(_flat(row))


def export_sold_csv(conn: sqlite3.Connection, sales: list[dict], out_dir: Path) -> None:
    """Land Registry sales, newest first."""
    columns = ["sold_on", "price", "property_type", "tenure", "new_build", "paon", "saon", "street", "locality",
               "postcode", "area"]
    with (out_dir / "sold.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(sales, key=lambda s: s["sold_on"], reverse=True))


def export_map_csv(out_dir: Path, basemap: Path) -> None:
    """What the dashboard's map draws behind the houses: the background, walking times from the station,
    then the school catchments and the schools."""
    rows = []
    for source in (basemap, basemap.with_name("walks.csv")):
        if source.exists():
            with source.open(newline="") as fh:
                rows += csv.DictReader(fh)
    catchments, table = schools.load(out_dir) or ({}, {})
    for phase, shapes in catchments.items():
        for c in shapes:
            found = [table[phase, n] for n in schools.split(c["name"]) if (phase, n) in table]
            if found:
                rows.append({"kind": f"catchment_{phase}", "name": " or ".join(s["school"] for s in found),
                             "results": schools.best(found), "shape": ";".join(
                                 ",".join(f"{lon} {lat}" for lon, lat in schools.thin(ring)) for p in c["polygons"] for ring in p)})
    rows += schools.on_map(out_dir)
    with (out_dir / "map.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["kind", "name", "results", "shape", "note", "url"])
        writer.writeheader()
        writer.writerows(rows)


def export_market_csv(conn: sqlite3.Connection, assessment: dict, out_dir: Path) -> None:
    """market.csv: today's indicators. market_series.csv: the rates and price index behind the charts."""
    with (out_dir / "market.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["key", "label", "value", "reading_text", "note"], extrasaction="ignore")
        writer.writeheader()
        writer.writerow({"key": "verdict", "label": "Overall", "value": assessment["verdict"],
                         "reading_text": f"{assessment['for_buyers']} good for buyers, {assessment['for_sellers']} bad, "
                                         f"{assessment['neutral']} neutral", "note": ""})
        writer.writerows(assessment["indicators"])
    with (out_dir / "market_series.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["series", "period", "value"])
        writer.writerows(conn.execute("SELECT series, period, value FROM market_series ORDER BY series, period"))
        for r in conn.execute("SELECT * FROM market_snapshots WHERE channel = 'buy' ORDER BY run_date"):
            for name in ("on_market", "reduced_share", "median_days", "median_price", "median_per_sqm"):
                if r[name] is not None:
                    writer.writerow([f"tracked_{name}", r["run_date"], r[name]])


def build_digest(conn: sqlite3.Connection, cfg: dict, notes: dict[int, dict], today: date,
                 assessment: dict | None = None) -> dict:
    email_cfg = cfg.get("email", {})
    since = (today - timedelta(days=email_cfg.get("new_within_days", 7))).isoformat()
    sections = {}
    for channel in ("buy", "land", "rent"):
        if channel == "land":  # the top of a longer list, much of it also under "To buy"
            limit = email_cfg.get("max_land", 5)
            rows = load_land(conn, notes, cfg["land"]["min_score"]) if cfg.get("land") else []
        else:
            limit = email_cfg.get("max_per_section", 15)
            rows = load(conn, channel, notes)
        active = [r for r in rows if r["status"] == "active" and r["my_status"] != "rejected"]
        new = [r for r in active if r["first_seen"] > since]
        new_ids = {r["id"] for r in new}

        drops = []
        for r in active:
            prices = conn.execute(
                "SELECT seen_on, price FROM price_history WHERE listing_id = ? ORDER BY seen_on", (r["id"],)
            ).fetchall()
            if len(prices) >= 2 and prices[-1]["seen_on"] > since and prices[-1]["price"] < prices[-2]["price"]:
                drops.append({**r, "old_price": prices[-2]["price"]})

        shown = new_ids | {r["id"] for r in drops}
        gone = [r for r in rows if r["status"] == "removed" and (r["removed_on"] or "") > since]
        sold = [r for r in rows if r["sold_price"] and channel != "land"]
        sections[channel] = {
            "active_count": len(active),
            "new": new[:limit],
            "new_more": max(0, len(new) - limit),
            "new_count": len(new),
            "drops": drops[:limit],
            "top": [r for r in active if r["id"] not in shown][: email_cfg.get("top_still_available", 5)],
            "gone_count": len(gone),
            "gone_starred": [r for r in gone if r["my_status"] in ("shortlist", "viewed")],
            # Tracked houses whose Land Registry sale price turned up this week.
            "sold": [r for r in sold if (r["sold_matched_on"] or "") > since],
            "sold_count": len(sold),
            "sold_avg_vs_asking": sum(r["sold_price"] / r["price"] - 1 for r in sold) / len(sold) if sold else None,
        }
    return {"today": today, "since": date.fromisoformat(since), "buy": sections["buy"], "land": sections["land"],
            "rent": sections["rent"],
            "market": assessment,
            "lisa_cap": cfg["buy"].get("lisa_price_cap", 450000), "weights": {c: cfg[c]["weights"] for c in ("buy", "rent")}}


def render(digest: dict) -> tuple[str, str]:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                      autoescape=select_autoescape(["html"]))
    env.filters["money"] = lambda v: f"£{v:,.0f}" if v is not None else "?"
    env.filters["pct"] = lambda v: f"{v:+.0%}" if v is not None else ""
    buy, rent = digest["buy"], digest["rent"]
    subject = (f"Chester house hunt: {buy['new_count']} new to buy, {rent['new_count']} new to rent "
               f"({digest['today']:%d %b})")
    return subject, env.get_template("email.html").render(**digest, subject=subject)


def send(subject: str, html: str) -> bool:
    """Send through SMTP. Returns False, without sending, when no login is set."""
    user, password, to = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD"), os.environ.get("EMAIL_TO")
    if not (user and password and to):
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("EMAIL_FROM") or user
    msg["To"] = to
    msg.set_content("This email needs an HTML-capable mail app.")
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "587"))) as smtp:
        smtp.starttls()
        smtp.login(user, password)
        smtp.send_message(msg)
    return True
