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
                r"parking space"],
}


def clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def find_keywords(*texts: str | None) -> set[str]:
    blob = " ".join(t for t in texts if t).lower()
    return {name for name, patterns in KEYWORDS.items() if any(re.search(p, blob) for p in patterns)}


def listing_text(row: dict) -> list[str]:
    features = row.get("key_features") or "[]"
    if isinstance(features, str):
        features = json.loads(features)
    return [row.get("summary") or "", " ".join(features), row.get("description") or ""]


# ---------------------------------------------------------------- areas


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6371 * math.hypot(x, y)


def assign_area(address: str | None, lat: float | None, lon: float | None, areas_cfg: dict) -> tuple[str, float]:
    """(area name, rating 0-10). Uses the locality the agent wrote, else the nearest area centre."""
    areas = areas_cfg.get("list", [])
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


# ---------------------------------------------------------------- value


def build_benchmarks(pool: list[dict], channel: str) -> dict:
    """Medians to compare against. Buy: £ per m² by area. Rent: rent by bedroom count."""
    if channel == "buy":
        sized = [r for r in pool if r.get("price") and r.get("size_sqm")]
        by_area: dict[str, list[float]] = {}
        for r in sized:
            by_area.setdefault(r["area"], []).append(r["price"] / r["size_sqm"])
        by_beds: dict[int, list[float]] = {}
        for r in pool:
            if r.get("price") and r.get("bedrooms"):
                by_beds.setdefault(r["bedrooms"], []).append(r["price"])
        return {
            "sqm_overall": median(r["price"] / r["size_sqm"] for r in sized) if sized else None,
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


def value_score(ratio: float | None, confidence: float = 1.0) -> float:
    """ratio = this listing / benchmark. 25% cheaper scores 1, level 0.5, 25% dearer 0."""
    if ratio is None:
        return 0.5
    return clamp(0.5 + (1 - ratio) * 2 * confidence)


# ---------------------------------------------------------------- buy


def negotiability(row: dict, today: date, history: list[tuple[str, int]], keywords: set[str],
                  value_ratio: float | None) -> tuple[float, list[str]]:
    """0-1: how likely a below-asking offer lands. Heuristic, from what the listing shows."""
    score, signals = 0.3, []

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
        signals.append(f"On the market {days} days" if days >= 14 else f"New: listed {days} days ago")

    drops = sum(1 for (_, a), (_, b) in zip(history, history[1:]) if b < a)
    first = history[0][1] if history else row.get("price")
    total_drop = (first - row["price"]) / first if first and row.get("price") else 0
    if drops or row.get("rm_reduced_on"):
        score += 0.15
        if drops >= 2 or total_drop >= 0.05:
            score += 0.10
        if total_drop > 0:
            signals.append(f"Reduced {total_drop:.1%} since first seen (was £{first:,})")
        else:
            signals.append(f"Reduced on {date.fromisoformat(row['rm_reduced_on']):%d %b %Y}")

    qualifier = (row.get("price_qualifier") or "").strip().lower()
    if qualifier in ("offers over", "offers in excess of"):
        score -= 0.10
        signals.append(f"Priced as '{row['price_qualifier']}'")
    elif qualifier == "fixed price":
        score -= 0.20
        signals.append("Fixed price")
    elif qualifier in ("offers in region of", "guide price", "offers invited", "from"):
        score += 0.05
        signals.append(f"Priced as '{row['price_qualifier']}'")

    if "no_chain" in keywords:
        score += 0.10
        signals.append("No chain")
    if "motivated" in keywords:
        score += 0.10
        signals.append("Wording suggests a keen seller")
    if "probate" in keywords:
        score += 0.05
        signals.append("Probate or executor sale")
    if "needs_work" in keywords:
        score += 0.05
        signals.append("Needs work")
    if value_ratio is not None and value_ratio > 1.15:
        score += 0.10
        signals.append("Priced well above similar homes, so room to come down")
    return clamp(score), signals


def score_buy(row: dict, bench: dict, cfg: dict, today: date, history: list[tuple[str, int]]) -> dict:
    weights = cfg["weights"]
    cap = cfg.get("lisa_price_cap", 450000)
    keywords = find_keywords(*listing_text(row))
    price = row["price"]
    signals: list[str] = []

    ppsqm = benchmark = ratio = None
    confidence = 1.0
    if row.get("size_sqm"):
        ppsqm = price / row["size_sqm"]
        benchmark = bench["sqm_by_area"].get(row["area"]) or bench["sqm_overall"]
        scope = row["area"] if row["area"] in bench["sqm_by_area"] else "Chester"
        if benchmark:
            ratio = ppsqm / benchmark
            signals.append(f"£{ppsqm:,.0f} per m², {versus(ratio)} the {scope} median (£{benchmark:,.0f})")
    else:
        benchmark = bench["price_by_beds"].get(row.get("bedrooms"))
        confidence = 0.6  # price per bedroom is a much rougher guide
        if benchmark:
            ratio = price / benchmark
            signals.append(f"No floor area listed; {versus(ratio)} the median "
                           f"{row['bedrooms']}-bed (£{benchmark:,.0f})")
        else:
            signals.append("No floor area listed")
    value = value_score(ratio, confidence)

    nego, nego_signals = negotiability(row, today, history, keywords, ratio)
    signals += nego_signals
    discount = 0.01 + 0.09 * nego
    target = int(round(price * (1 - discount), -3))

    gap = max(0, price - cap)
    if gap == 0:
        lisa = 1.0
    else:
        needed = gap / price
        lisa = 0.8 * clamp(1 - needed / 0.10)
        verdict = "plausible" if needed <= discount else "a stretch"
        signals.append(f"£{gap:,} ({needed:.1%}) over the £{cap:,} LISA cap: {verdict}")

    total = 100 * (weights["area"] * row["area_rating"] / 10 + weights["value"] * value
                   + weights["negotiability"] * nego + weights["lisa"] * lisa)
    if not row.get("tenure"):
        signals.append("Tenure not stated: check it is freehold")
    elif row["tenure"].upper() != "FREEHOLD":
        total -= 5
        signals.append(row["tenure"].replace("_", " ").capitalize())
    if row.get("flooded"):
        total -= 5
        signals.append("Flooded in the last five years")
    if "cash_only" in keywords:
        total -= 30
        signals.append("Cash buyers only")

    return {
        "area": row["area"],
        "score": round(clamp(total, 0, 100), 1),
        "score_area": round(row["area_rating"] / 10, 3),
        "score_value": round(value, 3),
        "score_negotiability": round(nego, 3),
        "score_lisa": round(lisa, 3),
        "price_per_sqm": round(ppsqm) if ppsqm else None,
        "benchmark": round(benchmark) if benchmark else None,
        "value_vs_benchmark": round(ratio - 1, 3) if ratio else None,
        "est_discount_pct": round(discount * 100, 1),
        "target_price": target,
        "lisa_gap": gap,
        "signals": json.dumps(signals),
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
