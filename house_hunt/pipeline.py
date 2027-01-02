"""Scrape Rightmove into the database, then score and rank everything."""
from __future__ import annotations

import csv
import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from statistics import median

from . import db, market, schools, scoring, sold, surroundings
from .rightmove import Client, Gone, ParseError, fetch_detail, fetch_keywords, fetch_search, parse_listing

CHANNELS = ("buy", "rent")
EXCLUDED_TYPES = {"house share", "flat share", "retirement property", "park home", "mobile home",
                  "plot", "land", "farm land"}
SURROUNDINGS_RULES = {  # column: the setting for the worst level to accept, the levels from best to worst, why it was dropped
    "noise": ("max_noise", surroundings.NOISE_LEVELS, db.TOO_NOISY),
    "flood": ("max_flood_risk", surroundings.BANDS, db.FLOOD_RISK),
}
COMPARE_WINDOW_DAYS = 180  # how far back removed listings still count as comparables


def today_uk() -> date:
    return datetime.now(ZoneInfo("Europe/London")).date()


def load_notes(path: Path) -> dict[int, dict]:
    """Your own verdicts: id, status (shortlist | viewed | rejected), note."""
    if not path.exists():
        return {}
    with path.open(newline="") as fh:
        return {int(r["id"]): r for r in csv.DictReader(fh) if (r.get("id") or "").strip().isdigit()}


def keep(item: dict, cfg: dict) -> bool:
    if item["price"] is None or item["students"]:
        return False
    if (item["property_type"] or "").lower() in EXCLUDED_TYPES:
        return False
    if item["auction"] and cfg.get("exclude_auctions"):
        return False
    return item["price"] <= cfg["max_price"]


def land_config(cfg: dict) -> dict:
    """The land search: the buying rules (budget, no auctions, freehold), wherever the land settings do not differ."""
    return {**cfg["buy"], "must_have": [], **cfg["land"]}


def search(conn: sqlite3.Connection, client: Client, channel: str, cfg: dict) -> tuple[list[dict], int]:
    """(raw listings, how many there should be) for one channel."""
    if channel != "land":
        return fetch_search(client, channel, cfg["location"], cfg[channel])
    location = {**cfg["location"], "radius_miles": cfg["land"]["radius_miles"]}
    raws = fetch_keywords(client, location, land_config(cfg))
    # Houses the main search already tracks stay there; they join the land list on their own merits.
    tracked = {r["id"] for r in conn.execute("SELECT id FROM listings WHERE channel = 'buy' AND status = 'active'")}
    # No matches at all means the keyword search broke, not that every farm was sold.
    found = [r for r in raws if int(r["id"]) not in tracked and r.get("bedrooms")]
    return found, len(found) or 1


def exclusion(detail: dict, channel: str) -> str | None:
    if detail["shared_ownership"]:
        return "shared ownership"
    if detail["retirement"]:
        return "retirement"
    if channel == "rent" and (detail.get("let_type") or "").lower().startswith("short"):
        return "short let"
    return None


def apply_tenure_rule(conn: sqlite3.Connection, cfg: dict) -> None:
    """Freehold only: drop anything known to be something else. Tenure not stated stays in, flagged."""
    conn.execute("UPDATE listings SET excluded = NULL WHERE excluded = 'not freehold'")
    if cfg["buy"].get("freehold_only"):
        conn.execute("UPDATE listings SET excluded = 'not freehold' WHERE channel IN ('buy', 'land') "
                     "AND excluded IS NULL AND tenure IS NOT NULL AND UPPER(tenure) <> 'FREEHOLD'")


def apply_tenanted_rule(conn: sqlite3.Connection, cfg: dict) -> None:
    """Drop houses sold with tenants in them, or split into flats: they are for landlords, and priced for them."""
    conn.execute("UPDATE listings SET excluded = NULL WHERE excluded = ?", (db.TENANTED,))
    if cfg["buy"].get("exclude_tenanted"):
        for r in conn.execute(f"SELECT * FROM listings WHERE channel IN ('buy', 'land') AND {db.IN_MARKET}").fetchall():
            if scoring.sold_with_tenants(dict(r)):
                conn.execute("UPDATE listings SET excluded = ? WHERE id = ?", (db.TENANTED, r["id"]))


def apply_walk_rule(conn: sqlite3.Connection, cfg: dict) -> None:
    """Drop houses to buy that are too long a walk from a place. Farms are meant to be further out, so they stay,
    and so does a house whose walk has not been looked up yet."""
    conn.execute("UPDATE listings SET excluded = NULL WHERE excluded = ?", (db.TOO_FAR,))
    limit = cfg["buy"].get("max_walk")
    if not limit:
        return
    for r in conn.execute("SELECT id, travel FROM listings WHERE channel = 'buy' AND excluded IS NULL AND travel IS NOT NULL").fetchall():
        times = json.loads(r["travel"]).get(limit["to"])
        if times and (times["walk"] is None or times["walk"] > limit["minutes"]):  # None: miles away
            conn.execute("UPDATE listings SET excluded = ? WHERE id = ?", (db.TOO_FAR, r["id"]))


def apply_surroundings_rules(conn: sqlite3.Connection, cfg: dict) -> None:
    """Drop houses for sale with more noise or flood risk than we will put up with. One with no reading stays."""
    for column, (setting, levels, reason) in SURROUNDINGS_RULES.items():
        conn.execute("UPDATE listings SET excluded = NULL WHERE excluded = ?", (reason,))
        limit = cfg["buy"].get(setting)
        for level in levels[levels.index(limit) + 1:] if limit else []:
            conn.execute(f"UPDATE listings SET excluded = ? WHERE channel IN ('buy', 'land') AND excluded IS NULL AND {column} = ?",
                         (reason, level))


def scrape(conn: sqlite3.Connection, cfg: dict, today: date, max_details: int | None = None,
           data_dir: Path | None = None) -> dict:
    client = Client()
    day = today.isoformat()
    summary = {}
    for channel in (*CHANNELS, "land") if cfg.get("land") else CHANNELS:
        try:
            raws, result_count = search(conn, client, channel, cfg)
        except (ParseError, RuntimeError, OSError) as exc:
            if channel != "land":
                raise
            print(f"[land] skipped: {exc}")  # an extra: never let it fail the scrape
            continue
        rules = land_config(cfg) if channel == "land" else cfg[channel]
        items = [i for i in (parse_listing(r, channel) for r in raws) if keep(i, rules)]
        events = Counter(db.upsert_from_search(conn, item, day) for item in items)

        # Only trust "it has gone" when the search came back whole.
        removed: list[int] = []
        if len(raws) >= 0.8 * result_count:
            removed = db.mark_removed(conn, channel, {i["id"] for i in items}, day)
        else:
            print(f"[{channel}] got {len(raws)} of {result_count} results: not marking anything removed")

        apply_tenure_rule(conn, cfg)
        todo = [r["id"] for r in conn.execute(
            "SELECT id FROM listings WHERE channel = ? AND status = 'active' AND detail_fetched_at IS NULL "
            "AND excluded IS NULL "
            "ORDER BY first_seen DESC, id DESC", (channel,))]
        failed = 0
        for listing_id in todo[:max_details]:
            try:
                detail = fetch_detail(client, listing_id)
            except (Gone, ParseError, RuntimeError, OSError) as exc:
                failed += 1
                print(f"[{channel}] {listing_id}: no detail ({exc})")
                continue
            db.apply_detail(conn, listing_id, detail, day)
            conn.execute("UPDATE listings SET excluded = ? WHERE id = ?", (exclusion(detail, channel), listing_id))
        conn.commit()

        for listing_id in removed:
            conn.execute("UPDATE listings SET removed_reason = ? WHERE id = ?",
                         (removal_reason(client, listing_id), listing_id))

        conn.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                     (datetime.now(ZoneInfo("Europe/London")).isoformat(timespec="seconds"), channel,
                      len(items), events["new"], events["price_change"], len(removed)))
        conn.commit()
        summary[channel] = {"fetched": f"{len(raws)} of {result_count}", "found": len(items), "new": events["new"], "price_changes": events["price_change"],
                            "relisted": events["relisted"], "removed": len(removed),
                            "details_fetched": len(todo[:max_details]) - failed,
                            "details_left": max(0, len(todo) - len(todo[:max_details])) + failed}
        print(f"[{channel}] {summary[channel]}")

    try:  # sold prices are a nice-to-have: never let Land Registry being down fail the scrape
        loaded = sold.refresh(conn, cfg, today)
        if loaded is not None:
            print(f"[sold] loaded {loaded} Land Registry sales")
        matched = sold.match_sales(conn, today)
        if matched:
            print(f"[sold] found the sale price for {matched} tracked houses")
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        print(f"[sold] skipped: {exc}")
    try:
        loaded = market.refresh(conn, cfg, today)
        if loaded is not None:
            print(f"[market] loaded {loaded} rate and price-index points")
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        print(f"[market] skipped: {exc}")
    try:
        loaded = schools.refresh(conn, cfg, data_dir, today) if data_dir else None
        if loaded is not None:
            print(f"[schools] loaded {loaded} schools")
    except (OSError, RuntimeError, LookupError, ValueError, StopIteration) as exc:
        print(f"[schools] skipped: {exc!r}")
    try:
        looked_up = surroundings.refresh(conn, cfg)
        if any(looked_up.values()):
            print(f"[surroundings] flood risk and noise for {looked_up['around']} houses, travel times for {looked_up['travel']}")
    except (OSError, RuntimeError, LookupError, ValueError, AttributeError) as exc:
        print(f"[surroundings] skipped: {exc!r}")
    return summary


def removal_reason(client: Client, listing_id: int) -> str:
    try:
        detail = fetch_detail(client, listing_id)
    except Gone:
        return "withdrawn"
    except (ParseError, RuntimeError, OSError):
        return "unknown"
    if detail["sold_stc"]:
        return "sold_stc"
    if detail["let_agreed"]:
        return "let_agreed"
    return "withdrawn" if not detail["published"] else "unknown"


MIN_SALES_TO_CALIBRATE = 10


def buy_config(conn: sqlite3.Connection, cfg: dict) -> dict:
    """The buy settings, with the typical discount taken from our own sold houses once there are enough."""
    gaps = [r[0] for r in conn.execute(
        "SELECT sold_price * 1.0 / price - 1 FROM listings WHERE sold_price IS NOT NULL AND price > 0")]
    if len(gaps) < MIN_SALES_TO_CALIBRATE:
        return cfg["buy"]
    typical = min(0.10, max(0.0, -median(gaps)))
    return {**cfg["buy"], "typical_discount": typical,
            "typical_source": f"the {len(gaps)} tracked houses that sold went {typical:.1%} under asking"}


def place_schools(conn: sqlite3.Connection, data_dir: Path) -> None:
    """Work out the catchments for every house for sale. How good they are is a part of the score."""
    loaded = schools.load(data_dir)
    if loaded is None:
        return
    for r in conn.execute("SELECT id, lat, lon FROM listings WHERE channel IN ('buy', 'land')").fetchall():
        db.save_schools(conn, r["id"], schools.for_house(r["lat"], r["lon"], *loaded))
    conn.commit()


def rescore(conn: sqlite3.Connection, cfg: dict, today: date, notes: dict[int, dict]) -> None:
    """Re-rate every active listing against the current pool and re-rank."""
    day = today.isoformat()
    cutoff = (today - timedelta(days=COMPARE_WINDOW_DAYS)).isoformat()
    history = db.price_changes(conn)
    apply_tenure_rule(conn, cfg)
    apply_tenanted_rule(conn, cfg)
    apply_walk_rule(conn, cfg)
    apply_surroundings_rules(conn, cfg)
    conn.execute("UPDATE listings SET rank = NULL WHERE excluded IS NOT NULL")
    comps = sold.build_comparables(sold.load_sales(conn, cfg), bool(cfg["buy"].get("freehold_only")))
    buy_cfg = {**buy_config(conn, cfg), "condition": cfg.get("condition")}
    for channel in CHANNELS:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM listings WHERE channel = ? AND {db.IN_MARKET} AND price IS NOT NULL", (channel,))]
        for row in rows:
            row["area"], row["area_rating"] = scoring.assign_area(
                row["address"], row["lat"], row["lon"], cfg["areas"])
        pool = [r for r in rows if r["last_seen"] >= cutoff]
        if channel == "buy":
            sizes = scoring.typical_sizes(pool)
            for row in rows:
                row["repair_cost"] = scoring.repair_cost(row, sizes, cfg.get("condition") or {})
        bench = scoring.build_benchmarks(pool, channel)
        if channel == "buy":
            bench["sizes"] = sizes
            bench["expected"] = scoring.expected_prices(pool, rows)
        active = [r for r in rows if r["status"] == "active"]
        for row in active:
            past = history.get(row["id"], [])
            if channel == "buy":
                row["scores"] = scoring.score_buy(row, bench, buy_cfg, today, past, sold.sold_context(row, comps))
            else:
                row["scores"] = scoring.score_rent(row, bench, cfg["rent"], today, past)
        ranked = sorted(
            (r for r in active if not r["excluded"] and (notes.get(r["id"], {}).get("status") or "").lower() != "rejected"),
            key=lambda r: -r["scores"]["score"])
        for position, row in enumerate(ranked, start=1):
            row["scores"]["rank"] = position
        for row in active:
            db.save_scores(conn, row["id"], row["scores"])
            last = conn.execute(
                "SELECT price, score FROM score_history WHERE listing_id = ? ORDER BY run_date DESC LIMIT 1",
                (row["id"],)).fetchone()
            if last is None or last["price"] != row["price"] or round(last["score"]) != round(row["scores"]["score"]):
                conn.execute("INSERT OR REPLACE INTO score_history VALUES (?, ?, ?, ?, ?)",
                             (row["id"], day, row["price"], row["scores"]["score"], row["scores"].get("rank")))
        # Removed listings keep their last score but still need an area for the comparison tables.
        conn.executemany("UPDATE listings SET area = ?, rank = NULL WHERE id = ?",
                         [(r["area"], r["id"]) for r in rows if r["status"] != "active"])
    if cfg.get("land"):
        rescore_land(conn, cfg, buy_cfg, today, notes, history)
    conn.commit()
    market.snapshot(conn, today)


def rescore_land(conn: sqlite3.Connection, cfg: dict, buy_cfg: dict, today: date, notes: dict[int, dict],
                 history: dict[int, list[tuple[str, int]]]) -> None:
    """Rank every house for sale with room to grow food, from either search. Only rated houses can be on the list."""
    conn.execute("UPDATE listings SET land_rank = NULL")
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM listings WHERE channel IN ('buy', 'land') AND status = 'active' AND excluded IS NULL "
        "AND price IS NOT NULL")]
    sizes = scoring.typical_sizes(rows)
    listed = []
    for row in rows:
        if row["land"] is None or row["land"] < cfg["land"].get("min_score", 6):
            continue
        if row["channel"] == "land":
            row["area"], _ = scoring.assign_area(row["address"], row["lat"], row["lon"], cfg["areas"])
            row["repair_cost"] = scoring.repair_cost(row, sizes, cfg.get("condition") or {})
        row["scores"] = scoring.score_land(row, cfg["land"], buy_cfg, today, history.get(row["id"], []))
        listed.append(row)
    listed.sort(key=lambda r: -r["scores"]["land_score"])
    position = 0
    for row in listed:
        if (notes.get(row["id"], {}).get("status") or "").lower() != "rejected":
            position += 1
            row["scores"]["land_rank"] = position
        if row["channel"] == "land":
            db.save_scores(conn, row["id"], row["scores"])
        else:  # a house from the main search has an offer already, which also weighs its price against others
            _, *facts = json.loads(row["scores"]["land_signals"])
            row["scores"]["land_signals"] = json.dumps([row["offer_why"], *facts])
        db.save_land(conn, row["id"], row["scores"])
