import json
from datetime import date

import pytest

from house_hunt import (condition, dashboard, db, floorplans, market, pipeline, report, rightmove, schools, scoring, settings,
                        sold, surroundings)

TODAY = date(2026, 12, 29)
AREAS = {
    "default_rating": 5,
    "list": [
        {"name": "Hoole", "rating": 9, "lat": 53.199, "lon": -2.8715, "radius_km": 0.8},
        {"name": "Newton", "rating": 7, "lat": 53.205, "lon": -2.879, "radius_km": 0.6},
        {"name": "Great Boughton", "rating": 8, "lat": 53.1835, "lon": -2.856, "radius_km": 0.8},
        {"name": "Boughton", "rating": 7, "lat": 53.1925, "lon": -2.87, "radius_km": 0.5},
    ],
}
BUY_CFG = {"lisa_price_cap": 450000,
           "weights": {"area": 0.30, "value": 0.30, "negotiability": 0.25, "lisa": 0.15}}
RENT_CFG = {"weights": {"area": 0.5, "value": 0.4, "extras": 0.1}}
BENCH = {"sqm_overall": 3600, "sqm_by_area": {"Hoole": 4000}, "price_by_beds": {3: 320000}}


def buy_row(**over):
    row = {"id": 1, "price": 400000, "size_sqm": 100, "bedrooms": 3, "area": "Hoole", "area_rating": 9,
           "listed_on": "2026-12-01", "rm_reduced_on": None, "price_qualifier": "", "tenure": "FREEHOLD",
           "summary": "", "key_features": "[]", "description": "", "flooded": 0}
    return {**row, **over}


# ---------------------------------------------------------------- parsing


def test_unflatten_follows_indexes_and_keeps_real_values():
    flat = [{"propertyData": 1, "flag": 4}, {"id": 2, "tags": 3, "missing": -5}, "96759195", [2, 4], True]
    assert rightmove._unflatten(flat) == {
        "propertyData": {"id": "96759195", "tags": ["96759195", True], "missing": None}, "flag": True}


def test_decode_page_model_handles_packed_and_plain():
    flat = json.dumps([{"propertyData": 1}, {"bedrooms": 2}, 4])
    packed = f"<script>window.__PAGE_MODEL = {json.dumps({'data': flat, 'encoding': 'on'})}</script>"
    plain = '<script>window.PAGE_MODEL = {"propertyData": {"bedrooms": 4}}</script>'
    assert rightmove.decode_page_model(packed)["propertyData"]["bedrooms"] == 4
    assert rightmove.decode_page_model(plain)["propertyData"]["bedrooms"] == 4
    with pytest.raises(rightmove.ParseError):
        rightmove.decode_page_model("<html>blocked</html>")


@pytest.mark.parametrize("text,expected", [
    ("1,232 sq. ft.", 114.5), ("114 sq. m.", 114.0), ("", None), (None, None),
    ("0.03 ac.", None), ("43,560 sq. ft.", None),  # a plot, not a house
])
def test_parse_size(text, expected):
    assert rightmove.parse_size_sqm(text) == expected


def test_parse_listing_rent_is_monthly_and_address_is_tidied():
    raw = {"id": 5, "displayAddress": "Wrexham Road,\nChester,\nCH4 7DQ",
           "price": {"amount": 300, "frequency": "weekly", "displayPrices": [{"displayPriceQualifier": ""}]},
           "listingUpdate": {"listingUpdateReason": "price_reduced", "listingUpdateDate": "2026-12-11T10:00:00Z"},
           "firstVisibleDate": "2026-11-23T09:00:00Z", "location": {"latitude": 53.1, "longitude": -2.9}}
    item = rightmove.parse_listing(raw, "rent")
    assert item["price"] == 1300
    assert item["address"] == "Wrexham Road, Chester, CH4 7DQ"
    assert item["rm_reduced_on"] == "2026-12-11" and item["listed_on"] == "2026-11-23"
    assert item["url"] == "https://www.rightmove.co.uk/properties/5"


def test_search_params():
    cfg = {"max_price": 250000, "property_types": ["detached", "terraced"], "must_have": ["garden", "parking"],
           "dont_show": []}
    params = rightmove.search_params("buy", {"identifier": "REGION^1"}, cfg, 24)
    assert params["mustHave"] == "garden,parking" and params["includeSSTC"] == "false" and params["index"] == 24
    assert "dontShow" not in params
    assert "includeLetAgreed" in rightmove.search_params("rent", {"identifier": "X"}, cfg, 0)


# ---------------------------------------------------------------- areas


@pytest.mark.parametrize("address,lat,lon,expected", [
    ("Richards Croft, Great Boughton, CH3", None, None, "Great Boughton"),  # longest name wins
    ("Hoole Road, Newton, Chester", 53.199, -2.8715, "Newton"),            # street name is ignored
    ("Some Street, Chester, CH2", 53.1992, -2.872, "Hoole"),               # falls back to the map
    ("Far Lane, Chester", 53.3, -2.5, "Other"),
])
def test_assign_area(address, lat, lon, expected):
    assert scoring.assign_area(address, lat, lon, AREAS)[0] == expected


# ---------------------------------------------------------------- scoring


def test_value_score_shape():
    assert scoring.value_score(1.0) == 0.5
    assert scoring.value_score(0.75) == 1.0
    assert scoring.value_score(1.25) == 0.0
    assert scoring.value_score(None) == 0.5
    assert scoring.value_score(0.75, confidence=0.6) == pytest.approx(0.8)


def test_buy_score_adds_up():
    out = scoring.score_buy(buy_row(), BENCH, BUY_CFG, TODAY, [])
    # area 0.9, value 0.5 (level with the Hoole median), negotiability 0.3 (28 days, no signals), LISA 1
    assert out["score"] == pytest.approx(100 * (0.3 * 0.9 + 0.3 * 0.5 + 0.25 * 0.3 + 0.15 * 1.0), abs=0.1)
    assert out["price_per_sqm"] == 4000 and out["lisa_gap"] == 0
    # Level with similar homes and neutral leverage: just the typical 3.5% under asking.
    assert out["offer_price"] == 386000 and out["offer_vs_asking"] == -0.035
    assert out["offer_why"] == ("Offer £386,000, 3.5% under asking. "
                                "Pulls it down: homes typically go about 3.5% under asking.")
    assert json.loads(out["signals"])[0] == out["offer_why"]


def test_stale_reduced_no_chain_listing_is_more_negotiable():
    fresh = scoring.score_buy(buy_row(listed_on="2026-12-20", price_qualifier="Offers Over"), BENCH, BUY_CFG, TODAY, [])
    stale = scoring.score_buy(
        buy_row(listed_on="2026-06-01", summary="No onward chain", price=380000),
        BENCH, BUY_CFG, TODAY, [("2026-06-01", 400000), ("2026-09-01", 390000), ("2026-11-01", 380000)])
    assert fresh["score_negotiability"] == pytest.approx(0.1)
    assert stale["score_negotiability"] == pytest.approx(0.3 + 0.3 + 0.25 + 0.1)
    assert "already reduced 5.0% (was £400,000)" in stale["offer_why"] and "no chain" in stale["offer_why"]
    assert stale["offer_price"] == 342000   # -3.5% typical, +1.25% cheap for its size, -7.8% leverage
    assert fresh["offer_price"] == 396000   # -3.5% typical, +2.4% because the seller holds the cards
    assert "Pulls it up: listed only 9 days ago; priced as 'Offers Over'." in fresh["offer_why"]


def test_lisa_cap():
    over = scoring.score_buy(buy_row(price=475000, size_sqm=None, bedrooms=None), BENCH, BUY_CFG, TODAY, [])
    assert over["lisa_gap"] == 25000
    assert over["score_lisa"] == pytest.approx(0.8 * (1 - (25000 / 475000) / 0.10), abs=0.001)
    # 3.5% off would be £458,000: close enough that the offer is held at the cap instead.
    assert over["offer_price"] == 450000 and "held at the £450,000 LISA cap" in over["offer_why"]
    assert "Asking is £25,000 over the £450,000 LISA cap; the offer is at or under it" in json.loads(over["signals"])
    far = scoring.score_buy(buy_row(price=499000, size_sqm=None, bedrooms=None), BENCH, BUY_CFG, TODAY, [])
    assert far["offer_price"] == 482000 and any("LISA cap: a stretch" in s for s in json.loads(far["signals"]))
    assert scoring.score_buy(buy_row(price=500000), BENCH, BUY_CFG, TODAY, [])["score_lisa"] == 0


def test_penalties():
    base = scoring.score_buy(buy_row(), BENCH, BUY_CFG, TODAY, [])["score"]
    assert scoring.score_buy(buy_row(tenure="LEASEHOLD"), BENCH, BUY_CFG, TODAY, [])["score"] == base - 5
    unstated = scoring.score_buy(buy_row(tenure=None), BENCH, BUY_CFG, TODAY, [])
    assert unstated["score"] == base and "Tenure not stated: check it is freehold" in json.loads(unstated["signals"])
    assert scoring.score_buy(buy_row(description="Cash buyers only"), BENCH, BUY_CFG, TODAY, [])["score"] == base - 30


def test_needs_work_is_not_triggered_by_a_finished_renovation():
    assert "needs_work" not in scoring.find_keywords("Recently renovated to a high standard")
    assert "needs_work" in scoring.find_keywords("In need of some modernisation")


def test_rent_score():
    bench = {"rent_by_beds": {3: 1200}, "rent_per_bed": 420}
    row = {"id": 2, "price": 1080, "bedrooms": 3, "area": "Hoole", "area_rating": 9, "has_parking": 1,
           "summary": "Pets considered", "key_features": "[]", "description": "", "listed_on": "2026-12-20",
           "let_available": "2026-12-01", "size_sqm": None}
    out = scoring.score_rent(row, bench, RENT_CFG, TODAY, [])
    assert out["score_value"] == pytest.approx(0.7) and out["score_extras"] == 1.0
    assert out["score"] == pytest.approx(100 * (0.5 * 0.9 + 0.4 * 0.7 + 0.1 * 1.0), abs=0.1)
    signals = json.loads(out["signals"])
    assert "10% below the median 3-bed rent (£1,200)" in signals and "Available now" in signals


# ---------------------------------------------------------------- database


def _item(**over):
    item = {"id": 1, "channel": "buy", "url": "u", "address": "A Street, Hoole", "lat": 53.199, "lon": -2.8715,
            "property_type": "Terraced", "bedrooms": 3, "bathrooms": 1, "price": 300000, "price_qualifier": "",
            "tenure": None, "agent": "x", "summary": "", "key_features": [], "image_url": None, "size_sqm": 90.0,
            "listed_on": "2026-12-01", "rm_reduced_on": None, "let_available": None,
            "students": False, "auction": False}
    return {**item, **over}


def test_listing_lifecycle(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    assert db.upsert_from_search(conn, _item(), "2026-12-01") == "new"
    assert db.upsert_from_search(conn, _item(), "2026-12-02") == "seen"
    conn.execute("UPDATE listings SET detail_fetched_at = '2026-12-02'")
    assert db.upsert_from_search(conn, _item(price=290000), "2026-12-08") == "price_change"
    assert db.price_changes(conn)[1] == [("2026-12-01", 300000), ("2026-12-08", 290000)]
    row = conn.execute("SELECT * FROM listings").fetchone()
    assert row["first_seen"] == "2026-12-01" and row["last_seen"] == "2026-12-08"
    assert row["detail_fetched_at"] is None  # a price change re-reads the property page

    assert db.mark_removed(conn, "buy", set(), "2026-12-09") == [1]
    assert conn.execute("SELECT status FROM listings").fetchone()[0] == "removed"
    assert db.upsert_from_search(conn, _item(price=290000), "2026-12-15") == "relisted"
    assert conn.execute("SELECT status, removed_on FROM listings").fetchone()[:] == ("active", None)


def test_rescore_ranks_and_skips_rejected(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.upsert_from_search(conn, _item(id=1, price=300000), "2026-12-01")
    db.upsert_from_search(conn, _item(id=2, price=240000), "2026-12-01")
    db.upsert_from_search(conn, _item(id=3, price=200000), "2026-12-01")
    cfg = {"areas": AREAS, "buy": BUY_CFG, "rent": RENT_CFG}
    pipeline.rescore(conn, cfg, TODAY, {3: {"status": "rejected"}})
    ranks = dict(conn.execute("SELECT id, rank FROM listings").fetchall())
    assert ranks == {2: 1, 1: 2, 3: None}
    assert conn.execute("SELECT COUNT(*) FROM score_history").fetchone()[0] == 3


def test_keep_filters():
    cfg = {"max_price": 1250, "exclude_auctions": True}
    assert pipeline.keep(_item(price=1200), cfg)
    assert not pipeline.keep(_item(price=1200, students=True), cfg)
    assert not pipeline.keep(_item(price=1200, property_type="House Share"), cfg)
    assert not pipeline.keep(_item(price=1200, auction=True), cfg)
    assert not pipeline.keep(_item(price=1400), cfg)


def test_freehold_only_drops_known_leasehold_but_keeps_unstated(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.upsert_from_search(conn, _item(id=1, tenure="FREEHOLD"), "2026-12-01")
    db.upsert_from_search(conn, _item(id=2, tenure="LEASEHOLD"), "2026-12-01")
    db.upsert_from_search(conn, _item(id=3, tenure="SHARE_OF_FREEHOLD"), "2026-12-01")
    db.upsert_from_search(conn, _item(id=4, tenure=None), "2026-12-01")
    db.upsert_from_search(conn, _item(id=5, tenure="LEASEHOLD", channel="rent", price=1200), "2026-12-01")
    cfg = {"areas": AREAS, "buy": {**BUY_CFG, "freehold_only": True}, "rent": RENT_CFG}

    pipeline.rescore(conn, cfg, TODAY, {})
    excluded = dict(conn.execute("SELECT id, excluded FROM listings").fetchall())
    assert excluded == {1: None, 2: "not freehold", 3: "not freehold", 4: None, 5: None}
    assert dict(conn.execute("SELECT id, rank IS NOT NULL FROM listings WHERE channel = 'buy'").fetchall()) == {
        1: 1, 2: 0, 3: 0, 4: 1}

    # Turning the rule off brings them back.
    cfg["buy"]["freehold_only"] = False
    pipeline.rescore(conn, cfg, TODAY, {})
    assert conn.execute("SELECT COUNT(*) FROM listings WHERE excluded IS NOT NULL").fetchone()[0] == 0


# ---------------------------------------------------------------- sold prices


@pytest.mark.parametrize("subtype,expected", [
    ("Semi-Detached", "S"), ("Detached", "D"), ("End of Terrace", "T"), ("Town House", "T"),
    ("Link Detached House", "D"), ("House", None), (None, None),
])
def test_type_code(subtype, expected):
    assert sold.type_code(subtype) == expected


def test_outcode():
    assert sold.outcode("CH3 5SJ") == "CH3"
    assert sold.outcode(None, "Richards Croft, Great Boughton, CH3") == "CH3"
    assert sold.outcode(None, "Louise Street, Chester, CH1 4HP") == "CH1"
    assert sold.outcode(None, "Durham Road, Chester") is None


def _sale(i, price, street="HOOLE LANE", postcode="CH2 3AA", kind="S", tenure="F", area="Hoole", on="2025-06-01"):
    return {"id": f"s{i}", "price": price, "sold_on": on, "postcode": postcode, "property_type": kind,
            "tenure": tenure, "street": street, "area": area}


def test_sold_context_uses_street_and_area_sales():
    sales = [_sale(i, 300000 + i * 10000) for i in range(5)] + [
        _sale(9, 150000, tenure="L"), _sale(10, 900000, kind="F"), _sale(11, 250000, street="OTHER ROAD", kind="T")]
    comps = sold.build_comparables(sales, freehold_only=True)
    row = {"address": "Hoole Lane, Hoole, Chester", "postcode": "CH2 3AB", "property_type": "Semi-Detached",
           "area": "Hoole", "price": 352000}
    columns, signals = sold.sold_context(row, comps)
    assert columns == {"street_sales": 5, "street_median": 320000, "area_sold_median": 320000, "area_sold_n": 5}
    assert signals == ["5 sold on this street since 2025: £300,000 to £340,000",
                       "Asking is 10% above the median sold semi-detached in Hoole (£320,000, 5 sales since 2025)"]
    # A terrace here has too few area sales to compare, and nothing on its street.
    assert sold.sold_context({**row, "address": "New Street, Hoole", "property_type": "Terraced"}, comps)[1] == []


def test_match_sales_finds_what_a_removed_listing_sold_for(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i, tenure in ((1, "FREEHOLD"), (2, "FREEHOLD")):
        db.upsert_from_search(conn, _item(id=i, price=300000, property_type="Semi-Detached"), "2026-01-10")
    conn.execute("UPDATE listings SET postcode = 'CH2 3AA', listed_on = '2026-01-05'")
    conn.execute("UPDATE listings SET status = 'removed' WHERE id = 1")
    conn.executemany(
        "INSERT INTO sold_prices (id, price, sold_on, postcode, property_type, tenure) VALUES (?, ?, ?, ?, ?, 'F')",
        [("before", 295000, "2025-12-01", "CH2 3AA", "S"),     # sold before it was listed
         ("wrong-type", 298000, "2026-04-01", "CH2 3AA", "T"),
         ("too-cheap", 200000, "2026-04-01", "CH2 3AA", "S"),
         ("elsewhere", 290000, "2026-04-01", "CH2 9ZZ", "S"),
         ("the-one", 288000, "2026-04-20", "CH2 3AA", "S")])
    assert sold.match_sales(conn, date(2026, 6, 1)) == 1
    row = conn.execute("SELECT sold_id, sold_price, sold_on, sold_match, sold_matched_on FROM listings WHERE id = 1").fetchone()
    assert row[:] == ("the-one", 288000, "2026-04-20", "only sale in the postcode", "2026-06-01")
    assert conn.execute("SELECT sold_price FROM listings WHERE id = 2").fetchone()[0] is None  # still on the market
    assert sold.match_sales(conn, date(2026, 6, 2)) == 0  # already matched


def test_connect_upgrades_an_older_database(tmp_path):
    path = tmp_path / "old.db"
    conn = db.connect(path)
    conn.execute("ALTER TABLE listings DROP COLUMN sold_price")
    conn.commit(); conn.close()
    assert "sold_price" in {r["name"] for r in db.connect(path).execute("PRAGMA table_info(listings)")}


# ---------------------------------------------------------------- the offer


@pytest.mark.parametrize("price,ratio,leverage,expected,why", [
    (300000, 1.0, 0.3, 290000, "typical discount only"),
    (300000, 0.8, 0.1, 309000, "cheap and fresh: over asking"),      # -3.5 +4.0 +2.4 = +2.9%
    (300000, 1.3, 1.0, 264000, "dear and stale: floor of 12% under"),
    (300000, 0.5, 0.0, 312000, "very cheap with no leverage: 4.1% over"),  # -3.5 +4.0 +3.6
    (448000, 0.8, 0.1, 450000, "over-asking offer held at the LISA cap"),
])
def test_recommend_offer(price, ratio, leverage, expected, why):
    offer, pct, _, _ = scoring.recommend_offer(price, ratio, 1.0, leverage, BUY_CFG)
    assert offer == expected, why
    assert pct == pytest.approx(expected / price - 1)


def test_offer_line_wording():
    assert scoring.offer_line(300000, 0.001, ["a"], []) == "Offer the asking price, £300,000. Pulls it down: a."
    assert scoring.offer_line(306000, 0.02, ["a"], ["b", "c"]) == (
        "Offer £306,000, 2.0% over asking. Pulls it down: a. Pulls it up: b; c.")


def test_typical_discount_comes_from_our_own_sales_once_there_are_enough(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    cfg = {"buy": {**BUY_CFG, "typical_discount": 0.035}}
    for i in range(10):
        db.upsert_from_search(conn, _item(id=i, price=300000), "2026-01-01")
    conn.execute("UPDATE listings SET sold_price = 294000 WHERE id < 9")   # nine sales: not enough yet
    assert pipeline.buy_config(conn, cfg)["typical_discount"] == 0.035
    conn.execute("UPDATE listings SET sold_price = 294000")
    calibrated = pipeline.buy_config(conn, cfg)
    assert calibrated["typical_discount"] == pytest.approx(0.02)
    assert calibrated["typical_source"] == "the 10 tracked houses that sold went 2.0% under asking"


def test_connect_drops_the_columns_the_offer_replaced(tmp_path):
    path = tmp_path / "old.db"
    conn = db.connect(path)
    conn.execute("ALTER TABLE listings ADD COLUMN target_price INTEGER")
    conn.commit(); conn.close()
    columns = {r["name"] for r in db.connect(path).execute("PRAGMA table_info(listings)")}
    assert "target_price" not in columns and "offer_price" in columns


# ---------------------------------------------------------------- market conditions


def test_monthly_payment():
    assert market.monthly_payment(300000, 90, 5.55, 30) == pytest.approx(1541.5, abs=1)
    assert market.monthly_payment(300000, 90, 0, 30) == pytest.approx(750)


def test_band_reads_either_direction():
    assert [market._band(v, 0.35, 0.20) for v in (0.4, 0.3, 0.1)] == [1, 0, -1]      # higher favours buyers
    assert [market._band(v, -0.15, 0.15) for v in (-0.3, 0.0, 0.39)] == [1, 0, -1]   # lower favours buyers


def test_assess_reads_rates_prices_and_the_tracked_market(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    conn.executemany("INSERT INTO market_series VALUES (?, ?, ?)", [
        ("fix_2yr", "2026-08", 5.16), ("fix_2yr", "2026-09", 5.37), ("fix_2yr", "2026-10", 5.60),
        ("fix_2yr", "2026-11", 5.55), ("fix_5yr", "2026-11", 5.34),
        ("bank_rate", "2024-01-02", 3.75), ("bank_rate", "2026-11-05", 4.0),
        ("hpi_annual_change", "2026-10", 0.4), ("hpi_average_price", "2026-10", 271340)])
    for i, (listed, reduced) in enumerate([("2026-06-01", "2026-10-01"), ("2026-09-01", None), ("2026-12-20", None)]):
        db.upsert_from_search(conn, _item(id=i, listed_on=listed, rm_reduced_on=reduced), "2026-12-29")
    market.snapshot(conn, TODAY)
    snap = conn.execute("SELECT * FROM market_snapshots WHERE channel = 'buy'").fetchone()
    assert (snap["on_market"], snap["reduced_share"], snap["median_days"], snap["new_7d"]) == (3, 0.333, 119, None)

    result = market.assess(conn, {"market": {"mortgage": {"ltv": 90, "term_years": 30, "example_price": 300000}}}, TODAY)
    by_key = {i["key"]: i for i in result["indicators"]}
    assert by_key["fix_2yr"]["value"] == "5.55%" and by_key["fix_2yr"]["reading"] == market.SELLER
    assert by_key["fix_2yr"]["note"].startswith("up 0.39 points in three months (Nov 2026")
    assert by_key["payment"]["value"] == "£1,542" and by_key["payment"]["note"].startswith("£66 a month more")
    assert by_key["bank_rate"]["note"] == "raised from 3.75% on 5 Nov 2026"
    assert by_key["hpi"]["reading"] == market.BUYER          # prices flat
    assert by_key["reduced"]["reading"] == market.NEUTRAL    # a third reduced
    assert by_key["days"]["reading"] == market.BUYER         # 119 days
    assert by_key["stock"]["reading"] is None and by_key["sold_gap"]["reading"] is None
    assert (result["for_buyers"], result["for_sellers"], result["neutral"]) == (2, 1, 1)
    assert result["verdict"] == "Conditions are mixed"


# ---------------------------------------------------------------- dashboard


def test_dashboard_builds_one_self_contained_file(tmp_path):
    for name in dashboard.DATASETS:
        (tmp_path / f"{name}.csv").write_text("id,address\n1,\"A </script> Street\"\n")
    out = dashboard.build(tmp_path, tmp_path / "out" / "dashboard.html", TODAY)
    html = out.read_text()
    assert "__DATA__" not in html and "__D3__" not in html and "__PAGE__" not in html and "__BUILT__" not in html
    assert "Built 29 December 2026" in html and "d3js.org" in html
    assert "A <\\/script> Street" in html                    # data cannot close its own script tag
    assert "<script>(function () {" in html                   # each page script gets its own scope
    assert html.count("<script") == html.count("</script>")


# ---------------------------------------------------------------- private settings, streets and preferences


ENV = """# a comment
SEARCH_LOCATION="REGION^1"
SEARCH_RADIUS_MILES=0
BUY_MAX_PRICE=250000
RENT_MAX_PRICE=900
MORTGAGE_EXAMPLE_PRICE=200000
AREA_DEFAULT_RATING=5
AREA_RATINGS="Hoole:8, Curzon Park:6.5"
"""


@pytest.fixture
def clean_env(monkeypatch):
    names = [*settings.PRIVATE, "AREA_RATINGS"]
    for name in names:
        monkeypatch.setenv(name, "")  # so monkeypatch also undoes what load() sets


def _load(tmp_path, text):
    (tmp_path / ".env").write_text(text)
    return settings.load(settings.Path(__file__).parent.parent / "config.yaml", tmp_path / ".env")


def test_private_settings_come_from_env(tmp_path, clean_env):
    cfg = _load(tmp_path, ENV + "PREFER_TYPE=detached\nPREFER_BEDROOMS=3\n")
    ratings = {a["name"]: a["rating"] for a in cfg["areas"]["list"]}
    assert cfg["buy"]["max_price"] == 250000 and cfg["rent"]["max_price"] == 900
    assert cfg["location"] == {"identifier": "REGION^1", "radius_miles": 0}
    assert cfg["buy"]["prefer"] == {"property_type": "detached", "bedrooms": 3}
    assert ratings["Hoole"] == 8 and ratings["Curzon Park"] == 6.5 and ratings["Newton"] == 5


def test_preferences_are_optional(tmp_path, clean_env):
    assert "prefer" not in _load(tmp_path, ENV)["buy"]


@pytest.mark.parametrize("old,new,named", [
    ("BUY_MAX_PRICE=250000", "", "BUY_MAX_PRICE"),
    ("BUY_MAX_PRICE=250000", "BUY_MAX_PRICE=98k", "BUY_MAX_PRICE"),
    ("Hoole:8", "Hoole:98", "AREA_RATINGS"),
    ("Hoole:8", "Hool98:8", "AREA_RATINGS"),
])
def test_bad_settings_are_named_but_never_printed(tmp_path, clean_env, old, new, named):
    with pytest.raises(settings.SettingsError) as error:
        _load(tmp_path, ENV.replace(old, new))
    assert named in str(error.value) and "98" not in str(error.value)


def test_public_files_hold_no_private_settings():
    root = settings.Path(__file__).parent.parent
    config = settings.yaml.safe_load((root / "config.yaml").read_text())
    assert "max_price" not in config["buy"] and "max_price" not in config["rent"] and "location" not in config
    assert not any("rating" in a for a in config["areas"]["list"])


def test_street_rule_beats_the_label_but_not_a_namesake_elsewhere():
    areas = {"default_rating": 5, "list": [
        {"name": "Curzon Park", "rating": 9, "lat": 53.1815, "lon": -2.9075, "radius_km": 0.6},
        {"name": "Saltney", "rating": 4, "lat": 53.177, "lon": -2.94, "radius_km": 1.0, "streets": ["Mount Pleasant"]}]}
    for address in ("Mount Pleasant, Chester, CH4", "48 Mount Pleasant Curzon Park Chester CH4 8BW"):
        assert scoring.assign_area(address, 53.18, -2.915, areas) == ("Saltney", 4)
    assert scoring.assign_area("Lansdowne Grove, Chester", 53.18, -2.913, areas)[0] == "Curzon Park"
    assert scoring.assign_area("Mount Pleasant, Elton", 53.276, -2.819, areas)[0] == "Other"


@pytest.mark.parametrize("kind,beds,expected", [
    ("Detached", 3, 1.0), ("Link Detached House", 3, 1.0), ("Detached", 4, 1.0), ("Detached", 2, 0.75), ("Semi-Detached", 3, 0.5),
    ("Terraced", 2, 0.25), ("Terraced", 6, 0.5), ("Terraced", 1, 0.0), (None, None, 0.0),
])
def test_preference_score(kind, beds, expected):
    prefer = {"property_type": "detached", "bedrooms": 3}
    assert scoring.preference_score({"property_type": kind, "bedrooms": beds}, prefer) == expected
    assert scoring.preference_score({"property_type": kind, "bedrooms": beds}, {}) == 0.5


def test_preference_moves_the_score_without_ruling_out():
    cfg = {**BUY_CFG, "prefer": {"property_type": "detached", "bedrooms": 3},
           "weights": {"area": 0.255, "value": 0.255, "negotiability": 0.2125, "lisa": 0.1275, "preference": 0.15}}
    match = scoring.score_buy(buy_row(property_type="Detached"), BENCH, cfg, TODAY, [])
    miss = scoring.score_buy(buy_row(property_type="Terraced"), BENCH, cfg, TODAY, [])
    assert match["score"] - miss["score"] == pytest.approx(7.5, abs=0.11) and miss["score"] > 50
    assert match["offer_price"] == miss["offer_price"]


def test_sweet_spot_leads_but_a_weak_match_does_not():
    root = settings.Path(__file__).parent.parent
    cfg = {**settings.yaml.safe_load((root / "config.yaml").read_text())["buy"],
           "prefer": {"property_type": "detached", "bedrooms": 3}}
    score = lambda **over: scoring.score_buy(buy_row(**over), BENCH, cfg, TODAY, [])["score"]
    good_semi = score(property_type="Semi-Detached", price=340000)
    assert score(property_type="Detached") > good_semi             # a level match beats a cheaper semi
    assert score(property_type="Detached", price=495000, area_rating=3) < good_semi


# ---------------------------------------------------------------- condition


REPAIR = {"good": 8, "repair_per_sqm": 80}
PHOTOS = [f"https://media.rightmove.co.uk/{n}.jpeg" for n in range(4)]
ANSWER = {"kitchen": 2, "bathroom": 4, "decor": 2, "exterior": 4, "why": "Old kitchen.\n Stained carpets.", "epc": "E",
          "land": 4, "acres": None, "land_why": "An ordinary garden."}


def test_detail_keeps_the_photos_plans_chart_and_whole_description():
    detail = rightmove.parse_detail({"propertyData": {
        "images": [{"url": "full.jpg", "resizedImageUrls": {"size656x437": "mid.jpg"}}, {"url": "only.jpg"}],
        "floorplans": [{"url": "plan.jpg"}], "epcGraphs": [{"url": "epc.png"}], "text": {"description": "x" * 5000}}})
    assert json.loads(detail["photo_urls"]) == ["mid.jpg", "only.jpg"]
    assert json.loads(detail["floorplan_urls"]) == ["plan.jpg"] and detail["epc_url"] == "epc.png"
    assert len(detail["description"]) == 5000
    bare = rightmove.parse_detail({"propertyData": {}})
    assert bare["photo_urls"] == "[]" and bare["epc_url"] is None


def test_overall_condition_is_worked_out_from_the_parts_on_show():
    assert condition.overall({"kitchen": 10, "bathroom": 10, "decor": 10, "exterior": 10}) == 10
    assert condition.overall(ANSWER) == 2.9
    assert condition.overall({"kitchen": 4, "bathroom": None, "decor": 8, "exterior": None}) == 5.8
    assert condition.overall({"kitchen": None, "bathroom": None, "decor": None, "exterior": 9}) is None


@pytest.mark.parametrize("bad", [None, "text", {**ANSWER, "kitchen": 11}, {**ANSWER, "decor": "good"}, {**ANSWER, "decor": True}])
def test_a_malformed_rating_is_refused(bad):
    with pytest.raises(condition.RatingError):
        condition.check(bad)


def test_photo_key_follows_the_photos_not_their_order():
    assert condition.photo_key(PHOTOS) == condition.photo_key(PHOTOS[::-1]) != condition.photo_key(PHOTOS[:3])


def test_images_only_come_from_rightmoves_photo_server(monkeypatch):
    monkeypatch.setattr(condition.requests, "get", lambda *a, **k: pytest.fail("fetched"))
    for url in ("http://media.rightmove.co.uk/a.jpg", "https://media.rightmove.co.uk.evil.example/a.jpg", "file:///etc/hosts"):
        assert condition.fetch_image(url) is None


def test_claude_output_is_read_and_limits_stop_the_run():
    line = lambda **e: json.dumps({"type": "result", **e})
    assert condition.parse_stream("noise\n" + line(structured_output=ANSWER, total_cost_usd=0.02)) == (ANSWER, 0.02)
    with pytest.raises(condition.StopRating):
        condition.parse_stream(line(is_error=True, result="Claude usage limit reached"))
    with pytest.raises(condition.RatingError):
        condition.parse_stream(line(is_error=True, result="something else"))


def test_repair_cost_needs_a_rating_and_a_size():
    sizes = {3: 90, None: 110}
    assert scoring.repair_cost(buy_row(condition=3), sizes, REPAIR) == 40000
    assert scoring.repair_cost(buy_row(condition=3, size_sqm=None), sizes, REPAIR) == 36000
    assert scoring.repair_cost(buy_row(condition=9), sizes, REPAIR) == 0
    assert scoring.repair_cost(buy_row(), sizes, REPAIR) is None
    assert scoring.repair_cost(buy_row(condition=3, size_sqm=None), {}, REPAIR) is None


def test_a_run_down_house_loses_its_price_advantage():
    cfg = {**BUY_CFG, "weights": {"area": 0.25, "value": 0.25, "negotiability": 0.2, "lisa": 0.15, "condition": 0.15}}
    def score(rating, **over):
        row = buy_row(price=340000, condition=rating, condition_why="Seen in photos.", **over)
        row["repair_cost"] = scoring.repair_cost(row, {}, REPAIR)
        return scoring.score_buy(row, BENCH, cfg, TODAY, [])
    good, unrated, wreck = score(8), score(None), score(2, description="In need of modernisation")
    assert good["score"] > unrated["score"] > wreck["score"]
    assert wreck["score_value"] < good["score_value"] and wreck["offer_price"] < good["offer_price"]
    assert wreck["price_per_sqm"] == good["price_per_sqm"] == 3400        # the asking figure stays as listed
    assert wreck["score_negotiability"] == good["score_negotiability"]    # the work is not counted twice
    assert "Condition 2/10 from the photos: Seen in photos;" in "; ".join(json.loads(wreck["signals"]))
    assert "about £48,000 of work added" in wreck["signals"].encode().decode("unicode_escape")
    assert "Condition not rated yet" in unrated["signals"] and unrated["score_condition"] is None


def _rated_db(tmp_path, n=3):
    conn = db.connect(tmp_path / "t.db")
    for i in range(1, n + 1):
        db.upsert_from_search(conn, _item(id=i), "2026-12-29")
        conn.execute("UPDATE listings SET photo_urls = ?, rank = ? WHERE id = ?", (json.dumps(PHOTOS), i, i))
    return conn


def _image(url):
    return {"type": "image", "source": {"url": url}}


def test_each_house_is_rated_once_until_its_photos_change(tmp_path):
    conn = _rated_db(tmp_path)
    run = lambda **k: condition.rate(conn, {}, "2026-12-29", ask=lambda content, model: (ANSWER, 0.01), fetch=_image, **k)
    assert run(limit=2)["rated"] == 2
    assert [r["id"] for r in condition.to_rate(conn)] == [3]   # best ranked went first
    assert run()["rated"] == 1 and run()["to_rate"] == 0
    row = conn.execute("SELECT * FROM listings WHERE id = 1").fetchone()
    assert row["condition"] == 2.9 and row["epc_rating"] == "E" and row["condition_why"] == "Old kitchen. Stained carpets."
    conn.execute("UPDATE listings SET photo_urls = ? WHERE id = 2", (json.dumps(PHOTOS[:2]),))
    assert [r["id"] for r in condition.to_rate(conn)] == [2]


def test_one_bad_answer_is_retried_and_a_failure_does_not_stop_the_rest(tmp_path):
    conn = _rated_db(tmp_path, 2)
    calls = []
    def ask(content, model):
        calls.append(1)
        return (None if len(calls) in (1, 3, 4) else ANSWER), 0.01
    out = condition.rate(conn, {"condition": {"parallel": 1}}, "2026-12-29", ask=ask, fetch=_image)
    assert out["rated"] == 1 and out["failed"] == 1 and len(calls) == 4


def test_a_usage_limit_stops_the_run_and_leaves_houses_unrated(tmp_path):
    conn = _rated_db(tmp_path)
    def ask(content, model):
        raise condition.StopRating("usage limit")
    out = condition.rate(conn, {"condition": {"parallel": 1}}, "2026-12-29", ask=ask, fetch=_image)
    assert out["rated"] == 0 and out["stopped"] and len(condition.to_rate(conn)) == 3


def test_a_house_whose_photos_mostly_fail_is_not_rated():
    row = {"photo_urls": json.dumps(PHOTOS)}
    with pytest.raises(condition.RatingError):
        condition.build_message(row, lambda url: _image(url) if url == PHOTOS[0] else None)


# ---------------------------------------------------------------- semi-detached and land


def test_several_preferred_types_count_the_same():
    prefer = {"property_type": "detached, semi-detached", "bedrooms": 3}
    score = lambda kind: scoring.preference_score({"property_type": kind, "bedrooms": 3}, prefer)
    assert score("Detached") == score("Semi-Detached") == score("Link Detached House") == 1.0
    assert score("Terraced") == score(None) == 0.5
    assert scoring.preference_score({"property_type": "Detached", "bedrooms": 3}, {"property_type": "semi-detached"}) == 0.0


LAND_CFG = {"radius_miles": 10, "keywords": ["acre", "paddock"], "min_score": 6, "centre": [53.19, -2.89], "far_miles": 15,
            "weights": {"land": 0.45, "closeness": 0.2, "condition": 0.15, "preference": 0.1, "lisa": 0.1}}
LAND_ANSWER = {**ANSWER, "land": 8, "acres": 1.2, "land_why": "A paddock and orchard."}


class FakeSearch:
    """Serves keyword results: {word: [pages of (id, matched)]}."""
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None):
        self.calls.append((params["keywords"], params["index"]))
        assert params["sortType"] == 18 and params["radius"] == 10
        page = self.pages.get(params["keywords"], [])[params["index"] // 24:][:1]
        props = [{"id": i, "bedrooms": 3, "keywordMatchType": "full" if hit else "no_match"} for i, hit in (page or [[]])[0]]
        body = {"props": {"pageProps": {"searchResults": {"properties": props}}}}
        return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(body)}</script>'


def test_keyword_search_keeps_matches_and_stops_after_the_last():
    client = FakeSearch({"acre": [[(9, False), (1, True), (2, True)], [(2, True), (8, False)], [(7, True)]],
                         "paddock": [[(2, True), (8, False)]]})
    found = rightmove.fetch_keywords(client, {"identifier": "X", "radius_miles": 10}, {**LAND_CFG, "max_price": 1})
    assert {r["id"]: r["land_words"] for r in found} == {1: ["acre"], 2: ["acre", "paddock"]}
    assert client.calls == [("acre", 0), ("acre", 24), ("paddock", 0)]


def test_land_search_leaves_tracked_houses_alone_and_never_reads_silence_as_sold(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.upsert_from_search(conn, _item(id=1), "2026-12-29")
    cfg = {"location": {"identifier": "X", "radius_miles": 0}, "buy": {**BUY_CFG, "max_price": 500000}, "land": LAND_CFG}
    found, expected = pipeline.search(conn, FakeSearch({"acre": [[(1, True), (2, True)]]}), "land", cfg)
    assert [r["id"] for r in found] == [2] and len(found) >= 0.8 * expected
    found, expected = pipeline.search(conn, FakeSearch({}), "land", cfg)
    assert found == [] and not len(found) >= 0.8 * expected


def test_bare_plots_are_not_houses():
    assert not pipeline.keep(_item(property_type="Plot"), {"max_price": 10**6})
    assert pipeline.keep(_item(property_type="Farm House"), {"max_price": 10**6})


def test_land_answer_is_checked():
    out = condition.check(LAND_ANSWER)
    assert (out["land"], out["acres"], out["land_why"]) == (8, 1.2, "A paddock and orchard.")
    assert condition.check({**LAND_ANSWER, "acres": 0})["acres"] is None
    with pytest.raises(condition.RatingError):
        condition.check({**LAND_ANSWER, "land": 12})


def test_a_wreck_cannot_ride_its_area_and_type_to_the_top():
    root = settings.Path(__file__).parent.parent
    config = settings.yaml.safe_load((root / "config.yaml").read_text())
    cfg = {**config["buy"], "condition": config["condition"], "prefer": {"property_type": "detached,semi-detached", "bedrooms": 3}}
    def score(rating, **over):
        row = buy_row(property_type="Semi-Detached", condition=rating, **over)
        row["repair_cost"] = scoring.repair_cost(row, {}, config["condition"])
        return scoring.score_buy(row, BENCH, cfg, TODAY, [])
    assert score(3.9, price=300000)["score"] < score(6.5, price=380000, area_rating=7)["score"]
    assert "Run down: 11 points off" in score(3.9)["signals"]
    assert "Run down" not in score(5)["signals"] + score(None)["signals"]


@pytest.mark.parametrize("land,acres,expected", [
    (10, 0.61, 8), (9, 0.36, 7), (6, 0.10, 5), (10, 2, 10), (4, 5, 4), (9, None, 9), (None, 1, None), (10, 0.01, 4)])
def test_a_stated_acreage_caps_the_land_score(land, acres, expected):
    assert condition.cap_land(land, acres) == expected


def _land_row(**over):
    return buy_row(land=8, land_acres=1.2, land_why="A paddock.", lat=53.19, lon=-2.89, condition=6, **over)


def test_land_score_rewards_land_and_closeness():
    score = lambda **over: scoring.score_land({**_land_row(), **over}, LAND_CFG, BUY_CFG, TODAY, [])
    base = score()
    assert base["miles"] == 0 and base["land_score"] == pytest.approx(100 * (.45 * .8 + .2 + .15 * .6 + .1 * .5 + .1), abs=0.1)
    assert score(land=10)["land_score"] > base["land_score"] > score(lat=53.30)["land_score"]
    assert score(description="Cash buyers only")["land_score"] == pytest.approx(base["land_score"] - 30, abs=0.1)
    assert json.loads(base["land_signals"])[0] == base["offer_why"] and "1.2 acres" in base["land_signals"]
    assert score(lat=None)["miles"] is None


def test_auctions_join_the_land_list_labelled_and_without_an_offer(tmp_path):
    root = settings.Path(__file__).parent.parent
    config = settings.yaml.safe_load((root / "config.yaml").read_text())
    config["buy"]["max_price"] = 500000
    lot = _item(id=1, channel="land", auction=True)
    assert pipeline.keep(lot, pipeline.land_config(config)) and not pipeline.keep(lot, config["buy"])
    conn = db.connect(tmp_path / "t.db")
    db.upsert_from_search(conn, lot, "2026-12-29")
    assert conn.execute("SELECT auction FROM listings").fetchone()[0] == 1
    out = scoring.score_land({**_land_row(), "auction": 1}, LAND_CFG, BUY_CFG, TODAY, [])
    assert out["offer_price"] is None and json.loads(out["land_signals"])[0].startswith("For sale by auction")


def test_land_list_takes_rated_houses_from_both_searches(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i, channel in ((1, "buy"), (2, "land"), (3, "land"), (4, "land"), (5, "land")):
        db.upsert_from_search(conn, _item(id=i, channel=channel, lat=53.19, lon=-2.89), "2026-12-29")
    conn.executemany("UPDATE listings SET land = ? WHERE id = ?", [(7, 1), (9, 2), (3, 3), (8, 5)])   # 4 is not rated
    cfg = {"areas": AREAS, "buy": BUY_CFG, "rent": RENT_CFG, "land": LAND_CFG}
    pipeline.rescore(conn, cfg, TODAY, {5: {"status": "rejected"}})
    rows = {r["id"]: r for r in report.load_land(conn, {}, 6)}
    assert {i: r["rank"] for i, r in rows.items()} == {2: 1, 1: 2, 5: None}
    main = conn.execute("SELECT * FROM listings WHERE id = 1").fetchone()
    assert main["rank"] == 1 and json.loads(main["land_signals"])[0] == main["offer_why"]   # one house, one offer
    assert conn.execute("SELECT rank FROM listings WHERE id = 2").fetchone()[0] is None       # not in the main ranking
    report.export_land_csv(conn, {}, 6, tmp_path)
    assert (tmp_path / "land.csv").read_text().count("\n") == 4


def test_dashboard_builds_before_there_is_any_land_data(tmp_path):
    for name in dashboard.DATASETS:
        if name != "land":
            (tmp_path / f"{name}.csv").write_text("id,address\n")
    assert '"land": ""' in dashboard.build(tmp_path, tmp_path / "d.html", TODAY).read_text()


def test_login_check_raises_when_claude_cannot_be_reached(monkeypatch):
    condition.check_login("m", run=lambda *a: (None, 0.0))
    monkeypatch.setenv("CLAUDE_BIN", "/nonexistent/claude")
    with pytest.raises(condition.StopRating):
        condition.check_login("m")


def test_email_has_a_land_section_with_its_own_scores(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i, land, auction in ((1, 9, False), (2, 8, True), (3, 2, False)):
        db.upsert_from_search(conn, _item(id=i, channel="land", lat=53.19, lon=-2.89, auction=auction), "2026-12-29")
        conn.execute("UPDATE listings SET land = ?, land_acres = 1.5, condition = 6 WHERE id = ?", (land, i))
    weights = {**BUY_CFG["weights"], "preference": 0, "condition": 0, "space": 0, "schools": 0}
    cfg = {"areas": AREAS, "buy": {**BUY_CFG, "weights": weights}, "rent": RENT_CFG, "land": LAND_CFG}
    pipeline.rescore(conn, cfg, TODAY, {})
    digest = report.build_digest(conn, cfg, {}, TODAY)
    assert [r["id"] for r in digest["land"]["new"]] == [1, 2] and digest["buy"]["new"] == []
    html = report.render(digest)[1]
    assert "Farms and houses with land" in html and "1.5 acres" in html and "For sale by auction" in html


# ---------------------------------------------------------------- schools


def square(name, west, south, size=0.02, hole=None):
    ring = [[west, south], [west + size, south], [west + size, south + size], [west, south + size], [west, south]]
    return {"properties": {"SCHOOL": name}, "geometry": {"type": "MultiPolygon", "coordinates": [[ring, *([hole] if hole else [])]]}}


def school(phase, name, results="5.0", church="0", **over):
    return {"phase": phase, "catchment": name, "school": name, "urn": "1", "church": church, "results": results,
            "ofsted": "Good", "ofsted_on": "2025-02-04", **over}


CENTRE = [53.19, -2.89]
CATCHMENTS = {
    "primary": schools.parse_catchments([square("Hill Primary", -2.90, 53.18), square("St Ann CE", -2.89, 53.18)], CENTRE, 20),
    "secondary": schools.parse_catchments([square("Shared Area: North High/South High", -2.90, 53.18)], CENTRE, 20),
}
SCHOOLS = {(s["phase"], s["catchment"]): s for s in (
    school("primary", "Hill Primary", "6.0"), school("primary", "St Ann CE", "9.0", church="1"),
    school("secondary", "North High", "4.0"), school("secondary", "South High", "8.0"))}


def test_catchments_overlap_have_holes_and_stop_at_the_search_area():
    hole = [[-2.895, 53.185], [-2.885, 53.185], [-2.885, 53.195], [-2.895, 53.195], [-2.895, 53.185]]
    found = schools.parse_catchments([square("  A   School ", -2.90, 53.18, hole=hole), square("Far", -1.0, 53.18)], CENTRE, 20)
    assert [c["name"] for c in found] == ["A School"]
    assert schools.find(found, 53.182, -2.898) == ["A School"] and schools.find(found, 53.19, -2.89) == []
    assert schools.find(CATCHMENTS["primary"], 53.19, -2.885) == ["Hill Primary", "St Ann CE"]
    with pytest.raises(ValueError):
        schools.parse_catchments([square("Far", -1.0, 53.18)], CENTRE, 20)


def test_a_house_gets_its_schools_and_the_better_one_counts_unless_it_is_a_church_school():
    both = schools.for_house(53.19, -2.885, CATCHMENTS, SCHOOLS)
    assert both["primary_school"] == "Hill Primary or St Ann CE" and both["primary_results"] == 6.0
    assert both["secondary_school"] == "North High or South High" and both["secondary_results"] == 8.0
    assert both["schools"] == 7.0 and "check its admission rules" in both["school_notes"]
    only_church = schools.for_house(53.19, -2.875, CATCHMENTS, SCHOOLS)
    assert only_church["primary_results"] == 9.0 and only_church["schools"] is None
    assert "No secondary catchment" in only_church["school_notes"]
    assert set(schools.for_house(53.0, -3.2, CATCHMENTS, SCHOOLS).values()) == {None}
    assert set(schools.for_house(None, None, CATCHMENTS, SCHOOLS).values()) == {None}


def test_a_new_school_without_results_leaves_the_figure_blank():
    table = {**SCHOOLS, ("primary", "New Primary"): school("primary", "New Primary", "", ofsted="", ofsted_on="")}
    shapes = {**CATCHMENTS, "primary": [*CATCHMENTS["primary"], schools.circle("New Primary", [53.19, -2.895], 0.3)]}
    house = schools.for_house(53.19, -2.895, shapes, table)
    assert house["primary_school"] == "Hill Primary or New Primary"
    assert house["primary_results"] is None and house["schools"] is None and house["secondary_results"] == 8.0
    assert "no results published yet. Not inspected" in house["school_notes"]


def test_a_house_by_a_boundary_is_flagged():
    edge = schools.for_house(53.19, -2.8999, CATCHMENTS, SCHOOLS)["school_notes"]
    assert "Very near the edge of the primary catchment" in edge
    assert "Very near" not in schools.for_house(53.19, -2.895, CATCHMENTS, SCHOOLS)["school_notes"]


def test_ofsted_outcome_is_the_newest_of_three_kinds_of_inspection():
    graded = {"Inspection start date of latest OEIF graded inspection": "20/11/2019", "Latest OEIF overall effectiveness": "2",
              "Latest OEIF quality of education": "2"}
    visit = {"Date of latest ungraded inspection": "30/04/2025", "Ungraded inspection overall outcome": "Standards maintained"}
    card = {"Inspection start date": "07/07/2026", "Achievement": "Needs attention", "Inclusion": "Strong standard",
            "Curriculum and teaching": "Needs attention", "Leadership and governance": "Expected standard"}
    assert schools.latest_ofsted(graded) == ("Good", date(2019, 11, 20))
    assert schools.latest_ofsted({**graded, **visit}) == ("Standards maintained (graded Good in 2019)", date(2025, 4, 30))
    assert schools.latest_ofsted({**graded, **visit, **card})[0] == (
        "needs attention for curriculum and teaching and achievement; strong standard for inclusion")
    assert schools.latest_ofsted({**graded, "Latest OEIF overall effectiveness": "Not judged"})[0] == "Good for quality of education"
    assert schools.latest_ofsted({"Inspection start date": "NULL", "Achievement": "NULL"}) == (None, None)


def ofsted_row(name, number, phase="Primary", **over):
    return {"School name": name, "LAESTAB": number, "URN": number, "Ofsted phase": phase, "Local authority": "Here",
            "Designated religious character": "None", **over}


def test_school_names_match_across_sources_without_guessing():
    rows = [ofsted_row("Frodsham CofE Primary School", "1"), ofsted_row("Frodsham Primary Academy", "2"),
            ofsted_row("Kingsley Community Primary School and Nursery", "3"), ofsted_row("Hill School", "4"),
            ofsted_row("Hill Academy", "5"), ofsted_row("Port College", "6", "Secondary")]
    found = lambda name, phase="primary", aliases={}: (schools.match(name, phase, rows, aliases) or {}).get("URN")
    assert found("Frodsham Church of England Primary School") == "1"
    assert found("Kingsley Community Primary School & Nursery School") == "3"
    assert found("Hill Primary School") is None  # two fit
    assert found("Old Name Academy", "secondary") is None
    assert found("Old Name Academy", "secondary", {"Old Name Academy": "Port College"}) == "6"


def test_results_are_ranked_against_mainstream_schools_in_england():
    inspected = [ofsted_row("Hill Primary School", "1", **{"Designated religious character": "Church of England"}),
                 ofsted_row("B", "2"), ofsted_row("C", "3"), ofsted_row("D", "4"), ofsted_row("Special", "5", "Special")]
    results = {"primary": {"1": [60, 70], "2": [40], "3": [50], "4": [90], "5": [0]}, "secondary": {}}
    rows = schools.build({"primary": CATCHMENTS["primary"][:1], "secondary": []}, inspected, results, {"authorities": ["Here"]})
    assert len(rows) == 1
    assert (rows[0]["results_percent"], rows[0]["results_years"], rows[0]["results"], rows[0]["church"]) == (65, 2, 5.0, 1)


class Answers:
    """A session that gives back canned JSON, whatever is asked."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def post(self, *args, **kwargs):
        answer = self.answers.pop(0)
        return type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: answer})()


def test_schools_are_placed_by_number_then_by_postcode():
    inspected = [ofsted_row("Mapped", "1", Postcode="CH1 1AA"), ofsted_row("Two Sites", "2", Postcode="CH1 1AB"),
                 ofsted_row("New", "3", Postcode="CH1 1AC"), ofsted_row("Far", "4", Postcode="CH1 1AD"),
                 ofsted_row("Lost", "5", Postcode="CH1 1AE"), ofsted_row("Special", "6", "Special", Postcode="CH1 1AA")]
    site = lambda number, lat, lon: {"tags": {"ref:edubase": number}, "center": {"lat": lat, "lon": lon}}
    osm = {"elements": [site("1", 53.19, -2.89), site("2", 53.25, -2.89), site("2", 53.20, -2.89), site("6", 53.19, -2.89)]}
    posted = {"CH1 1AA": (53.21, -2.89), "CH1 1AB": (53.201, -2.89), "CH1 1AC": (53.18, -2.88), "CH1 1AD": (52.0, -2.88)}
    postcodes = {"result": [{"query": q, "result": {"latitude": a, "longitude": o}} for q, (a, o) in posted.items()]
                 + [{"query": "CH1 1AE", "result": None}]}
    cfg = {"authorities": ["Here"], "centre": CENTRE, "radius_km": 20}
    assert schools.fetch_places(Answers(osm, postcodes), inspected, cfg) == {
        "1": (53.19, -2.89), "2": (53.20, -2.89), "3": (53.18, -2.88)}
    with pytest.raises(ValueError):
        schools.fetch_places(Answers({"elements": []}), inspected, cfg)


def test_a_school_with_no_catchment_is_marked_but_never_given_to_a_house(tmp_path):
    inspected = [ofsted_row("Hill Primary School", "1"),
                 ofsted_row("St Bede's Catholic Primary School", "2", **{"Designated religious character": "Roman Catholic"}),
                 ofsted_row("Elsewhere", "3")]
    shapes = {"primary": CATCHMENTS["primary"][:1], "secondary": []}
    rows = schools.build(shapes, inspected, {"primary": {"1": [60], "2": [80]}, "secondary": {}}, {"authorities": ["Here"]},
                         {"1": (53.19, -2.89), "2": (53.2, -2.88)})
    assert [(r["catchment"], r["urn"]) for r in rows] == [("Hill Primary", "1"), (None, "2")]
    (tmp_path / "catchments.json").write_text(json.dumps(shapes))
    with (tmp_path / "schools.csv").open("w", newline="") as fh:
        writer = schools.csv.DictWriter(fh, fieldnames=schools.COLUMNS)
        writer.writeheader()
        writer.writerows([*rows, rows[0]])  # a school with two catchments is still marked once
    assert list(schools.load(tmp_path)[1]) == [("primary", "Hill Primary")]
    hill, bede = schools.on_map(tmp_path)
    assert (hill["kind"], hill["shape"]) == ("school_primary", "-2.89 53.19") and hill["note"].startswith("Primary school. Results better than")
    assert bede["note"].startswith("Primary school. Church school: check its admission rules. No catchment on the council's map. Results")


def test_schools_reach_the_csv_and_leave_the_score_alone(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    raw = {"id": 7, "displayAddress": "Hoole", "price": {"amount": 300000}, "bedrooms": 3, "location": {"latitude": 53.19, "longitude": -2.885}}
    db.upsert_from_search(conn, rightmove.parse_listing(raw, "buy"), "2026-12-29")
    conn.execute("UPDATE listings SET score = 50")
    pipeline.place_schools(conn, tmp_path)  # nothing fetched yet: no harm
    (tmp_path / "catchments.json").write_text(json.dumps(CATCHMENTS))
    with (tmp_path / "schools.csv").open("w", newline="") as fh:
        writer = schools.csv.DictWriter(fh, fieldnames=schools.COLUMNS)
        writer.writeheader()
        writer.writerows(SCHOOLS.values())
    pipeline.place_schools(conn, tmp_path)
    report.export_csv(conn, {}, tmp_path)
    row = next(schools.csv.DictReader((tmp_path / "buy.csv").open()))
    assert (row["schools"], row["score"]) == ("7.0", "50.0") and row["school_notes"].startswith("Primary: Hill Primary: results better than 60%")
    assert "schools" not in (tmp_path / "rent.csv").read_text().splitlines()[0]


def test_map_file_has_the_background_then_each_catchment_with_its_figure(tmp_path):
    (tmp_path / "base.csv").write_text("kind,name,shape\nriver,Dee,\"-2.9 53.1,-2.8 53.2\"\n")
    report.export_map_csv(tmp_path, tmp_path / "base.csv")  # no schools fetched yet: just the background
    assert [r["kind"] for r in schools.csv.DictReader((tmp_path / "map.csv").open())] == ["river"]
    (tmp_path / "catchments.json").write_text(json.dumps(CATCHMENTS))
    with (tmp_path / "schools.csv").open("w", newline="") as fh:
        writer = schools.csv.DictWriter(fh, fieldnames=schools.COLUMNS)
        writer.writeheader()
        writer.writerows(SCHOOLS.values())
    report.export_map_csv(tmp_path, tmp_path / "base.csv")
    rows = {r["name"]: r for r in schools.csv.DictReader((tmp_path / "map.csv").open())}
    assert rows["Hill Primary"]["kind"] == "catchment_primary" and rows["Hill Primary"]["results"] == "6.0"
    assert rows["North High or South High"]["results"] == "8.0"
    assert rows["Hill Primary"]["shape"].startswith("-2.9 53.18,-2.88 53.18,")


def test_thinning_an_outline_keeps_it_closed():
    ring = [[-2.9, 53.18], [-2.90001, 53.18], [-2.88, 53.18], [-2.88, 53.2], [-2.9, 53.18]]
    assert schools.thin(ring) == [ring[0], *ring[2:]]


def test_a_source_being_down_keeps_last_months_schools(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    (tmp_path / "schools.csv").write_text("old")
    monkeypatch.setattr(schools, "fetch_catchments", lambda *a: dict(CATCHMENTS))
    monkeypatch.setattr(schools, "fetch_ofsted", lambda *a: (_ for _ in ()).throw(OSError("down")))
    with pytest.raises(OSError):
        schools.refresh(conn, {"schools": {"centre": CENTRE, "radius_km": 20, "authorities": []}}, tmp_path, TODAY)
    assert (tmp_path / "schools.csv").read_text() == "old" and not (tmp_path / "catchments.json").exists()


# ---------------------------------------------------------------- flood risk, noise and travel


def flood_area(e, n, half, **properties):
    ring = [[e - half, n - half], [e + half, n - half], [e + half, n + half], [e - half, n + half], [e - half, n - half]]
    return {"geometry": {"type": "Polygon", "coordinates": [ring]}, "properties": properties}


def flood_shapes(*features):
    return surroundings.Shapes(list(features), lambda p: surroundings.BANDS.index(p["risk_band"]))


def test_grid_reference_of_a_known_postcode():
    e, n = surroundings.to_grid(53.190461, -2.89218)
    assert abs(e - 340488) < 30 and abs(n - 366250) < 60


def test_flood_band_is_the_one_over_the_house_with_worse_ones_nearby_noted():
    over = flood_shapes(flood_area(0, 0, 50, risk_band="Low"), flood_area(0, 0, 20, risk_band="High"))
    assert surroundings.flood_level(over, 0, 0) == ("High", None)
    beside = flood_shapes(flood_area(0, 0, 50, risk_band="Low"), flood_area(55, 0, 15, risk_band="High"))
    assert surroundings.flood_level(beside, 0, 0) == ("Low", "High")
    near = flood_shapes(flood_area(55, 0, 15, risk_band="Low"))
    assert surroundings.flood_level(near, 0, 0) == surroundings.flood_level(flood_shapes(), 0, 0) == ("Very low", None)


def test_a_hole_in_a_flood_area_is_dry():
    shape = flood_area(0, 0, 100, risk_band="High")
    shape["geometry"]["coordinates"] += flood_area(0, 0, 65)["geometry"]["coordinates"]
    assert surroundings.flood_level(flood_shapes(shape), 0, 0) == ("Very low", None)


GRID = """Grid bounds: GeneralBounds[(0.0, 0.0), (100.0, 100.0)]
Grid CRS: whatever
Contents:
Band 0:
""" + "\n".join(" ".join("75.0" if col == 5 else "50.0" if row < 5 else "-96.0" for col in range(10)) for row in range(10))


def test_road_noise_is_the_houses_not_the_road_the_pin_sits_in():
    grid = surroundings.parse_grid(GRID)
    assert surroundings.road_noise(grid, 55, 65) == 50.0      # one column of road through the circle
    assert surroundings.road_noise(grid, 500, 500) is None    # off the map
    with pytest.raises(surroundings.Unavailable):
        surroundings.parse_grid("<html>slow down</html>")


@pytest.mark.parametrize("road,rail,level", [(45, None, "Low"), (53, None, "Medium"), (45, 60, "High"), (None, None, None)])
def test_noise_level_takes_the_louder(road, rail, level):
    assert surroundings.noise_level(road, rail) == level


class Answer:
    def __init__(self, data=None, text="", status=200):
        self.data, self.text, self.status_code = data, text, status

    def json(self):
        return self.data

    def raise_for_status(self):
        assert self.status_code == 200


class Web:
    """Stands in for the map services and routers."""

    def __init__(self, country="England"):
        self.country, self.asked = country, []

    def post(self, url, json, timeout):
        return Answer({"result": [{"query": p, "result": {"country": self.country}} for p in json["postcodes"]]})

    def get(self, url, params, timeout, headers):
        self.asked.append(url)
        if "table/v1" in url:
            return Answer({"code": "Ok", "durations": [[600, None] for _ in params["sources"].split(";")]})
        if "sources_to_targets" in url:
            return Answer({"sources_to_targets": [[{"time": 900}] for _ in json.loads(params["json"])["sources"]]})
        if url.endswith("wcs"):
            west, south = (float(v.split("(")[1].split(",")[0]) for k, v in params if k == "subset")
            return Answer(text=GRID.replace("(0.0, 0.0), (100.0, 100.0)", f"({west}, {south}), ({west + 300}, {south + 300})").replace("-96.0", "50.0"))
        return Answer({"type": "FeatureCollection", "features": []})


def test_surroundings_are_looked_up_once_per_spot_and_wales_is_not_called_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(surroundings.time, "sleep", lambda s: None)
    conn = db.connect(tmp_path / "t.db")
    raw = {"id": 7, "displayAddress": "Hoole", "price": {"amount": 300000}, "bedrooms": 3, "location": {"latitude": 53.19, "longitude": -2.885}}
    db.upsert_from_search(conn, rightmove.parse_listing(raw, "buy"), "2026-12-29")
    conn.execute("UPDATE listings SET postcode = 'CH2 3AA', score = 50")
    cfg = {"travel": {"places": [{"name": "Station", "at": [53.1968, -2.8796]}, {"name": "Island", "at": [53.3, -3.3]}]}}
    web = Web()
    assert surroundings.refresh(conn, cfg, 0, web) == {"around": 1, "travel": 1}
    assert surroundings.refresh(conn, cfg, 0, web) == {"around": 0, "travel": 0} and len(web.asked) == 6   # four maps, one drive, and a walk to the near place only
    report.export_csv(conn, {}, tmp_path)
    row = next(schools.csv.DictReader((tmp_path / "buy.csv").open()))
    assert (row["flood"], row["noise"], row["score"]) == ("Very low", "Low", "50.0")
    assert "Station 10 min drive or 15 min walk" in row["around"] and "Island" not in row["around"]
    assert "flood" not in (tmp_path / "rent.csv").read_text().splitlines()[0]

    conn.execute("UPDATE listings SET lat = 53.1, lon = -3.0")  # moved: look again
    surroundings.refresh(conn, cfg, 0, Web("Wales"))
    row = dict(conn.execute("SELECT * FROM listings").fetchone())
    assert row["flood"] is None and row["noise"] is None and "in Wales" in surroundings.describe(row)[0]


def test_told_to_slow_down_it_waits_then_gives_up(monkeypatch):
    waits = []
    monkeypatch.setattr(surroundings.time, "sleep", waits.append)
    busy = type("Busy", (), {"get": lambda self, *a, **k: Answer(status=429)})()
    with pytest.raises(surroundings.Unavailable):
        surroundings.ask("x", {}, busy, 5)
    assert waits == [5, 30, 60]


# ---------------------------------------------------------------- floor plans


def plan_answer(*figures, whole=True, garages=None):
    return {"figures": [{"number": n, "unit": u} for n, u in figures], "whole_house": whole,
            "includes_garage": garages is not None, "garages": [{"length": a, "width": b} for a, b in garages or []]}


@pytest.mark.parametrize("answer,expected", [
    (plan_answer((82, "sqm")), (82.0, False)),
    (plan_answer((473, "sqft"), (410, "sqft")), (82.0, False)),         # a figure for each floor
    (plan_answer((70, "sqm"), whole=False), (None, False)),             # the ground floor only
    (plan_answer((120, "sqm"), garages=[(5, 3)]), (105.0, True)),
    (plan_answer((120, "sqm"), garages=[]), (None, False)),             # a garage of unknown size
    (plan_answer((8200, "sqm")), (None, False)), (plan_answer(), (None, False)),
])
def test_floor_area_from_a_plan(answer, expected):
    assert floorplans.area(answer) == expected


def test_a_plan_is_read_once_and_the_listings_own_size_wins(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    raw = {"id": 7, "displayAddress": "Hoole", "price": {"amount": 300000}, "bedrooms": 3, "location": {"latitude": 53.19, "longitude": -2.885}}
    db.upsert_from_search(conn, rightmove.parse_listing(raw, "buy"), "2026-12-29")
    conn.execute("UPDATE listings SET floorplan_urls = ?", (json.dumps(["a", "b"]),))
    image = {"type": "image"}
    gone = floorplans.read(conn, {}, ask=None, fetch=lambda url: image if url == "a" else None)
    assert gone["failed"] == 1 and len(floorplans.to_read(conn)) == 1   # half the plans is not the whole house
    done = floorplans.read(conn, {}, ask=lambda content, model: (plan_answer((82, "sqm")), 0.01), fetch=lambda url: image)
    assert done["found"] == 1 and floorplans.to_read(conn) == []
    row = conn.execute("SELECT size_sqm, size_from FROM listings").fetchone()
    assert tuple(row) == (82.0, "floor plan")

    detail = {f: None for f in db.DETAIL_FIELDS} | {"size_sqm": None, "tenure": None, "key_features": []}
    db.apply_detail(conn, 7, detail, "2026-12-30")
    assert tuple(conn.execute("SELECT size_sqm, size_from FROM listings").fetchone()) == (82.0, "floor plan")
    db.apply_detail(conn, 7, {**detail, "size_sqm": 90}, "2026-12-31")
    assert tuple(conn.execute("SELECT size_sqm, size_from FROM listings").fetchone()) == (90.0, None)


@pytest.mark.parametrize("column, setting, reason", [("noise", "max_noise", db.TOO_NOISY), ("flood", "max_flood_risk", db.FLOOD_RISK)])
def test_noisy_or_flood_risk_houses_and_farms_are_dropped_but_still_compared_with(tmp_path, column, setting, reason):
    conn = db.connect(tmp_path / "t.db")
    for i, (channel, level) in enumerate([("buy", "Low"), ("buy", "Medium"), ("buy", "High"), ("buy", None),
                                          ("land", "High"), ("land", None)], start=1):
        raw = {"id": i, "displayAddress": "Hoole", "price": {"amount": 300000}, "bedrooms": 3, "location": {"latitude": 53.19, "longitude": -2.885}}
        db.upsert_from_search(conn, rightmove.parse_listing(raw, channel), "2026-12-29")
        conn.execute(f"UPDATE listings SET {column} = ? WHERE id = ?", (level, i))
    cfg = {"buy": {**BUY_CFG, setting: "Medium"}, "rent": RENT_CFG, "areas": AREAS}
    dropped = lambda: [r["id"] for r in conn.execute("SELECT id FROM listings WHERE excluded = ? ORDER BY id", (reason,))]
    pipeline.rescore(conn, cfg, TODAY, {})
    assert dropped() == [3, 5] and [r["id"] for r in report.load(conn, "buy", {})] == [1, 2, 4]
    assert conn.execute("SELECT on_market FROM market_snapshots WHERE channel = 'buy'").fetchone()[0] == 4
    cfg["buy"][setting] = "Low"
    pipeline.rescore(conn, cfg, TODAY, {})
    assert dropped() == [2, 3, 5]
    del cfg["buy"][setting]
    pipeline.rescore(conn, cfg, TODAY, {})
    assert dropped() == []


def test_houses_too_far_to_walk_are_dropped_but_still_compared_with(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    walks = {1: 20, 2: 36, 3: None, 4: "not looked up", 5: 35}
    for i, walk in walks.items():
        raw = {"id": i, "displayAddress": "Hoole", "price": {"amount": 300000}, "bedrooms": 3, "location": {"latitude": 53.19, "longitude": -2.885}}
        db.upsert_from_search(conn, rightmove.parse_listing(raw, "buy"), "2026-12-29")
        if walk != "not looked up":
            conn.execute("UPDATE listings SET travel = ? WHERE id = ?", (json.dumps({"Station": {"drive": 5, "walk": walk}}), i))
    cfg = {"buy": {**BUY_CFG, "max_walk": {"to": "Station", "minutes": 35}}, "rent": RENT_CFG, "areas": AREAS}
    pipeline.rescore(conn, cfg, TODAY, {})
    shown = lambda: [r["id"] for r in conn.execute("SELECT id FROM listings WHERE rank IS NOT NULL AND excluded IS NULL ORDER BY id")]
    assert shown() == [1, 4, 5] == sorted(r["id"] for r in report.load(conn, "buy", {}))
    assert conn.execute("SELECT on_market FROM market_snapshots WHERE channel = 'buy'").fetchone()[0] == 5
    assert conn.execute("SELECT score, rank FROM listings WHERE id = 2").fetchone()["score"] is not None
    del cfg["buy"]["max_walk"]
    pipeline.rescore(conn, cfg, TODAY, {})
    assert shown() == [1, 2, 3, 4, 5]


# ---------------------------------------------------------------- what a house like it usually asks


def priced(n, sqm, kind="Semi-Detached", area="Hoole", condition=6, factor=1.0):
    """A house priced by a rule the model should find: size^0.7, terraces 15% less, 5% a point of condition."""
    price = 300000 * (sqm / 90) ** 0.7 * (0.85 if kind == "Terraced" else 1) * 1.05 ** (condition - 6) * factor
    return {"id": n, "price": round(price), "size_sqm": sqm, "bedrooms": 3, "property_type": kind, "area": area,
            "condition": condition}


def a_market():
    return [priced(n, 60 + n % 9 * 10, "Terraced" if n % 3 == 0 else "Semi-Detached",
                   "Newton" if n % 4 == 0 else "Hoole", 4 + n % 5) for n in range(60)]


def test_expected_price_allows_for_size_type_and_condition():
    pool = a_market()
    expected = scoring.expected_prices(pool, pool)
    assert all(expected[r["id"]] == pytest.approx(r["price"], rel=0.03) for r in pool)
    unsized = {**priced(99, 100), "size_sqm": None}
    assert scoring.expected_prices(pool, [unsized])[99] == pytest.approx(priced(99, 100)["price"], rel=0.05)  # a typical size
    assert scoring.expected_prices(pool, [{**priced(98, 90, area="Elsewhere"), "condition": None}])[98] > 0
    assert scoring.expected_prices(pool[:20], pool) == {}                                                 # too few to learn from


def test_a_house_does_not_set_its_own_expected_price():
    pool = a_market()
    bargain = priced(60, 100, factor=0.5)
    without = scoring.expected_prices(pool, [bargain])[60]
    assert scoring.expected_prices([*pool, bargain], [bargain])[60] == pytest.approx(without, rel=0.001)


def test_value_uses_the_expected_price():
    bench = {**BENCH, "expected": {1: 400000}}
    score = lambda **over: scoring.score_buy(buy_row(**over), bench, BUY_CFG, TODAY, [])
    assert score()["score_value"] == 0.5 and score(price=320000)["score_value"] == 1.0
    assert score(price=360000)["value_vs_benchmark"] == -0.1 and score(price=360000)["benchmark"] == 400000
    assert score(price=320000, size_sqm=None)["score_value"] == pytest.approx(0.8)   # a guessed size counts for less
    assert "Asking 10% below the £400,000 usual for its size" in json.loads(score(price=360000)["signals"])[1]
    assert score(repair_cost=40000, condition=3, condition_why="Dated.")["score_value"] == 0.5   # condition is in the figure already


# ---------------------------------------------------------------- what the listing gives away


@pytest.mark.parametrize("text, expected", [
    ("Offered for sale with tenants in situ.", True), ("TENANT IN SITU", True), ("Student house, currently fully let", True),
    ("Comprising four self-contained flats", True), ("Currently used as an HMO", True), ("A sitting tenant", True),
    ("Tenants in situ until March, then vacant possession", False), ("Structural beam already in situ", False),
    ("Possible self-contained accommodation above the garage", False), ("Ideal for families or investors", False),
    ("", False)])
def test_sold_with_tenants(text, expected):
    assert scoring.sold_with_tenants({"description": text}) is expected


def test_houses_sold_with_tenants_are_dropped_and_not_compared_with(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i in (1, 2, 3):
        db.upsert_from_search(conn, _item(id=i), "2026-12-29")
    conn.execute("UPDATE listings SET description = 'Tenants in situ' WHERE id > 1")
    conn.execute("UPDATE listings SET excluded = ? WHERE id = 3", (db.TOO_FAR,))
    cfg = {"areas": AREAS, "buy": {**BUY_CFG, "exclude_tenanted": True}, "rent": RENT_CFG}
    dropped = lambda: [r["id"] for r in conn.execute("SELECT id FROM listings WHERE excluded = ? ORDER BY id", (db.TENANTED,))]
    pipeline.rescore(conn, cfg, TODAY, {})
    assert dropped() == [2, 3] and [r["id"] for r in report.load(conn, "buy", {})] == [1]
    assert conn.execute(f"SELECT COUNT(*) FROM listings WHERE {db.IN_MARKET}").fetchone()[0] == 1
    cfg["buy"]["exclude_tenanted"] = False
    pipeline.rescore(conn, cfg, TODAY, {})
    assert dropped() == []


@pytest.mark.parametrize("beds, text, expected", [
    (3, "Exceptional two/three bedroom semi", 2), (3, "2/3 bed house", 2), (4, "Three or four bedrooms", 3),
    (4, "An extended 4/5 bedroom home", 4), (3, "Three bedroom semi, two double bedrooms", 3), (3, "", 3), (None, "2/3 bed", None)])
def test_sure_bedrooms(beds, text, expected):
    assert scoring.sure_bedrooms({"bedrooms": beds, "description": text}) == expected


@pytest.mark.parametrize("text, points, says", [
    ("On-street permit parking", 8, "on the street only"), ("Residents’ parking scheme in the area", 8, "on the street only"),
    ("On street parking and a garage", 0, None), ("Private driveway", 0, None), ("A lovely house", 0, "does not say what the parking is")])
def test_street_parking_loses_points(text, points, says):
    lost, facts = scoring.penalties({"tenure": "FREEHOLD"}, scoring.find_keywords(text), 8)
    assert lost == points and (not facts if says is None else says in facts[0])
    assert scoring.penalties({"tenure": "FREEHOLD"}, scoring.find_keywords(text)) == (0, [])   # off unless it is set


def test_things_to_ask_about_are_flagged():
    row = buy_row(listed_on="2025-06-01", description="A useful loft room. The extension is sold as seen. Two/three bedroom.")
    signals = "; ".join(json.loads(scoring.score_buy(row, BENCH, BUY_CFG, TODAY, [])["signals"]))
    for words in ("for over a year", "building control", "sold as seen", "counted as 2"):
        assert words in signals


def test_space_and_schools_move_the_score():
    cfg = {**BUY_CFG, "weights": {"area": 0.25, "value": 0.25, "negotiability": 0.2, "lisa": 0.1, "space": 0.1, "schools": 0.1}}
    bench = {**BENCH, "expected": {1: 400000}, "sizes": {3: 90, None: 100}}
    score = lambda **over: scoring.score_buy(buy_row(**over), bench, cfg, TODAY, [])
    assert [score(size_sqm=s)["score_space"] for s in (50, 90, 150, None)] == [0, 0.5, 1, 0.5]
    assert score(primary_results=9, secondary_results=7)["score_schools"] == 0.8
    assert score(secondary_results=9)["score_schools"] == 0.7 and score()["score_schools"] == 0.5   # unknown counts as average
    assert score(size_sqm=120)["score"] - score(size_sqm=60)["score"] == pytest.approx(10, abs=0.11)


def test_the_shipped_weights_add_up():
    config = settings.yaml.safe_load((settings.Path(__file__).parent.parent / "config.yaml").read_text())
    for part in ("buy", "land", "rent"):
        assert sum(config[part]["weights"].values()) == pytest.approx(1)


def test_a_floor_area_too_small_for_the_bedrooms_is_checked_against_the_plan(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i, size in ((1, 50.0), (2, 90.0), (3, 55.0)):
        db.upsert_from_search(conn, _item(id=i, size_sqm=size), "2026-12-29")
        conn.execute("UPDATE listings SET floorplan_urls = ? WHERE id = ?", (json.dumps([str(i)]), i))
    assert [r["id"] for r in floorplans.to_read(conn)] == [1, 3]
    answers = {"1": plan_answer((88, "sqm")), "3": plan_answer()}
    floorplans.read(conn, {}, ask=lambda content, model: (answers[content[1]["url"]], 0), fetch=lambda url: {"url": url})
    sizes = lambda: [tuple(r) for r in conn.execute("SELECT size_sqm, size_from FROM listings ORDER BY id")]
    assert sizes() == [(88, "floor plan"), (90, None), (55, None)] and floorplans.to_read(conn) == []
    detail = {f: None for f in db.DETAIL_FIELDS} | {"size_sqm": 50, "tenure": None, "key_features": []}
    db.apply_detail(conn, 1, detail, "2026-12-30")   # the page still says 50: the plan stands
    assert sizes()[0] == (88, "floor plan")
