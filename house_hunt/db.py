"""SQLite store: one row per listing, plus its price and score history."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id                  INTEGER PRIMARY KEY,   -- Rightmove property id
    channel             TEXT NOT NULL,         -- buy | rent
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
    benchmark           REAL,                  -- what it was compared against
    value_vs_benchmark  REAL,                  -- -0.10 = 10% cheaper than the benchmark
    est_discount_pct    REAL,
    target_price        INTEGER,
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

CREATE TABLE IF NOT EXISTS runs (
    run_at        TEXT NOT NULL,
    channel       TEXT NOT NULL,
    found         INTEGER,
    new           INTEGER,
    price_changes INTEGER,
    removed       INTEGER
);
"""

SEARCH_FIELDS = [
    "channel", "url", "address", "lat", "lon", "property_type", "bedrooms", "bathrooms",
    "price", "price_qualifier", "agent", "summary", "image_url",
]
DETAIL_FIELDS = [
    "postcode", "council_tax_band", "description", "has_parking", "flooded",
    "station", "station_miles", "furnish_type", "deposit",
]
SCORE_FIELDS = [
    "area", "score", "score_area", "score_value", "score_negotiability", "score_lisa",
    "score_extras", "price_per_sqm", "benchmark", "value_vs_benchmark", "est_discount_pct",
    "target_price", "lisa_gap", "signals", "rank",
]


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def upsert_from_search(conn: sqlite3.Connection, item: dict, today: str) -> str:
    """Store one search result. Returns new | price_change | relisted | seen."""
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


def apply_detail(conn: sqlite3.Connection, listing_id: int, detail: dict, today: str) -> None:
    conn.execute(
        f"""UPDATE listings SET {', '.join(f'{f} = ?' for f in DETAIL_FIELDS)},
                size_sqm = COALESCE(?, size_sqm),
                tenure = COALESCE(?, tenure),
                key_features = ?,
                detail_fetched_at = ?
            WHERE id = ?""",
        [*(detail[f] for f in DETAIL_FIELDS), detail["size_sqm"], detail["tenure"],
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


def price_changes(conn: sqlite3.Connection) -> dict[int, list[tuple[str, int]]]:
    """listing id -> [(date, price), ...] oldest first."""
    out: dict[int, list[tuple[str, int]]] = {}
    for r in conn.execute("SELECT listing_id, seen_on, price FROM price_history ORDER BY seen_on"):
        out.setdefault(r["listing_id"], []).append((r["seen_on"], r["price"]))
    return out
