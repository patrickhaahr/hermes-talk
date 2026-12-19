import asyncio
import sys

import e2e_echo as E
from e2e_echo import log

handoffs = []
forecasts = []
handlers = E.talk_tools._HANDLERS
handlers["delegate_task"] = lambda a: handoffs.append(a.get("task")) or "WORK_STARTED run 1"
handlers["get_weather"] = lambda a: forecasts.append(a) or (
    "Rain this afternoon, clear tomorrow with a high of 19 C."
)
HOME = {
    "nika_reboot": ("nika", "reboot"),
    "nika_off": ("nika", "shutdown"),
    "nika_on": ("nika", "wake"),
    "da_taend_lys": ("lights", "on"),
    "da_sluk_lys": ("lights", "off"),
    "da_tv": ("tv", "power"),
    "youtube": ("tv", "1"),
    "play": ("tv", "ok"),
    "da_tilbage": ("tv", "back"),
    "mute": ("speaker", "mute"),
    "bluetooth": ("speaker", "bluetooth"),
    "optical": ("speaker", "optical"),
}
SPOKEN = ["da_klokken", "da_dag"]
WEATHER = ["en_today", "en_weather", "da_weather", "en_rain"]
HANDOFF = ["da_status", "da_nyheder", "da_cando", "whatcan", "en_away"]


async def main():
    echo = E.Echo()
    server = await asyncio.start_server(echo.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    surface = asyncio.create_task(E.talk_echo.serve("127.0.0.1", port))
    await asyncio.sleep(12)
    good = 0
    clips = sys.argv[2:] or [*HOME, *SPOKEN, *WEATHER, *HANDOFF]
    for clip in clips:
        echo.wake()
        await asyncio.sleep(0.5)
        E.homes.clear()
        forecasts.clear()
        handoffs.clear()
        spoken, ends = echo.out_bytes, len(echo.ends)
        await echo.say(clip)
        await echo.quiet(3)
        if handoffs and len(echo.ends) == ends:
            await echo.ended(8)
        got = [(a.get("device"), a.get("command")) for a in E.homes]
        spoke = (echo.out_bytes - spoken) / 48000
        ended = len(echo.ends) > ends
        if clip in HOME:
            ok = got == [HOME[clip]] and not handoffs and not spoke
        elif clip in HANDOFF:
            ok = not got and len(handoffs) == 1 and ended and 0 < spoke < 3
        else:
            ok = not got and not handoffs and spoke > 0 and not ended
        ok = ok and forecasts == ([{}] if clip in WEATHER else [])
        good += ok
        log(
            f"{clip}: {'OK' if ok else 'WRONG'} home={got} handoff={handoffs} "
            f"weather={forecasts} spoke={spoke:.1f}s ended={ended}"
        )
        if not ended:
            await echo.say("bye")
            await echo.ended(15)
        await asyncio.sleep(4)
    log(f"SCORE {good}/{len(clips)}")
    surface.cancel()
    server.close()


asyncio.run(main())
