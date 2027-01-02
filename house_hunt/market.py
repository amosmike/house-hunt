"""Is it a good time to buy? Mortgage rates, local prices, and how the tracked market is behaving.

None of this predicts prices. It says whether conditions today favour a buyer: cheaper borrowing,
sellers cutting prices, houses sitting unsold. The thresholds are rules of thumb.
"""
from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date, datetime, timedelta
from statistics import median

import requests

from . import db

BOE_URL = "https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp"
HPI_URL = "https://landregistry.data.gov.uk/data/ukhpi/region/{region}.json"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# Bank of England quoted mortgage rates, by loan-to-value: (2-year fix, 5-year fix).
FIXED_RATE_CODES = {75: ("IUMBV34", "IUMBV42"), 90: ("IUMB482", "IUMZO28"), 95: ("IUM2WTL", "IUM5WTL")}
BANK_RATE_CODE = "IUDBEDR"
HPI_FIELDS = {"averagePrice": "hpi_average_price", "percentageAnnualChange": "hpi_annual_change",
              "averagePriceFirstTimeBuyer": "hpi_first_time_buyer_price"}

BUYER, NEUTRAL, SELLER = 1, 0, -1
READING_WORDS = {BUYER: "Good for buyers", NEUTRAL: "Neutral", SELLER: "Bad for buyers", None: "For context"}


# ---------------------------------------------------------------- fetching


def fetch_boe(session: requests.Session, codes: list[str], since: date) -> dict[str, list[tuple[str, float]]]:
    """series code -> [(ISO date, value)], oldest first."""
    resp = session.get(BOE_URL, timeout=60, headers={"User-Agent": USER_AGENT}, params={
        "csv.x": "yes", "Datefrom": f"{since:%d/%b/%Y}", "Dateto": "now", "SeriesCodes": ",".join(codes),
        "CSVF": "TN", "UsingCodes": "Y", "VPD": "Y", "VFD": "N"})
    resp.raise_for_status()
    out: dict[str, list[tuple[str, float]]] = {code: [] for code in codes}
    for row in csv.DictReader(io.StringIO(resp.text)):
        day = datetime.strptime(row["DATE"].strip(), "%d %b %Y").date().isoformat()
        for code in codes:
            if (row.get(code) or "").strip():
                out[code].append((day, float(row[code])))
    return out


def fetch_hpi(session: requests.Session, region: str) -> list[dict]:
    resp = session.get(HPI_URL.format(region=region), timeout=60, params={
        "_pageSize": 48, "_sort": "-refMonth", "_properties": "refMonth," + ",".join(HPI_FIELDS)})
    resp.raise_for_status()
    return resp.json()["result"]["items"]


def refresh(conn: sqlite3.Connection, cfg: dict, today: date, force: bool = False) -> int | None:
    """Pull rates and the local house price index. Both move monthly, so weekly is plenty."""
    market_cfg = cfg.get("market")
    if not market_cfg:
        return None
    last = conn.execute("SELECT value FROM meta WHERE key = 'market_refreshed'").fetchone()
    if last and not force and date.fromisoformat(last[0]) > today - timedelta(days=market_cfg.get("refresh_days", 7)):
        return None

    session = requests.Session()
    two_year, five_year = FIXED_RATE_CODES[market_cfg["mortgage"]["ltv"]]
    boe = fetch_boe(session, [two_year, five_year, BANK_RATE_CODE], today - timedelta(days=365 * 3))
    rows = [("fix_2yr", day[:7], value) for day, value in boe[two_year]]
    rows += [("fix_5yr", day[:7], value) for day, value in boe[five_year]]
    # Bank Rate is daily: keep the days it changed, plus the first day as the starting level.
    previous = None
    for day, value in boe[BANK_RATE_CODE]:
        if value != previous:
            rows.append(("bank_rate", day, value))
        previous = value
    for item in fetch_hpi(session, market_cfg["hpi_region"]):
        rows += [(name, item["refMonth"], item[field]) for field, name in HPI_FIELDS.items() if item.get(field) is not None]

    conn.executemany("INSERT OR REPLACE INTO market_series VALUES (?, ?, ?)", rows)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('market_refreshed', ?)", (today.isoformat(),))
    conn.commit()
    return len(rows)


# ---------------------------------------------------------------- our own market


def snapshot(conn: sqlite3.Connection, today: date) -> None:
    """One row a day per channel: how much is for sale, how stale it is, how much has been cut."""
    day, week_ago = today.isoformat(), (today - timedelta(days=7)).isoformat()
    tracked_a_week = (conn.execute("SELECT MIN(first_seen) FROM listings").fetchone()[0] or day) <= week_ago
    for channel in ("buy", "rent"):
        rows = conn.execute(
            "SELECT l.price, l.price_per_sqm, l.listed_on, l.rm_reduced_on, "
            "(SELECT price FROM price_history p WHERE p.listing_id = l.id ORDER BY seen_on LIMIT 1) AS first_price "
            f"FROM listings l WHERE channel = ? AND status = 'active' AND {db.IN_MARKET} AND price IS NOT NULL",
            (channel,)).fetchall()
        if not rows:
            continue
        reduced = sum(1 for r in rows if r["rm_reduced_on"] or (r["first_price"] and r["price"] < r["first_price"]))
        days = [(today - date.fromisoformat(r["listed_on"])).days for r in rows if r["listed_on"]]
        per_sqm = [r["price_per_sqm"] for r in rows if r["price_per_sqm"]]
        count = lambda where: conn.execute(  # noqa: E731
            f"SELECT COUNT(*) FROM listings WHERE channel = ? AND {db.IN_MARKET} AND {where} > ?",
            (channel, week_ago)).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO market_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day, channel, len(rows), count("first_seen") if tracked_a_week else None,
             count("removed_on") if tracked_a_week else None, round(reduced / len(rows), 3),
             median(days) if days else None, median(r["price"] for r in rows),
             round(median(per_sqm)) if per_sqm else None))
    conn.commit()


# ---------------------------------------------------------------- the reading


def monthly_payment(price: float, ltv: float, rate_pct: float, years: int) -> float:
    loan, r, n = price * ltv / 100, rate_pct / 100 / 12, years * 12
    return loan * r / (1 - (1 + r) ** -n) if r else loan / n


def _series(conn: sqlite3.Connection, name: str) -> list[tuple[str, float]]:
    return [(r["period"], r["value"]) for r in conn.execute(
        "SELECT period, value FROM market_series WHERE series = ? ORDER BY period", (name,))]


def _month(period: str) -> str:
    return f"{date.fromisoformat(period[:7] + '-01'):%b %Y}"


def _band(value: float, buyer_at: float, seller_at: float) -> int:
    """Reading for a number where one end favours buyers and the other sellers."""
    if buyer_at > seller_at:
        return BUYER if value >= buyer_at else SELLER if value <= seller_at else NEUTRAL
    return BUYER if value <= buyer_at else SELLER if value >= seller_at else NEUTRAL


def assess(conn: sqlite3.Connection, cfg: dict, today: date) -> dict:
    """Every indicator with a plain reading, and an overall verdict."""
    mortgage = (cfg.get("market") or {}).get("mortgage") or {"ltv": 90, "term_years": 30, "example_price": 300000}
    ltv, years, example = mortgage["ltv"], mortgage["term_years"], mortgage["example_price"]
    indicators: list[dict] = []

    def add(key: str, label: str, value: str, reading: int | None, note: str) -> None:
        indicators.append({"key": key, "label": label, "value": value, "reading": reading,
                           "reading_text": READING_WORDS[reading], "note": note})

    two, five = _series(conn, "fix_2yr"), _series(conn, "fix_5yr")
    if two:
        period, rate = two[-1]
        if len(two) >= 4:
            change = rate - two[-4][1]
            direction = "unchanged" if abs(change) < 0.005 else f"{'up' if change > 0 else 'down'} {abs(change):.2f} points"
            reading = _band(change, -0.15, 0.15)
            pay, pay_then = monthly_payment(example, ltv, rate, years), monthly_payment(example, ltv, two[-4][1], years)
            pay_note = (f"£{abs(pay - pay_then):,.0f} a month {'more' if pay > pay_then else 'less'} than three months "
                        f"earlier, on a £{example:,} house over {years} years")
        else:
            direction, reading, pay = "not enough history", None, monthly_payment(example, ltv, rate, years)
            pay_note = f"on a £{example:,} house over {years} years"
        add("fix_2yr", f"2-year fixed mortgage, {ltv}% loan", f"{rate:.2f}%", reading,
            f"{direction} in three months ({_month(period)}, Bank of England average quoted rate)")
        add("payment", "Monthly repayment at that rate", f"£{pay:,.0f}", None, pay_note)
    if five:
        add("fix_5yr", f"5-year fixed mortgage, {ltv}% loan", f"{five[-1][1]:.2f}%", None, _month(five[-1][0]))

    bank = _series(conn, "bank_rate")
    if bank:
        day, rate = bank[-1]
        moved = "held since the start of the data" if len(bank) == 1 else (
            f"{'raised' if rate > bank[-2][1] else 'cut'} from {bank[-2][1]:.2f}% on {date.fromisoformat(day):%-d %b %Y}")
        add("bank_rate", "Bank Rate", f"{rate:.2f}%", None, moved)

    annual, average = _series(conn, "hpi_annual_change"), _series(conn, "hpi_average_price")
    if annual:
        period, change = annual[-1]
        add("hpi", "Local house prices, year on year", f"{change:+.1f}%", _band(change, 1.0, 5.0),
            f"Cheshire West and Chester, {_month(period)}" + (f"; average £{average[-1][1]:,.0f}" if average else ""))

    snaps = [dict(r) for r in conn.execute(
        "SELECT * FROM market_snapshots WHERE channel = 'buy' ORDER BY run_date")]
    if snaps:
        now = snaps[-1]
        add("reduced", "Listings that have cut their price", f"{now['reduced_share']:.0%}",
            _band(now["reduced_share"], 0.35, 0.20), f"of the {now['on_market']} tracked houses to buy")
        if now["median_days"] is not None:
            add("days", "Typical time on the market", f"{now['median_days']:.0f} days",
                _band(now["median_days"], 60, 30), "median across the tracked houses to buy")
        target = (today - timedelta(days=28)).isoformat()
        earlier = [s for s in snaps if (today - timedelta(days=35)).isoformat() <= s["run_date"] <= target]
        if earlier:
            change = now["on_market"] / earlier[-1]["on_market"] - 1
            add("stock", "Houses for sale against four weeks ago", f"{change:+.0%}", _band(change, 0.05, -0.05),
                f"{now['on_market']} now, {earlier[-1]['on_market']} then")
        else:
            add("stock", "Houses for sale against four weeks ago", "Not yet", None,
                "needs four weeks of tracking")

    sold = [r[0] for r in conn.execute(
        "SELECT sold_price * 1.0 / price - 1 FROM listings WHERE sold_price IS NOT NULL AND price > 0")]
    if len(sold) >= 5:
        gap = sum(sold) / len(sold)
        add("sold_gap", "Sold price against asking", f"{gap:+.1%}", _band(gap, -0.04, -0.015),
            f"average across {len(sold)} tracked houses with a registered sale")
    else:
        add("sold_gap", "Sold price against asking", "Not yet", None,
            "needs five tracked houses to sell and reach Land Registry")

    readings = [i["reading"] for i in indicators if i["reading"] is not None]
    total = sum(readings)
    verdict = ("Conditions lean in a buyer's favour" if total >= 2 else
               "Conditions lean against buyers" if total <= -2 else "Conditions are mixed")
    return {"verdict": verdict, "indicators": indicators,
            "for_buyers": readings.count(BUYER), "for_sellers": readings.count(SELLER), "neutral": readings.count(NEUTRAL)}
