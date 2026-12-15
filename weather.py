#!/usr/bin/env python3
"""Open-Meteo weather forecast fetching and caching."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

import storage

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_TTL = 30 * 60
WEATHER_STALE_MAX = 3 * 3600
WEATHER_RETRY = 5 * 60
WEATHER_DAYS = 5
WEATHER_TIMEOUT = 8
WEATHER_MAX_BYTES = 256 * 1024
WEATHER_UNITS = ("celsius", "fahrenheit")
weather_lock = threading.Lock()
weather_cache: dict[tuple, dict] = {}

_WMO = {
    0: "Clear",
    1: "Mostly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Fog",
    51: "Drizzle",
    53: "Drizzle",
    55: "Drizzle",
    56: "Freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Snow showers",
    95: "Storms",
    96: "Storms, hail",
    99: "Storms, hail",
}


def http_json(url, params):
    if not str(url).startswith("https://"):
        raise ValueError("only https JSON endpoints are allowed")
    req = urllib.request.Request(  # noqa: S310
        url + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": "DailyMarrow/2.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:  # noqa: S310
        raw = r.read(WEATHER_MAX_BYTES + 1)
    if len(raw) > WEATHER_MAX_BYTES:
        raise ValueError("response too large")
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON response: {exc}") from exc


def weather_location(data=None):
    loc = (data if isinstance(data, dict) else {}).get("weather")
    return loc if isinstance(loc, dict) and loc.get("name") else None


def num_in(val, lo, hi):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return val if lo <= val <= hi else None


def int_in(val, lo, hi):
    if isinstance(val, bool):
        return None
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    if isinstance(val, int) and lo <= val <= hi:
        return val
    return None


def validate_weather(raw):
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["Weather location is not valid."]
    errors = []
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        errors.append("Weather location needs a name of up to 120 characters.")
    lat = num_in(raw.get("latitude"), -90, 90)
    lon = num_in(raw.get("longitude"), -180, 180)
    if lat is None or lon is None:
        errors.append("Weather location needs a valid latitude and longitude.")
    unit = raw.get("unit", "celsius")
    if unit not in WEATHER_UNITS:
        errors.append("Temperature unit must be Celsius or Fahrenheit.")
    if errors:
        return None, errors
    assert isinstance(name, str) and lat is not None and lon is not None
    return {
        "name": name.strip(),
        "latitude": round(float(lat), 4),
        "longitude": round(float(lon), 4),
        "unit": unit,
    }, []


def shape_forecast(raw, loc):
    daily = raw.get("daily") if isinstance(raw, dict) else None
    if not isinstance(daily, dict):
        raise ValueError("no daily forecast")
    cols = [
        daily.get(k)
        for k in (
            "time",
            "weather_code",
            "temperature_2m_max",
            "temperature_2m_min",
            "precipitation_probability_max",
        )
    ]
    if not all(isinstance(c, list) for c in cols) or not cols[0]:
        raise ValueError("daily forecast is incomplete")

    def num(v):
        return round(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    days = []
    for date, code, hi, lo, rain in zip(*cols, strict=False):
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("bad date in forecast")
        days.append(
            {
                "date": date,
                "sky": _WMO.get(code, ""),
                "hi": num(hi),
                "lo": num(lo),
                "rain": num(rain),
            }
        )
    raw_now = raw.get("current") if isinstance(raw.get("current"), dict) else {}
    now: dict = raw_now if isinstance(raw_now, dict) else {}
    code_now = now.get("weather_code")
    return {
        "enabled": True,
        "place": loc["name"].split(",")[0].strip(),
        "unit": "F" if loc["unit"] == "fahrenheit" else "C",
        "now": {
            "temp": num(now.get("temperature_2m")),
            "sky": _WMO.get(code_now if isinstance(code_now, int) else -1, ""),
        },
        "days": days[:WEATHER_DAYS],
        "as_of": storage.now_iso(),
        "source": {"name": "Open-Meteo", "url": "https://open-meteo.com/"},
    }


def fetch_forecast(loc):
    raw = http_json(
        WEATHER_URL,
        {
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "current": "temperature_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "temperature_unit": loc["unit"],
            "timezone": "auto",
            "forecast_days": WEATHER_DAYS,
        },
    )
    return shape_forecast(raw, loc)


def weather(data=None, *, fetch_fn=None):
    loc = weather_location(data if data is not None else {})
    if loc is None:
        return {"enabled": False}
    key = (loc["latitude"], loc["longitude"], loc["unit"], loc["name"])
    should_fetch = False
    with weather_lock:
        c = weather_cache.get(key)
        if c is None:
            c = {"data": None, "fetched": 0.0, "tried": 0.0}
            weather_cache[key] = c
            if len(weather_cache) > 64:
                oldest = min(weather_cache, key=lambda k: weather_cache[k]["tried"])
                if oldest != key:
                    weather_cache.pop(oldest, None)
        now = time.time()
        fresh = c["data"] is not None and now - float(c["fetched"]) < WEATHER_TTL
        if not fresh and now - float(c["tried"]) >= WEATHER_RETRY:
            c["tried"] = now
            should_fetch = True
        snapshot = dict(c)
    if should_fetch:
        failed = False
        fetched_data = None
        try:
            fetcher = fetch_fn if fetch_fn is not None else fetch_forecast
            fetched_data = fetcher(loc)
        except Exception as exc:  # noqa: BLE001 - weather failures degrade
            failed = True
            sys.stderr.write(f"weather fetch failed: {exc}\n")
        with weather_lock:
            entry = weather_cache.get(key)
            if entry is None:
                entry = {"data": None, "fetched": 0.0, "tried": time.time()}
                weather_cache[key] = entry
            if not failed:
                entry["data"] = fetched_data
                entry["fetched"] = time.time()
            snapshot = dict(entry)
    now = time.time()
    if snapshot["data"] is not None and now - float(snapshot["fetched"]) < WEATHER_STALE_MAX:
        return snapshot["data"]
    return {"enabled": True, "unavailable": True}


def geocode(query):
    raw = http_json(
        GEOCODE_URL, {"name": query, "count": 8, "language": "en", "format": "json"}
    )
    out = []
    for r in (raw.get("results") or []) if isinstance(raw, dict) else []:
        if not isinstance(r, dict):
            continue
        lat = num_in(r.get("latitude"), -90, 90)
        lon = num_in(r.get("longitude"), -180, 180)
        if lat is None or lon is None or not isinstance(r.get("name"), str):
            continue
        parts = [r.get("name"), r.get("admin1"), r.get("country")]
        label = ", ".join(
            p for i, p in enumerate(parts) if isinstance(p, str) and p and p not in parts[:i]
        )
        out.append({"name": label[:120], "latitude": lat, "longitude": lon})
    return out


# Backwards-compatible private aliases for callers that used the old names.
_weather_lock = weather_lock
_weather_cache = weather_cache
_http_json = http_json
_weather_location = weather_location
_num_in = num_in
_int_in = int_in
_validate_weather = validate_weather
_shape_forecast = shape_forecast
_fetch_forecast = fetch_forecast
_weather = weather
_geocode = geocode
