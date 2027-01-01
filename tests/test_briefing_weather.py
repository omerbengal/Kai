"""Briefing weather: snow in cm (never as rain), readable negative temps, ski rows by height, never raises."""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import run_morning_briefing as rmb  # noqa: E402
import travel_mode  # noqa: E402

LRM, RLM = "\u200e", "\u200f"
SKI = {"active": True, "destination_he": "יעד", "tz": "Europe/Vienna", "weather_city": "Midtown",
       "ski_resort": "peak", "end": None}

RESORTS = {"peak": {"name": "Testberg", "main": 1, "points": [
    {"label": "הפסגה, 3,000 מ׳", "lat": 47.0, "lon": 11.0, "elevation": 3000},
    {"label": "Midtown", "lat": 47.1, "lon": 11.1, "elevation": 2000},
    {"label": "תחתית המסלולים, 1,000 מ׳", "lat": 47.2, "lon": 11.2, "elevation": 1000}]}}


def _plain(t):
    return t.replace(LRM, "").replace(RLM, "")


def _day(code=0, mn=10, mx=20, precip=0, snow=0, gust=30):
    return {"daily": {"time": ["2026-02-01"], "weathercode": [code], "temperature_2m_min": [mn],
                      "temperature_2m_max": [mx], "precipitation_sum": [precip], "snowfall_sum": [snow],
                      "wind_gusts_10m_max": [gust]}}


@pytest.fixture
def world(monkeypatch):
    def setup(cfg, answer):
        monkeypatch.setattr(rmb.local_tz, "load_config", lambda path=None: dict(cfg))

        def get(url, tries=2):
            if "geocoding" in url:
                return {"results": [{"latitude": 45.5, "longitude": 6.8}]}
            out = answer(url)
            if isinstance(out, Exception):
                raise out
            return out
        monkeypatch.setattr(rmb, "_load_ski_resorts", lambda: RESORTS)
        monkeypatch.setattr(rmb, "_get_json", get)
        monkeypatch.setattr(rmb, "_log", lambda *a: None)
    return setup


def test_home_line_is_unchanged(world):
    world({}, lambda u: _day(61, 9.6, 17.2, 4.3))
    assert rmb._fetch_weather() == "גשם קל, 10°-17°, צפוי 4.3מ\"מ גשם"
    world({}, lambda u: _day(0, 20, 30, 0.5))
    assert rmb._fetch_weather() == "שמשי, 20°-30°"


def test_snow_is_in_cm_and_not_rain(world):
    world({}, lambda u: _day(75, -6, -1, 36.3, 25.41))
    assert _plain(rmb._fetch_weather()) == "שלג כבד, בין 6 ל-1 מתחת לאפס, צפוי 25 ס\"מ שלג"


def test_mixed_rain_and_snow():
    assert rmb._precip_text(20, 7) == "7 ס\"מ שלג + 10.0מ\"מ גשם"


def test_snow_shower_codes_have_text():
    for code in (77, 85, 86, 97, 56, 66):
        assert rmb.WMO[code]


def _hours(code=0, temp=-5, snow=None, rain=0, gust=20, night_temp=-30, night_gust=200):
    """48 hourly values; snow = {hour index: cm}. Night values must never reach the text."""
    fall = [(snow or {}).get(h, 0) for h in range(48)]
    ride = range(9, 18)
    return {"hourly": {"temperature_2m": [temp if h in ride else night_temp for h in range(48)],
                       "precipitation": [f / 0.7 + rain for f in fall], "snowfall": fall,
                       "weathercode": [code] * 48,
                       "wind_gusts_10m": [gust if h in ride else night_gust for h in range(48)]}}


def test_ski_text(world):
    allday = {h: 1 for h in range(1, 25)}
    top = _hours(96, -12, allday, gust=149)
    top["hourly"]["temperature_2m"][10] = -16
    world(SKI, lambda u: [top, _hours(75, -4, allday, gust=80), _hours(61, 2, rain=1)])
    assert rmb._fetch_weather().split("\n") == [
        "🏂 היום: הרבה שלג חדש, רוח סוערת בפסגה, ייתכנו רעמים",
        "השלג יורד לאורך כל היום",
        "", "הפסגה, 3,000 מ׳", "🌡️ בין 16 ל-12 מתחת לאפס", "❄️ 24 ס\"מ שלג חדש", "💨 רוח סוערת, עד 149 קמ\"ש",
        "", "Midtown", "🌡️ 4 מתחת לאפס", "❄️ 24 ס\"מ שלג חדש", "💨 רוח חזקה מאוד, עד 80 קמ\"ש",
        "", "תחתית המסלולים, 1,000 מ׳", "🌡️ 2°", "🌧️ גשם", "💨 רוח חלשה, עד 20 קמ\"ש"]


def test_ski_calm_sunny_day(world):
    world(SKI, lambda u: [_hours(), _hours(), _hours()])
    text = rmb._fetch_weather()
    assert text.startswith("🏂 היום: שמש\n\n")
    assert "שלג" not in text and "200" not in text and "30" not in text


def test_when_the_snow_falls():
    def when(*v):
        return rmb._snow_when([(n, x) for (n, _, _), x in zip(rmb.DAY_PARTS, v)])
    assert when(1, 8, 1, 0) == "רוב השלג יורד בבוקר"
    assert when(3, 3, 3, 3) == "השלג יורד לאורך כל היום"
    assert when(0, 0, 5, 5) == "השלג יורד בעיקר אחר הצהריים ובערב"


def test_snow_counts_today_only(world):
    world(SKI, lambda u: [_hours(snow={0: 50, 24: 3, 25: 50})] * 3)
    assert "3 ס\"מ שלג חדש" in rmb._fetch_weather() and "רוב השלג יורד בערב" in rmb._fetch_weather()


@pytest.mark.parametrize("lo,hi,text", [(-7, -3, "בין 7 ל-3 מתחת לאפס"), (-3, 2, "בין 3 מתחת לאפס ל-2 מעל"),
                                        (-3, 0, "בין 3 מתחת לאפס ל-0"), (-4, -4, "4 מתחת לאפס"), (9, 19, "9°-19°")])
def test_temperatures_in_words(lo, hi, text):
    assert rmb._temp_range(lo, hi) == text


def test_every_ski_line_is_rtl(world):
    world(SKI, lambda u: [_hours()] * 3)
    text = rmb._rlm_lines(rmb._compose({"header": "h", "weather": rmb._fetch_weather()}).split("\n"))
    assert all(l.startswith(RLM) for l in text.split("\n") if l)


def test_ski_failure_falls_back_to_city(world):
    world(SKI, lambda u: OSError("reset") if "elevation=" in u else _day(73, -3, -1, 10, 7))
    assert _plain(rmb._fetch_weather()) == "Midtown: שלג, בין 3 ל-1 מתחת לאפס, צפוי 7 ס\"מ שלג"


@pytest.mark.parametrize("answer", [OSError("down"), {}, _day(0, None, None), []])
def test_weather_never_raises(world, answer):
    for cfg in (SKI, {}):
        world(cfg, lambda u: answer)
        assert rmb._fetch_weather() is None


def _on(monkeypatch, old, **kw):
    saved = {}
    monkeypatch.setattr(travel_mode.local_tz, "load_config", lambda path=None: dict(old))
    monkeypatch.setattr(travel_mode, "_write_config", lambda cfg, path=None: saved.update(cfg))
    monkeypatch.setattr(travel_mode, "_log", lambda *a: None)
    args = dict(dest="יעד", dest_en="Dest", tz="Europe/Vienna", end=None, weather=None, ski=None)
    args.update(kw)
    assert travel_mode.cmd_on(argparse.Namespace(**args)) == 0
    return saved


def test_on_saves_ski_and_end_date_rerun_keeps_it(monkeypatch):
    cfg = _on(monkeypatch, {}, weather="Midtown", ski="peak")
    assert cfg["ski_resort"] == "peak" and cfg["weather_city"] == "Midtown"
    again = _on(monkeypatch, cfg, end="2026-02-09")
    assert again["ski_resort"] == "peak" and again["weather_city"] == "Midtown"
    assert "ski_resort" not in _on(monkeypatch, cfg, weather="Elsewhere")


def test_unknown_resort_falls_back_to_city(world):
    world(dict(SKI, ski_resort="nope"), lambda u: _day(0, 1, 5))
    assert rmb._fetch_weather() == "Midtown: שמשי, 1°-5°"
