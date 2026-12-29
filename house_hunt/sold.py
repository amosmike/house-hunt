"""Sold prices from HM Land Registry's open Price Paid Data, and what our tracked houses went for."""
from __future__ import annotations

import csv
import io
import re
import sqlite3
from datetime import date, timedelta
from statistics import median

import requests

from . import scoring

PPD_URL = "https://landregistry.data.gov.uk/app/ppd/ppd_data.csv"
POSTCODES_URL = "https://api.postcodes.io/postcodes"
TYPE_NAMES = {"D": "detached", "S": "semi-detached", "T": "terraced"}
MIN_AREA_SALES = 5


def type_code(subtype: str | None) -> str | None:
    """Rightmove's 'End of Terrace' / 'Semi-Detached' -> Land Registry's T / S / D."""
    text = (subtype or "").lower()
    if "semi" in text:
        return "S"
    if "detached" in text:
        return "D"
    if any(word in text for word in ("terrace", "town house", "mews", "cottage")):
        return "T"
    return None


def outcode(postcode: str | None, address: str | None = None) -> str | None:
    if postcode:
        return postcode.split(" ")[0].upper()
    m = re.search(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b(?: ?\d[A-Z]{2})?\s*$", (address or "").upper())
    return m.group(1) if m else None


def street_key(street: str | None) -> str:
    return re.sub(r"[^A-Z ]", "", (street or "").upper()).strip()


# ---------------------------------------------------------------- fetching


def fetch_price_paid(session: requests.Session, town: str, min_date: date) -> list[dict]:
    resp = session.get(PPD_URL, timeout=120, params={
        "header": "true", "limit": "all", "town": town, "min_date": f"{min_date:%-d %B %Y}"})
    resp.raise_for_status()
    return list(csv.DictReader(io.StringIO(resp.text)))


def geocode(session: requests.Session, postcodes: list[str]) -> dict[str, tuple[float | None, float | None]]:
    out: dict[str, tuple[float | None, float | None]] = {}
    for start in range(0, len(postcodes), 100):
        resp = session.post(POSTCODES_URL, json={"postcodes": postcodes[start:start + 100]}, timeout=60)
        resp.raise_for_status()
        for item in resp.json()["result"]:
            found = item.get("result") or {}
            out[item["query"]] = (found.get("latitude"), found.get("longitude"))
    return out


def refresh(conn: sqlite3.Connection, cfg: dict, today: date, force: bool = False) -> int | None:
    """Pull the last few years of sales. Land Registry adds a month at a time, so weekly is plenty."""
    sold_cfg = cfg.get("sold") or {}
    if not sold_cfg.get("town"):
        return None
    last = conn.execute("SELECT value FROM meta WHERE key = 'sold_refreshed'").fetchone()
    if last and not force and date.fromisoformat(last[0]) > today - timedelta(days=sold_cfg.get("refresh_days", 7)):
        return None

    session = requests.Session()
    outcodes = {o.upper() for o in sold_cfg.get("outcodes", [])}
    rows = fetch_price_paid(session, sold_cfg["town"], today - timedelta(days=365 * sold_cfg.get("years", 2)))
    kept = [r for r in rows
            if r["transaction_category"] == "A"  # ordinary sales, not repossessions or transfers
            and r["postcode"] and (not outcodes or r["postcode"].split(" ")[0] in outcodes)]
    conn.executemany(
        "INSERT OR REPLACE INTO sold_prices (id, price, sold_on, postcode, property_type, new_build, tenure, "
        "paon, saon, street, locality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(r["unique_id"], int(r["price_paid"]), r["deed_date"], r["postcode"], r["property_type"],
          1 if r["new_build"] == "Y" else 0, r["estate_type"], r["paon"], r["saon"], r["street"], r["locality"])
         for r in kept])

    unknown = [r[0] for r in conn.execute(
        "SELECT DISTINCT postcode FROM sold_prices WHERE postcode NOT IN (SELECT postcode FROM postcodes)")]
    conn.executemany("INSERT OR REPLACE INTO postcodes VALUES (?, ?, ?)",
                     [(pc, lat, lon) for pc, (lat, lon) in geocode(session, unknown).items()])
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('sold_refreshed', ?)", (today.isoformat(),))
    conn.commit()
    return len(kept)


# ---------------------------------------------------------------- comparables


def load_sales(conn: sqlite3.Connection, cfg: dict) -> list[dict]:
    """Every stored sale, with its area worked out the same way as for listings."""
    sales = []
    for r in conn.execute("SELECT s.*, p.lat, p.lon FROM sold_prices s LEFT JOIN postcodes p USING (postcode)"):
        sale = dict(r)
        sale["area"], _ = scoring.assign_area(
            f"{sale['street']}, {sale['locality']}", sale["lat"], sale["lon"], cfg["areas"])
        sales.append(sale)
    return sales


def build_comparables(sales: list[dict], freehold_only: bool) -> dict:
    """Sales grouped two ways: by street, and by area + house type."""
    by_street: dict[tuple[str, str], list[dict]] = {}
    by_area_type: dict[tuple[str, str], list[int]] = {}
    for sale in sales:
        if sale["property_type"] not in TYPE_NAMES or (freehold_only and sale["tenure"] != "F"):
            continue
        by_street.setdefault((street_key(sale["street"]), sale["postcode"].split(" ")[0]), []).append(sale)
        by_area_type.setdefault((sale["area"], sale["property_type"]), []).append(sale["price"])
    return {"by_street": by_street,
            "by_area_type": {k: (median(v), len(v)) for k, v in by_area_type.items() if len(v) >= MIN_AREA_SALES},
            "since": min((s["sold_on"] for s in sales), default=None)}


def sold_context(row: dict, comps: dict) -> tuple[dict, list[str]]:
    """What nearby sales say about one listing: (columns to store, plain-English lines)."""
    out = {"street_sales": None, "street_median": None, "area_sold_median": None, "area_sold_n": None}
    signals: list[str] = []
    since = (comps.get("since") or "")[:4]
    code = type_code(row.get("property_type"))

    street = street_key((row.get("address") or "").split(",")[0])
    on_street = comps["by_street"].get((street, outcode(row.get("postcode"), row.get("address")) or ""), [])
    if on_street:
        prices = sorted(s["price"] for s in on_street)
        out["street_sales"], out["street_median"] = len(prices), round(median(prices))
        spread = f"£{prices[0]:,}" if len(prices) == 1 else f"£{prices[0]:,} to £{prices[-1]:,}"
        signals.append(f"{len(prices)} sold on this street since {since}: {spread}")

    area_median = comps["by_area_type"].get((row.get("area"), code))
    if area_median and row.get("price"):
        mid, n = area_median
        out["area_sold_median"], out["area_sold_n"] = round(mid), n
        signals.append(f"Asking is {scoring.versus(row['price'] / mid)} the median sold {TYPE_NAMES[code]} "
                       f"in {row['area']} (£{mid:,.0f}, {n} sales since {since})")
    return out, signals


# ---------------------------------------------------------------- what ours sold for


def match_sales(conn: sqlite3.Connection, today: date) -> int:
    """Find the Land Registry sale for each tracked house that has left the market.

    Rightmove hides the house number, so the match is on full postcode, house type, a sale dated
    after it was listed, and a price near the asking price. sold_match records how sure it is.
    """
    used = {r[0] for r in conn.execute("SELECT sold_id FROM listings WHERE sold_id IS NOT NULL")}
    matched = 0
    for row in conn.execute(
            "SELECT id, postcode, property_type, price, listed_on, first_seen FROM listings "
            "WHERE channel = 'buy' AND status = 'removed' AND sold_id IS NULL AND postcode IS NOT NULL "
            "AND price IS NOT NULL").fetchall():
        code = type_code(row["property_type"])
        candidates = [
            s for s in conn.execute(
                "SELECT id, price, sold_on, property_type FROM sold_prices WHERE postcode = ? AND sold_on > ?",
                (row["postcode"], row["listed_on"] or row["first_seen"]))
            if s["id"] not in used and (code is None or s["property_type"] == code)
            and 0.8 * row["price"] <= s["price"] <= 1.1 * row["price"]]
        if not candidates:
            continue
        best = min(candidates, key=lambda s: abs(s["price"] - row["price"]))
        how = "only sale in the postcode" if len(candidates) == 1 else f"closest of {len(candidates)} in the postcode"
        conn.execute("UPDATE listings SET sold_id = ?, sold_price = ?, sold_on = ?, sold_match = ?, "
                     "sold_matched_on = ? WHERE id = ?",
                     (best["id"], best["price"], best["sold_on"], how, today.isoformat(), row["id"]))
        used.add(best["id"])
        matched += 1
    conn.commit()
    return matched
