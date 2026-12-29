import json
from datetime import date

import pytest

from house_hunt import dashboard, db, market, pipeline, rightmove, scoring, settings, sold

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
