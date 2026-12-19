"""The Echo surface: Wyoming framing, resampling, paced playback, and one wake word end to end."""

from __future__ import annotations

import array
import asyncio
import json
import time

import pytest

import talk_echo
from talk_echo import EchoAudio, Upsampler, encode_event, read_event


@pytest.fixture(autouse=True)
def _say_socket(monkeypatch, tmp_path):
    monkeypatch.setattr(talk_echo, "say_socket_path", lambda: tmp_path / "say.sock")


def _reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


def _pcm(samples) -> bytes:
    return array.array("h", samples).tobytes()


def _samples(pcm: bytes) -> list[int]:
    out = array.array("h")
    out.frombytes(pcm)
    return list(out)


def _heard(audio: EchoAudio, pcm: bytes) -> bool:
    """Whether the session hears any of this chunk, once it is through the gate's delay."""

    audio.feed_microphone(pcm)
    for _ in range(20):
        audio.feed_microphone(bytes(1280))
    heard = b""
    while (chunk := audio.read_input_chunk()) is not None:
        heard += chunk
    return any(heard)


# -- framing -------------------------------------------------------------------


def test_reads_hassmics_own_framing():
    # Byte for byte what hassmic's wy_write sends for a microphone chunk.
    data = b'{"rate":16000,"width":2,"channels":1,"timestamp":5}'
    raw = (
        b'{"type":"audio-chunk","version":"1.5.4","data_length":%d,"payload_length":4}\n'
        % len(data)
        + data
        + b"\x01\x00\x02\x00"
    )

    async def go():
        reader = _reader(raw)
        first = await read_event(reader)
        return first, await read_event(reader)

    event, after = asyncio.run(go())
    assert event.type == "audio-chunk"
    assert event.data["rate"] == 16000
    assert event.payload == b"\x01\x00\x02\x00"
    assert after is None


def test_encoded_events_read_back_and_inline_data_is_accepted():
    raw = encode_event("audio-start", {"rate": 24000}) + b'{"type":"ping","data":{"text":"x"}}\n'

    async def go():
        reader = _reader(raw)
        return await read_event(reader), await read_event(reader)

    start, ping = asyncio.run(go())
    assert (start.type, start.data, start.payload) == ("audio-start", {"rate": 24000}, b"")
    assert (ping.type, ping.data) == ("ping", {"text": "x"})


@pytest.mark.parametrize(
    "raw",
    [b"not json\n", b'{"type":"x","payload_length":-1}\n', b'{"type":"x","payload_length":9}\nab'],
)
def test_malformed_events_are_refused(raw):
    async def go():
        return await read_event(_reader(raw))

    with pytest.raises(talk_echo.WyomingError):
        asyncio.run(go())


# -- resampling -------------------------------------------------------------------


def test_upsampler_makes_three_samples_of_two_and_interpolates():
    up = Upsampler()
    out = _samples(up.feed(_pcm([0, 300, 600, 900, 1200])))
    assert out == [0, 200, 400, 600, 800, 1000]
    assert _samples(up.feed(_pcm([1500, 1800]))) == [1200, 1400, 1600]


def test_upsampler_is_continuous_across_any_chunking():
    ramp = _pcm(range(0, 3000, 3))
    whole = Upsampler().feed(ramp)
    up = Upsampler()
    pieces = b"".join(up.feed(ramp[i : i + 7]) for i in range(0, len(ramp), 7))
    assert pieces == whole


# -- paced playback -----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _sent(raw: list[bytes]) -> list[talk_echo.WyomingEvent]:
    async def go():
        reader = _reader(b"".join(raw))
        events = []
        while (event := await read_event(reader)) is not None:
            events.append(event)
        return events

    return asyncio.run(go())


def _ms(n: float) -> bytes:
    return b"\x00\x01" * int(talk_echo.RATE * n / 1000)


def test_playback_goes_out_at_the_rate_it_plays_plus_the_lead():
    clock, wire = Clock(), []
    audio = EchoAudio(wire.append, clock=clock)
    audio.queue_playback(_ms(1000), "item")
    audio.pace_once()
    events = _sent(wire)
    assert [e.type for e in events] == ["audio-start", "audio-chunk"]
    assert events[0].data == {"rate": 24000, "width": 2, "channels": 1}
    assert len(events[1].payload) == len(_ms(talk_echo.PLAYBACK_LEAD_S * 1000))

    wire.clear()
    audio.pace_once()  # no time passed: nothing more is due
    assert wire == []
    clock.now += 0.1
    audio.pace_once()
    (chunk,) = _sent(wire)
    assert chunk.type == "audio-chunk" and len(chunk.payload) == len(_ms(100))
    assert audio.playback_pending


def test_barge_in_discards_the_unsent_and_reports_what_was_sent():
    clock, wire = Clock(), []
    audio = EchoAudio(wire.append, clock=clock)
    audio.queue_playback(_ms(2000), "item")
    audio.pace_once()
    for _ in range(35):  # the pacing task's ticks, 10 ms apart
        clock.now += 0.01
        audio.pace_once()
    item, heard_ms = audio.drain_playback()
    assert item == "item" and abs(heard_ms - 500) <= 1  # 150 ms lead + 350 ms played
    assert not audio.playback_pending
    wire.clear()
    clock.now += 1
    audio.pace_once()
    assert wire == []
    assert audio.end_event() == encode_event("audio-stop")


def test_a_session_that_never_spoke_ends_quietly():
    audio = EchoAudio(lambda _: None, clock=Clock())
    event = _sent([audio.end_event()])[0]
    assert (event.type, event.data["code"]) == ("error", talk_echo.QUIET_END_CODE)
    assert _sent([audio.end_event(failed=True)])[0].data["code"] == "talk-session-failed"


def test_quiet_timer_counts_actions_and_playback_not_sound():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    clock.now += 5
    audio.feed_microphone(_pcm([0] * 1600))
    assert audio.quiet_s() == 5
    audio.feed_microphone(_pcm([8000, -8000] * 800))
    assert audio.quiet_s() == 5
    audio.mark_activity()
    assert audio.quiet_s() == 0
    clock.now += 3
    audio.queue_playback(_ms(100))
    assert audio.quiet_s() == 0


def test_microphone_is_held_until_read_and_dropped_while_paused():
    audio = EchoAudio(lambda _: None, clock=Clock())
    audio.feed_microphone(_pcm([0] * 1024))
    assert audio.read_input_chunk() is None  # one sample short of a frame: the upsampler carries it
    audio.feed_microphone(_pcm([0] * 1024))
    assert len(audio.read_input_chunk()) == talk_echo.GATE_FRAME_BYTES
    assert audio.read_input_chunk() is None
    audio.pause_input()
    audio.feed_microphone(_pcm([0] * 1000))
    audio.resume_input()
    assert audio.read_input_chunk() is None


def test_microphone_backlog_keeps_the_newest_audio():
    audio = EchoAudio(lambda _: None, clock=Clock())
    for _ in range(100):
        audio.feed_microphone(_pcm([0] * 1600))  # 100 ms each
    assert audio.dropped_input_blocks > 0
    held = 0
    while (chunk := audio.read_input_chunk()) is not None:
        held += len(chunk)
    assert held <= talk_echo.MAX_INPUT_BYTES


# -- one wake word, end to end ---------------------------------------------------------


def test_wake_word_runs_a_session_on_the_echo_and_hands_it_back_when_quiet(monkeypatch):
    """A fake Echo speaking hassmic's side of Wyoming over a real socket."""

    monkeypatch.setattr(talk_echo, "PACE_TICK_S", 0.005)
    heard: list[bytes] = []

    async def session(*, audio, lane, announce_queue=None):
        assert lane == "echo"
        audio.start()
        try:
            while sum(map(len, heard)) < 3000:
                if (chunk := audio.read_input_chunk()) is not None:
                    heard.append(chunk)
                await asyncio.sleep(0.005)
            audio.queue_playback(_ms(50), "reply")
            await asyncio.Event().wait()
        finally:
            audio.stop()

    async def go():
        received: list[talk_echo.WyomingEvent] = []
        done = asyncio.Event()

        async def echo(reader, writer):
            while (event := await read_event(reader)) is not None:
                received.append(event)
                if event.type == "run-satellite":
                    writer.write(
                        encode_event("run-pipeline", {"start_stage": "asr", "end_stage": "tts"})
                    )
                    for _ in range(2):
                        writer.write(encode_event("audio-chunk", {"rate": 16000}, _pcm([0] * 1600)))
                    await writer.drain()
                if event.type == "audio-stop":
                    done.set()

        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(
            talk_echo.serve("127.0.0.1", port, idle_s=0.3, runner=session)
        )
        try:
            await asyncio.wait_for(done.wait(), 5)
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()
        return received

    received = asyncio.run(go())
    types = [e.type for e in received]
    assert types[:3] == ["describe", "run-satellite", "time"]
    assert abs(received[2].data["epoch"] - time.time()) < 60  # the Echo's only clock source
    assert types.index("audio-start") < types.index("audio-chunk") < types.index("audio-stop")
    assert sum(len(e.payload) for e in received if e.type == "audio-chunk") == len(_ms(50))
    assert json.loads(json.dumps(received[types.index("audio-start")].data))["rate"] == 24000


def test_while_the_echo_speaks_only_a_voice_louder_than_its_echo_gets_through():
    """The echo canceller's leftover of the reply must not reach the session as the operator."""

    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock, barge_in_level=0.02)
    leftover = _pcm([300, -300] * 501)  # about -40 dBFS
    voice = _pcm([4000, -4000] * 2000)  # about -18 dBFS
    audio.queue_playback(_ms(1000), "reply")
    audio.pace_once()

    assert not _heard(audio, leftover)
    assert _heard(audio, voice)

    clock.now += talk_echo.PLAYBACK_LEAD_S + talk_echo.ECHO_TAIL_S + 0.01
    audio.drain_playback()
    assert _heard(audio, voice)
    assert " gated under 0.02 or" in audio.level_report()


@pytest.mark.parametrize("reflected", [False, True])
def test_casual_interruptions_pass_but_a_delayed_copy_of_the_reply_does_not(monkeypatch, reflected):
    np = pytest.importorskip("numpy")
    monkeypatch.delenv("TALK_ECHO_RATIO", raising=False)
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    reply_time = np.arange(talk_echo.RATE * 2) / talk_echo.RATE
    reply = (6000 * np.sin(2 * np.pi * (220 + 100 * reply_time) * reply_time)).astype("<i2")
    noise = np.random.default_rng(7).standard_normal(9600)
    if reflected:
        t = reply_time[:9600]
        reply[:9600] = 5000 * np.sin(2 * np.pi * (118 + 40 * t) * t) + 1200 * noise
        leak = reply[:9600] - np.convolve(reply[:9600], np.ones(32) / 32)[:9600]
        leak[96:] += 0.25 * leak[:-96]
        leak *= 0.35
    else:
        reply[:9600] = 3400 * noise
        leak = 1.2 * reply[:9600]
    audio.queue_playback(reply.tobytes(), "weather")

    def heard(samples):
        for offset in range(0, len(samples), 256):
            audio.pace_once()
            audio.feed_microphone(samples[offset:offset + 256].tobytes())
            clock.now += 0.016
        return any(b"".join(iter(audio.read_input_chunk, None)))

    room = np.random.default_rng(42).normal(0, 100, 6400).astype("<i2")
    assert not heard(room)
    echo = leak[np.arange(6400) * 3 // 2].astype("<i2")
    assert not heard(echo)
    assert not heard(room)
    sample = np.arange(12800)
    t = sample / 16000
    operator = 800 * np.sin(2 * np.pi * (550 - 150 * t) * t)
    residual = 0.05 * reply[19200 + sample * 3 // 2]
    assert heard((operator + residual).astype("<i2"))


def _during_playback(speaker, mic):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.queue_playback(speaker.tobytes(), "forecast")
    for offset in range(0, len(mic), 256):
        audio.pace_once()
        audio.feed_microphone(mic[offset:offset + 256].tobytes())
        clock.now += 0.016
    heard = b"".join(iter(audio.read_input_chunk, None))
    return heard[talk_echo.GATE_ONSET_FRAMES * talk_echo.GATE_FRAME_BYTES:]


def test_a_quiet_syllable_is_preserved_when_the_speaker_overlaps_it(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.delenv("TALK_ECHO_RATIO", raising=False)
    noise = np.random.default_rng(42).normal(0, 14000, 3072)
    speaker = np.convolve(noise, np.hanning(13) / 6, "same").astype("<i2")
    t = np.arange(20 * 1024)
    voice = np.where((t >= 2048) & (t < 12288), 1200, 0)
    overlap = slice(6144, 8192)
    voice[overlap] = 320
    clean = (voice * np.sin(2 * np.pi * 310 * t / 16000)).astype("<i2")
    mic = clean.copy()
    mic[overlap] += (0.15 * speaker[np.arange(2048) * 3 // 2]).astype("<i2")
    heard = _during_playback(np.pad(speaker, (3072, 24000)), mic)
    segment = slice(overlap.start * 3 // 2, overlap.stop * 3 // 2)
    syllable = np.frombuffer(heard, "<i2")[segment] / talk_echo.TALKER_LIFT
    wanted = np.frombuffer(talk_echo.Upsampler().feed(clean.tobytes()), "<i2")[segment]
    assert np.linalg.norm(syllable - wanted) < 0.5 * np.linalg.norm(wanted)


def test_strong_reflections_cannot_open_the_microphone_on_their_own(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.delenv("TALK_ECHO_RATIO", raising=False)
    speaker = np.random.default_rng(42).normal(0, 3600, 24000).astype("<i2")
    index = np.arange(8192)
    reflection = np.where(index % 1024 < 512, 0, 96)
    leak = speaker[240 + index * 3 // 2 - reflection] // 2
    mic = np.pad(leak, (4096, 8192))
    assert not any(_during_playback(speaker, mic))


def test_echo_as_loud_as_the_operator_is_held_back_by_the_reply_level():
    """After the operator talks over it, the canceller can leak the reply at its own level."""

    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock, barge_in_level=0.02, echo_ratio=2)
    reply = _pcm([3300, -3300] * 2400)  # about -20 dBFS, a normal reply
    leak = _pcm([4000, -4000] * 501)  # the reply coming back, a little louder
    shout = _pcm([12000, -12000] * 2000)
    audio.queue_playback(reply, "reply")
    audio.pace_once()

    assert not _heard(audio, leak)
    assert _heard(audio, shout)

    audio.drain_playback()
    clock.now += talk_echo.PLAYBACK_LEAD_S + 0.45  # the room still carries the reply back
    assert not _heard(audio, leak)


def test_talk_echo_ratio_env_allows_normal_barge_in_over_loud_reply(monkeypatch):
    monkeypatch.setenv("TALK_ECHO_RATIO", "0.2")
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock, barge_in_level=0.02)
    reply = _pcm([5000, -5000] * 2400)
    self_echo = _pcm([300, -300] * 501)
    stop_voice = _pcm([2500, -2500] * 2000)
    audio.queue_playback(reply, "reply")
    audio.pace_once()

    assert not _heard(audio, self_echo)
    assert _heard(audio, stop_voice)
    assert "0.2x the reply" in audio.level_report()


def test_wake_word_during_the_reply_stops_it_and_opens_the_microphone():
    clock, wire = Clock(), []
    audio = EchoAudio(wire.append, clock=clock, barge_in_level=0.02)
    audio.queue_playback(_pcm([3300, -3300] * 24000), "reply")
    audio.pace_once()

    audio.cut_reply()
    assert not audio.playback_pending
    audio.queue_playback(_ms(500), "reply")  # the rest of it, still streaming in
    assert not audio.playback_pending
    assert _heard(audio, _pcm([4000, -4000] * 2000))  # "stop", over what the Echo still plays

    assert audio.drain_playback()[0] == "reply", "the session still learns what was heard"
    audio.queue_playback(_ms(500), "next")
    assert audio.playback_pending


@pytest.mark.parametrize("queued", [False, True])
def test_wake_cuts_the_pending_item_and_never_truncates_an_old_answer(queued):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.queue_playback(_ms(80), "old")
    audio.pace_once()
    clock.now += 1
    if queued:
        audio.queue_playback(_ms(500), "new")
    audio.cut_reply()
    if queued:
        audio.queue_playback(_ms(500), "new")
    assert not audio.playback_pending
    assert audio.drain_playback() == (None, 0)


# -- standby, end_call, echo-say ---------------------------------------------------------


def _fake_echo(on_event):
    """A fake hassmic: answers run-satellite, records events, and lets the test act on each."""

    received: list[talk_echo.WyomingEvent] = []

    async def echo(reader, writer):
        while (event := await read_event(reader)) is not None:
            received.append(event)
            await on_event(event, writer)

    return echo, received


async def _until(predicate):
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


def _wake(writer):
    writer.write(encode_event("run-pipeline", {"start_stage": "asr", "end_stage": "tts"}))
    writer.write(encode_event("audio-chunk", {"rate": 16000}, _pcm([0] * 1600)))


def test_a_standby_session_is_connected_before_the_wake_word_and_takes_the_call(monkeypatch):
    """The first words reach a session that is already live; the next one is ready after."""

    monkeypatch.setattr(talk_echo, "PACE_TICK_S", 0.005)
    started: list[float] = []
    loop_time = []

    async def session(*, audio, lane, announce_queue=None):
        started.append(asyncio.get_running_loop().time())
        audio.start()
        try:
            while audio.read_input_chunk() is None:
                await asyncio.sleep(0.005)
            audio.queue_playback(_ms(20), "reply")
            await asyncio.Event().wait()
        finally:
            audio.stop()

    async def go():
        stopped = asyncio.Event()

        async def on_event(event, writer):
            if event.type == "run-satellite":
                await asyncio.sleep(0.2)  # the standby connects while the room is quiet
                loop_time.append(asyncio.get_running_loop().time())
                _wake(writer)
                await writer.drain()
            if event.type == "audio-stop":
                stopped.set()

        echo, received = _fake_echo(on_event)
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(
            talk_echo.serve("127.0.0.1", port, idle_s=0.2, runner=session)
        )
        try:
            await asyncio.wait_for(stopped.wait(), 5)
            await asyncio.sleep(0.8)  # the next standby
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()
        return received

    received = asyncio.run(go())
    assert len(started) == 2
    assert started[0] < loop_time[0], "the call's session started before the wake word"
    assert [e.type for e in received].count("audio-stop") == 1


@pytest.mark.parametrize(("woken", "heard"), [(False, True), (True, False)])
def test_only_a_wake_word_call_skips_the_first_sound(monkeypatch, woken, heard):
    monkeypatch.setenv("TALK_ECHO_RATIO", "0")

    async def session(**kwargs):
        await asyncio.Event().wait()

    async def go():
        call = talk_echo._Conversation(lambda _: None, session, 10, lambda *_: None, active=woken)
        try:
            await asyncio.sleep(0)
            call.audio.queue_playback(_pcm([3300, -3300] * 24000), "result")
            call.audio.pace_once()
            call.audio.feed_microphone(bytes(25600))
            return _heard(call.audio, _pcm([1800, 1800, -1800, -1800] * 1280))
        finally:
            await call.close()

    assert asyncio.run(go()) is heard


@pytest.mark.parametrize(
    ("wakes", "action", "ends"),
    [([], None, True), (["run-pipeline"], None, True), (["detection"], None, False),
     (["run-pipeline"], "get_time", False), (["run-pipeline"], "unclear", True),
     (["run-pipeline"], "late_transcript", True),
     (["run-pipeline"], "follow_up", False)],
)
def test_a_readout_ends_soon_unless_addressed(monkeypatch, wakes, action, ends):
    monkeypatch.setattr(talk_echo, "UNWOKEN_IDLE_S", 0.3)
    monkeypatch.setattr(talk_echo, "PACE_TICK_S", 0.005)

    async def session(*, audio, lane, announce_queue=None):
        audio.start()
        try:
            await asyncio.sleep(0.05)
            audio.queue_playback(_ms(20), "news")  # a result that landed while nobody listened
            await asyncio.Event().wait()
        finally:
            audio.stop()

    async def go():
        stopped = asyncio.Event()

        async def on_event(event, writer):
            if event.type == "audio-start":
                for wake in wakes:
                    writer.write(encode_event(wake))
                if action == "follow_up":
                    talk_echo._calling.operator_said("And what about tomorrow?")
                elif action == "unclear":
                    talk_echo._calling.operator_said("Previously on tonight's episode.")
                    talk_echo.note_action(action)
                elif action == "late_transcript":
                    talk_echo.note_action("unclear")
                    talk_echo._calling.operator_said("Previously on tonight's episode.")
                elif action:
                    talk_echo.note_action(action)
            if event.type == "audio-stop":
                stopped.set()

        echo, received = _fake_echo(on_event)
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(
            talk_echo.serve("127.0.0.1", port, idle_s=30, runner=session)
        )
        try:
            await asyncio.wait({asyncio.ensure_future(stopped.wait())}, timeout=1.5)
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()
        return stopped.is_set(), [e.type for e in received]

    stopped, types = asyncio.run(go())
    assert "audio-start" in types
    assert stopped is ends


def test_a_result_landing_after_the_call_restarts_the_standby_to_pick_it_up(monkeypatch):
    """A new session adopts owed results when it starts, so the standby restarts for one."""

    monkeypatch.setattr(talk_echo, "STANDBY_REFRESH_S", 60)
    landed = []
    monkeypatch.setattr(
        talk_echo.talk_runs, "owed_since",
        lambda session_id, since: session_id == talk_echo.RETURN_SESSION_ID and bool(landed),
    )
    started: list[int] = []

    async def session(*, audio, lane, announce_queue=None):
        started.append(1)
        if len(started) == 2:
            landed.clear()  # the new standby adopted it
        audio.start()
        try:
            await asyncio.Event().wait()
        finally:
            audio.stop()

    async def go():
        echo, _ = _fake_echo(lambda event, writer: asyncio.sleep(0))
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(
            talk_echo.serve("127.0.0.1", port, idle_s=0.2, runner=session)
        )
        try:
            await _until(lambda: len(started) == 1)
            landed.append(1)
            await _until(lambda: len(started) == 2)
            await asyncio.sleep(0.8)
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()

    asyncio.run(go())
    assert len(started) == 2


def test_echo_say_reaches_the_standby_session_as_an_announcement(monkeypatch):
    monkeypatch.setenv("TALK_ECHO_RATIO", "0")
    got: list = []
    heard = []

    async def session(*, audio, lane, announce_queue=None):
        got.append(await announce_queue.get())  # the call's clock
        got.append(await announce_queue.get())
        audio.queue_playback(_ms(500), "say")
        audio.pace_once()
        heard.append(_heard(audio, _pcm([1800, 1800, -1800, -1800] * 1280)))
        await asyncio.Event().wait()

    async def go():
        async def on_event(event, writer):
            pass

        echo, _ = _fake_echo(on_event)
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(talk_echo.serve("127.0.0.1", port, runner=session))
        try:
            await asyncio.sleep(0.2)
            answer = await asyncio.to_thread(talk_echo.send_say, "the  laundry\nis done")
            await _until(lambda: bool(heard))
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()
        return answer

    assert asyncio.run(go()) == "ok"
    assert len(got) == 2
    assert "from the host's clock" in got[0][0].text
    response, = got[1]
    assert response.allow_tools is False and response.input == ()
    assert "verbatim" in response.instructions
    assert "the laundry is done" in response.instructions
    assert heard == [True]


def test_end_call_waits_for_the_goodbye_then_hangs_up():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    assert not audio.hung_up()
    audio.request_hang_up()
    audio.queue_playback(_ms(4000), "bye")
    audio.pace_once()
    clock.now += talk_echo.HANG_UP_MIN_S
    assert not audio.hung_up(), "the goodbye is still playing"
    audio.drain_playback()
    clock.now += talk_echo.PLAYBACK_LEAD_S + talk_echo.ECHO_TAIL_S
    assert audio.hung_up()


def test_echo_handoff_speaks_immediately_while_home_control_stays_silent(monkeypatch):
    import talk_tools

    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    monkeypatch.setitem(talk_tools._HANDLERS, "delegate_task", lambda a: "WORK_STARTED run 1")

    output = talk_tools.execute_talk_tool("delegate_task", {"task": "tjek homelab"})
    assert talk_tools.scripted_reply("delegate_task", output) is None
    assert talk_tools.scripted_reply("home_control", "done: lights off") == ""


def test_end_call_accepts_garbled_barge_in_right_after_reply(monkeypatch):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    monkeypatch.setattr(talk_echo, "GOODBYE_WAIT_S", 0.1)
    audio.queue_playback(_ms(500), "news")
    audio.pace_once()
    clock.now += 0.8
    audio.operator_said("Hello.")
    assert talk_echo.run_end_call({}) == talk_echo.HANGING_UP


@pytest.mark.parametrize(
    ("heard", "hangs_up"),
    [("Farvel.", True), ("Tovel.", True), ("Forvel farve.", True), ("Thank you, bye-bye.", True),
     ("CV.", False), ("Simba.", False), ("You...", False), ("Alright.", False), ("Hvordan?", False),
     ("Tænd TV, tilbage.", False), ("Stop music.", False), ("Okay tak, tænd TV.", False),
     ("Is that all?", False), ("How do you say goodbye?", False)],
)
def test_end_call_needs_a_goodbye_the_transcriber_heard_too(monkeypatch, heard, hangs_up):
    audio = EchoAudio(lambda _: None)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    monkeypatch.setattr(talk_echo, "GOODBYE_WAIT_S", 0.1)
    audio.operator_said(heard)
    reply = talk_echo.run_end_call({})
    assert (reply == talk_echo.HANGING_UP) is hangs_up
    assert talk_echo.run_end_call({}) == talk_echo.HANGING_UP, "asked again, the operator insists"


@pytest.mark.parametrize(
    ("heard", "hangs_up"),
    [("Bye-bye.", True), ("Okay, that's it.", True), ("Tak, farvel.", True), ("Stop.", True),
     ("Okay, stop.", True), ("Slut.", True), ("Hold op.", True), ("Okay, tak.", True),
     ("Thank you.", True), ("Thanks!", True), ("OK, thank you so much.", True),
     ("No thanks, that's all.", True), ("Tak.", True), ("Tak for det.", True),
     ("Tusind tak.", True), ("Mange tak for hjælpen!", True), ("Tak skal du have.", True),
     ("Can you hang up?", True), ("Please stop listening.", True), ("Stop med at lytte.", True),
     ("Perfect, thank you.", True), ("That's enough, thanks.", True), ("Tak for nu.", True),
     ("That's all for now.", True), ("Stop talking.", True), ("Stop, stop, stop.", True),
     ("Nej tak, det var det, farvel.", True), ("Farvel og tak.", True),
     ("Thanks, turn on lights.", False), ("Tak, sluk lyset.", False),
     ("Okay tak, tænd TV.", False), ("What does thanks mean?", False),
     ("Stop the music.", False), ("Stop work.", False), ("Stop playback.", False),
     ("When should I stop?", False), ("Say goodbye in Danish.", False),
     ("Play.", False), ("How do you say goodbye in Danish?", False)],
)
def test_a_plain_goodbye_hangs_up_without_the_model(heard, hangs_up):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.operator_said(heard)
    clock.now += talk_echo.HANG_UP_MIN_S
    assert audio.hung_up() is hangs_up


def test_a_request_that_continues_after_thanks_keeps_the_call_open(monkeypatch):
    import talk_tools

    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    monkeypatch.setitem(talk_tools._HANDLERS, "home_control", lambda a: "done: lights off")
    audio.operator_said("Thanks.")
    clock.now += 0.3
    assert _heard(audio, _pcm([4000, -4000] * 4000))
    clock.now += 0.3
    assert not audio.hung_up()
    audio.operator_said("And turn off the lights.")
    talk_tools.execute_talk_tool("home_control", {"device": "lights", "command": "off"})
    clock.now += 3
    assert not audio.hung_up()
    audio.operator_said("Tak for det.")
    clock.now += talk_echo.HANG_UP_MIN_S
    assert audio.hung_up()


@pytest.mark.parametrize(
    ("question", "tool"),
    [("Hvad er klokken?", "get_time"), ("How is the weather today?", "get_weather")],
)
def test_thanks_after_a_pause_allows_an_unanswered_question_to_finish(monkeypatch, question, tool):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    audio.operator_said(question)
    clock.now += 1
    talk_echo.note_action(tool + " {}")
    audio.operator_said("Tak.")
    assert talk_echo.run_end_call({}) == talk_echo.FINISH_LOOKUP
    assert talk_echo.run_end_call({}) == talk_echo.HANGING_UP
    clock.now += talk_echo.HANG_UP_MIN_S
    assert not audio.hung_up()
    audio.queue_playback(_ms(100), "answer")
    audio.pace_once()
    assert not audio.hung_up()
    clock.now += 1
    assert audio.hung_up()


def test_thanks_during_a_spoken_answer_never_restarts_it(monkeypatch):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    audio.operator_said("When is the next bus?")
    talk_echo.note_action("next_bus {}")
    audio.queue_playback(_ms(5000), "bus")
    audio.pace_once()
    clock.now += 1
    audio.drain_playback()
    audio.operator_said("Thanks.")
    assert talk_echo.run_end_call({}) == talk_echo.HANGING_UP
    clock.now += talk_echo.HANG_UP_MIN_S
    assert audio.hung_up()


@pytest.mark.parametrize("stop", ["Stop.", "Thanks, stop.", "Stop, thanks.", "Tak, farvel."])
def test_explicit_stop_does_not_wait_for_an_unanswered_question(stop):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.operator_said("Hvad er klokken?")
    clock.now += 1
    audio.operator_said(stop)
    clock.now += talk_echo.HANG_UP_MIN_S
    assert audio.hung_up()


@pytest.mark.parametrize("followup", ["transcript", "action"])
def test_followup_cancels_thanks_even_if_the_transcripts_are_late(monkeypatch, followup):
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    assert _heard(audio, _pcm([4000, -4000] * 4000))
    clock.now += 0.1
    audio.operator_said("Thank you.")
    clock.now += 0.2
    if followup == "transcript":
        audio.operator_said("One more thing.")
    else:
        talk_echo.note_action("home_control {}")
    clock.now += 6
    assert not audio.hung_up()


def test_a_long_interruption_can_finish_before_a_readout_closes():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.call_started(talk_echo._CallMode.READOUT)
    audio.queue_playback(_ms(80), "news")
    audio.pace_once()
    clock.now += 2
    for _ in range(7):
        assert _heard(audio, _pcm([4000, -4000] * 4000))
        clock.now += 1
        assert not audio.idle(10)
    audio.operator_said("And what will the weather be like in Copenhagen tomorrow?")
    clock.now += 3
    assert not audio.idle(10)
    clock.now += 10
    assert audio.idle(10)


def test_a_goodbye_without_a_transcript_hangs_up(monkeypatch):
    audio = EchoAudio(lambda _: None)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    monkeypatch.setattr(talk_echo, "GOODBYE_WAIT_S", 0.1)
    for _ in range(40):
        audio.feed_microphone(_pcm([9000, -9000] * 128))
    assert talk_echo.run_end_call({}) == talk_echo.HANGING_UP


def test_the_room_does_not_keep_the_call_open_but_someone_speaking_puts_the_end_off():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.call_started()

    def hear(level, seconds):
        for _ in range(int(seconds / 0.016)):
            audio.feed_microphone(_pcm([level, -level] * 128))
            clock.now += 0.016

    hear(900, 10.5)
    assert audio.idle(10), "a room of 0.027 is no activity"
    audio.mark_activity()
    hear(900, 9.0)
    hear(9000, 1.5)
    assert not audio.idle(10)
    hear(900, 10)
    assert audio.idle(10)


def test_unclear_stays_silent_and_does_not_keep_the_call_alive(monkeypatch):
    import talk_tools

    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    monkeypatch.setattr(talk_echo, "_calling", audio)
    for _ in range(2):
        clock.now += 5
        output = talk_tools.execute_talk_tool("unclear", {})
        assert talk_tools.scripted_reply("unclear", output) == ""
    assert audio.idle(10)


def test_silent_reply_audio_does_not_gate_the_microphone():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock, barge_in_level=0.02)
    for _ in range(10):
        audio.feed_microphone(_pcm([100, 100, -100, -100] * 256))
    audio.queue_playback(bytes(talk_echo.RATE * 2), "silent")
    audio.pace_once()
    soft = _pcm([550, 550, -550, -550] * 1000)
    assert _heard(audio, soft)


def test_end_call_plays_the_goodbye_then_the_bye_tone_then_hands_back(monkeypatch):
    monkeypatch.setattr(talk_echo, "PACE_TICK_S", 0.005)

    async def session(*, audio, lane, announce_queue=None):
        audio.start()
        try:
            while audio.read_input_chunk() is None:
                await asyncio.sleep(0.005)
            audio.queue_playback(_ms(50), "bye")
            audio.operator_said("Farvel.")
            talk_echo.run_end_call({})
            await asyncio.Event().wait()
        finally:
            audio.stop()

    async def go():
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        times = {}

        async def on_event(event, writer):
            if event.type == "run-satellite":
                await asyncio.sleep(0.1)
                _wake(writer)
                await writer.drain()
                times["woke"] = loop.time()
            if event.type == "audio-stop":
                times["stopped"] = loop.time()
                stopped.set()

        echo, received = _fake_echo(on_event)
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        surface = asyncio.create_task(
            talk_echo.serve("127.0.0.1", port, idle_s=30, runner=session)
        )
        try:
            await asyncio.wait_for(stopped.wait(), 5)
        finally:
            surface.cancel()
            await asyncio.gather(surface, return_exceptions=True)
            server.close()
        return received, times

    received, times = asyncio.run(go())
    played = b"".join(e.payload for e in received if e.type == "audio-chunk")
    assert played == _ms(50) + talk_echo.BYE_TONE
    assert times["stopped"] - times["woke"] < 1.5, "hung up soon after the goodbye"


def test_end_call_never_waits_past_its_bound_even_if_the_model_keeps_talking():
    clock = Clock()
    audio = EchoAudio(lambda _: None, clock=clock)
    audio.request_hang_up()
    audio.queue_playback(_ms(20_000), "rambling")
    clock.now += talk_echo.HANG_UP_MAX_S
    assert audio.hung_up()


def test_end_call_without_a_call_says_so():
    assert "no call" in talk_echo.run_end_call({})


def test_end_call_is_offered_only_to_a_surface_that_can_hang_up():
    import talk_operator_auth
    import talk_tools

    def names(**kw):
        return [t["name"] for t in talk_tools.default_talk_tools(**kw)]

    assert "end_call" in names(hangable=True)
    assert "end_call" not in names()
    assert "get_time" in names(hangable=True)
    assert "get_time" not in names()
    # A misheard room fragment once made the speaker recite the whole skill catalog.
    assert "talk_capabilities" in names()
    assert "talk_capabilities" not in names(hangable=True)
    assert talk_tools._HANDLERS["end_call"] is talk_echo.run_end_call
    assert talk_tools._HANDLERS["get_time"] is talk_echo.run_get_time
    assert "end_call" in talk_operator_auth.READ_ONLY_TALK_TOOLS
    assert "get_time" in talk_operator_auth.READ_ONLY_TALK_TOOLS


def test_a_standby_taking_the_call_learns_the_time_it_started():
    """The standby's prompt clock can be 15 minutes old; the wake word brings it up to date."""

    import talk_identity
    import talk_realtime

    async def go():
        queues = []

        async def session(*, audio, lane, announce_queue=None):
            queues.append(announce_queue)
            await asyncio.Event().wait()

        conversation = talk_echo._Conversation(
            lambda data: None, session, 20.0, lambda c, failed: None, active=False
        )
        await asyncio.sleep(0)
        assert queues[0].empty()
        conversation.activate()
        batch = queues[0].get_nowait()
        await conversation.close(notify_echo=False)
        return batch

    batch = asyncio.run(go())
    assert [type(command) for command in batch] == [talk_realtime.AddContext]
    assert talk_identity.current_moment() in batch[0].text


def _frames_heard(levels, piece_bytes):
    gate = talk_echo.TalkerGate()
    frame_samples = talk_echo.GATE_FRAME_BYTES // 2
    pcm = b"".join(_pcm([round(level * 32768)] * frame_samples) for level in levels)
    pieces = [pcm[i : i + piece_bytes] for i in range(0, len(pcm), piece_bytes)]
    heard = b"".join(gate.feed(piece) for piece in pieces)
    size = talk_echo.GATE_FRAME_BYTES
    assert len(heard) == len(pcm) // size * size
    return [i // size - talk_echo.GATE_ONSET_FRAMES for i in range(0, len(heard), size)
            if any(heard[i : i + size])]


HASSMIC_PIECE = 768  # 16 ms, what the Echo 2 sends


@pytest.mark.parametrize("piece", [HASSMIC_PIECE, 1000, 3072])
def test_the_room_behind_the_talker_is_silenced_and_words_keep_their_edges(piece):
    music, word = 0.011, 0.05
    assert _frames_heard([music] * 10 + [word] * 3 + [music] * 12, piece) == list(range(6, 17))


@pytest.mark.parametrize("knock", [[0.3], [0.3, 0.3], [0.3, 0.003, 0.3]])
def test_a_knock_does_not_open_the_gate(knock):
    assert _frames_heard([0.003] * 10 + knock + [0.003] * 12, HASSMIC_PIECE) == []


def test_a_soft_command_is_heard_in_a_quiet_room_and_the_same_level_of_music_is_not():
    quiet, soft = 0.003, 0.015
    heard = _frames_heard([quiet] * 10 + [soft] * 3 + [quiet] * 12, HASSMIC_PIECE)
    assert heard == list(range(6, 17))
    music = 0.011
    assert _frames_heard([music] * 10 + [soft] * 3 + [music] * 12, HASSMIC_PIECE) == []


@pytest.mark.parametrize("word", [
    [0.0098, 0.0171, 0.0146, 0.0023, 0.0174, 0.0274, 0.0248, 0.0120],
    [0.0059, 0.0169, 0.0163, 0.0042, 0.0116, 0.0272, 0.0262, 0.0157],
])
def test_soft_thanks_after_silence_is_not_used_as_the_room_level(word):
    heard = _frames_heard([0.0] * 12 + word + [0.0] * 12, HASSMIC_PIECE)
    assert set(range(13, 19)) <= set(heard)
    assert not _frames_heard([0.0] * 12 + [0.016] * 12, HASSMIC_PIECE)


def test_a_single_quiet_frame_does_not_turn_startup_music_into_a_command():
    levels = [0.0] * 12 + [0.016] * 3 + [0.003] + [0.016] * 20
    assert not _frames_heard(levels, HASSMIC_PIECE)


@pytest.mark.parametrize("word", [
    [0.0017, 0.0059, 0.0061, 0.022, 0.0141, 0.0023, 0.0075, 0.0132, 0.0054, 0.0067, 0.0061],
    [0.0022, 0.0062, 0.0126, 0.022, 0.0100, 0.0040, 0.0040, 0.0101, 0.0114, 0.0043, 0.0062],
    [0.0043, 0.0129, 0.022, 0.0061, 0.0045, 0.0094, 0.0157, 0.0058, 0.0091, 0.0072, 0.0098],
])
def test_soft_danish_light_commands_are_heard_whole_around_their_silent_k(word):
    """Frame levels of "sluk lyset" and "tænd lyset" by two Danish voices at a casual volume."""

    heard = _frames_heard([0.004] * 20 + word + [0.004] * 12, HASSMIC_PIECE)
    assert set(range(22, 20 + len(word))) <= set(heard)


def test_a_command_softer_than_the_wake_word_reaches_the_session_louder():
    gate = talk_echo.TalkerGate()
    size = talk_echo.GATE_FRAME_BYTES // 2
    heard = gate.feed(_pcm([300] * size * 10 + [700] * size * 4 + [300] * size * 12))
    assert max(_samples(heard)) == 700 * talk_echo.TALKER_LIFT
    loud = talk_echo.TalkerGate().feed(_pcm([20000] * size * 8))
    assert max(_samples(loud)) == 32767


def test_the_end_of_the_wake_word_is_dropped_and_the_command_after_it_is_not():
    size = talk_echo.GATE_FRAME_BYTES // 2
    tail, command, room = 2000, 1500, 200

    def heard(*stretches):
        gate = talk_echo.TalkerGate()
        gate.skip_wake_word()
        levels = [level for level, frames in stretches for _ in range(frames)]
        out = _samples(gate.feed(_pcm([s for level in levels for s in [level] * size])))
        return {s // talk_echo.TALKER_LIFT for s in out}

    paused = heard((0, 12), (tail, 5), (room, 5), (command, 6), (room, 12))
    assert tail not in paused and command in paused
    one_breath = heard((0, 12), (tail, 7), (command, 8), (room, 12))
    assert tail not in one_breath and command in one_breath
    waited = heard((0, 12), (room, 4), (command, 6), (room, 12))
    assert command in waited


def test_a_loud_room_stays_shut_out_and_a_command_over_it_gets_in():
    room, command = 0.026, 0.07
    heard = _frames_heard(
        [0.0] * 12 + [room] * 30 + [command] * 6 + [room] * 30, HASSMIC_PIECE
    )
    assert set(range(42, 48)) <= set(heard)
    assert not set(range(33, 36)) & set(heard)
    assert max(heard) < 55
