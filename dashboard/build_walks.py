"""Draw how far you can walk from Chester station in 20 and 30 minutes, by real streets and paths, not a circle.

    python dashboard/build_walks.py      # writes dashboard/walks.csv

Only needed again if the paths change much. The areas come from Valhalla, a router for OpenStreetMap.
"""
from __future__ import annotations

import csv
from pathlib import Path

import requests

ROUTER = "https://valhalla1.openstreetmap.de/isochrone"
STATION = ("Chester station", 53.1961, -2.8801)   # the way out to the street, on the south side
MINUTES = (20, 30)


def rows(features: list[dict]) -> list[dict]:
    name, lat, lon = STATION
    out = [{"kind": "station", "name": name, "shape": f"{lon} {lat}"}]
    for f in sorted(features, key=lambda f: f["properties"]["contour"]):
        geometry, limit = f["geometry"], round(f["properties"]["contour"])
        polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
        out.append({"kind": f"walk_{limit}", "name": f"{limit} min walk from {name}", "shape": ";".join(
            ",".join(f"{x:.5f} {y:.5f}" for x, y in ring) for rings in polygons for ring in rings)})
    return out


def main() -> None:
    _, lat, lon = STATION
    resp = requests.post(ROUTER, timeout=60, headers={"User-Agent": "house-map-builder/1.0"}, json={
        "locations": [{"lat": lat, "lon": lon}], "costing": "pedestrian", "polygons": True, "generalize": 15,
        "denoise": 0.1, "contours": [{"time": m} for m in MINUTES]})
    resp.raise_for_status()
    found = rows(resp.json()["features"])
    path = Path(__file__).with_name("walks.csv")
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["kind", "name", "shape"])
        writer.writeheader()
        writer.writerows(found)
    print(f"Wrote {len(found)} features to {path}")


if __name__ == "__main__":
    main()
