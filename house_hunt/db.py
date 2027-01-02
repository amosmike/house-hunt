"""SQLite store: one row per listing, plus its price and score history."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id                  INTEGER PRIMARY KEY,   -- Rightmove property id
    channel             TEXT NOT NULL,         -- buy | rent | land (further out, found by a land keyword)
    url                 TEXT NOT NULL,
    address             TEXT,
    postcode            TEXT,
    lat                 REAL,
    lon                 REAL,
    property_type       TEXT,
    bedrooms            INTEGER,
    bathrooms           INTEGER,
    size_sqm            REAL,
    price               INTEGER,               -- asking price, or rent per month
    price_qualifier     TEXT,
    tenure              TEXT,
    council_tax_band    TEXT,
    agent               TEXT,
    summary             TEXT,
    key_features        TEXT,                  -- JSON list
    description         TEXT,
    image_url           TEXT,
    has_parking         INTEGER,
    flooded             INTEGER,
    station             TEXT,
    station_miles       REAL,
    let_available       TEXT,
    furnish_type        TEXT,
    deposit             INTEGER,
    listed_on           TEXT,                  -- when Rightmove first showed it
    rm_reduced_on       TEXT,                  -- last reduction Rightmove reports
    first_seen          TEXT NOT NULL,         -- when this tracker first saw it
    last_seen           TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active',   -- active | removed
    removed_on          TEXT,
    removed_reason      TEXT,                  -- sold_stc | let_agreed | withdrawn
    excluded            TEXT,                  -- why it is kept out of the rankings
    detail_fetched_at   TEXT,
    -- filled in by scoring
    area                TEXT,
    score               REAL,
    score_area          REAL,
    score_value         REAL,
    score_negotiability REAL,
    score_lisa          REAL,
    score_extras        REAL,
    price_per_sqm       REAL,
    benchmark           REAL,                  -- to buy: the usual price for a house like it. Rent: the median for its bedrooms
    value_vs_benchmark  REAL,                  -- -0.10 = 10% cheaper than the benchmark
    offer_price         INTEGER,               -- what to offer
    offer_vs_asking     REAL,                  -- -0.05 = 5% under asking
    offer_why           TEXT,
    lisa_gap            INTEGER,               -- pounds over the LISA cap, 0 if under
    signals             TEXT,                  -- JSON list of plain-English reasons
    rank                INTEGER
);
CREATE INDEX IF NOT EXISTS listings_channel_status ON listings (channel, status);

CREATE TABLE IF NOT EXISTS price_history (
    listing_id INTEGER NOT NULL,
    seen_on    TEXT NOT NULL,
    price      INTEGER NOT NULL,
    PRIMARY KEY (listing_id, seen_on)
);

CREATE TABLE IF NOT EXISTS score_history (
    listing_id INTEGER NOT NULL,
    run_date   TEXT NOT NULL,
    price      INTEGER,
    score      REAL,
    rank       INTEGER,
    PRIMARY KEY (listing_id, run_date)
);

CREATE TABLE IF NOT EXISTS sold_prices (       -- HM Land Registry Price Paid Data
    id            TEXT PRIMARY KEY,
    price         INTEGER NOT NULL,
    sold_on       TEXT NOT NULL,
    postcode      TEXT,
    property_type TEXT,                         -- D | S | T | F | O
    new_build     INTEGER,
    tenure        TEXT,                         -- F | L
    paon          TEXT,                         -- house number or name
    saon          TEXT,
    street        TEXT,
    locality      TEXT
);
CREATE INDEX IF NOT EXISTS sold_prices_postcode ON sold_prices (postcode);

CREATE TABLE IF NOT EXISTS postcodes (postcode TEXT PRIMARY KEY, lat REAL, lon REAL);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS market_series (     -- mortgage rates, Bank Rate, local house price index
    series TEXT NOT NULL,
    period TEXT NOT NULL,                       -- YYYY-MM, or the day Bank Rate changed
    value  REAL NOT NULL,
    PRIMARY KEY (series, period)
);

CREATE TABLE IF NOT EXISTS market_snapshots (  -- the tracked market, one row a day
    run_date       TEXT NOT NULL,
    channel        TEXT NOT NULL,
    on_market      INTEGER,
    new_7d         INTEGER,
    gone_7d        INTEGER,
    reduced_share  REAL,
    median_days    REAL,
    median_price   REAL,
    median_per_sqm REAL,
    PRIMARY KEY (run_date, channel)
);

CREATE TABLE IF NOT EXISTS runs (
    run_at        TEXT NOT NULL,
    channel       TEXT NOT NULL,
    found         INTEGER,
    new           INTEGER,
    price_changes INTEGER,
    removed       INTEGER
);
"""

# Columns added after the first release: connect() adds any that an older database lacks.
ADDED_COLUMNS = {
    "score_preference": "REAL",
    "photo_urls": "TEXT",            # JSON list
    "floorplan_urls": "TEXT",        # JSON list
    "epc_url": "TEXT",               # the energy chart, an image
    "epc_rating": "TEXT",            # A-G, read off that chart
    "condition": "REAL",             # 0-10 from the photos
    "condition_parts": "TEXT",       # JSON: kitchen, bathroom, decor, exterior
    "condition_why": "TEXT",
    "condition_key": "TEXT",         # which set of photos was rated
    "condition_on": "TEXT",
    "score_condition": "REAL",
    "score_space": "REAL",
    "score_schools": "REAL",
    "auction": "INTEGER",
    "land_words": "TEXT",            # JSON list: the keywords that found it
    "land": "REAL",                  # 0-10: room to grow food and keep a few hens
    "land_acres": "REAL",            # the plot, when the listing says
    "land_why": "TEXT",
    "miles": "REAL",                 # from the centre of Chester, in a straight line
    "land_score": "REAL",            # 0-100, for the farms and land list
    "land_rank": "INTEGER",
    "land_signals": "TEXT",          # JSON list
    "repair_cost": "INTEGER",        # rough pounds to bring it up to good condition
    "primary_school": "TEXT",        # whose catchment it is in; "A or B" where they overlap
    "secondary_school": "TEXT",
    "primary_results": "REAL",       # 0-10: the share of England's schools it does better than
    "secondary_results": "REAL",
    "schools": "REAL",               # the two averaged
    "school_notes": "TEXT",          # JSON list
    "size_from": "TEXT",             # where size_sqm came from when the listing did not give it
    "floorplan_key": "TEXT",         # which set of plans was read
    "flood": "TEXT",                 # Very low | Low | Medium | High: the worse of the next two
    "flood_rivers": "TEXT",
    "flood_surface": "TEXT",
    "noise": "TEXT",                 # Low | Medium | High: the louder of the next two
    "noise_road": "REAL",            # decibels, averaged over day, evening and night
    "noise_rail": "REAL",
    "around_notes": "TEXT",          # JSON list
    "around_key": "TEXT",            # the spot that was looked up
    "travel": "TEXT",                # JSON: place -> {drive, walk} in minutes
    "travel_key": "TEXT",
    "street_sales": "INTEGER",       # sales on the same street in the sold-price window
    "street_median": "INTEGER",
    "area_sold_median": "INTEGER",   # median sold price, same area and house type
    "area_sold_n": "INTEGER",
    "sold_id": "TEXT",               # the Land Registry sale matched to this listing
    "sold_price": "INTEGER",
    "sold_on": "TEXT",
    "sold_match": "TEXT",            # how sure the match is
    "sold_matched_on": "TEXT",
    "offer_price": "INTEGER",
    "offer_vs_asking": "REAL",
    "offer_why": "TEXT",
}
DROPPED_COLUMNS = ["est_discount_pct", "target_price"]  # replaced by the offer columns

SEARCH_FIELDS = [
    "channel", "url", "address", "lat", "lon", "property_type", "bedrooms", "bathrooms",
    "price", "price_qualifier", "agent", "summary", "image_url",
]
DETAIL_FIELDS = [
    "postcode", "council_tax_band", "description", "has_parking", "flooded",
    "station", "station_miles", "furnish_type", "deposit",
    "photo_urls", "floorplan_urls", "epc_url",
]
SCORE_FIELDS = [
    "area", "score", "score_area", "score_value", "score_negotiability", "score_lisa", "score_preference",
    "score_condition", "score_space", "score_schools", "repair_cost",
    "score_extras", "price_per_sqm", "benchmark", "value_vs_benchmark", "offer_price",
    "offer_vs_asking", "offer_why", "lisa_gap", "signals", "rank",
    "street_sales", "street_median", "area_sold_median", "area_sold_n",
]


# Left out of the lists, but still on the market and still worth comparing prices with.
TOO_FAR = "too far to walk"
TOO_NOISY = "too noisy"
FLOOD_RISK = "flood risk"
TENANTED = "sold with tenants"   # priced for landlords, so not compared with either
IN_MARKET = f"(excluded IS NULL OR excluded IN ('{TOO_FAR}', '{TOO_NOISY}', '{FLOOD_RISK}'))"

SCHOOL_FIELDS = ["primary_school", "secondary_school", "primary_results", "secondary_results", "schools", "school_notes"]
LAND_FIELDS = ["miles", "land_score", "land_rank", "land_signals"]


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(listings)")}
    for column, kind in ADDED_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE listings ADD COLUMN {column} {kind}")
    for column in DROPPED_COLUMNS:
        if column in existing:
            conn.execute(f"ALTER TABLE listings DROP COLUMN {column}")
    return conn


def upsert_from_search(conn: sqlite3.Connection, item: dict, today: str) -> str:
    """Store one search result. Returns new | price_change | relisted | seen."""
    event = _upsert(conn, item, today)
    conn.execute("UPDATE listings SET auction = ? WHERE id = ?", (1 if item.get("auction") else 0, item["id"]))
    if item.get("land_words") is not None:
        conn.execute("UPDATE listings SET land_words = ? WHERE id = ?", (json.dumps(item["land_words"]), item["id"]))
    return event


def _upsert(conn: sqlite3.Connection, item: dict, today: str) -> str:
    row = conn.execute("SELECT price, status FROM listings WHERE id = ?", (item["id"],)).fetchone()
    features = json.dumps(item["key_features"])
    if row is None:
        cols = ["id", *SEARCH_FIELDS, "size_sqm", "tenure", "key_features", "listed_on",
                "rm_reduced_on", "let_available", "first_seen", "last_seen"]
        values = [item["id"], *(item[f] for f in SEARCH_FIELDS), item["size_sqm"], item["tenure"],
                  features, item["listed_on"], item["rm_reduced_on"], item["let_available"], today, today]
        conn.execute(f"INSERT INTO listings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", values)
        if item["price"] is not None:
            conn.execute("INSERT INTO price_history VALUES (?, ?, ?)", (item["id"], today, item["price"]))
        return "new"

    event = "seen"
    refetch = ""
    if item["price"] is not None and item["price"] != row["price"]:
        conn.execute("INSERT OR REPLACE INTO price_history VALUES (?, ?, ?)", (item["id"], today, item["price"]))
        event, refetch = "price_change", ", detail_fetched_at = NULL"
    if row["status"] == "removed":
        event = "relisted"
    conn.execute(
        f"""UPDATE listings SET {', '.join(f'{f} = ?' for f in SEARCH_FIELDS)},
                size_sqm = COALESCE(size_sqm, ?),
                tenure = COALESCE(tenure, ?),
                key_features = CASE WHEN detail_fetched_at IS NULL THEN ? ELSE key_features END,
                listed_on = COALESCE(MIN(listed_on, ?), listed_on, ?),
                rm_reduced_on = COALESCE(?, rm_reduced_on),
                let_available = COALESCE(?, let_available),
                last_seen = ?, status = 'active', removed_on = NULL, removed_reason = NULL
                {refetch}
            WHERE id = ?""",
        [*(item[f] for f in SEARCH_FIELDS), item["size_sqm"], item["tenure"], features,
         item["listed_on"], item["listed_on"], item["rm_reduced_on"], item["let_available"], today, item["id"]],
    )
    return event


def too_small(size_sqm: float | None, bedrooms: int | None) -> bool:
    """Under 20 m² a bedroom is more often a slip than a tiny house, so it is worth checking against the floor plan."""
    return bool(size_sqm and bedrooms and size_sqm < 20 * bedrooms)


def apply_detail(conn: sqlite3.Connection, listing_id: int, detail: dict, today: str) -> None:
    """Store what the property page says. Its floor area beats one read off a plan, unless it is too small to be right."""
    row = conn.execute("SELECT size_from, bedrooms FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if row and row["size_from"] and too_small(detail["size_sqm"], row["bedrooms"]):
        detail = {**detail, "size_sqm": None}
    conn.execute(
        f"""UPDATE listings SET {', '.join(f'{f} = ?' for f in DETAIL_FIELDS)},
                size_sqm = COALESCE(?, size_sqm),
                size_from = CASE WHEN ? IS NULL THEN size_from END,
                tenure = COALESCE(?, tenure),
                key_features = ?,
                detail_fetched_at = ?
            WHERE id = ?""",
        [*(detail[f] for f in DETAIL_FIELDS), detail["size_sqm"], detail["size_sqm"], detail["tenure"],
         json.dumps(detail["key_features"]), today, listing_id],
    )


def mark_removed(conn: sqlite3.Connection, channel: str, seen_ids: set[int], today: str) -> list[int]:
    active = [r["id"] for r in conn.execute(
        "SELECT id FROM listings WHERE channel = ? AND status = 'active'", (channel,))]
    gone = [i for i in active if i not in seen_ids]
    conn.executemany(
        "UPDATE listings SET status = 'removed', removed_on = ? WHERE id = ?", [(today, i) for i in gone])
    return gone


def save_scores(conn: sqlite3.Connection, listing_id: int, scores: dict) -> None:
    conn.execute(
        f"UPDATE listings SET {', '.join(f'{f} = ?' for f in SCORE_FIELDS)} WHERE id = ?",
        [*(scores.get(f) for f in SCORE_FIELDS), listing_id],
    )


def save_land(conn: sqlite3.Connection, listing_id: int, scores: dict) -> None:
    conn.execute(f"UPDATE listings SET {', '.join(f'{f} = ?' for f in LAND_FIELDS)} WHERE id = ?",
                 [*(scores.get(f) for f in LAND_FIELDS), listing_id])


def save_schools(conn: sqlite3.Connection, listing_id: int, found: dict) -> None:
    conn.execute(f"UPDATE listings SET {', '.join(f'{f} = ?' for f in SCHOOL_FIELDS)} WHERE id = ?",
                 [*(found.get(f) for f in SCHOOL_FIELDS), listing_id])


def save_fields(conn: sqlite3.Connection, listing_id: int, fields: dict) -> None:
    conn.execute(f"UPDATE listings SET {', '.join(f'{f} = ?' for f in fields)} WHERE id = ?", [*fields.values(), listing_id])


def price_changes(conn: sqlite3.Connection) -> dict[int, list[tuple[str, int]]]:
    """listing id -> [(date, price), ...] oldest first."""
    out: dict[int, list[tuple[str, int]]] = {}
    for r in conn.execute("SELECT listing_id, seen_on, price FROM price_history ORDER BY seen_on"):
        out.setdefault(r["listing_id"], []).append((r["seen_on"], r["price"]))
    return out
