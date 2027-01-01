"""Fetch and parse Rightmove search and property pages."""
from __future__ import annotations

import html
import json
import random
import re
import time

import requests

BASE = "https://www.rightmove.co.uk"
SEARCH_PATHS = {"buy": "/property-for-sale/find.html", "rent": "/property-to-rent/find.html"}
PAGE_SIZE = 24
MAX_PAGES = 42  # Rightmove stops serving results after this
SQFT_PER_SQM = 10.7639
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# A house is rarely outside this; anything else is usually the plot size or a typo.
MIN_SQM, MAX_SQM = 35, 400


class ParseError(Exception):
    pass


class Gone(Exception):
    """The property page no longer exists."""


class Client:
    """One slow, polite session: a pause before every request, a few retries."""

    def __init__(self, min_delay: float = 1.0, max_delay: float = 2.5):
        self.min_delay, self.max_delay = min_delay, max_delay
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"})

    def get(self, url: str, params: dict | None = None) -> str:
        last: Exception | None = None
        for attempt in range(4):
            time.sleep(random.uniform(self.min_delay, self.max_delay) * (attempt + 1))
            try:
                resp = self.session.get(url, params=params, timeout=30)
            except requests.RequestException as exc:
                last = exc
                continue
            if resp.status_code in (404, 410):
                raise Gone(url)
            if resp.status_code == 200:
                return resp.text
            last = RuntimeError(f"HTTP {resp.status_code} from {url}")
        raise last or RuntimeError(f"failed to fetch {url}")


# ---------------------------------------------------------------- search


def search_params(channel: str, location: dict, cfg: dict, index: int) -> dict:
    params = {
        "locationIdentifier": location["identifier"],
        "radius": location.get("radius_miles", 0),
        "sortType": 6,  # newest first
        "index": index,
        "maxPrice": cfg["max_price"],
        "propertyTypes": ",".join(cfg.get("property_types", [])),
        "mustHave": ",".join(cfg.get("must_have", [])),
        "dontShow": ",".join(cfg.get("dont_show", [])),
    }
    params["includeSSTC" if channel == "buy" else "includeLetAgreed"] = "false"
    if cfg.get("min_bedrooms"):
        params["minBedrooms"] = cfg["min_bedrooms"]
    return {k: v for k, v in params.items() if v != ""}


def extract_search_results(page: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise ParseError("search page has no __NEXT_DATA__ block (layout changed or blocked)")
    try:
        return json.loads(m.group(1))["props"]["pageProps"]["searchResults"]
    except (KeyError, ValueError) as exc:
        raise ParseError(f"search page data not in the expected shape: {exc}") from exc


def fetch_search(client: Client, channel: str, location: dict, cfg: dict) -> tuple[list[dict], int]:
    """Every result for one search. Returns (raw listings, Rightmove's own count)."""
    seen: dict[int, dict] = {}
    result_count = 0
    for page_no in range(MAX_PAGES):
        params = search_params(channel, location, cfg, page_no * PAGE_SIZE)
        results = extract_search_results(client.get(BASE + SEARCH_PATHS[channel], params))
        result_count = int(str(results.get("resultCount", "0")).replace(",", "") or 0)
        props = results.get("properties") or []
        for raw in props:
            seen.setdefault(raw["id"], raw)  # the featured listing repeats on each page
        if not props or "next" not in (results.get("pagination") or {}):
            break
    return list(seen.values()), result_count


KEYWORD_MATCH_FIRST = 18  # the sort that puts listings containing the keyword at the top
MAX_KEYWORD_PAGES = 10


def fetch_keywords(client: Client, location: dict, cfg: dict) -> list[dict]:
    """Every listing for sale that mentions one of cfg's keywords, each with the "land_words" it matched."""
    seen: dict[int, dict] = {}
    for word in cfg["keywords"]:
        for page_no in range(MAX_KEYWORD_PAGES):
            params = {**search_params("buy", location, cfg, page_no * PAGE_SIZE),
                      "keywords": word, "sortType": KEYWORD_MATCH_FIRST}
            props = extract_search_results(client.get(BASE + SEARCH_PATHS["buy"], params)).get("properties") or []
            for raw in props:
                if raw.get("keywordMatchType") == "full":
                    seen.setdefault(raw["id"], {**raw, "land_words": []})["land_words"].append(word)
            if not props or props[-1].get("keywordMatchType") != "full":  # past the last match
                break
    for raw in seen.values():
        raw["land_words"] = sorted(set(raw["land_words"]))  # a featured listing repeats on each page
    return list(seen.values())


def _monthly(price: dict) -> int | None:
    amount, freq = price.get("amount"), price.get("frequency")
    if amount is None:
        return None
    if freq == "weekly":
        return round(amount * 52 / 12)
    if freq == "yearly":
        return round(amount / 12)
    return int(amount)


def parse_size_sqm(text: str | None) -> float | None:
    """'1,232 sq. ft.' or '114 sq. m.' -> square metres."""
    if not text:
        return None
    m = re.search(r"([\d,]+(?:\.\d+)?)\s*sq\.?\s*(ft|m)", text, re.I)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    sqm = value / SQFT_PER_SQM if m.group(2).lower() == "ft" else value
    return round(sqm, 1) if MIN_SQM <= sqm <= MAX_SQM else None


def parse_listing(raw: dict, channel: str) -> dict:
    price = raw.get("price") or {}
    display = (price.get("displayPrices") or [{}])[0]
    update = raw.get("listingUpdate") or {}
    loc = raw.get("location") or {}
    images = raw.get("images") or []
    return {
        "id": int(raw["id"]),
        "channel": channel,
        "url": f"{BASE}/properties/{raw['id']}",
        "address": re.sub(r"\s*,\s*", ", ", " ".join((raw.get("displayAddress") or "").split())).strip(", "),
        "lat": loc.get("latitude"),
        "lon": loc.get("longitude"),
        "property_type": raw.get("propertySubType"),
        "bedrooms": raw.get("bedrooms"),
        "bathrooms": raw.get("bathrooms"),
        "price": _monthly(price) if channel == "rent" else price.get("amount"),
        "price_qualifier": display.get("displayPriceQualifier") or "",
        "tenure": (raw.get("tenure") or {}).get("tenureType"),
        "agent": (raw.get("customer") or {}).get("branchDisplayName"),
        "summary": raw.get("summary") or "",
        "key_features": [f.get("description", "") for f in raw.get("keyFeatures") or []],
        "image_url": images[0].get("srcUrl") if images else None,
        "size_sqm": parse_size_sqm(raw.get("displaySize")),
        "listed_on": (raw.get("firstVisibleDate") or "")[:10] or None,
        "rm_reduced_on": (update.get("listingUpdateDate") or "")[:10]
        if update.get("listingUpdateReason") == "price_reduced"
        else None,
        "let_available": (raw.get("letAvailableDate") or "")[:10] or None,
        "students": bool(raw.get("students")),
        "auction": bool(raw.get("auction")),
        "land_words": raw.get("land_words"),
    }


# ---------------------------------------------------------------- property page


def _unflatten(flat: list):
    """Rightmove packs the page data as one flat list whose containers hold indexes into it."""
    memo: dict[int, object] = {}

    def resolve(ref):
        if type(ref) is not int:
            return ref
        if ref < 0:
            return None
        if ref in memo:
            return memo[ref]
        value = flat[ref]
        if isinstance(value, dict):
            out: object = {}
            memo[ref] = out
            for key, child in value.items():
                out[key] = resolve(child)
        elif isinstance(value, list):
            out = []
            memo[ref] = out
            out.extend(resolve(child) for child in value)
        else:
            out = memo[ref] = value
        return out

    return resolve(0)


def decode_page_model(page: str) -> dict:
    m = re.search(r"window\.(?:__)?PAGE_MODEL\s*=\s*", page)
    if not m:
        raise ParseError("property page has no PAGE_MODEL (layout changed or blocked)")
    model, _ = json.JSONDecoder().raw_decode(page, m.end())
    data = model if "propertyData" in model else model.get("data")
    if isinstance(data, str):
        data = _unflatten(json.loads(data))
    if not isinstance(data, dict) or "propertyData" not in data:
        raise ParseError("PAGE_MODEL has no propertyData")
    return data


def strip_html(text: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def _urls(items: list | None, size: str | None = None) -> list[str]:
    """One link per photo, plan or chart: the given size where there is one, else the full image."""
    links = (((item.get("resizedImageUrls") or {}).get(size) or item.get("url")) for item in items or [])
    return [link for link in links if link]


def parse_detail(model: dict) -> dict:
    pd = model["propertyData"]
    analytics = (model.get("analyticsInfo") or {}).get("analyticsProperty") or {}
    address = pd.get("address") or {}
    features = pd.get("features") or {}
    lettings = pd.get("lettings") or {}
    stations = pd.get("nearestStations") or []

    size = None
    for sizing in pd.get("sizings") or []:
        if sizing.get("unit") == "sqm":
            lo, hi = sizing.get("minimumSize") or 0, sizing.get("maximumSize") or 0
            mid = (lo + hi) / 2 if lo and hi else (lo or hi)
            if MIN_SQM <= mid <= MAX_SQM:
                size = round(mid, 1)

    postcode = " ".join(p for p in (address.get("outcode"), address.get("incode")) if p) or None
    deposit = lettings.get("deposit")
    return {
        "postcode": postcode,
        "size_sqm": size,
        "tenure": (pd.get("tenure") or {}).get("tenureType"),
        "council_tax_band": (pd.get("livingCosts") or {}).get("councilTaxBand"),
        "description": strip_html((pd.get("text") or {}).get("description")),
        "photo_urls": json.dumps(_urls(pd.get("images"), "size656x437")),
        "floorplan_urls": json.dumps(_urls(pd.get("floorplans"))),
        "epc_url": next(iter(_urls(pd.get("epcGraphs"))), None),
        "key_features": [strip_html(f) for f in pd.get("keyFeatures") or []],
        "has_parking": 1 if features.get("parking") else 0,
        "flooded": 1 if (features.get("risks") or {}).get("floodedInLastFiveYears") else 0,
        "station": stations[0].get("name") if stations else None,
        "station_miles": round(stations[0].get("distance") or 0, 2) if stations else None,
        "furnish_type": lettings.get("furnishType"),
        "let_type": lettings.get("letType"),
        "deposit": int(deposit) if isinstance(deposit, (int, float)) else None,
        "shared_ownership": bool((pd.get("sharedOwnership") or {}).get("sharedOwnershipFlag")),
        "retirement": bool(analytics.get("retirement")),
        "sold_stc": bool(analytics.get("soldSTC")),
        "let_agreed": bool(analytics.get("letAgreed")),
        "published": bool((pd.get("status") or {}).get("published", True)),
    }


def fetch_detail(client: Client, listing_id: int) -> dict:
    return parse_detail(decode_page_model(client.get(f"{BASE}/properties/{listing_id}")))
