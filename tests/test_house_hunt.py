import json
from datetime import date

import pytest

from house_hunt import db, pipeline, rightmove, scoring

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
    cfg = {"max_price": 500000, "property_types": ["detached", "terraced"], "must_have": ["garden", "parking"],
           "dont_show": []}
    params = rightmove.search_params("buy", {"identifier": "REGION^313"}, cfg, 24)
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
    assert out["target_price"] == 385000  # 1% + 9% x 0.3 = 3.7% off


def test_stale_reduced_no_chain_listing_is_more_negotiable():
    fresh = scoring.score_buy(buy_row(listed_on="2026-12-20", price_qualifier="Offers Over"), BENCH, BUY_CFG, TODAY, [])
    stale = scoring.score_buy(
        buy_row(listed_on="2026-06-01", summary="No onward chain", price=380000),
        BENCH, BUY_CFG, TODAY, [("2026-06-01", 400000), ("2026-09-01", 390000), ("2026-11-01", 380000)])
    assert fresh["score_negotiability"] == pytest.approx(0.1)
    assert stale["score_negotiability"] == pytest.approx(0.3 + 0.3 + 0.25 + 0.1)
    assert "Reduced 5.0% since first seen (was £400,000)" in json.loads(stale["signals"])


def test_lisa_cap():
    over = scoring.score_buy(buy_row(price=475000, size_sqm=None, bedrooms=None), BENCH, BUY_CFG, TODAY, [])
    assert over["lisa_gap"] == 25000
    assert over["score_lisa"] == pytest.approx(0.8 * (1 - (25000 / 475000) / 0.10), abs=0.001)
    assert any("LISA cap: a stretch" in s for s in json.loads(over["signals"]))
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
    cfg = {"max_price": 1300, "exclude_auctions": True}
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
