"""What is around each house for sale: flood risk, road and railway noise, and how long it takes to get to places.

Flood risk is the Environment Agency's and noise is Defra's. Their maps are fetched a patch at a time, as both
services turn away anyone who asks house by house. Travel times come from OpenStreetMap routing.
None of it is part of the score.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections import defaultdict

import requests

from . import db

VERSION = "1"                # change it to have every house looked up again
DEFRA = "https://environment.data.gov.uk/spatialdata/"
FLOOD_MAPS = {               # column -> dataset, layer
    "flood_rivers": ("nafra2-risk-of-flooding-from-rivers-and-sea", "rofrs_4band"),
    "flood_surface": ("nafra2-risk-of-flooding-from-surface-water", "rofsw"),
}
RAIL_MAP = ("rail-noise-lden-england-round-3", "Rail_Noise_Lden_England_Round_3")
ROAD_MAP = ("road-noise-all-metrics-england-round-4",
            "562c9d56-7c2d-4d42-83bb-578d6e97a517__Road_Noise_Lden_England_Round_4_All")
DRIVING = "https://router.project-osrm.org/table/v1/driving/"
WALKING = "https://valhalla1.openstreetmap.de/sources_to_targets"
MAX_WALK_KM = 8              # nobody walks further, and the router turns long ones down
PAUSE_S = 5                  # between requests to Defra
PATCH_M = 4000               # houses in the same square this size share their requests
MARGIN_M = 100
PIN_M = 30                   # a pin is often in the road or a few doors off, so look at a circle round it
NEAR_M = 60
COVERED = 0.2                # the share of that circle a flood band has to cover to count as the house's own
BANDS = ["Very low", "Low", "Medium", "High"]
MAX_ROUTED = 40              # houses per request, to keep each one small


class Unavailable(RuntimeError):
    """A map or router did not give a usable answer."""


# ---------------------------------------------------------------- where things are


def to_grid(lat: float, lon: float) -> tuple[float, float]:
    """Latitude and longitude to British National Grid metres, within about 5 m."""
    def cartesian(lat, lon, a, b):
        e2 = 1 - (b / a) ** 2
        v = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        return (v * math.cos(lat) * math.cos(lon), v * math.cos(lat) * math.sin(lon), (1 - e2) * v * math.sin(lat))

    x, y, z = cartesian(math.radians(lat), math.radians(lon), 6378137.0, 6356752.3142)
    s = 1 + 20.4894e-6
    rx, ry, rz = (math.radians(r / 3600) for r in (-0.1502, -0.2470, -0.8421))
    x, y, z = (-446.448 + x * s - y * rz + z * ry, 125.157 + x * rz + y * s - z * rx, -542.060 - x * ry + y * rx + z * s)

    a, b = 6377563.396, 6356256.909
    e2 = 1 - (b / a) ** 2
    p = math.hypot(x, y)
    phi = math.atan2(z, p * (1 - e2))
    for _ in range(6):
        phi = math.atan2(z + e2 * a / math.sqrt(1 - e2 * math.sin(phi) ** 2) * math.sin(phi), p)
    lam = math.atan2(y, x)

    f0, phi0, lam0, n = 0.9996012717, math.radians(49), math.radians(-2), (a - b) / (a + b)
    sin, cos, tan = math.sin(phi), math.cos(phi), math.tan(phi)
    nu = a * f0 / math.sqrt(1 - e2 * sin ** 2)
    rho = a * f0 * (1 - e2) / (1 - e2 * sin ** 2) ** 1.5
    eta2 = nu / rho - 1
    d, t = phi - phi0, phi + phi0
    m = b * f0 * ((1 + n + 1.25 * n ** 2 + 1.25 * n ** 3) * d
                  - (3 * n + 3 * n ** 2 + 2.625 * n ** 3) * math.sin(d) * math.cos(t)
                  + (1.875 * n ** 2 + 1.875 * n ** 3) * math.sin(2 * d) * math.cos(2 * t)
                  - 35 / 24 * n ** 3 * math.sin(3 * d) * math.cos(3 * t))
    o = lam - lam0
    north = (m - 100000 + nu / 2 * sin * cos * o ** 2 + nu / 24 * sin * cos ** 3 * (5 - tan ** 2 + 9 * eta2) * o ** 4
             + nu / 720 * sin * cos ** 5 * (61 - 58 * tan ** 2 + tan ** 4) * o ** 6)
    east = (400000 + nu * cos * o + nu / 6 * cos ** 3 * (nu / rho - tan ** 2) * o ** 3
            + nu / 120 * cos ** 5 * (5 - 18 * tan ** 2 + tan ** 4 + 14 * eta2 - 58 * tan ** 2 * eta2) * o ** 5)
    return east, north


def circle(e: float, n: float, radius: float, step: float = 5) -> list[tuple[float, float]]:
    """Points on a grid covering a circle."""
    k = int(radius // step)
    return [(e + i * step, n + j * step) for i in range(-k, k + 1) for j in range(-k, k + 1)
            if math.hypot(i * step, j * step) <= radius]


def inside(e: float, n: float, rings: list) -> bool:
    """Is the point in this polygon, holes left out?"""
    odd = False
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            if (y1 > n) != (y2 > n) and e < (x2 - x1) * (n - y1) / (y2 - y1) + x1:
                odd = not odd
    return odd


class Shapes:
    """The polygons of one map, each with its value, quick to look a point up in."""

    def __init__(self, features: list[dict], value) -> None:
        self.parts = []
        for f in features:
            geometry = f.get("geometry") or {}
            polygons = {"Polygon": [geometry.get("coordinates")], "MultiPolygon": geometry.get("coordinates")}.get(geometry.get("type"), [])
            for rings in polygons:
                xs, ys = zip(*rings[0])
                self.parts.append((min(xs), min(ys), max(xs), max(ys), rings, value(f["properties"])))

    def near(self, e: float, n: float, radius: float) -> "Shapes":
        found = Shapes([], None)
        found.parts = [p for p in self.parts if p[0] <= e + radius and p[2] >= e - radius and p[1] <= n + radius and p[3] >= n - radius]
        return found

    def at(self, e: float, n: float):
        """The highest value covering the point, or None."""
        return max((p[5] for p in self.parts if p[0] <= e <= p[2] and p[1] <= n <= p[3] and inside(e, n, p[4])), default=None)


# ---------------------------------------------------------------- reading the maps


def flood_level(shapes: Shapes, e: float, n: float) -> tuple[str, str | None]:
    """(the band at the house, a worse band close by or None). Close by, only medium and high are worth saying."""
    shapes = shapes.near(e, n, NEAR_M)
    here = [shapes.at(*p) or 0 for p in circle(e, n, PIN_M)]
    own = max((b for b in range(len(BANDS)) if sum(v >= b for v in here) >= COVERED * len(here)), default=0)
    worst = max(shapes.at(*p) or 0 for p in circle(e, n, NEAR_M))
    return BANDS[own], BANDS[worst] if worst > max(own, 1) else None


def parse_grid(text: str) -> tuple[float, float, float, list[list[float]]]:
    """Defra's plain-text grid: (west edge, north edge, cell size, rows from the north)."""
    bounds = re.search(r"Grid bounds: GeneralBounds\[\(([-\d.]+), ([-\d.]+)\), \(([-\d.]+), ([-\d.]+)\)\]", text)
    _, marker, body = text.partition("Contents:")
    if not bounds or not marker:
        raise Unavailable("the noise map did not come back as a grid")
    west, _, east, north = map(float, bounds.groups())
    rows = [[float(v) for v in line.split()] for line in body.splitlines() if re.match(r"\s*-?\d", line)]
    if not rows or len({len(r) for r in rows}) != 1:
        raise Unavailable("the noise map came back incomplete")
    return west, north, (east - west) / len(rows[0]), rows


def road_noise(grid: tuple, e: float, n: float) -> float | None:
    """Decibels at the house: the middle value of the circle, so that a pin in the road does not count as the road."""
    west, north, cell, rows = grid
    found = []
    for x, y in circle(e, n, PIN_M):
        i, j = int((x - west) // cell), int((north - y) // cell)
        if 0 <= j < len(rows) and 0 <= i < len(rows[0]) and rows[j][i] > 0:
            found.append(rows[j][i])
    return round(sorted(found)[len(found) // 2], 1) if found else None


def rail_noise(shapes: Shapes, e: float, n: float) -> float | None:
    """The bottom of the 5-decibel band at the house, or None below the map's lowest (55)."""
    shapes = shapes.near(e, n, PIN_M)
    values = sorted(shapes.at(*p) or 0 for p in circle(e, n, PIN_M))
    return values[len(values) // 2] or None


NOISE_LEVELS = ("Low", "Medium", "High")


def noise_level(road: float | None, rail: float | None) -> str | None:
    """Low is under the World Health Organization's guideline for road traffic, 53 decibels averaged over the day,
    evening and night. High is 60 or more."""
    loudest = max(road or 0, rail or 0)
    return None if not loudest else "Low" if loudest < 53 else "Medium" if loudest < 60 else "High"


# ---------------------------------------------------------------- fetching


def ask(url: str, params, session, pause: float) -> requests.Response:
    """One request, waiting before it, and again for longer if told to slow down."""
    for wait in (pause, pause * 6, pause * 12):
        time.sleep(wait)
        resp = session.get(url, params=params, timeout=90, headers={"User-Agent": "house-hunt"})
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
    raise Unavailable("asked to slow down three times")


def fetch_shapes(source: tuple[str, str], box: tuple, value, session, pause: float) -> Shapes:
    dataset, layer = source
    west, south, east, north = box
    params = {"service": "WMS", "version": "1.1.1", "request": "GetMap", "layers": layer, "styles": "",
              "srs": "EPSG:27700", "bbox": f"{west},{south},{east},{north}", "format": "application/json;type=geojson",
              "width": max(2, (east - west) // 2), "height": max(2, (north - south) // 2)}   # 2 m, as fine as the maps go
    data = ask(f"{DEFRA}{dataset}/wms", params, session, pause).json()
    if data.get("type") != "FeatureCollection":
        raise Unavailable(f"{dataset} did not answer with shapes")
    return Shapes(data["features"], value)


def fetch_grid(box: tuple, session, pause: float) -> tuple:
    dataset, coverage = ROAD_MAP
    west, south, east, north = box
    params = [("service", "WCS"), ("version", "2.0.1"), ("request", "GetCoverage"), ("coverageId", coverage),
              ("format", "text/plain"), ("subset", f"E({west},{east})"), ("subset", f"N({south},{north})")]
    return parse_grid(ask(f"{DEFRA}{dataset}/wcs", params, session, pause).text)


def in_england(postcodes: list[str], session) -> dict[str, bool]:
    """Which postcodes are in England, the only country these maps cover. Any it does not know are left out."""
    found = {}
    for i in range(0, len(postcodes), 100):
        resp = session.post("https://api.postcodes.io/postcodes", json={"postcodes": postcodes[i:i + 100]}, timeout=30)
        resp.raise_for_status()
        found.update({r["query"]: r["result"]["country"] == "England" for r in resp.json()["result"] if r["result"]})
    return found


def patches(houses: list[dict]) -> list[tuple[tuple, list[dict]]]:
    """Houses grouped by square, each group with the smallest box that holds it."""
    groups = defaultdict(list)
    for h in houses:
        h["e"], h["n"] = to_grid(h["lat"], h["lon"])
        groups[h["e"] // PATCH_M, h["n"] // PATCH_M].append(h)
    return [((int(min(h["e"] for h in g)) - MARGIN_M, int(min(h["n"] for h in g)) - MARGIN_M,
              int(max(h["e"] for h in g)) + MARGIN_M, int(max(h["n"] for h in g)) + MARGIN_M), g) for g in groups.values()]


def look_up(box: tuple, houses: list[dict], session, pause: float) -> dict[int, dict]:
    """Flood risk and noise for the houses in one patch."""
    floods = {column: fetch_shapes(source, box, lambda p: BANDS.index(p["risk_band"]), session, pause)
              for column, source in FLOOD_MAPS.items()}
    rail = fetch_shapes(RAIL_MAP, box, lambda p: float(re.match(r"[\d.]+", p["noiseclass"].lstrip(">=< ")).group()), session, pause)
    grid = fetch_grid(box, session, pause)
    out = {}
    for h in houses:
        found = {}
        found["flood_rivers"], nearby = flood_level(floods["flood_rivers"], h["e"], h["n"])
        found["flood_surface"], _ = flood_level(floods["flood_surface"], h["e"], h["n"])  # most roads hold some water
        notes = [f"{nearby} flood risk from rivers and the sea within {NEAR_M} m"] if nearby else []
        found["flood"] = max(found["flood_rivers"], found["flood_surface"], key=BANDS.index)
        found["noise_road"], found["noise_rail"] = road_noise(grid, h["e"], h["n"]), rail_noise(rail, h["e"], h["n"])
        found["noise"] = noise_level(found["noise_road"], found["noise_rail"])
        out[h["id"]] = {**found, "around_notes": json.dumps(notes)}
    return out


def minutes(seconds: float | None) -> int | None:
    return None if seconds is None else max(1, round(seconds / 60))


def drives(houses: list[dict], places: list[dict], session) -> list[list[int | None]]:
    points = [(h["lat"], h["lon"]) for h in houses] + [tuple(p["at"]) for p in places]
    data = ask(DRIVING + ";".join(f"{lon},{lat}" for lat, lon in points),
               {"sources": ";".join(map(str, range(len(houses)))), "annotations": "duration",
                "destinations": ";".join(map(str, range(len(houses), len(points))))}, session, 1).json()
    if data.get("code") != "Ok":
        raise Unavailable(f"no driving times: {data.get('code')}")
    return [[minutes(s) for s in row] for row in data["durations"]]


def walks(houses: list[dict], place: dict, session) -> list[int | None]:
    """Minutes on foot to one place, for the houses near enough to it."""
    e, n = to_grid(*place["at"])
    near = [h for h in houses if math.dist((e, n), to_grid(h["lat"], h["lon"])) <= MAX_WALK_KM * 1000]
    if not near:
        return [None] * len(houses)
    spot = lambda at: {"lat": at[0], "lon": at[1]}
    request = {"sources": [spot((h["lat"], h["lon"])) for h in near], "targets": [spot(place["at"])], "costing": "pedestrian"}
    # No spaces: the router does not read them back from the address.
    data = ask(WALKING, {"json": json.dumps(request, separators=(",", ":"))}, session, 1).json()
    times = {h["id"]: minutes(row[0]["time"]) for h, row in zip(near, data["sources_to_targets"], strict=True)}
    return [times.get(h["id"]) for h in houses]


def journeys(houses: list[dict], places: list[dict], session) -> dict[int, dict]:
    """listing id -> place -> minutes by car and on foot."""
    by_car = drives(houses, places, session)
    on_foot = [walks(houses, p, session) for p in places]
    return {h["id"]: {p["name"]: {"drive": by_car[i][j], "walk": on_foot[j][i]} for j, p in enumerate(places)}
            for i, h in enumerate(houses)}


# ---------------------------------------------------------------- the run


def refresh(conn: sqlite3.Connection, cfg: dict, pause: float = PAUSE_S, session=None) -> dict:
    """Look up houses that are new or have moved on the map. Each patch is saved as it comes, so a run that stops keeps it."""
    session = session or requests.Session()
    places = (cfg.get("travel") or {}).get("places") or []
    rows = [dict(r) for r in conn.execute(
        "SELECT id, lat, lon, postcode, around_key, travel_key FROM listings WHERE channel IN ('buy', 'land') "
        f"AND status = 'active' AND {db.IN_MARKET} AND lat IS NOT NULL AND lon IS NOT NULL")]
    done = {"around": 0, "travel": 0}

    for r in rows:
        r["key"] = f"{VERSION}:{r['lat']},{r['lon']}"
    todo = [r for r in rows if r["around_key"] != r["key"]]
    if todo:
        england = in_england(sorted({r["postcode"] for r in todo if r["postcode"]}), session)
        for r in todo:
            if england.get(r["postcode"]) is False:
                db.save_fields(conn, r["id"], AROUND_BLANK | {"around_key": r["key"], "around_notes": json.dumps(
                    ["Flood risk and noise not checked: it is in Wales, and these maps cover England"])})
                done["around"] += 1
        conn.commit()
        for box, houses in patches([r for r in todo if england.get(r["postcode"])]):
            for listing_id, found in look_up(box, houses, session, pause).items():
                db.save_fields(conn, listing_id, {**found, "around_key": next(h["key"] for h in houses if h["id"] == listing_id)})
            conn.commit()
            done["around"] += len(houses)

    for r in rows:
        r["key"] = json.dumps([r["lat"], r["lon"], places])
    todo = [r for r in rows if r["travel_key"] != r["key"]] if places else []
    for i in range(0, len(todo), MAX_ROUTED):
        batch = todo[i:i + MAX_ROUTED]
        found = journeys(batch, places, session)
        for r in batch:
            db.save_fields(conn, r["id"], {"travel_key": r["key"], "travel": json.dumps(found[r["id"]])})
        conn.commit()
        done["travel"] += len(batch)
    return done


AROUND_BLANK = {"flood": None, "flood_rivers": None, "flood_surface": None, "noise": None, "noise_road": None, "noise_rail": None}


def describe(row: dict) -> list[str]:
    """The flood, noise and travel lines shown under a house."""
    lines = []
    if row.get("flood"):
        lines.append(f"Flood risk: {row['flood_rivers'].lower()} from rivers and the sea, {row['flood_surface'].lower()} from surface water")
    if row.get("noise"):
        rail = f", railway {row['noise_rail']:.0f} dB or more" if row.get("noise_rail") else ""
        road = f"road {row['noise_road']:.0f} dB" if row.get("noise_road") else "no road noise mapped"
        lines.append(f"Noise: {row['noise'].lower()} ({road}{rail}, averaged over day and night)")
    lines += json.loads(row.get("around_notes") or "[]")
    trips = []
    for place, times in json.loads(row.get("travel") or "{}").items():
        ways = [f"{times[mode]} min {word}" for mode, word in (("drive", "drive"), ("walk", "walk"))
                if times.get(mode) is not None and (mode == "drive" or times[mode] <= 60)]
        if ways:
            trips.append(f"{place} {' or '.join(ways)}")
    if trips:
        lines.append("Travel, without traffic: " + "; ".join(trips))
    return lines
