"""Which schools' catchments a house is in, and how good those schools are.

Catchments come from the council, results from the Department for Education and inspections from Ofsted, all open
data. They are refreshed monthly into data/catchments.json and data/schools.csv; placing a house needs no network.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean

import requests

CATCHMENTS_URL = "https://maps.cheshireeast.gov.uk/geoserver/CWaCOpenData/wfs"  # hosts both Cheshire councils' maps
LAYERS = {"primary": "AU_S_PrimaryCatchments_POLY_CURRENT", "secondary": "AU_S_SecondaryCatchments_POLY_CURRENT"}
OFSTED_URL = ("https://www.gov.uk/api/content/government/statistical-data-sets/"
              "monthly-management-information-ofsteds-school-inspections-outcomes")
RESULTS_URL = "https://api.education.gov.uk/statistics/v1/data-sets"
RESULTS = {  # the data set, the measure, and the filter options that mean "every pupil"
    "primary": ("019afee4-e5d0-72f9-9a8f-d7a1a56eac1d", "expected_standard_pupil_percent",
                {"breakdown": "Total", "breakdown_topic": "All pupils", "subject": "Reading, writing and maths"}),
    "secondary": ("19e39901-a96c-be76-b9c2-6af54ae076d2", "engmath_95_percent",
                  {"disadvantage_status": "Total", "first_language": "Total", "mobility": "Total",
                   "prior_attainment": "Total", "sex": "Total"}),
}
PHASES = tuple(LAYERS)
COLUMNS = ["phase", "catchment", "school", "urn", "church", "results_percent", "results_years", "results", "ofsted",
           "ofsted_on", "ofsted_url"]
GRADES = {"1": "Outstanding", "2": "Good", "3": "Requires improvement", "4": "Inadequate"}
REPORT_CARD = ["Inclusion", "Curriculum and teaching", "Achievement", "Attendance and behaviour",
               "Personal development and wellbeing", "Early years (where applicable)",
               "Post-16 provision (where applicable)", "Leadership and governance"]
KM_PER_DEGREE = 111.32
NEAR_EDGE_KM = 0.05  # Rightmove's pin is about this good


# ---------------------------------------------------------------- catchments


def _in_ring(lon: float, lat: float, ring: list) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def find(catchments: list[dict], lat: float, lon: float) -> list[str]:
    """The catchments a point is in. Some overlap, which gives a choice of schools."""
    found = set()
    for c in catchments:
        west, south, east, north = c["box"]
        if west <= lon <= east and south <= lat <= north and any(
                _in_ring(lon, lat, outer) and not any(_in_ring(lon, lat, hole) for hole in holes)
                for outer, *holes in c["polygons"]):
            found.add(c["name"])
    return sorted(found)


def near_edge(catchments: list[dict], lat: float, lon: float) -> bool:
    """Would a pin a few doors out put it in a different catchment?"""
    here = find(catchments, lat, lon)
    for step in range(8):
        angle = step * math.pi / 4
        up = NEAR_EDGE_KM * math.sin(angle) / KM_PER_DEGREE
        across = NEAR_EDGE_KM * math.cos(angle) / (KM_PER_DEGREE * math.cos(math.radians(lat)))
        if find(catchments, lat + up, lon + across) != here:
            return True
    return False


def thin(ring: list, metres: float = 20) -> list:
    """Fewer points, for drawing: skip any within this distance of the last one kept."""
    gap, kept = metres / 1000 / KM_PER_DEGREE, [ring[0]]
    for lon, lat in ring[1:-1]:
        if math.hypot((lon - kept[-1][0]) * 0.6, lat - kept[-1][1]) > gap:
            kept.append([lon, lat])
    return [*kept, ring[-1]]


def parse_catchments(features: list[dict], centre: list[float], radius_km: float) -> list[dict]:
    """The council's shapes, keeping only those that reach the area we search."""
    lat, lon = centre
    up, across = radius_km / KM_PER_DEGREE, radius_km / (KM_PER_DEGREE * math.cos(math.radians(lat)))
    kept = []
    for f in features:
        name = re.sub(r"\s+", " ", f["properties"].get("SCHOOL") or "").strip()
        shape = f["geometry"]
        polygons = shape["coordinates"] if shape["type"] == "MultiPolygon" else [shape["coordinates"]]
        polygons = [[[[round(x, 5), round(y, 5)] for x, y, *_ in ring] for ring in polygon] for polygon in polygons]
        points = [p for polygon in polygons for p in polygon[0]]
        if not name or not points:
            continue
        box = [min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)]
        if box[0] <= lon + across and box[2] >= lon - across and box[1] <= lat + up and box[3] >= lat - up:
            kept.append({"name": name, "box": box, "polygons": polygons})
    if not kept:
        raise ValueError("the council's map has no catchments in the search area")
    return sorted(kept, key=lambda c: (c["name"], c["box"]))


def circle(name: str, centre: list[float], radius_km: float) -> dict:
    """A stand-in catchment for a school the council has not drawn yet."""
    lat, lon = centre
    up, across = radius_km / KM_PER_DEGREE, radius_km / (KM_PER_DEGREE * math.cos(math.radians(lat)))
    ring = [[round(lon + across * math.cos(i * math.pi / 12), 5), round(lat + up * math.sin(i * math.pi / 12), 5)]
            for i in range(24)]
    return {"name": name, "box": [lon - across, lat - up, lon + across, lat + up], "polygons": [[[*ring, ring[0]]]]}


def fetch_catchments(session: requests.Session, centre: list[float], radius_km: float) -> dict[str, list[dict]]:
    out = {}
    for phase, layer in LAYERS.items():
        resp = session.get(CATCHMENTS_URL, timeout=120, params={
            "service": "WFS", "version": "1.1.0", "request": "GetFeature", "typeName": layer,
            "outputFormat": "application/json", "srsName": "EPSG:4326"})
        resp.raise_for_status()
        out[phase] = parse_catchments(resp.json()["features"], centre, radius_km)
    return out


# ---------------------------------------------------------------- results


def fetch_results(session: requests.Session, phase: str) -> dict[str, list[float]]:
    """School number -> the share of pupils reaching the standard, for each of the last few years."""
    data_set, measure, everyone = RESULTS[phase]
    resp = session.get(f"{RESULTS_URL}/{data_set}/meta", timeout=120)
    resp.raise_for_status()
    meta = resp.json()
    indicator = next(i["id"] for i in meta["indicators"] if i["column"] == measure)
    criteria = [{"filters": {"eq": next(o["id"] for o in f["options"] if o["label"] == everyone[f["column"]])}}
                for f in meta["filters"]]
    criteria.append({"geographicLevels": {"eq": "SCH"}})
    schools = {o["id"]: o["laEstab"] for level in meta["locations"] if level["level"]["code"] == "SCH"
               for o in level["options"] if o.get("laEstab")}

    def page(number: int) -> dict:
        answer = session.post(f"{RESULTS_URL}/{data_set}/query", timeout=120, json={
            "criteria": {"and": criteria}, "indicators": [indicator], "page": number, "pageSize": 10000})
        answer.raise_for_status()
        return answer.json()

    first = page(1)
    with ThreadPoolExecutor(3) as pool:
        pages = [first, *pool.map(page, range(2, first["paging"]["totalPages"] + 1))]
    out: dict[str, list[float]] = defaultdict(list)
    for row in (r for p in pages for r in p["results"]):
        school = schools.get(row["locations"]["SCH"])
        try:
            value = float(row["values"][indicator])
        except (TypeError, ValueError):  # letters stand for "too few pupils" and "not available"
            continue
        if school:
            out[school].append(value)
    return dict(out)


def beats(value: float, others: list[float]) -> float:
    """0-10: the share of schools in England it does better than. `others` must be sorted."""
    return round(10 * bisect_left(others, value) / len(others), 1)


# ---------------------------------------------------------------- Ofsted


def _day(text: str | None) -> date | None:
    try:
        return datetime.strptime(text or "", "%d/%m/%Y").date()
    except ValueError:
        return None


def latest_ofsted(row: dict) -> tuple[str | None, date | None]:
    """What the newest inspection said, in a few words. Ofsted has changed how it reports twice since 2024."""
    def get(column: str) -> str:
        value = (row.get(column) or "").strip()
        return "" if value == "NULL" else value

    options = []
    card_on = _day(get("Inspection start date"))
    card = {area.split(" (")[0].lower(): get(area) for area in REPORT_CARD if get(area)}
    if card_on and card:
        words = [f"{grade.lower()} for {_and([a for a, g in card.items() if g == grade])}"
                 for grade in ("Urgent improvement", "Needs attention", "Strong standard", "Exceptional")
                 if grade in card.values()]
        options.append((card_on, "; ".join(words) or "expected standard throughout"))
    graded_on = _day(get("Inspection start date of latest OEIF graded inspection"))
    overall = GRADES.get(get("Latest OEIF overall effectiveness"))
    teaching = GRADES.get(get("Latest OEIF quality of education"))
    graded = overall or (f"{teaching} for quality of education" if teaching else None)
    if graded_on and graded:
        options.append((graded_on, graded))
    visit_on, visit = _day(get("Date of latest ungraded inspection")), get("Ungraded inspection overall outcome")
    if visit_on and visit:
        visit = visit.split(" - ")[0]
        options.append((visit_on, f"{visit} (graded {graded} in {graded_on.year})" if graded_on and graded else visit))
    if not options:
        return None, None
    on, words = max(options, key=lambda o: o[0])
    return words, on


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def fetch_ofsted(session: requests.Session) -> list[dict]:
    resp = session.get(OFSTED_URL, timeout=60)
    resp.raise_for_status()
    newest = None
    for a in resp.json()["details"]["attachments"]:
        m = re.search(r"latest inspections as at (\d+ \w+ \d{4})$", a.get("title") or "")
        if m and a["url"].endswith(".csv"):
            day, month, year = m.group(1).split()
            on = datetime.strptime(f"{day} {month[:3]} {year}", "%d %b %Y")
            if newest is None or on > newest[0]:
                newest = (on, a["url"])
    if newest is None:
        raise ValueError("no Ofsted file of latest inspections found")
    resp = session.get(newest[1], timeout=180)
    resp.raise_for_status()
    return list(csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig", errors="replace"))))


# ---------------------------------------------------------------- putting them together


def name_key(name: str) -> str:
    """The council, Ofsted and the schools themselves all write a name differently."""
    text = name.lower().replace("&", "and").replace("'", "").replace("’", "")
    text = re.sub(r"\b(church of england|c of e|cofe|ce)\b", " ce ", text)
    text = re.sub(r"\b(primary|high|school|academy|community|nursery|college|sixth form|6th form|specialist sports|"
                  r"a|and|the)\b", " ", text)
    return re.sub(r"[^a-z]", "", text)


def match(name: str, phase: str, inspected: list[dict], aliases: dict[str, str]) -> dict | None:
    """The Ofsted row for a catchment's school. No match, or more than one, is better than a guess."""
    pool = [r for r in inspected if r["Ofsted phase"].lower() == phase]
    wanted = aliases.get(name, name)
    exact = [r for r in pool if r["School name"].strip() == wanted]
    close = exact or [r for r in pool if name_key(r["School name"]) == name_key(wanted)]
    if not close:  # "Hoole Primary" and "Hoole CE Primary" only count as the same when nothing else fits
        bare = name_key(wanted).replace("ce", "")
        close = [r for r in pool if name_key(r["School name"]).replace("ce", "") == bare]
    return close[0] if len(close) == 1 else None


def build(catchments: dict[str, list[dict]], inspected: list[dict], results: dict[str, dict[str, list[float]]],
          cfg: dict) -> list[dict]:
    """One row for each school with a catchment near the search area."""
    local = [r for r in inspected if r["Local authority"] in cfg["authorities"]]
    rows = []
    for phase in PHASES:
        mainstream = {r["LAESTAB"] for r in inspected if r["Ofsted phase"].lower() == phase}
        averages = {school: mean(years) for school, years in results[phase].items() if school in mainstream}
        ranked = sorted(averages.values())
        for name in sorted({school for c in catchments[phase] for school in split(c["name"])}):
            row = dict.fromkeys(COLUMNS)
            row.update(phase=phase, catchment=name, school=name)
            found = match(name, phase, local, cfg.get("aliases") or {})
            if found:
                words, on = latest_ofsted(found)
                religion = found.get("Designated religious character") or ""
                row.update(school=re.sub(r"\s+", " ", found["School name"]).strip(), urn=found["URN"],
                           church=1 if re.search("church|anglican|catholic|christian|methodist", religion, re.I) else 0,
                           ofsted=words, ofsted_on=on.isoformat() if on else None,
                           ofsted_url=next((v for k, v in found.items() if k.startswith("Web Link")), None))
                if found["LAESTAB"] in averages:
                    average = averages[found["LAESTAB"]]
                    row.update(results_percent=round(average), results_years=len(results[phase][found["LAESTAB"]]),
                               results=beats(average, ranked))
            rows.append(row)
    return rows


def split(name: str) -> list[str]:
    """'Shared Area: A School/B School' -> both. 'No designated school...' -> none."""
    if name.lower().startswith("no designated"):
        return []
    return [n.strip() for n in re.sub(r"^shared area:", "", name, flags=re.I).split("/") if n.strip()]


def refresh(conn: sqlite3.Connection, cfg: dict, data_dir: Path, today: date, force: bool = False) -> int | None:
    """Fetch it all again once a month. Nothing is written unless every source answered."""
    settings = cfg.get("schools")
    if not settings:
        return None
    last = conn.execute("SELECT value FROM meta WHERE key = 'schools_refreshed'").fetchone()
    shapes, table = data_dir / "catchments.json", data_dir / "schools.csv"
    if last and not force and shapes.exists() and table.exists() and \
            date.fromisoformat(last[0]) > today - timedelta(days=settings.get("refresh_days", 30)):
        return None
    session = requests.Session()
    catchments = fetch_catchments(session, settings["centre"], settings["radius_km"])
    for s in settings.get("not_on_map") or []:
        catchments[s["phase"]].append(circle(s["name"], s["centre"], s["radius_km"]))
    rows = build(catchments, fetch_ofsted(session), {p: fetch_results(session, p) for p in PHASES}, settings)
    shapes.write_text(json.dumps(catchments, separators=(",", ":")) + "\n")
    with table.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('schools_refreshed', ?)", (today.isoformat(),))
    conn.commit()
    return len(rows)


def load(data_dir: Path) -> tuple[dict[str, list[dict]], dict[tuple[str, str], dict]] | None:
    shapes, table = data_dir / "catchments.json", data_dir / "schools.csv"
    if not (shapes.exists() and table.exists()):
        return None
    with table.open(newline="") as fh:
        return json.loads(shapes.read_text()), {(r["phase"], r["catchment"]): r for r in csv.DictReader(fh)}


# ---------------------------------------------------------------- one house


def describe(school: dict, phase: str) -> str:
    if not school["urn"]:
        return f"{school['school']} (not on Ofsted's list, so it may have closed or changed its name)"
    church = " (church school: check its admission rules)" if school["church"] == "1" else ""
    results = (f"results better than {float(school['results']) * 10:.0f}% of England's {phase.replace('y', 'ies')}"
               if school["results"] else "no results published yet")
    ofsted = (f"Ofsted {date.fromisoformat(school['ofsted_on']):%b %Y}: {school['ofsted']}"
              if school["ofsted"] else "Not inspected by Ofsted yet")
    return f"{school['school']}{church}: {results}. {ofsted}"


def best(choice: list[dict]) -> float | None:
    """The figure for a house with this choice of schools."""
    # A church school may put churchgoers ahead of the catchment, so do not count on it when there is another.
    open_to_all = [s for s in choice if s["church"] != "1"] or choice
    # One with no results yet could be better or worse than the others, so there is no figure.
    rated = [float(s["results"]) for s in open_to_all if s["results"]]
    return max(rated) if rated and len(rated) == len(open_to_all) else None


def for_house(lat: float | None, lon: float | None, catchments: dict[str, list[dict]],
              table: dict[tuple[str, str], dict]) -> dict:
    """The school columns for one house. Blank where the council has no catchment for it."""
    out = {"primary_school": None, "secondary_school": None, "primary_results": None, "secondary_results": None,
           "schools": None, "school_notes": None}
    if lat is None or lon is None:
        return out
    notes = []
    for phase in PHASES:
        names = [n for c in find(catchments[phase], lat, lon) for n in split(c)]
        found = [table[phase, n] for n in dict.fromkeys(names) if (phase, n) in table]
        if not found:
            notes.append(f"No {phase} catchment here on the council's map")
            continue
        out[f"{phase}_school"] = " or ".join(s["school"] for s in found)
        out[f"{phase}_results"] = best(found)
        notes.append(f"{phase.capitalize()}: " + "; or ".join(describe(s, phase) for s in found))
        if near_edge(catchments[phase], lat, lon):
            notes.append(f"Very near the edge of the {phase} catchment, so check the exact address")
    if out["primary_results"] is not None and out["secondary_results"] is not None:
        out["schools"] = round((out["primary_results"] + out["secondary_results"]) / 2, 1)
    out["school_notes"] = json.dumps(notes) if any(out[f"{p}_school"] for p in PHASES) else None
    return out
