# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportOptionalCall=false, reportAttributeAccessIssue=false
"""The weather row: the saved location, the cached Open-Meteo forecast behind
/weather.json, and the place search on the settings page. Open-Meteo is never
contacted; _http_json is replaced with canned answers."""

import json
import unittest
from unittest import mock

import _support as T
from test_http import H, ServerTest, setUpModule, tearDownModule  # noqa: F401  (shared server)

s = T.server
BRISBANE = {"name": "Brisbane, Queensland, Australia", "latitude": -27.4679,
            "longitude": 153.0281, "unit": "celsius"}
FORECAST = {
    "current": {"temperature_2m": 20.4, "weather_code": 0},
    "daily": {
        "time": ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06"],
        "weather_code": [1, 61, 95, 3, 999],
        "temperature_2m_max": [26.0, 28.4, 29.6, 31.8, 31.9],
        "temperature_2m_min": [17.4, 16.6, 18.7, 18.1, 21.6],
        "precipitation_probability_max": [0, 60, 85, 2, None],
    },
}
PLACES = {"results": [
    {"name": "Brisbane", "admin1": "Queensland", "country": "Australia",
     "latitude": -27.46794, "longitude": 153.02809},
    {"name": "Brisbane", "admin1": "California", "country": "United States",
     "latitude": 37.68077, "longitude": -122.39997},
    {"name": "Nowhere", "latitude": 400, "longitude": 0},          # dropped: bad latitude
    {"name": "Paris", "admin1": "Paris", "country": "France",       # repeated part shown once
     "latitude": 48.85, "longitude": 2.35},
]}


class WeatherTest(ServerTest):
    def setUp(self):
        super().setUp()
        s._weather_cache.update(key=None, data=None, fetched=0.0, tried=0.0)
        self.calls = []
        self.answer = FORECAST
        patcher = mock.patch.object(s, "_http_json", self.fake_http)
        patcher.start()
        self.addCleanup(patcher.stop)
        quiet = mock.patch.object(s.sys, "stderr")
        quiet.start()
        self.addCleanup(quiet.stop)

    def fake_http(self, url, params):
        self.calls.append((url, params))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def save_location(self, loc=BRISBANE):
        (T.NEWS_DIR / "settings.json").write_text(json.dumps({"weather": loc}), "utf-8")

    def weather(self):
        r, _, payload = self.request("/weather.json")
        self.assertEqual(r.status, 200)
        self.assertIn("application/json", r.headers["Content-Type"])
        return payload


class Forecast(WeatherTest):
    def test_off_until_a_place_is_chosen(self):
        self.assertEqual(self.weather(), {"enabled": False})
        self.assertEqual(self.calls, [])

    def test_forecast_for_the_saved_place(self):
        self.save_location()
        w = self.weather()
        self.assertEqual((w["place"], w["unit"]), ("Brisbane", "C"))
        self.assertEqual(w["now"], {"temp": 20, "sky": "Clear"})
        self.assertEqual([d["sky"] for d in w["days"]], ["Mostly clear", "Light rain", "Storms", "Overcast", ""])
        self.assertEqual(w["days"][1], {"date": "2026-12-03", "sky": "Light rain", "hi": 28, "lo": 17, "rain": 60})
        self.assertIsNone(w["days"][4]["rain"])
        self.assertEqual(w["source"]["name"], "Open-Meteo")
        url, params = self.calls[0]
        self.assertEqual(url, s.WEATHER_URL)
        self.assertEqual((params["latitude"], params["longitude"]), (-27.4679, 153.0281))
        self.assertEqual((params["timezone"], params["temperature_unit"]), ("auto", "celsius"))

    def test_fahrenheit(self):
        self.save_location(dict(BRISBANE, unit="fahrenheit"))
        self.assertEqual(self.weather()["unit"], "F")
        self.assertEqual(self.calls[0][1]["temperature_unit"], "fahrenheit")

    def test_one_fetch_shared_by_every_visitor(self):
        self.save_location()
        for _ in range(4):
            self.weather()
        self.assertEqual(len(self.calls), 1)

    def test_refetched_once_stale(self):
        self.save_location()
        self.weather()
        s._weather_cache["fetched"] -= s.WEATHER_TTL + 1
        s._weather_cache["tried"] -= s.WEATHER_TTL + 1
        self.weather()
        self.assertEqual(len(self.calls), 2)

    def test_new_place_is_fetched_at_once(self):
        self.save_location()
        self.weather()
        self.save_location(dict(BRISBANE, name="Brisbane, California", latitude=37.68, longitude=-122.4))
        self.assertEqual(self.weather()["place"], "Brisbane")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][1]["latitude"], 37.68)

    def test_outage_keeps_a_recent_forecast_then_hides_it(self):
        self.save_location()
        good = self.weather()
        self.answer = OSError("down")
        age = s.WEATHER_TTL + 60
        s._weather_cache["fetched"] -= age
        s._weather_cache["tried"] -= age
        self.assertEqual(self.weather(), good)           # stale but recent: still shown
        self.assertEqual(len(self.calls), 2)
        self.weather()                                     # failed just now: no retry yet
        self.assertEqual(len(self.calls), 2)
        s._weather_cache["fetched"] -= s.WEATHER_STALE_MAX
        s._weather_cache["tried"] -= s.WEATHER_RETRY
        self.assertEqual(self.weather(), {"enabled": True, "unavailable": True})
        self.assertEqual(len(self.calls), 3)

    def test_first_fetch_failing(self):
        self.save_location()
        self.answer = OSError("down")
        self.assertEqual(self.weather(), {"enabled": True, "unavailable": True})

    def test_odd_answers_are_refused(self):
        self.save_location()
        for bad in ({}, {"daily": None}, {"daily": {"time": []}},
                    {"daily": dict(FORECAST["daily"], time=["<b>", 1, 2, 3, 4])}, ["nope"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    s._shape_forecast(bad, BRISBANE)

    def test_damaged_location_counts_as_off(self):
        self.save_location({"latitude": 1})
        self.assertEqual(self.weather(), {"enabled": False})


class WeatherSettings(WeatherTest):
    def setUp(self):
        super().setUp()
        with mock.patch("builtins.print"):
            s._ensure_setup_code()
        r, _, _ = self.request("/api/settings/login", "POST", {
            "setup_code": s._setup_code["code"], "new_password": "correct horse"}, H)
        self.assertEqual(r.status, 200)

    def save(self, **extra):
        body = dict({"fetch_ttl_seconds": 3600, "refresh_cooldown_seconds": 900, "sections": None}, **extra)
        return self.request("/api/settings", "POST", body, H)

    def stored(self):
        return json.loads((T.NEWS_DIR / "settings.json").read_text("utf-8")).get("weather")

    def test_choose_change_and_turn_off(self):
        r, _, view = self.save(weather=dict(BRISBANE, latitude=-27.467941234))
        self.assertEqual(r.status, 200, view)
        self.assertEqual(view["weather"], dict(BRISBANE, latitude=-27.4679))
        self.assertEqual(self.stored()["name"], BRISBANE["name"])
        self.save()                                        # no "weather" key: left alone
        self.assertEqual(self.stored()["latitude"], -27.4679)
        r, _, view = self.save(weather=None)
        self.assertEqual(r.status, 200)
        self.assertIsNone(view["weather"])
        self.assertIsNone(self.stored())

    def test_bad_location_refused(self):
        for bad in ("Brisbane", dict(BRISBANE, latitude=95), dict(BRISBANE, longitude="x"),
                    dict(BRISBANE, name=""), dict(BRISBANE, name="x" * 121), dict(BRISBANE, unit="kelvin")):
            with self.subTest(bad=bad):
                r, _, payload = self.save(weather=bad)
                self.assertEqual(r.status, 400)
                self.assertTrue(payload["errors"])
        self.assertIsNone(self.stored())

    def test_place_search(self):
        self.answer = PLACES
        r, _, payload = self.request("/api/weather/search?q=Brisbane")
        self.assertEqual(r.status, 200)
        self.assertEqual([p["name"] for p in payload["results"]], [
            "Brisbane, Queensland, Australia", "Brisbane, California, United States", "Paris, France"])
        self.assertEqual(self.calls[0][0], s.GEOCODE_URL)
        self.assertEqual(self.calls[0][1]["name"], "Brisbane")

    def test_place_search_limits(self):
        r, _, _ = self.request("/api/weather/search?q=B")
        self.assertEqual(r.status, 400)
        self.answer = OSError("down")
        r, _, payload = self.request("/api/weather/search?q=Brisbane")
        self.assertEqual(r.status, 502)
        self.assertFalse(payload["ok"])

    def test_place_search_needs_sign_in(self):
        self.cookie = ""
        r, _, _ = self.request("/api/weather/search?q=Brisbane")
        self.assertEqual(r.status, 401)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
