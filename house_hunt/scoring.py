"""Turn a listing into a 0-100 score. Pure functions: no network, no database."""
from __future__ import annotations

import json
import math
import re
from datetime import date
from statistics import median

MIN_COMPARABLES = 5

KEYWORDS = {
    "no_chain": [r"no (onward |upward |forward )?chain", r"chain[- ]free", r"vacant possession"],
    "motivated": [r"motivated (seller|vendor)", r"quick sale", r"priced to sell", r"must be sold",
                  r"realistically priced", r"open to offers"],
    "probate": [r"\bprobate\b", r"\bexecutors?\b"],
    "needs_work": [r"in need of (some |full |complete |general )?(modernis|refurb|renovat|updat|improve)",
                   r"requir(es|ing) (some |full |complete |general )?(modernis|refurb|renovat|updat)",
                   r"would benefit from (some |general )?(modernis|refurb|updat)",
                   r"(renovation|refurbishment|modernisation) (project|opportunity)"],
    "cash_only": [r"cash (buyers?|purchasers?|offers?) only"],
    "pets": [r"pets? (considered|allowed|welcome|friendly|accepted|permitted)"],
    "no_pets": [r"no pets", r"pets? not (allowed|permitted|accepted)"],
    "parking": [r"off[- ](street|road) parking", r"\bdriveway\b", r"\bgarage\b", r"allocated parking",
                r"parking space", r"\bdrive way\b", r"\bcar ?port\b", r"hard ?standing", r"private parking"],
    "street_parking": [r"on[- ](street|road) (permit )?parking", r"permit parking", r"parking permit",
                       r"resident(s|'s|s')? parking"],
    "vacant": [r"vacant possession"],
    "loft_room": [r"\b(loft|attic) (room|conversion)", r"converted (loft|attic)"],
    "as_seen": [r"sold as seen"],
    "tenanted": [r"tenants? in[- ]situ", r"sitting tenant", r"\b(fully|currently|presently) (let|tenanted)\b",
                 r"\b(two|three|four|five|six|\d) self[- ]contained (flats|apartments)",
                 r"\b(licensed|used as an?) (\S+ ){0,2}hmo\b"],
}
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def find_keywords(*texts: str | None) -> set[str]:
    blob = " ".join(t for t in texts if t).lower().replace("\u2019", "'")
    return {name for name, patterns in KEYWORDS.items() if any(re.search(p, blob) for p in patterns)}


def listing_text(row: dict) -> list[str]:
    features = row.get("key_features") or "[]"
    if isinstance(features, str):
        features = json.loads(features)
    return [row.get("summary") or "", " ".join(features), row.get("description") or ""]


def sold_with_tenants(row: dict) -> bool:
    """A house being sold to a landlord: let, or split into flats, with nothing said about it being empty."""
    words = find_keywords(*listing_text(row))
    return "tenanted" in words and "vacant" not in words


def sure_bedrooms(row: dict) -> int | None:
    """The bedrooms to count on. Agents list a "two/three bedroom" house as a three: count it as two."""
    beds = row.get("bedrooms")
    number = "(" + "|".join(NUMBERS) + r"|\d)"
    for low, high in re.findall(rf"\b{number} ?(?:/|or|to|-) ?{number}[- ]bed", " ".join(listing_text(row)).lower()):
        low, high = (NUMBERS.get(n) or int(n) for n in (low, high))
        if beds == high == low + 1:
            return low
    return beds


# ---------------------------------------------------------------- areas


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6371 * math.hypot(x, y)


def assign_area(address: str | None, lat: float | None, lon: float | None, areas_cfg: dict) -> tuple[str, float]:
    """(area name, rating 0-10). Uses the locality the agent wrote, else the nearest area centre."""
    areas = areas_cfg.get("list", [])
    street = (address or "").split(",")[0].lower()
    for area in areas:  # a street agents label inconsistently; the distance check skips a namesake elsewhere
        if any(re.search(rf"\b{re.escape(s.lower())}\b", street) for s in area.get("streets", [])) and (
                lat is None or lon is None or _km(lat, lon, area["lat"], area["lon"]) <= 2 * area.get("radius_km", 1.0)):
            return area["name"], float(area["rating"])
    # Skip the street (first part) so "Hoole Road, Newton" is Newton, not Hoole.
    localities = [p.strip().lower() for p in (address or "").split(",")[1:]]
    for area in sorted(areas, key=lambda a: -len(a["name"])):
        names = [area["name"].lower(), *(n.lower() for n in area.get("aliases", []))]
        if any(name == loc or re.search(rf"\b{re.escape(name)}\b", loc) for name in names for loc in localities):
            return area["name"], float(area["rating"])
    if lat is not None and lon is not None:
        best = None
        for area in areas:
            dist = _km(lat, lon, area["lat"], area["lon"])
            if dist <= area.get("radius_km", 1.0) and (best is None or dist < best[0]):
                best = (dist, area)
        if best:
            return best[1]["name"], float(best[1]["rating"])
    return "Other", float(areas_cfg.get("default_rating", 5))


# ---------------------------------------------------------------- condition


UNRATED = 0.5  # what condition counts as until the photos have been rated


def typical_sizes(pool: list[dict]) -> dict:
    """Median floor area by bedroom count, and overall under None: for houses that list no floor area."""
    sized = [r for r in pool if r.get("size_sqm")]
    by_beds: dict[int | None, list[float]] = {}
    for r in sized:
        by_beds.setdefault(r.get("bedrooms"), []).append(r["size_sqm"])
    sizes: dict[int | None, float] = {b: median(v) for b, v in by_beds.items() if len(v) >= MIN_COMPARABLES}
    if sized:
        sizes[None] = median(r["size_sqm"] for r in sized)
    return sizes


def repair_cost(row: dict, sizes: dict, cfg: dict) -> int | None:
    """Roughly what it would take to bring a house up to good condition. None until it has been rated."""
    if row.get("condition") is None:
        return None
    sqm = row.get("size_sqm") or sizes.get(row.get("bedrooms")) or sizes.get(None)
    if not sqm:
        return None
    short = max(0.0, cfg.get("good", 8) - row["condition"])
    return int(round(short * cfg.get("repair_per_sqm", 80) * sqm, -3))


def all_in(row: dict) -> int:
    """The asking price plus the work the house needs."""
    return row["price"] + (row.get("repair_cost") or 0)


# ---------------------------------------------------------------- value


MIN_TO_MODEL = 40     # with fewer sized houses than this, compare with a median instead
AREA_PULL = 3.0       # how strongly an area's own price level is pulled towards the rest: about three houses' worth


def house_kind(row: dict) -> str:
    kind = (row.get("property_type") or "").lower()
    return "semi" if "semi" in kind else "detached" if "detached" in kind else "terraced"


def _inverse(matrix: list[list[float]]) -> list[list[float]]:
    """Gauss-Jordan, with pivoting."""
    n = len(matrix)
    rows = [list(map(float, row)) + [float(i == j) for j in range(n)] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(rows[r][col]))
        rows[col], rows[pivot] = rows[pivot], rows[col]
        scale = rows[col][col]
        rows[col] = [v / scale for v in rows[col]]
        for r in range(n):
            if r != col and rows[r][col]:
                factor = rows[r][col]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[col])]
    return [row[n:] for row in rows]


def expected_prices(pool: list[dict], rows: list[dict]) -> dict[int, float]:
    """What each house would be asking if it were priced like the others: {id: pounds}.

    A ridge regression of log price on log floor area, type, condition and area. It copes with what a price per m²
    cannot: bigger houses cost less per m², and a terrace costs less than a semi the same size. A house never helps
    to set its own figure, or a bargain would look less of one. Empty when there are too few houses to learn from.
    """
    sizes = typical_sizes(pool)
    known = [r for r in pool if r.get("price") and r.get("size_sqm")]
    if len(known) < MIN_TO_MODEL:
        return {}
    conditions = [r["condition"] for r in known if r.get("condition") is not None]
    usual = median(conditions) if conditions else 6
    areas = sorted({r["area"] for r in known})

    def features(r: dict) -> list[float]:
        size = r.get("size_sqm") or sizes.get(r.get("bedrooms")) or sizes[None]
        condition = r["condition"] if r.get("condition") is not None else usual
        kind = house_kind(r)
        return [1, math.log(size / 90), kind == "detached", kind == "terraced", condition - usual,
                *(r["area"] == a for a in areas)]

    def dot(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))

    table = [features(r) for r in known]
    target = [math.log(r["price"]) for r in known]
    columns = list(zip(*table))
    plain = len(columns) - len(areas)
    inverse = _inverse([[dot(a, b) + (i == j) * (0.01 if i < plain else AREA_PULL) for j, b in enumerate(columns)]
                        for i, a in enumerate(columns)])
    weights = [dot(row, [dot(c, target) for c in columns]) for row in inverse]

    actual = {r["id"]: y for r, y in zip(known, target)}
    out = {}
    for r in rows:
        x = features(r)
        guess = dot(weights, x)
        if r["id"] in actual:  # the same answer as fitting again without this house
            pull = dot(x, [dot(row, x) for row in inverse])
            guess = (guess - pull * actual[r["id"]]) / (1 - pull)
        out[r["id"]] = math.exp(guess)
    return out


def build_benchmarks(pool: list[dict], channel: str) -> dict:
    """Medians to compare against. Buy: £ per m² by area, work included. Rent: rent by bedroom count."""
    if channel == "buy":
        sized = [r for r in pool if r.get("price") and r.get("size_sqm")]
        by_area: dict[str, list[float]] = {}
        for r in sized:
            by_area.setdefault(r["area"], []).append(all_in(r) / r["size_sqm"])
        by_beds: dict[int, list[float]] = {}
        for r in pool:
            if r.get("price") and r.get("bedrooms"):
                by_beds.setdefault(r["bedrooms"], []).append(all_in(r))
        return {
            "sqm_overall": median(all_in(r) / r["size_sqm"] for r in sized) if sized else None,
            "sqm_by_area": {a: median(v) for a, v in by_area.items() if len(v) >= MIN_COMPARABLES},
            "price_by_beds": {b: median(v) for b, v in by_beds.items() if len(v) >= MIN_COMPARABLES},
        }
    by_beds = {}
    per_bed = []
    for r in pool:
        if r.get("price") and r.get("bedrooms"):
            by_beds.setdefault(r["bedrooms"], []).append(r["price"])
            per_bed.append(r["price"] / r["bedrooms"])
    return {
        "rent_by_beds": {b: median(v) for b, v in by_beds.items() if len(v) >= MIN_COMPARABLES},
        "rent_per_bed": median(per_bed) if per_bed else None,
    }


def versus(ratio: float) -> str:
    """'12% below' / 'in line with' / '8% above'."""
    if abs(1 - ratio) < 0.005:
        return "in line with"
    return f"{abs(1 - ratio):.0%} {'below' if ratio < 1 else 'above'}"


def value_score(ratio: float | None, confidence: float = 1.0, full: float = 0.25) -> float:
    """ratio = this listing / benchmark. `full` cheaper (25%) scores 1, level 0.5, the same dearer 0."""
    if ratio is None:
        return 0.5
    return clamp(0.5 + (1 - ratio) * 0.5 / full * confidence)


# ---------------------------------------------------------------- buy


def negotiability(row: dict, today: date, history: list[tuple[str, int]], keywords: set[str],
                  value_ratio: float | None) -> tuple[float, list[str], list[str], list[str]]:
    """How much leverage a buyer has, 0-1, from what the listing shows.

    Returns (score, reasons to offer less, reasons to offer more, plain facts).
    """
    score = 0.3
    down: list[str] = []
    up: list[str] = []
    facts: list[str] = []

    days = (today - date.fromisoformat(row["listed_on"])).days if row.get("listed_on") else None
    if days is not None:
        if days >= 120:
            score += 0.30
        elif days >= 60:
            score += 0.20
        elif days >= 30:
            score += 0.10
        elif days < 14:
            score -= 0.10
        if days >= 30:
            down.append(f"on the market {days} days")
        elif days < 14:
            up.append(f"listed only {days} days ago")
        else:
            facts.append(f"On the market {days} days")
        if days >= 365:
            facts.append("For sale for over a year: ask why it has not sold")

    drops = sum(1 for (_, a), (_, b) in zip(history, history[1:]) if b < a)
    first = history[0][1] if history else row.get("price")
    total_drop = (first - row["price"]) / first if first and row.get("price") else 0
    if drops or row.get("rm_reduced_on"):
        score += 0.15
        if drops >= 2 or total_drop >= 0.05:
            score += 0.10
        if total_drop > 0:
            down.append(f"already reduced {total_drop:.1%} (was £{first:,})")
        else:
            down.append(f"already reduced ({date.fromisoformat(row['rm_reduced_on']):%-d %b %Y})")

    qualifier = (row.get("price_qualifier") or "").strip()
    if qualifier.lower() in ("offers over", "offers in excess of"):
        score -= 0.10
        up.append(f"priced as '{qualifier}'")
    elif qualifier.lower() == "fixed price":
        score -= 0.20
        up.append("fixed price")
    elif qualifier.lower() in ("offers in region of", "guide price", "offers invited", "from"):
        score += 0.05
        down.append(f"priced as '{qualifier}'")

    if "no_chain" in keywords:
        score += 0.10
        down.append("no chain")
    if "motivated" in keywords:
        score += 0.10
        down.append("wording suggests a keen seller")
    if "probate" in keywords:
        score += 0.05
        down.append("probate or executor sale")
    if "needs_work" in keywords:
        if row.get("condition") is None:  # once rated, the work is already counted in the price
            score += 0.05
        down.append("needs work")
    if value_ratio is not None and value_ratio > 1.15:
        score += 0.10  # the wording for this comes from the value side of the offer
    return clamp(score), down, up, facts


def recommend_offer(price: int, ratio: float | None, confidence: float, leverage: float,
                    cfg: dict) -> tuple[int, float, float, bool]:
    """What to offer: (pounds, fraction against asking, the part due to value, held at the LISA cap?).

    Starts from what homes typically go for against asking, moves up for a house that is cheap
    for what it is or has little leverage against it, and down for the opposite.
    """
    typical = cfg.get("typical_discount", 0.035)
    value_adj = clamp((1 - ratio) * 0.25 * confidence, -0.04, 0.04) if ratio else 0.0
    leverage_adj = -(leverage - 0.3) * 0.12
    pct = clamp(-typical + value_adj + leverage_adj, -0.12, 0.05)
    offer = int(round(price * (1 + pct), -3))

    cap = cfg.get("lisa_price_cap", 450000)
    capped = price <= cap < offer or cap < offer <= cap * 1.03
    if capped:
        offer = cap  # a few thousand more is never worth losing the LISA
    return offer, offer / price - 1, value_adj, capped


def offer_line(offer: int, pct: float, down: list[str], up: list[str]) -> str:
    if abs(pct) < 0.005:
        head = f"Offer the asking price, £{offer:,}."
    else:
        head = f"Offer £{offer:,}, {abs(pct):.1%} {'under' if pct < 0 else 'over'} asking."
    parts = [head]
    if down:
        parts.append("Pulls it down: " + "; ".join(down) + ".")
    if up:
        parts.append("Pulls it up: " + "; ".join(up) + ".")
    return " ".join(parts)


def preference_score(row: dict, prefer: dict) -> float:
    """0-1: half for a preferred house type (a comma-separated list), half for having at least the bedrooms (one short gets half of that)."""
    def is_type(wanted: str, actual: str) -> bool:
        semi = "semi" in actual and "semi" not in wanted  # a semi-detached is not a detached
        return bool(re.search(rf"\b{re.escape(wanted)}\b", actual)) and not semi

    parts = []
    wanted = [w.strip().lower() for w in (prefer.get("property_type") or "").split(",") if w.strip()]
    if wanted:
        parts.append(1.0 if any(is_type(w, (row.get("property_type") or "").lower()) for w in wanted) else 0.0)
    if prefer.get("bedrooms"):
        short = max(0, prefer["bedrooms"] - (sure_bedrooms(row) or 0))
        parts.append({0: 1.0, 1: 0.5}.get(short, 0.0))
    return sum(parts) / len(parts) if parts else 0.5  # no preference: the same for every house


def space_score(row: dict, sizes: dict, cfg: dict) -> float:
    """0-1 for how big the house is, between the `small` and `big` floor areas. An unlisted size is guessed from the bedrooms."""
    size = row.get("size_sqm") or sizes.get(row.get("bedrooms")) or sizes.get(None)
    small, big = cfg.get("small", 60), cfg.get("big", 120)
    return clamp((size - small) / (big - small)) if size else 0.5


def schools_score(row: dict) -> float:
    """0-1 for the results of the schools whose catchments it is in. One with no figure counts as average."""
    found = [row.get("primary_results"), row.get("secondary_results")]
    return sum(5 if r is None else r for r in found) / len(found) / 10


def lisa_fit(price: int, cap: int) -> tuple[float, int]:
    """(0-1, pounds over the cap): full marks at or under it, falling to nothing at 10% over."""
    gap = max(0, price - cap)
    return (1.0 if gap == 0 else 0.8 * clamp(1 - gap / price / 0.10)), gap


def penalties(row: dict, keywords: set[str], street_parking: int = 0) -> tuple[int, list[str]]:
    """Points off for things that matter whatever else the house has going for it."""
    points, facts = 0, []
    if not row.get("tenure"):
        facts.append("Tenure not stated: check it is freehold")
    elif row["tenure"].upper() != "FREEHOLD":
        points += 5
        facts.append(row["tenure"].replace("_", " ").capitalize())
    if row.get("flooded"):
        points += 5
        facts.append("Flooded in the last five years")
    if "cash_only" in keywords:
        points += 30
        facts.append("Cash buyers only")
    if "loft_room" in keywords:
        facts.append("Has a loft room: check it was signed off by building control before counting it as a bedroom")
    if "as_seen" in keywords:
        facts.append("Some or all of it is sold as seen: ask what is unfinished")
    if street_parking and "parking" not in keywords:  # Rightmove's parking box is ticked for these too
        if "street_parking" in keywords:
            points += street_parking
            facts.append(f"Parking looks to be on the street only: {street_parking} points off")
        else:
            facts.append("The listing does not say what the parking is: check")
    return points, facts


def score_buy(row: dict, bench: dict, cfg: dict, today: date, history: list[tuple[str, int]],
              sold: tuple[dict, list[str]] | None = None) -> dict:
    weights = cfg["weights"]
    cap = cfg.get("lisa_price_cap", 450000)
    keywords = find_keywords(*listing_text(row))
    price = row["price"]
    facts: list[str] = []

    repair = row.get("repair_cost") or 0
    worked = f", with about £{repair:,} of work added" if repair else ""
    if row.get("condition") is not None:
        facts.append(f"Condition {row['condition']:g}/10 from the photos: {(row.get('condition_why') or '').rstrip('.')}")
    elif weights.get("condition"):
        facts.append("Condition not rated yet")
    if row.get("epc_rating"):
        facts.append(f"Energy rating {row['epc_rating']}")

    benchmark = ratio = None
    ppsqm = price / row["size_sqm"] if row.get("size_sqm") else None
    confidence = 1.0 if ppsqm else 0.6  # without a floor area any comparison is much rougher
    compared_to = "similar homes"
    full = 0.25
    expected = bench.get("expected", {}).get(row.get("id"))
    if expected:
        benchmark, ratio, full = expected, price / expected, 0.20  # a closer comparison, so less of a gap means as much
        same = "size, type, condition and area" if ppsqm else "type, condition and area, guessing its size from its bedrooms"
        facts.append(f"{f'£{ppsqm:,.0f} per m². ' if ppsqm else 'No floor area listed. '}"
                     f"Asking {versus(ratio)} the £{expected:,.0f} usual for its {same}")
        if repair:
            facts.append(f"About £{repair:,} of work to bring it up to good condition")
    elif ppsqm:
        benchmark = bench["sqm_by_area"].get(row["area"]) or bench["sqm_overall"]
        scope = row["area"] if row["area"] in bench["sqm_by_area"] else "Chester"
        if benchmark:
            ratio = all_in(row) / row["size_sqm"] / benchmark
            facts.append(f"£{ppsqm:,.0f} per m²{worked}, {versus(ratio)} the {scope} median (£{benchmark:,.0f})")
    else:
        benchmark = bench["price_by_beds"].get(row.get("bedrooms"))
        compared_to = f"other {row.get('bedrooms')}-beds"
        if benchmark:
            ratio = all_in(row) / benchmark
            facts.append(f"No floor area listed{worked}; {versus(ratio)} the median "
                         f"{row['bedrooms']}-bed (£{benchmark:,.0f})")
        else:
            facts.append("No floor area listed")
    if ppsqm and row.get("size_from"):
        facts.append(f"{row['size_sqm']:.0f} m², read off the {row['size_from']}")
    value = value_score(ratio, confidence, full)

    sold_columns, sold_signals = sold or ({}, [])
    facts += sold_signals  # for reference only: sold prices carry no floor area, so they do not move the score

    leverage, down, up, leverage_facts = negotiability(row, today, history, keywords, ratio)
    facts += leverage_facts
    offer, offer_pct, value_adj, capped = recommend_offer(price, ratio, confidence, leverage, cfg)
    typical = cfg.get("typical_discount", 0.035)
    down.insert(0, cfg.get("typical_source") or f"homes typically go about {typical:.1%} under asking")
    if value_adj >= 0.01:
        up.append(f"{abs(1 - ratio):.0%} cheaper than {compared_to}")
    elif value_adj <= -0.01:
        down.append(f"{abs(1 - ratio):.0%} dearer than {compared_to}")

    if capped:
        down.append(f"held at the £{cap:,} LISA cap")
    lisa, gap = lisa_fit(price, cap)
    if gap:
        needed = gap / price
        if offer <= cap:
            facts.append(f"Asking is £{gap:,} over the £{cap:,} LISA cap; the offer is at or under it")
        else:
            facts.append(f"£{gap:,} ({needed:.1%}) over the £{cap:,} LISA cap: a stretch")
    why = offer_line(offer, offer_pct, down, up)
    preference = preference_score(row, cfg.get("prefer") or {})
    if sure_bedrooms(row) != row.get("bedrooms"):
        facts.append(f"Listed with {row['bedrooms']} bedrooms, but the agent calls it {sure_bedrooms(row)} or "
                     f"{row['bedrooms']}: counted as {sure_bedrooms(row)}")
    condition = row["condition"] / 10 if row.get("condition") is not None else UNRATED
    space = space_score(row, bench.get("sizes", {}), cfg.get("space") or {})
    school = schools_score(row)

    total = 100 * (weights["area"] * row["area_rating"] / 10 + weights["value"] * value
                   + weights["negotiability"] * leverage + weights["lisa"] * lisa
                   + weights.get("preference", 0) * preference + weights.get("condition", 0) * condition
                   + weights.get("space", 0) * space + weights.get("schools", 0) * school)
    points, warnings = penalties(row, keywords, cfg.get("street_parking_points", 0))
    total -= points
    facts += warnings
    rules = cfg.get("condition") or {}
    below = rules.get("run_down", 5) - row["condition"] if row.get("condition") is not None else 0
    if below > 0:  # otherwise a good area, type and price can carry a wreck to the top
        lost = below * rules.get("run_down_points", 10)
        total -= lost
        facts.append(f"Run down: {lost:.0f} points off")

    return {
        "area": row["area"],
        "score": round(clamp(total, 0, 100), 1),
        "score_area": round(row["area_rating"] / 10, 3),
        "score_value": round(value, 3),
        "score_negotiability": round(leverage, 3),
        "score_lisa": round(lisa, 3),
        "score_preference": round(preference, 3),
        "score_condition": round(condition, 3) if row.get("condition") is not None else None,
        "score_space": round(space, 3),
        "score_schools": round(school, 3),
        "repair_cost": row.get("repair_cost"),
        "price_per_sqm": round(ppsqm) if ppsqm else None,
        "benchmark": round(benchmark) if benchmark else None,
        "value_vs_benchmark": round(ratio - 1, 3) if ratio else None,
        "offer_price": offer,
        "offer_vs_asking": round(offer_pct, 4),
        "offer_why": why,
        "lisa_gap": gap,
        "signals": json.dumps([why, *facts]),
        **sold_columns,
    }


# ---------------------------------------------------------------- farms and land


def score_land(row: dict, cfg: dict, buy_cfg: dict, today: date, history: list[tuple[str, int]]) -> dict:
    """Rate a house for the farms and land list. Its price is not compared with others: land makes each one different."""
    weights = cfg["weights"]
    cap = buy_cfg.get("lisa_price_cap", 450000)
    keywords = find_keywords(*listing_text(row))
    price = row["price"]

    acres = f"{row['land_acres']:.2g} acres. " if row.get("land_acres") else ""
    facts = [f"Land {row['land']:g}/10: {acres}{(row.get('land_why') or '').rstrip('.')}"]
    miles = closeness = None
    if row.get("lat") is not None and row.get("lon") is not None:
        miles = round(_km(row["lat"], row["lon"], *cfg["centre"]) / 1.609, 1)
        closeness = clamp(1 - miles / cfg.get("far_miles", 15))
        facts.append(f"{miles:g} miles from the centre of Chester")
    if row.get("condition") is not None:
        facts.append(f"Condition {row['condition']:g}/10 from the photos: {(row.get('condition_why') or '').rstrip('.')}")
    if row.get("repair_cost"):
        facts.append(f"About £{row['repair_cost']:,} of work")
    if row.get("epc_rating"):
        facts.append(f"Energy rating {row['epc_rating']}")

    # Work is not counted in a price comparison here, so wording like "needs modernising" still gives leverage.
    leverage, down, up, leverage_facts = negotiability({**row, "condition": None}, today, history, keywords, None)
    offer, offer_pct, _, capped = recommend_offer(price, None, 1.0, leverage, buy_cfg)
    typical = buy_cfg.get("typical_discount", 0.035)
    down.insert(0, buy_cfg.get("typical_source") or f"homes typically go about {typical:.1%} under asking")
    if capped:
        down.append(f"held at the £{cap:,} LISA cap")
    lisa, gap = lisa_fit(price, cap)
    if gap:
        facts.append(f"Asking is £{gap:,} over the £{cap:,} LISA cap")
    points, warnings = penalties(row, keywords)
    why = offer_line(offer, offer_pct, down, up)
    if row.get("auction"):  # the asking price is only a guide, so an offer under it would mislead
        offer = offer_pct = None
        why = ("For sale by auction: the price is a guide and it may sell for more. Read the legal pack and have the "
               "money arranged before bidding.")

    condition = row["condition"] / 10 if row.get("condition") is not None else UNRATED
    preference = preference_score(row, buy_cfg.get("prefer") or {})
    total = 100 * (weights["land"] * row["land"] / 10 + weights["closeness"] * (0.5 if closeness is None else closeness)
                   + weights["condition"] * condition + weights["preference"] * preference
                   + weights["lisa"] * lisa) - points
    return {
        "land_score": round(clamp(total, 0, 100), 1), "miles": miles,
        "land_signals": json.dumps([why, *facts, *leverage_facts, *warnings]),
        "offer_price": offer, "offer_vs_asking": None if offer_pct is None else round(offer_pct, 4),
        "offer_why": why, "lisa_gap": gap,
        "score_condition": round(condition, 3) if row.get("condition") is not None else None,
        "score_preference": round(preference, 3), "score_lisa": round(lisa, 3), "repair_cost": row.get("repair_cost"),
        "price_per_sqm": round(price / row["size_sqm"]) if row.get("size_sqm") else None, "area": row.get("area"),
    }


# ---------------------------------------------------------------- rent


def score_rent(row: dict, bench: dict, cfg: dict, today: date, history: list[tuple[str, int]]) -> dict:
    weights = cfg["weights"]
    keywords = find_keywords(*listing_text(row))
    price, beds = row["price"], row.get("bedrooms")
    signals: list[str] = []

    benchmark = ratio = None
    if beds:
        benchmark = bench["rent_by_beds"].get(beds)
        if benchmark is None and bench["rent_per_bed"]:
            benchmark = bench["rent_per_bed"] * beds
        if benchmark:
            ratio = price / benchmark
            signals.append(f"{versus(ratio).capitalize()} the median {beds}-bed rent (£{benchmark:,.0f})")
    value = value_score(ratio)
    if row.get("size_sqm"):
        signals.append(f"{row['size_sqm']:.0f} m², £{price / row['size_sqm']:.1f} per m² a month")

    extras = 0.4
    if row.get("has_parking") or "parking" in keywords:
        extras += 0.4
        signals.append("Parking")
    if "pets" in keywords and "no_pets" not in keywords:
        extras += 0.2
        signals.append("Pets considered")
    elif "no_pets" in keywords:
        signals.append("No pets")

    if row.get("listed_on"):
        days = (today - date.fromisoformat(row["listed_on"])).days
        signals.append(f"Listed {days} days ago")
    first = history[0][1] if history else price
    if first and price < first:
        signals.append(f"Reduced from £{first:,}")
    elif row.get("rm_reduced_on"):
        signals.append(f"Reduced on {date.fromisoformat(row['rm_reduced_on']):%d %b %Y}")
    if row.get("let_available"):
        available = date.fromisoformat(row["let_available"])
        signals.append("Available now" if available <= today else f"Available {available:%d %b %Y}")
    if row.get("furnish_type"):
        signals.append(row["furnish_type"])

    total = 100 * (weights["area"] * row["area_rating"] / 10 + weights["value"] * value
                   + weights["extras"] * clamp(extras))
    return {
        "area": row["area"],
        "score": round(clamp(total, 0, 100), 1),
        "score_area": round(row["area_rating"] / 10, 3),
        "score_value": round(value, 3),
        "score_extras": round(clamp(extras), 3),
        "price_per_sqm": round(price / row["size_sqm"], 1) if row.get("size_sqm") else None,
        "benchmark": round(benchmark) if benchmark else None,
        "value_vs_benchmark": round(ratio - 1, 3) if ratio else None,
        "signals": json.dumps(signals),
    }
