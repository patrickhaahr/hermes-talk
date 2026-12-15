"""Home control: the one live action a voice call runs itself."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import subprocess
import threading

import talk_home
import talk_tools


class Runner:
    def __init__(self, returncode=0, stdout="", stderr="", raises=None):
        self.calls: list[list[str]] = []
        self.returncode, self.stdout, self.stderr, self.raises = returncode, stdout, stderr, raises

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        assert kwargs["timeout"] == talk_home.TIMEOUT_S
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def test_each_device_maps_to_its_cli_call():
    assert talk_home.argv("lights", " Off ") == ["openhome", "lights", "off"]
    assert talk_home.argv("tv", "power") == ["openhome", "ir", "lgtv", "power"]
    assert talk_home.argv("speaker", "volume-up") == ["openhome", "ir", "edifier", "volume-up"]
    assert talk_home.argv("backlight", "red") == ["openhome", "backlight", "red"]
    assert talk_home.argv("backlight", "red", brightness=40) == [
        "openhome", "backlight", "red", "--brightness", "40",
    ]
    assert talk_home.argv("backlight", "color 0080ff", brightness=80) == [
        "openhome", "backlight", "color", "0080ff", "--brightness", "80",
    ]
    assert talk_home.argv("backlight", "tv") == ["openhome", "backlight", "tv"]
    assert talk_home.argv("backlight", "automatic") == ["openhome", "backlight", "automatic"]
    assert talk_home.argv("backlight", "off", brightness=50) == ["openhome", "backlight", "off"]


def test_host_power_dispatches_once_with_the_cli_confirmation():
    for host in ("nika", "zaza", "vivi", "lili"):
        for action in ("reboot", "shutdown", "wake"):
            runner = Runner()
            result = talk_home.run({"device": host, "command": action, "repeat": 3}, runner=runner)
            if action == "wake" and host in ("vivi", "lili"):
                assert not talk_home.worked(result)
                assert runner.calls == []
            else:
                flags = [] if action == "wake" else ["--confirm"]
                assert runner.calls == [["openhome", "hosts", host, action, *flags]]
                assert result == f"done: {host} {action}"


def test_backlight_device_write_failure_is_reported():
    runner = Runner(stdout='{"intended":{"mode":"color"},"command":"failed"}')
    reply = talk_home.run({"device": "backlight", "command": "red"}, runner=runner)
    assert not talk_home.worked(reply)
    assert "failed" in reply


def test_an_unknown_device_or_an_option_shaped_command_runs_nothing():
    for device, command in (
        ("garage", "open"),
        ("nika", "power"),
        ("nika", "shutdown --confirm"),
        ("hosts", "reboot"),
        ("tv", ""),
        ("tv", "--url=http://evil"),
        ("tv", "-h"),
        ("backlight", "status"),
        ("backlight", "color --bad"),
        ("backlight", "color"),
    ):
        runner = Runner()
        assert "unknown device or command" in talk_home.run(
            {"device": device, "command": command}, runner=runner
        )
        assert runner.calls == []


def test_repeat_presses_are_bounded():
    runner = Runner()
    assert talk_home.run({"device": "tv", "command": "volume-up", "repeat": 99}, runner=runner) == (
        f"done: tv volume-up x{talk_home.MAX_REPEAT}"
    )
    assert len(runner.calls) == talk_home.MAX_REPEAT


def test_a_failed_or_silent_press_is_said_and_stops_the_rest():
    runner = Runner(returncode=1, stderr="error: request failed\nAPI said 502")
    reply = talk_home.run({"device": "tv", "command": "mute", "repeat": 3}, runner=runner)
    assert reply == "tv mute failed: API said 502" and len(runner.calls) == 1

    hung = Runner(raises=subprocess.TimeoutExpired("openhome", talk_home.TIMEOUT_S))
    assert "nothing confirmed" in talk_home.run({"device": "lights", "command": "on"}, runner=hung)


def test_advertised_only_where_the_cli_exists(monkeypatch):
    names = lambda: [tool["name"] for tool in talk_tools.default_talk_tools()]  # noqa: E731
    assert "home_control" not in names()
    assert "next_bus" not in names()
    monkeypatch.setattr(talk_home, "available", lambda: True)
    assert names()[1] == "home_control"
    assert names()[2] == "next_bus"


def test_a_power_press_heard_twice_toggles_once():
    runner, now = Runner(), [100.0]

    def press():
        arguments = {"device": "tv", "command": "power", "repeat": 2}
        return talk_home.run(arguments, runner=runner, clock=lambda: now[0])

    talk_home._power_pressed.clear()
    assert talk_home.worked(press())
    now[0] += 3
    assert talk_home.worked(press())
    assert len(runner.calls) == 1
    now[0] += talk_home.POWER_REPEAT_S
    press()
    assert len(runner.calls) == 2
    talk_home._power_pressed.clear()


def test_tv_scene_runs_stage_one_immediately_and_stage_two_after_gap():
    talk_home._power_pressed.clear()
    calls: list[list[str]] = []
    slept: list[float] = []
    done = threading.Event()

    def track(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 4:
            done.set()
        return subprocess.CompletedProcess(argv, 0, "", "")

    reply = talk_home.run(
        {"device": "scene", "command": "TV mode"}, runner=track, sleep=slept.append
    )
    assert talk_home.worked(reply)
    assert reply == "done: scene tv"
    assert done.wait(2.0)
    assert calls[0] == ["openhome", "ir", "lgtv", "power"]
    assert sorted(calls[1:]) == sorted([
        ["openhome", "lights", "off"],
        ["openhome", "backlight", "automatic"],
        ["openhome", "ir", "edifier", "optical"],
    ])
    assert slept == [talk_home.IR_GAP_S]

    talk_home._power_pressed.clear()
    failed = talk_home.run(
        {"device": "scene", "command": "tv"},
        runner=Runner(returncode=1, stderr="IR offline"),
        sleep=lambda _: None,
    )
    assert not talk_home.worked(failed)
    assert "tv power failed: IR offline" in failed
    assert "unknown device or command" in talk_home.run(
        {"device": "scene", "command": "party"}, runner=Runner(), sleep=lambda _: None
    )
    talk_home._power_pressed.clear()


def test_format_departures_converts_utc_to_local_and_handles_soon_and_later():
    cet = timezone(timedelta(hours=1))
    payload = {
        "state": "available",
        "board": {
            "stop": {"id": 1086, "name": "Universitetsparken"},
            "departures": [
                {"line": "18", "destination": "Valby St.", "expected_at": "2026-12-15T04:19:00Z"},
                {"line": "18", "destination": "Valby St.", "expected_at": "2026-12-15T04:41:00Z"},
                {"line": "18", "destination": "Valby St.", "expected_at": "2026-12-15T05:00:00Z"},
                {"line": "18", "destination": "Valby St.", "expected_at": "2026-12-15T05:20:00Z"},
            ],
        },
    }
    later = talk_home.format_departures(payload, now=datetime(2026, 12, 15, 1, 29, tzinfo=cet))
    assert later == "Bus 18 toward Valby St. from Universitetsparken: 05:19, then 05:41, 06:00."

    soon = talk_home.format_departures(payload, now=datetime(2026, 12, 15, 5, 12, tzinfo=cet))
    assert soon == (
        "Bus 18 toward Valby St. from Universitetsparken: "
        "in 7 min (05:19), then in 29 min (05:41), in 48 min (06:00)."
    )

    assert "unavailable" in talk_home.format_departures({"state": "stale"})
    assert "No upcoming" in talk_home.format_departures(
        {"state": "available", "board": {"stop": {"name": "Universitetsparken"}, "departures": []}}
    )


def test_run_departures_calls_openhome_and_handles_errors():
    cet = timezone(timedelta(hours=1))
    sample = json.dumps({
        "state": "available",
        "board": {
            "stop": {"name": "Universitetsparken"},
            "departures": [
                {"line": "18", "destination": "Valby St.", "expected_at": "2026-12-15T04:19:00Z"},
            ],
        },
    })
    runner = Runner(stdout=sample)
    reply = talk_home.run_departures({}, runner=runner, now=datetime(2026, 12, 15, 1, 29, tzinfo=cet))
    assert runner.calls == [["openhome", "departures"]]
    assert reply == "Bus 18 toward Valby St. from Universitetsparken: 05:19."

    fail = Runner(returncode=1, stderr="API 503")
    assert talk_home.run_departures({}, runner=fail) == "Bus departures failed: API 503"

    hung = Runner(raises=subprocess.TimeoutExpired("openhome", talk_home.TIMEOUT_S))
    assert "did not answer" in talk_home.run_departures({}, runner=hung)
