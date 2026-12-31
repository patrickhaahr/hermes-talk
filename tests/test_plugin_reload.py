"""Hermes can evict and re-import a directory plugin while its Echo surface keeps running."""

import importlib.util
import sys
from pathlib import Path

import pytest

PACKAGE = "hermes_talk_reload_test"
ROOT = Path(__file__).parents[1]


def _evict() -> None:
    for name in [n for n in sys.modules if n == PACKAGE or n.startswith(f"{PACKAGE}.")]:
        del sys.modules[name]


def _load():
    _evict()
    spec = importlib.util.spec_from_file_location(
        PACKAGE, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def running_cli():
    cli = _load().talk_cli
    _load()
    assert cli.__name__ == f"{PACKAGE}.talk_cli"
    yield cli
    _evict()


def test_a_reload_leaves_the_running_echo_speaking_its_own_types(running_cli, monkeypatch):
    monkeypatch.setenv("TALK_PROVIDER", "grok")
    monkeypatch.setenv("TALK_TURN_DETECTION", "server_vad")
    types = running_cli.talk_realtime

    commands = running_cli.talk_echo.clock_commands() + running_cli.talk_echo.say_commands("Hi")
    for command in commands:
        assert running_cli.talk_grok_realtime.encode_command(command)["type"]

    types.SessionSetup(
        model="m",
        voice="ara",
        instructions="i",
        turn_detection=running_cli.talk_config.turn_detection("grok"),
    )
