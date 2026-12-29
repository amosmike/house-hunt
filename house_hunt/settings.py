"""config.yaml holds what anyone may read; .env holds the private part: budget, area ratings, preferences, mail login."""
from __future__ import annotations

import os
from pathlib import Path

import yaml


def _number(text: str) -> int | float:
    value = float(text)
    return int(value) if value.is_integer() else value


# .env name -> where the value goes in the config, and its type
PRIVATE = {
    "SEARCH_LOCATION": (("location", "identifier"), str),
    "SEARCH_RADIUS_MILES": (("location", "radius_miles"), _number),
    "BUY_MAX_PRICE": (("buy", "max_price"), int),
    "RENT_MAX_PRICE": (("rent", "max_price"), int),
    "PREFER_TYPE": (("buy", "prefer", "property_type"), str),
    "PREFER_BEDROOMS": (("buy", "prefer", "bedrooms"), int),
    "MORTGAGE_EXAMPLE_PRICE": (("market", "mortgage", "example_price"), int),
    "AREA_DEFAULT_RATING": (("areas", "default_rating"), _number),
}
OPTIONAL = {"PREFER_TYPE", "PREFER_BEDROOMS"}  # leave blank for no preference


class SettingsError(Exception):
    """Something is missing or wrong in .env. Messages name the setting, never its value: Actions logs are public."""


def read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                name, value = line.split("=", 1)
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[name.strip()] = value
    return values


def parse_ratings(text: str, known: set[str]) -> dict[str, float]:
    """'Hoole:9, Newton:7' -> {'Hoole': 9.0, 'Newton': 7.0}"""
    ratings = {}
    for position, item in enumerate((i for i in text.split(",") if i.strip()), start=1):
        name, _, rating = item.rpartition(":")
        try:
            value = float(rating)
        except ValueError:
            raise SettingsError(f"AREA_RATINGS: entry {position} should look like Name:7") from None
        if name.strip() not in known or not 0 <= value <= 10:
            raise SettingsError(f"AREA_RATINGS: entry {position} needs an area from config.yaml and a rating from 0 to 10")
        ratings[name.strip()] = value
    return ratings


def load(config_path: Path, env_path: Path) -> dict:
    """The full config. Real environment variables win over .env."""
    cfg = yaml.safe_load(config_path.read_text())
    for name, value in read_env_file(env_path).items():
        if not os.environ.get(name):
            os.environ[name] = value

    missing = [n for n in (*PRIVATE, "AREA_RATINGS") if n not in OPTIONAL and not os.environ.get(n)]
    if missing:
        raise SettingsError(f"Missing from .env: {', '.join(missing)}. Copy .env.example to .env and fill it in "
                            "(on GitHub, that is the HOUSE_HUNT_ENV secret).")
    for name, (keys, kind) in PRIVATE.items():
        text = os.environ.get(name)
        if not text:
            continue
        try:
            value = kind(text)
        except ValueError:
            raise SettingsError(f"{name} should be a number") from None
        target = cfg
        for key in keys[:-1]:
            target = target.setdefault(key, {})
        target[keys[-1]] = value

    areas = cfg["areas"]
    ratings = parse_ratings(os.environ["AREA_RATINGS"], {a["name"] for a in areas["list"]})
    for area in areas["list"]:
        area["rating"] = ratings.get(area["name"], areas["default_rating"])
    return cfg
