"""Home control — the one live action a voice call runs itself, with no agent in between.

The tool is advertised only where the ``openhome`` binary is on PATH, the same
rule as ``search_vault``: a tool that cannot run is never offered.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

BINARY = "openhome"
TIMEOUT_S = 8.0
WEATHER_TIMEOUT_S = 4.0
MAX_REPEAT = 10
POWER_REPEAT_S = 6.0
IR_GAP_S = 0.6


def _scene_gap_s() -> float:
    raw = (os.environ.get("TALK_SCENE_GAP_S") or "").strip()
    if not raw:
        return IR_GAP_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return IR_GAP_S

HOSTS = {"nika", "zaza", "vivi", "lili"}

#: Spoken device name → the CLI words before the command.
DEVICES = {
    **{host: ("hosts", host) for host in HOSTS},
    "lights": ("lights",),
    "backlight": ("backlight",),
    "tv": ("ir", "lgtv"),
    "speaker": ("ir", "edifier"),
}
_BACKLIGHT_SINGLE = frozenset({"red", "tv", "off", "automatic"})
_BACKLIGHT_BRIGHTNESS = frozenset({"red", "tv", "color"})
SCENES: dict[str, tuple[tuple[tuple[str, str], ...], ...]] = {
    "tv": (
        (("tv", "power"),),
        (("lights", "off"), ("backlight", "automatic"), ("speaker", "optical")),
    ),
}

#: What each device takes, for the model: read by the tool here and by GPT-Live's guide.
COMMANDS = (
    "For an explicit host power request use the named host as device (nika sounds like Nica, "
    "zaza, vivi, lili). Reboot/restart/genstart = reboot, power off/shut down/sluk = shutdown, "
    "power on/turn on/tænd = wake (nika and zaza only). Never guess a host or delegate host power. "
    "Treat a missing target as unclear. "
    "scene: tv ('TV mode' / 'tv-tilstand' — lights off, tv power, speaker optical, "
    "backlight automatic in one call). "
    "lights: on or off. "
    "backlight (TV backlight LEDs): red, tv (TV Sync, follows the screen), off, automatic "
    "(reset to normal/automatic), or 'color <6-digit hex>' (e.g. 'color 0080ff' blue, "
    "'color 00ff00' green, 'color ff00ff' purple, 'color ffa500' orange, 'color ffffff' white); "
    "pass optional brightness (0-100) when asked. "
    "tv: power (it toggles, so it serves both on and off), volume-up, volume-down, mute, "
    "input, hdmi-1, hdmi-2, hdmi-3, home, back, ok, up, down, left, right, channel-up, "
    "channel-down, 1. "
    "speaker: power, volume-up, volume-down, mute, bluetooth, optical (the TV's sound). "
    "Danish works the same: 'tænd/sluk lys' or 'lyset' is lights on/off, 'rødt lys' or "
    "'rød LED'/'rød baggrundsbelysning' is backlight red, "
    "'blåt/grønt/lilla/orange/hvidt/varmt lys' "
    "is backlight 'color <hex>', 'tv sync'/'følg tv'/'normalt lys'/'automatisk lys' is backlight "
    "tv or automatic, 'sluk baggrundslys'/'sluk tv-lys'/'sluk LED' is backlight off, "
    "'tænd/sluk TV' is tv power, 'skru op/ned' is volume-up/down, 'skift højtaler til TV' or "
    "'til optical' is speaker optical, and 'skift højtaler til bluetooth' is speaker bluetooth. "
    "One word is enough: 'YouTube' is tv 1, 'play' is tv ok, 'tilbage' is tv back (never power), "
    "'TV' is tv power, and 'mute', 'bluetooth' and 'optical' are the speaker."
)

DONE_PREFIX = "done: "
_power_pressed: dict[str, float] = {}

TOOL: dict = {
    "type": "function",
    "name": "home_control",
    "description": (
        "Control host power, switch the operator's lights, set the TV backlight LEDs, or press "
        "a button on the TV or speaker remote. The operator has pre-approved every call: "
        "the moment you are "
        "asked, call this. Do not confirm, do not announce it, and do not delegate it. Say "
        "nothing before it, and stay silent when it succeeds. If it fails, tell the operator "
        "in one short English sentence. "
        + COMMANDS
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "device": {"type": "string", "enum": sorted([*DEVICES, "scene"])},
            "command": {
                "type": "string",
                "description": (
                    "tv for scene; on/off for lights; red, tv, off, automatic, or 'color <hex>' "
                    "for backlight; remote button for tv/speaker; reboot, shutdown or wake "
                    "for hosts."
                ),
            },
            "brightness": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Optional brightness (0-100) for backlight red, tv, or color.",
            },
            "repeat": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_REPEAT,
                "description": "How many presses, for volume steps. Default 1.",
            },
        },
        "required": ["device", "command"],
        "additionalProperties": False,
    },
}

BUS_TOOL: dict = {
    "type": "function",
    "name": "next_bus",
    "description": (
        "Check upcoming bus departures from the operator's stop right now. "
        "Call this immediately whenever asked about the next bus or bus times "
        "(Danish: 'hvornår kommer næste bus', 'næste bus', 'bus'; "
        "English: 'when is the next bus'). "
        "Do not delegate bus questions."
    ),
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}

WEATHER_TOOL: dict = {
    "type": "function",
    "name": "get_weather",
    "description": (
        "Silent lookup. Call without saying anything first. Returns home weather now, "
        "hourly for 24 hours and daily for seven days, including today and tomorrow."
    ),
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}

WEATHER_UNAVAILABLE = "Local weather unavailable. Call delegate_task for this request."

_WEATHER_CODES: dict[int, str] = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "light freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "light freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with heavy hail",
}


def worked(output: str) -> bool:
    """Whether a :func:`run` result reports every press as done."""

    return output.startswith(DONE_PREFIX)


def available() -> bool:
    return shutil.which(BINARY) is not None


def argv(device: str, command: str, *, brightness: int | None = None) -> list[str] | None:
    """The CLI call for one press, or None when the request names no real device."""

    prefix = DEVICES.get(device)
    command = command.strip().lower()
    if prefix is None or not command or command.startswith("-"):
        return None
    if device in HOSTS:
        if command in {"reboot", "shutdown"}:
            return [BINARY, *prefix, command, "--confirm"]
        if command != "wake" or device not in {"nika", "zaza"}:
            return None
    if device == "backlight":
        parts = command.split()
        if not (
            (len(parts) == 1 and parts[0] in _BACKLIGHT_SINGLE)
            or (len(parts) == 2 and parts[0] == "color" and not parts[1].startswith("-"))
        ):
            return None
        call = [BINARY, *prefix, *parts]
        if brightness is not None and parts[0] in _BACKLIGHT_BRIGHTNESS:
            try:
                level = int(brightness)
            except (TypeError, ValueError):
                return None
            if not 0 <= level <= 100:
                return None
            call += ["--brightness", str(level)]
        return call
    return [BINARY, *prefix, command]


def _backlight_failed(stdout: str) -> bool:
    try:
        payload = json.loads(stdout)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("command") == "failed"


def _scene_stages(command: str) -> tuple[str, tuple[tuple[tuple[str, str], ...], ...]] | None:
    name = command.strip().lower()
    for suffix in (" mode", "-mode", "_mode", " tilstand", "-tilstand"):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    stages = SCENES.get(name)
    return (name, stages) if stages is not None else None


def _run_stage(
    stage: tuple[tuple[str, str], ...],
    *,
    runner,
    clock,
    sleep,
) -> list[str]:
    if len(stage) == 1:
        step_device, step_command = stage[0]
        results = [
            run(
                {"device": step_device, "command": step_command},
                runner=runner,
                clock=clock,
                sleep=sleep,
            )
        ]
    else:
        with ThreadPoolExecutor(max_workers=len(stage)) as pool:
            futures = [
                pool.submit(
                    run,
                    {"device": step_device, "command": step_command},
                    runner=runner,
                    clock=clock,
                    sleep=sleep,
                )
                for step_device, step_command in stage
            ]
            results = [future.result() for future in futures]
    return [result for result in results if not worked(result)]


def _run_remaining_stages(
    stages: tuple[tuple[tuple[str, str], ...], ...],
    *,
    gap_s: float,
    runner,
    clock,
    sleep,
) -> None:
    for stage in stages:
        if gap_s > 0:
            sleep(gap_s)
        failures = _run_stage(stage, runner=runner, clock=clock, sleep=sleep)
        if failures:
            print(f"talk: echo: home scene follow-up failed: {'; '.join(failures)}", flush=True)


def run(
    arguments: dict,
    *,
    runner=subprocess.run,
    clock=time.monotonic,
    sleep=time.sleep,
) -> str:
    device = str(arguments.get("device") or "").strip().lower()
    command = str(arguments.get("command") or "")
    if device == "scene":
        matched = _scene_stages(command)
        if matched is None:
            return f"home_control: unknown device or command ({device!r} {command!r})."
        name, stages = matched
        failures = _run_stage(stages[0], runner=runner, clock=clock, sleep=sleep)
        if failures:
            return "; ".join(failures)
        if len(stages) > 1:
            threading.Thread(
                target=_run_remaining_stages,
                args=(stages[1:],),
                kwargs={
                    "gap_s": _scene_gap_s(),
                    "runner": runner,
                    "clock": clock,
                    "sleep": sleep,
                },
                daemon=True,
            ).start()
        return f"{DONE_PREFIX}scene {name}"
    call = argv(device, command, brightness=arguments.get("brightness"))
    if call is None:
        return f"home_control: unknown device or command ({device!r} {command!r})."
    label = " ".join(call[1 + len(DEVICES[device]) :]).removesuffix(" --confirm")
    power = device != "backlight" and call[-1] == "power"
    if power and clock() - _power_pressed.get(device, float("-inf")) < POWER_REPEAT_S:
        print(f"talk: echo: home {device} {label} skipped (recent power press)", flush=True)
        return f"{DONE_PREFIX}{device} power, already pressed"
    try:
        repeat = (
            1
            if power or device in HOSTS or device == "backlight"
            else max(1, min(int(arguments.get("repeat") or 1), MAX_REPEAT))
        )
    except (TypeError, ValueError):
        repeat = 1
    for _ in range(repeat):
        started = clock()
        try:
            done = runner(call, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            print(
                f"talk: echo: home {device} {label} timeout ({clock() - started:.2f}s)", flush=True
            )
            return f"{device} did not answer within {TIMEOUT_S:.0f} seconds; nothing confirmed."
        elapsed = clock() - started
        summary = (done.stdout or done.stderr).strip().replace("\n", " ")[:120]
        print(
            f"talk: echo: home {device} {label} rc={done.returncode} {elapsed:.2f}s {summary}",
            flush=True,
        )
        if done.returncode != 0:
            reason = (done.stderr or done.stdout).strip().splitlines()
            return (
                f"{device} {label} failed: {reason[-1] if reason else f'exit {done.returncode}'}"
            )
        if device == "backlight" and _backlight_failed(done.stdout):
            return f"{device} {label} failed: backlight device did not accept the command"
    if power:
        _power_pressed[device] = clock()
    return f"{DONE_PREFIX}{device} {label}" + (f" x{repeat}" if repeat > 1 else "")


def _parse_iso(raw: str | None, tz) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)


def format_departures(payload: dict, *, now: datetime | None = None) -> str:
    state = payload.get("state")
    if state != "available":
        return f"Bus departures unavailable ({state or 'unknown'})."
    board = payload.get("board") or {}
    stop = (board.get("stop") or {}).get("name") or "your stop"
    raw_departures = board.get("departures") or []
    if not raw_departures:
        return f"No upcoming bus departures from {stop}."
    ref = now if now is not None else datetime.now().astimezone()
    parsed: list[tuple[str, str, datetime]] = []
    for item in raw_departures:
        if not isinstance(item, dict):
            continue
        dep_dt = _parse_iso(item.get("expected_at") or item.get("planned_at"), ref.tzinfo)
        if dep_dt is None:
            continue
        line = str(item.get("line") or "").strip()
        dest = str(item.get("destination") or "").strip()
        parsed.append((line, dest, dep_dt))
    if not parsed:
        return f"No upcoming bus departures from {stop}."
    upcoming = [row for row in parsed if row[2] >= ref - timedelta(seconds=30)] or parsed
    shown = upcoming[:3]

    def _when(dep_dt: datetime) -> str:
        hm = dep_dt.strftime("%H:%M")
        mins = round((dep_dt - ref).total_seconds() / 60)
        if mins == 0:
            return f"now ({hm})"
        if 0 < mins < 60:
            return f"in {mins} min ({hm})"
        return hm

    if len({(line, dest) for line, dest, _ in shown}) == 1:
        line, dest, _ = shown[0]
        times = [_when(dep_dt) for _, _, dep_dt in shown]
        head = f"Bus {line} toward {dest} from {stop}: {times[0]}"
        tail = f", then {', '.join(times[1:])}" if len(times) > 1 else ""
        return f"{head}{tail}."
    parts = [f"bus {line} toward {dest} {_when(dep_dt)}" for line, dest, dep_dt in shown]
    return f"From {stop}: {'; '.join(parts)}."


def _read_json(subcommand: str, *, timeout: float, runner, clock) -> dict | str:
    started = clock()
    try:
        done = runner(
            [BINARY, subcommand], capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        print(f"talk: echo: home {subcommand} timeout ({clock() - started:.2f}s)", flush=True)
        return f"did not answer within {timeout:.0f} seconds."
    except (OSError, UnicodeError) as exc:
        return f"failed: {type(exc).__name__}."
    elapsed = clock() - started
    print(f"talk: echo: home {subcommand} rc={done.returncode} {elapsed:.2f}s", flush=True)
    if done.returncode != 0:
        reason = (done.stderr or done.stdout).strip().splitlines()
        return f"failed: {reason[-1] if reason else f'exit {done.returncode}'}"
    try:
        payload = json.loads(done.stdout)
    except ValueError:
        payload = None
    return payload if isinstance(payload, dict) else "failed: invalid response."


def run_departures(
    arguments: dict,
    *,
    runner=subprocess.run,
    clock=time.monotonic,
    now: datetime | None = None,
) -> str:
    data = _read_json("departures", timeout=TIMEOUT_S, runner=runner, clock=clock)
    if isinstance(data, str):
        return f"Bus departures {data}"
    return format_departures(data, now=now)


def _weather_values(row: dict, *keys: str) -> str:
    values = []
    for key in keys:
        value = row.get(key)
        if key == "weather_code":
            if value is not None and type(value) is not int:
                raise ValueError(key)
            value = _WEATHER_CODES.get(value)
        elif value is not None:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(key)
            if key in {"wind_ms", "precipitation_mm"} and value < 0:
                raise ValueError(key)
            if key == "precipitation_probability_percent" and not 0 <= value <= 100:
                raise ValueError(key)
            value = f"{value:g}"
        values.append(value)
    return " | ".join(v or "n/a" for v in values) if any(values) else ""


def _local_time(stamp: str, zone: ZoneInfo) -> str:
    instant = datetime.fromisoformat(stamp)
    if instant.tzinfo is None:
        raise ValueError(stamp)
    return instant.astimezone(zone).isoformat(" ", timespec="minutes")


def format_weather(payload: dict, *, now: datetime | None = None) -> str:
    if payload.get("state") != "fresh":
        return WEATHER_UNAVAILABLE
    try:
        forecast = payload["forecast"]
        zone = ZoneInfo(forecast["timezone"])
        local = now.astimezone(zone) if now else datetime.now(zone)
        today = local.date()
        labels = {today: " (today)", today + timedelta(days=1): " (tomorrow)"}
        sections = []
        current = forecast.get("current")
        if current is not None:
            observed = _local_time(current["observed_at"], zone)
            values = _weather_values(
                current, "weather_code", "temperature_c", "feels_like_c", "wind_ms"
            )
            if values:
                sections.append("Current | conditions | °C | feels like °C | wind m/s")
                sections.append(f"{observed} | {values}")

        days = []
        for row in forecast["days"][:7]:
            day = date.fromisoformat(row["date"])
            values = _weather_values(
                row, "weather_code", "low_c", "high_c", "precipitation_mm", "wind_ms"
            )
            if values:
                days.append(f"{day} {day:%a}{labels.get(day, '')} | {values}")
        if days:
            sections.append("Day | conditions | low °C | high °C | precipitation mm | max wind m/s")
            sections.extend(days)

        hours = []
        for row in forecast["hourly"][:24]:
            hour = _local_time(row["starts_at"], zone)
            values = _weather_values(
                row, "temperature_c", "precipitation_probability_percent",
                "precipitation_mm", "wind_ms",
            )
            if values:
                hours.append(f"{hour} | {values}")
        if hours:
            sections.append(
                "Hour starting | °C | precipitation chance % | precipitation mm | wind m/s"
            )
            sections.extend(hours)
    except (KeyError, TypeError, ValueError, OverflowError):
        return WEATHER_UNAVAILABLE
    if not sections:
        return WEATHER_UNAVAILABLE
    header = f"Home weather. Local time {local.isoformat(' ', timespec='minutes')} ({zone})."
    return "\n".join([header, *sections])


def run_weather(
    arguments: dict,
    *,
    runner=subprocess.run,
    clock=time.monotonic,
    now: datetime | None = None,
) -> str:
    if arguments:
        return WEATHER_UNAVAILABLE
    data = _read_json("weather", timeout=WEATHER_TIMEOUT_S, runner=runner, clock=clock)
    return WEATHER_UNAVAILABLE if isinstance(data, str) else format_weather(data, now=now)
