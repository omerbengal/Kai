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
    assert _plain(rmb._fetch_weather()) == "שלג כבד, -6° עד -1°, צפוי 25 ס\"מ שלג"


def test_mixed_rain_and_snow():
    assert rmb._precip_text(20, 7) == "7 ס\"מ שלג + 10.0מ\"מ גשם"


def test_snow_shower_codes_have_text():
    for code in (77, 85, 86, 97, 56, 66):
        assert rmb.WMO[code]


def test_ski_rows(world):
    pts = [_day(96, -16.5, -10.4, 50.5, 35, 117), _day(96, -7.4, -2.7, 44.7, 31.2, 98),
           _day(95, -5.7, 1.7, 0, 0, 57)]
    world(SKI, lambda u: pts)
    lines = [_plain(l) for l in rmb._fetch_weather().split("\n")]
    assert lines[0] == "Testberg היום: סופת רעמים ושלג"
    assert len(lines) == 4
    assert "3,000" in lines[1] and "-16° עד -10°, 35 ס\"מ שלג, משבי רוח עד 117 קמ\"ש" in lines[1]
    assert "Midtown" in lines[2] and "31 ס\"מ" in lines[2]
    assert "1,000" in lines[3] and "-6° עד 2°, בלי שלג" in lines[3]


def test_every_ski_row_is_rtl(world):
    world(SKI, lambda u: [_day(), _day(), _day()])
    text = rmb._rlm_lines(rmb._compose({"header": "h", "weather": rmb._fetch_weather()}).split("\n"))
    assert all(l.startswith(RLM) for l in text.split("\n") if l)


def test_ski_failure_falls_back_to_city(world):
    world(SKI, lambda u: OSError("reset") if "elevation=" in u else _day(73, -3, -1, 10, 7))
    assert _plain(rmb._fetch_weather()) == "Midtown: שלג, -3° עד -1°, צפוי 7 ס\"מ שלג"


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
