"""Two calls through the real `hermes talk echo` command, with a forced Hermes plugin reload between them.

The other scripts import the plugin as flat modules, which Hermes never reloads. Only asks the time.
  e2e_entry.py        (Hermes' python, on zaza; exits 0 when both calls answer and hang up)
"""
import array, asyncio, os, sys, tempfile, threading, time
from pathlib import Path

PORT = 16799
CLIPS = Path(__file__).parent / "e2e-clips"
sys.argv = ["hermes", "talk", "echo", "127.0.0.1", "--port", str(PORT)]


def clip(name):
    x = array.array("h", (CLIPS / f"{name}.pcm").read_bytes())
    return array.array("h", (x[int(j * 1.5)] for j in range(len(x) * 2 // 3))).tobytes()


def fake_echo():
    def surface():
        return next((m for n, m in list(sys.modules.items())
                     if n.endswith(".talk_echo") and hasattr(m, "cli_entry")), None)
    while (te := surface()) is None:
        time.sleep(0.02)
    te.say_socket_path = lambda: Path(tempfile.gettempdir()) / f"e2e-entry-{os.getpid()}.sock"
    te.RETURN_SESSION_ID = "talk-echo-bench"
    events, mic = [], bytearray()

    async def handle(reader, writer):
        async def stream():
            while True:
                chunk = bytes(mic[:512]).ljust(512, b"\0")
                del mic[:512]
                writer.write(te.encode_event(
                    "audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, chunk))
                await asyncio.sleep(0.016)

        async def calls():
            for n in (1, 2):
                await asyncio.sleep(12)
                writer.write(te.encode_event("run-pipeline", {}))
                mic.extend(bytes(25600) + clip("hello")[-9000:] + bytes(9600) + clip("da_klokken"))
                await asyncio.sleep(12)
                mic.extend(clip("bye"))
                await asyncio.sleep(8)
                if n == 1:
                    from hermes_cli.plugins import discover_plugins
                    await asyncio.to_thread(discover_plugins, True)
            ok = events == ["audio-start", "audio-stop"] * 2
            print("PASS" if ok else "FAIL", events, flush=True)
            te.say_socket_path().unlink(missing_ok=True)
            os._exit(0 if ok else 1)

        tasks = [asyncio.create_task(stream()), asyncio.create_task(calls())]
        while (event := await te.read_event(reader)) is not None:
            if event.type in {"audio-start", "audio-stop", "error"}:
                events.append(event.type)
        for task in tasks:
            task.cancel()

    async def serve():
        async with await asyncio.start_server(handle, "127.0.0.1", PORT) as server:
            await server.serve_forever()

    asyncio.run(serve())


threading.Thread(target=fake_echo, daemon=True).start()
from hermes_cli.main import main

main()
