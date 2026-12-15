"""Offline tests for weather.py: Open-Meteo shaping, geocoding and caching."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import weather


class ShapeForecastTests(unittest.TestCase):
    def test_shape_forecast_builds_days_and_current_conditions(self):
        loc = {
            "name": "London, England, United Kingdom",
            "latitude": 51.5074,
            "longitude": -0.1278,
            "unit": "fahrenheit",
        }
        raw = {
            "current": {"temperature_2m": 21.2, "weather_code": 2},
            "daily": {
                "time": [
                    "2026-01-01",
                    "2026-01-02",
                    "2026-01-03",
                    "2026-01-04",
                    "2026-01-05",
                    "2026-01-06",
                ],
                "weather_code": [0, 3, 61, 95, 71, 1],
                "temperature_2m_max": [10.2, 11.6, 12.0, 9.4, 2.0, 4.0],
                "temperature_2m_min": [1.4, 2.6, 3.0, -1.2, -4.0, -2.0],
                "precipitation_probability_max": [0, 10, None, 80, 60, 5],
            },
        }
        out = weather._shape_forecast(raw, loc)
        self.assertTrue(out["enabled"])
        self.assertEqual(out["place"], "London")
        self.assertEqual(out["unit"], "F")
        self.assertEqual(out["now"], {"temp": 21, "sky": "Partly cloudy"})
        self.assertEqual(len(out["days"]), 5)
        first = out["days"][0]
        self.assertEqual(first["date"], "2026-01-01")
        self.assertEqual(first["sky"], "Clear")
        self.assertEqual(first["hi"], 10)
        self.assertEqual(first["lo"], 1)
        self.assertEqual(first["rain"], 0)
        self.assertIsNone(out["days"][2]["rain"])
        self.assertEqual(out["source"]["name"], "Open-Meteo")
        self.assertTrue(out["as_of"])

    def test_shape_forecast_rejects_incomplete_or_bad_payloads(self):
        loc = {"name": "A", "latitude": 0, "longitude": 0, "unit": "celsius"}
        with self.assertRaises(ValueError):
            weather._shape_forecast({}, loc)
        incomplete = {"daily": {"time": ["2026-01-01"]}}
        with self.assertRaises(ValueError):
            weather._shape_forecast(incomplete, loc)
        bad_date = {
            "daily": {
                "time": ["01/01/2026"],
                "weather_code": [0],
                "temperature_2m_max": [1],
                "temperature_2m_min": [0],
                "precipitation_probability_max": [0],
            }
        }
        with self.assertRaises(ValueError):
            weather._shape_forecast(bad_date, loc)


class GeocodeTests(unittest.TestCase):
    def test_geocode_filters_and_formats_results(self):
        raw = {
            "results": [
                {
                    "name": "Paris",
                    "admin1": "Ile-de-France",
                    "country": "France",
                    "latitude": 48.8566,
                    "longitude": 2.3522,
                },
                {"name": "Bad", "latitude": 120, "longitude": 2},
                "not-a-dict",
                {"name": "Same", "admin1": "Same", "country": "Same", "latitude": 1, "longitude": 2},
            ]
        }
        with mock.patch.object(weather, "http_json", return_value=raw) as http:
            out = weather._geocode("Paris")
        http.assert_called_once()
        self.assertEqual(
            out[0],
            {"name": "Paris, Ile-de-France, France", "latitude": 48.8566, "longitude": 2.3522},
        )
        self.assertEqual(out[1]["name"], "Same")
        self.assertEqual(len(out), 2)

    def test_geocode_handles_empty_and_malformed_responses(self):
        with mock.patch.object(weather, "http_json", return_value={"results": []}):
            self.assertEqual(weather._geocode("x"), [])
        with mock.patch.object(weather, "http_json", return_value=[]):
            self.assertEqual(weather._geocode("x"), [])


class CachingTests(unittest.TestCase):
    def setUp(self):
        weather.weather_cache.clear()

    def tearDown(self):
        weather.weather_cache.clear()

    def test_weather_cache_does_not_hold_lock_during_fetch(self):
        data = {
            "weather": {
                "name": "Slow Town",
                "latitude": 1.0,
                "longitude": 2.0,
                "unit": "celsius",
            }
        }
        started = threading.Event()
        release = threading.Event()
        first_result: dict = {}

        def slow_forecast(loc):
            started.set()
            release.wait(timeout=5)
            return {"enabled": True, "place": "Slow Town"}

        def run_first():
            first_result["value"] = weather._weather(data)

        with mock.patch.object(weather, "fetch_forecast", side_effect=slow_forecast):
            thread = threading.Thread(target=run_first)
            thread.start()
            self.assertTrue(started.wait(timeout=2))
            # The module lock must be free while the network fetch is blocked.
            acquired = weather.weather_lock.acquire(timeout=0.2)
            if acquired:
                weather.weather_lock.release()
            self.assertTrue(acquired)
            # Another reader of the same key returns without waiting on the fetch.
            began = time.monotonic()
            second = weather._weather(data)
            self.assertLess(time.monotonic() - began, 1.0)
            self.assertTrue(second.get("unavailable"))
            release.set()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(first_result["value"]["place"], "Slow Town")


if __name__ == "__main__":
    unittest.main()
