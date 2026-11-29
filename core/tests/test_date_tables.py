# SPDX-License-Identifier: AGPL-3.0-only
"""Every language's date table is built in a thread (`gmail.date_tables`): the first Gmail sync after the user
connects Google runs on the API's event loop, and a chat turn there must not wait for the build (A1, HB-1)."""

import subprocess
import sys
import textwrap

# a cold process: the build starts in its thread, and a synthetic chat turn (its own date read on the loop,
# then a reply after a short wait) runs while it does
_SCRIPT = textwrap.dedent(
    """
    import asyncio, time
    from datetime import UTC, datetime
    from pisa.connectors.google import gmail
    from pisa.domain import when

    async def turn() -> float:
        started = time.perf_counter()
        sent = datetime(2026, 11, 28, 10, tzinfo=UTC)
        got = when.resolve("tomorrow at 9:00", lang="en", sent_at=sent, tz="UTC")
        assert got is not None
        await asyncio.sleep(0.05)  # the reply's own await
        return time.perf_counter() - started

    async def main() -> None:
        build = asyncio.create_task(gmail.date_tables())
        await asyncio.sleep(0)  # the build's thread has started
        lag, last = 0.0, time.perf_counter()
        took = await turn()
        for _ in range(20):  # the loop keeps serving: no tick waits long
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            lag, last = max(lag, now - last - 0.01), now
        busy = not build.done()
        started = time.perf_counter()
        await build
        print(f"{took:.3f} {lag:.3f} {int(busy)} {time.perf_counter() - started:.3f} {when.tables_built()}")

    asyncio.run(main())
    """
)


def test_a_chat_turn_completes_while_the_date_tables_build() -> None:
    out = subprocess.run(  # noqa: S603 (the interpreter running the tests, on the script above)
        [sys.executable, "-c", _SCRIPT], capture_output=True, text=True, timeout=120, check=True
    )
    # the last line, after the build's own log line
    took, lag, busy, rest, tables = out.stdout.strip().splitlines()[-1].split()
    assert int(tables) > 100  # every language was built
    assert busy == "1" and float(rest) > 0.5  # the turn finished while the build was still running
    # and it never waited for the build: held, the turn would take the build's whole 4-5 s (8 or more on a
    # busy runner); in a thread it takes about 0.3 s, the GIL shared
    assert float(took) < 2.0 and float(lag) < 2.0


# (E1 HB-2) the first sync's cut too: the cold build, then mails made to cost the header check the most
# (blocks of addresses whose third value fails in every language), cut by the connector's own fetch, while a
# chat turn and a health check run on the loop
_FETCH_SCRIPT = textwrap.dedent(
    """
    import asyncio, base64, json, time
    from datetime import UTC, datetime
    from pisa.connectors.google.gmail import GmailSource
    from pisa.domain import when

    WORST = "2026-11-26 10:12 2026-11-27 11:12 2026-11-28 12:12"
    BLOCK = "Sales: s{0}@y.example\\nSupport: t{0}@y.example\\nNote: {1}\\n\\n"
    TEXT = "".join(BLOCK.format(i, WORST) for i in range(40))
    TEXT += "Please ship order 123 today."

    class Response:
        def __init__(self, body):
            self.status_code, self._body = 200, body
        def json(self):
            return self._body

    class Api:
        async def get(self, url, params=None):
            mid = url.rsplit("/", 1)[1]
            data = base64.urlsafe_b64encode(TEXT.encode()).decode()
            headers = [{"name": "From", "value": "Shop <shop@y.example>"}, {"name": "Subject", "value": "x"}]
            payload = {"mimeType": "text/plain", "body": {"data": data}, "headers": headers}
            return Response({"id": mid, "threadId": mid, "internalDate": "1795000000000", "payload": payload})

    async def turn() -> float:
        started = time.perf_counter()
        sent = datetime(2026, 11, 28, 10, tzinfo=UTC)
        assert when.resolve("tomorrow at 9:00", lang="en", sent_at=sent, tz="UTC") is not None
        await asyncio.sleep(0.05)
        return time.perf_counter() - started

    async def health() -> float:
        started = time.perf_counter()
        await asyncio.sleep(0)
        json.dumps({"status": "ok"})
        return time.perf_counter() - started

    async def main() -> None:
        source = GmailSource(Api(), lang="en-US")
        fetch = asyncio.create_task(source._fetch([f"m{i}" for i in range(12)]))
        await asyncio.sleep(0)
        lag, last, worst = 0.0, time.perf_counter(), 0.0
        took = await turn()
        while not fetch.done():
            worst = max(worst, await health())
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            lag, last = max(lag, now - last - 0.01), now
        mails = await fetch
        kept = all("Please ship order 123 today." in (m.new_text or "") for m in mails)
        print(f"{took:.3f} {worst:.3f} {lag:.3f} {len(mails)} {int(kept)} {when.tables_built()}")

    asyncio.run(main())
    """
)


def test_a_chat_turn_and_health_complete_while_crafted_mail_is_cut_cold() -> None:
    out = subprocess.run(  # noqa: S603 (the interpreter running the tests, on the script above)
        [sys.executable, "-c", _FETCH_SCRIPT], capture_output=True, text=True, timeout=300, check=True
    )
    took, worst, lag, mails, kept, tables = out.stdout.strip().splitlines()[-1].split()
    assert int(mails) == 12 and kept == "1" and int(tables) > 100  # every mail cut, its ask kept as new
    # held on the loop, the build alone is 4-6 s; off it nothing waits long (one mail: test_mail_segments)
    assert float(took) < 2.0 and float(worst) < 2.0 and float(lag) < 2.0
