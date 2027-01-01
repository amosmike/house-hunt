"""Draw the map's background once: rivers, roads, railways, parks and place names from OpenStreetMap.

    python dashboard/build_basemap.py      # writes dashboard/basemap.csv

Only needed again if the search area moves. A Claude artifact cannot load map tiles, so the page draws these itself.
"""
from __future__ import annotations

import csv
import math
from collections import defaultdict
from pathlib import Path

import requests

OVERPASS = "https://overpass-api.de/api/interpreter"
WIDE = (52.96, -3.45, 53.42, -2.38)   # the farms and land search: south, west, north, east
CHESTER = (53.14, -2.98, 53.25, -2.79)  # the main search, in more detail
QUERY = """[out:json][timeout:120];(
way[highway~"^(motorway|trunk|primary)$"]({wide});way[highway~"^(secondary|tertiary)$"]({chester});
way[waterway~"^(river|canal)$"]({wide});way[railway=rail][service!~"."]({wide});way[natural=coastline]({wide});
way[leisure=park]({chester});way[natural=water]({wide});relation[natural=water]({wide});
node[place~"^(city|town|village|suburb|neighbourhood)$"]({wide}););out tags geom;"""
KM = 111.32
SQUASH = math.cos(math.radians(53.2))  # a degree of longitude is this much of a degree of latitude here
SMALLEST_KM2 = {"park": 0.03, "water": 0.15}


def kind_of(tags: dict) -> str | None:
    road = tags.get("highway")
    if road:
        return "motorway" if road in ("motorway", "trunk") else "road" if road == "primary" else "street"
    if tags.get("railway") == "rail":
        return "rail"
    if tags.get("natural") == "coastline":
        return "coast"
    return tags.get("waterway") if tags.get("waterway") in ("river", "canal") else \
        "water" if tags.get("natural") == "water" else "park" if tags.get("leisure") == "park" else None


def join(lines: list[list]) -> list[list]:
    """Chain lines that meet end to end: OpenStreetMap cuts a road wherever a detail changes."""
    lines = [list(line) for line in lines if len(line) > 1]
    starts = defaultdict(list)
    for i, line in enumerate(lines):
        starts[line[0]].append(i)
    used: set[int] = set()
    ends = {line[-1] for line in lines}
    out = []
    for i in sorted(range(len(lines)), key=lambda i: lines[i][0] in ends):  # true beginnings first
        if i in used:
            continue
        used.add(i)
        chain = lines[i]
        while (after := next((j for j in starts[chain[-1]] if j not in used), None)) is not None:
            used.add(after)
            chain = chain + lines[after][1:]
        out.append(chain)
    return out


def rings(lines: list[list]) -> list[list]:
    """Closed outlines from pieces that may run either way round."""
    left, out = [list(line) for line in lines if len(line) > 1], []
    while left:
        ring = left.pop()
        while ring[0] != ring[-1]:
            i = next((i for i, l in enumerate(left) if ring[-1] in (l[0], l[-1])), None)
            if i is None:
                break
            piece = left.pop(i)
            ring += piece[1:] if piece[0] == ring[-1] else piece[-2::-1]
        if ring[0] == ring[-1]:
            out.append(ring)
    return out


def simplify(line: list, metres: float) -> list:
    """Drop points that bend the line by less than this (Douglas-Peucker)."""
    limit, keep, stack = metres / 1000 / KM, {0, len(line) - 1}, [(0, len(line) - 1)]
    while stack:
        a, b = stack.pop()
        (y1, x1), (y2, x2) = line[a], line[b]
        dx, dy = (x2 - x1) * SQUASH, y2 - y1
        length = math.hypot(dx, dy)
        worst, at = 0.0, None
        for i in range(a + 1, b):
            px, py = (line[i][1] - x1) * SQUASH, line[i][0] - y1
            off = abs(dx * py - dy * px) / length if length else math.hypot(px, py)
            if off > worst:
                worst, at = off, i
        if at is not None and worst > limit:
            keep.add(at)
            stack += [(a, at), (at, b)]
    return [line[i] for i in sorted(keep)]


def area_km2(ring: list) -> float:
    return abs(sum(a[1] * b[0] - b[1] * a[0] for a, b in zip(ring, ring[1:]))) / 2 * KM * KM * SQUASH


def shape(line: list) -> str:
    return ",".join(f"{lon:.5f} {lat:.5f}" for lat, lon in line)


def rows(elements: list[dict]) -> list[dict]:
    lines: dict[tuple[str, str], list] = defaultdict(list)
    out = []
    points = lambda geometry: [(p["lat"], p["lon"]) for p in geometry if p]
    for e in elements:
        tags = e.get("tags", {})
        if e["type"] == "node":
            out.append({"kind": tags["place"], "name": tags.get("name"), "shape": shape([(e["lat"], e["lon"])])})
            continue
        kind = kind_of(tags)
        if kind in ("water", "park"):
            pieces = [points(m["geometry"]) for m in e.get("members", []) if m.get("role") != "inner" and m.get("geometry")] \
                if e["type"] == "relation" else [points(e.get("geometry", []))]
            big = [r for r in rings(pieces) if area_km2(r) > SMALLEST_KM2[kind]]
            if big:
                out.append({"kind": kind, "name": tags.get("name"), "shape": ";".join(shape(simplify(r, 8)) for r in big)})
        elif kind:
            lines[kind, tags.get("ref") or tags.get("name") or ""].append(points(e["geometry"]))
    for (kind, name), pieces in lines.items():
        long = [line for line in (simplify(p, 8) for p in join(pieces)) if len(line) > 1]
        out.append({"kind": kind, "name": name, "shape": ";".join(map(shape, long))})
    return sorted((r for r in out if r["shape"]), key=lambda r: (r["kind"], r["name"] or "", r["shape"]))


def main() -> None:
    box = lambda b: ",".join(map(str, b))
    resp = requests.post(OVERPASS, data={"data": QUERY.format(wide=box(WIDE), chester=box(CHESTER))}, timeout=180,
                         headers={"User-Agent": "house-map-builder/1.0"})
    resp.raise_for_status()
    found = rows(resp.json()["elements"])
    path = Path(__file__).with_name("basemap.csv")
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["kind", "name", "shape"])
        writer.writeheader()
        writer.writerows(found)
    print(f"Wrote {len(found)} features to {path}")


if __name__ == "__main__":
    main()
