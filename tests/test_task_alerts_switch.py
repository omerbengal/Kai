"""Task alerts switch (18/12/2026): heartbeat sends no "due in ~Xh" / "OVERDUE" when config/task_alerts.json is off."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import heartbeat  # noqa: E402


def test_missing_file_means_off(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat, "TASK_ALERTS_CONFIG", str(tmp_path / "nope.json"))
    assert heartbeat.task_alerts_enabled() is False


def test_switch_values(tmp_path, monkeypatch):
    p = tmp_path / "task_alerts.json"
    monkeypatch.setattr(heartbeat, "TASK_ALERTS_CONFIG", str(p))
    p.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    assert heartbeat.task_alerts_enabled() is True
    p.write_text(json.dumps({"enabled": False}), encoding="utf-8")
    assert heartbeat.task_alerts_enabled() is False


def test_live_config_is_off():
    assert heartbeat.task_alerts_enabled() is False


def test_task_steps_gated_in_code():
    src = open(heartbeat.__file__, encoding="utf-8").read()
    i = src.index("alerts_on = task_alerts_enabled()")
    assert i < src.index("— due in ~") and i < src.index("OVERDUE [P")
    assert "if alerts_on:" in src
