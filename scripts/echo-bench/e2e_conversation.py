import array
import asyncio
import logging
import math
import os
import sys

import e2e_echo as bench
from e2e_leak import LeakyEcho

import talk_cli
import talk_home
import talk_transcript

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
FORECAST = (
    "The forecast at home is cloudy today, with light rain coming from the west "
    "during the afternoon. It will be around eight degrees until sunset. If you are taking "
    "the train to the office in the morning, remember to check the platform before you leave."
)
CASES = (
    "during_lights", "during_asktomorrow", "during_thanks", "after_lights",
    "thanks", "takfordet", "thanks_request", "tvchat", "tvbits", "weather", "weather_missing",
)
SPLIT = {
    "split_time": ("da_klokken", 0.9, "thanks"),
    "split_answer": ("da_klokken", 1.5, "thanks"),
    "split_request": ("thanks", 0.9, "lights"),
    "split_lights": ("lights", 0.9, "thanks"),
}
session = f"talk-echo-bench-{os.getpid()}"
bench.talk_echo.RETURN_SESSION_ID = session
bench.talk_echo.say_socket_path = lambda: bench.OUT / f"{session}.sock"
talk_transcript.TranscriptCapture.append_turn = lambda *args: None
talk_transcript.sweep_transcripts = lambda *args: None
tasks = []
lookups = []
forecasts = []
unexpected = []
handlers = bench.talk_tools._HANDLERS
for name in handlers.keys() - {"home_control", "end_call", "unclear", "delegate_task"}:
    handlers[name] = lambda args, name=name: unexpected.append(name) or "Unavailable."
handlers["delegate_task"] = lambda args: tasks.append(args["task"]) or "WORK_STARTED run 1"
handlers["get_time"] = lambda args: lookups.append(args) or bench.talk_echo.run_get_time(args)


async def until(done, seconds):
    async with asyncio.timeout(seconds):
        while not done():
            await asyncio.sleep(0.025)


def voice_clip(clip):
    return array.array("h", bench.to16k((bench.CLIPS / f"{clip}.pcm").read_bytes()))


def trimmed(clip):
    samples = voice_clip(clip)
    speech = [i for i, x in enumerate(samples) if abs(x) > 300]
    return samples[max(0, speech[0] - 400):speech[-1] + 400].tobytes()


async def interrupt(echo, announcements, case):
    when, clip = case.split("_", 1)
    before = echo.out_bytes
    if when == "say":
        answer = await asyncio.to_thread(bench.talk_echo.send_say, FORECAST)
        assert answer == "ok"
    else:
        result = {"runId": 42, "status": "done", "output": FORECAST}
        announcements.put_nowait(talk_cli.QueuedAnnouncement(talk_cli.run_finished_commands(result)))
    await until(lambda: echo.out_bytes > before + 28800, 25)
    echo.writer.write(bench.encode_event("run-pipeline"))
    if when == "after":
        await echo.quiet(1)
    else:
        await asyncio.sleep(0.35)
    voice = voice_clip(clip)
    peak = max(math.sqrt(sum(x * x for x in voice[i:i + 1024]) / 1024)
               for i in range(0, len(voice), 1024))
    echo.pending += array.array("h", (round(x * 32768 * 0.027 / peak) for x in voice)).tobytes()
    await until(lambda: not echo.pending, 6)


async def check(echo, announcements, case):
    tasks.clear()
    lookups.clear()
    forecasts.clear()
    unexpected.clear()
    bench.homes.clear()
    before, calls = echo.out_bytes, len(echo.ends)
    forecast = (
        talk_home.WEATHER_UNAVAILABLE
        if case == "weather_missing" else "Today 2 C and rainy. Tomorrow clear with a high of 19 C."
    )
    handlers["get_weather"] = lambda args: forecasts.append(args) or forecast

    def ended():
        return len(echo.ends) > calls

    if case in {"weather", "weather_missing"}:
        echo.wake()
        clips = ("en_today", "asktomorrow") if case == "weather" else ("en_today",)
        for clip in clips:
            before = echo.out_bytes
            await echo.say(clip)
            await until(lambda before=before: echo.out_bytes > before, 8)
            await echo.quiet(1)
        assert forecasts == [{}] and not bench.homes
        assert len(tasks) == int(case == "weather_missing")
        assert not unexpected and not lookups and not ended()
        await echo.say("thanks")
        await until(ended, 5)
        return
    if case.startswith(("during_", "after_", "say_")):
        await interrupt(echo, announcements, case)
    elif case in SPLIT:
        echo.wake()
        first, gap, last = SPLIT[case]
        echo.pending += trimmed(first) + bytes(round(16000 * gap) * 2) + trimmed(last)
        await until(lambda: not echo.pending, 10)
    else:
        echo.wake()
        if case.startswith("tv"):
            await echo.say("play")
            await asyncio.sleep(3)
        await echo.say(case)
    timed = case in {"split_time", "split_answer"}
    if timed or case in {"thanks", "takfordet", "during_thanks", "say_thanks", "split_lights"}:
        await until(ended, bench.talk_echo.HANG_UP_MAX_S + 2 if timed else 6)
        audio = bench.OUT / f"out{echo.segments:02d}.wav"
        assert audio.read_bytes().endswith(bench.talk_echo.BYE_TONE)
        if timed:
            assert echo.out_bytes - before > len(bench.talk_echo.BYE_TONE)
        elif case in {"thanks", "takfordet", "split_lights"}:
            assert echo.out_bytes - before == len(bench.talk_echo.BYE_TONE)
        expected = [{"device": "lights", "command": "off"}] if case == "split_lights" else []
        assert not tasks and bench.homes == expected
    elif case.startswith("tv"):
        await until(ended, 12)
        assert echo.out_bytes == before and not tasks
        assert bench.homes == [{"device": "tv", "command": "ok"}]
    else:
        await until(lambda: forecasts or tasks or bench.homes or ended(), 6)
        if case.endswith("_asktomorrow"):
            assert forecasts == [{}] and not tasks and not bench.homes
        else:
            command = "on" if case == "thanks_request" else "off"
            assert bench.homes == [{"device": "lights", "command": command}] and not tasks
            await asyncio.sleep(4.5)
        assert not ended()
        await echo.say("bye")
        await until(ended, 5)
    assert len(lookups) == int(timed)
    assert len(forecasts) == int(case.endswith("_asktomorrow"))
    assert not unexpected


async def main():
    sessions = asyncio.Queue()

    async def runner(**kwargs):
        queue = kwargs["announce_queue"]
        queue.put_nowait(talk_cli.QueuedAnnouncement([], lambda: sessions.put_nowait(queue)))
        return await talk_cli.run_talk_session(return_session_id=session, **kwargs)

    cases = sys.argv[2:] or CASES
    if cases[0] == "--overlap":
        echo = LeakyEcho(ratio=0.15)
        cases = cases[1:] or ("during_lights", "during_asktomorrow", "during_thanks")
    else:
        echo = bench.Echo()
    server = await asyncio.start_server(echo.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    surface = asyncio.create_task(bench.talk_echo.serve("127.0.0.1", port, runner=runner))
    try:
        for case in cases:
            announcements = await asyncio.wait_for(sessions.get(), 15)
            bench.log(f"Testing {case}")
            try:
                await check(echo, announcements, case)
            finally:
                bench.log(
                    f"{case} home={bench.homes} tasks={tasks} "
                    f"weather={forecasts} unexpected={unexpected}"
                )
            bench.log(f"PASS {case}")
        bench.log(f"SCORE {len(cases)}/{len(cases)}")
    finally:
        surface.cancel()
        await asyncio.gather(surface, return_exceptions=True)
        server.close()
        bench.talk_echo.say_socket_path().unlink(missing_ok=True)


asyncio.run(main())
