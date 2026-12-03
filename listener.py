"""Mark invoices paid from a live stream of USDT transfers on Tron. Needs a plan with streams.

    python3 listener.py invoices.csv >> events.jsonl

Prints one JSON line per event to stdout (see engine.py) and notes to stderr. Stop it with Ctrl-C.
It keeps no file of its own: on start it reads the history of the invoices in the file again
(up to 47 hours back) and repeats the events."""
import argparse
import asyncio
import json
import os
import sys
import time

import websockets

import api
from engine import Engine, OutputFailed
from poll import OVERLAP_BLOCKS, feed, load_table, log, quiet_exit, start_block

SILENCE_LIMIT = 45         # seconds without data; Tron makes a block every 3 seconds
CATCH_UP_AFTER = (4, 14)   # seconds after a subscribe: read by query what the new stream may have missed
SAFETY_READ = 300          # seconds between routine catch-up reads while the stream is healthy
CHECK_PAUSE = 3            # seconds between chain checks: one block
RETRY_READ = 15            # seconds before a failed catch-up read is tried again


def stamp(path):
    try:
        info = os.stat(path)
        return info.st_mtime_ns, info.st_size
    except OSError:
        return None


async def catch_up(engine, unread, since=None):
    """Read by query what the stream did not deliver. Repeats are ignored by the ledger.
    `unread` holds invoices whose history is not read yet; it is emptied only after a read that worked.
    `since` is the block of the previous routine read. Returns False when the read failed."""
    try:
        head = engine.last_block if engine.last_block is not None else await asyncio.to_thread(api.head_block)
        start = (since if since is not None else head) - OVERLAP_BLOCKS
        if unread:
            start = min(start, start_block(unread, head))
        rows, blocks = await asyncio.to_thread(api.fetch, start, engine.addresses())
    except api.AccessRefused:
        raise
    except Exception as error:      # the stream keeps running; the read is tried again shortly
        log("catch-up read failed, trying again in %d seconds: %s: %s" % (RETRY_READ, type(error).__name__, str(error)[:200]))
        return False
    feed(engine, rows, blocks)
    unread.clear()
    return True


async def run_once(engine, path, noted, unread):
    async with websockets.connect(api.WS_URL, subprotocols=["graphql-transport-ws"], max_size=None,
                                  additional_headers={"Authorization": "Bearer " + api.token()}) as ws:
        await ws.send(json.dumps({"type": "connection_init"}))
        await asyncio.wait_for(ws.recv(), 20)

        async def subscribe(number):
            name = "usdt-%d" % number
            await ws.send(json.dumps({"id": name, "type": "subscribe",
                                      "payload": {"query": api.subscription(engine.addresses())}}))
            return name

        table_time, count = stamp(path), 1
        unread += load_table(engine, path, False, noted)
        watched = set(engine.addresses())
        current = await subscribe(count)

        async def read(since=None):
            """One catch-up read. Returns the time of the next one."""
            ok = await catch_up(engine, unread, since)
            return time.monotonic() + (SAFETY_READ if ok else RETRY_READ), ok

        _, ok = await read()
        now = time.monotonic()
        later = [now + s for s in CATCH_UP_AFTER] if ok else [now + RETRY_READ]
        routine_from = engine.last_block          # the routine read starts where the previous one ended
        last_data, check_after = now, 0
        while True:
            if stamp(path) != table_time:
                table_time = stamp(path)
                unread += load_table(engine, path, False, noted)
                if set(engine.addresses()) != watched:
                    # A subscription's filter cannot change, so close it and open a new one (in that
                    # order: a plan caps how many run at once), then read the gap by query.
                    watched, count = set(engine.addresses()), count + 1
                    await ws.send(json.dumps({"id": current, "type": "complete"}))
                    current = await subscribe(count)
                    _, ok = await read()
                    now = time.monotonic()
                    later = [now + s for s in CATCH_UP_AFTER] if ok else [now + RETRY_READ]
            if time.monotonic() >= later[0]:
                # A stream starts a moment after the subscribe, and the first query can run a moment
                # before a block is stored. Two later reads close that gap. After them, one read every
                # few minutes covers every block since the previous read, as a guard against a frame
                # the stream never sent.
                later.pop(0)
                routine = not later
                nxt, ok = await read(routine_from if routine else None)
                if routine and ok:
                    routine_from = engine.last_block
                if not later:
                    later = [nxt]
            due = engine.checks_due()
            if due and time.monotonic() >= check_after:
                check_after = time.monotonic() + CHECK_PAUSE
                engine.apply_checks(due, await asyncio.to_thread(api.on_chain, due))   # frames wait in the socket
            try:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 3))
            except asyncio.TimeoutError:
                if time.monotonic() - last_data > SILENCE_LIMIT:
                    raise RuntimeError("no data for %d seconds" % SILENCE_LIMIT)
                continue
            kind = frame.get("type")
            if kind == "pong":
                continue
            if kind == "ping":
                await ws.send(json.dumps({"type": "pong"}))
                continue
            if kind == "complete" and frame.get("id") != current:
                continue
            if kind != "next" or frame["payload"].get("errors"):
                # An error or a "complete" frame ends the subscription. The socket stays open and silent.
                raise RuntimeError("stream stopped: " + json.dumps(frame)[:300])
            last_data = time.monotonic()
            data = frame["payload"]["data"]["Tron"]
            feed(engine, data.get("Transfers") or [], data.get("Blocks") or [])


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("invoices", help="CSV file: address, invoice_id, amount_due, created_at, expires_at")
    args = parser.parse_args()
    engine, noted, wait = Engine(), set(), 1
    unread = load_table(engine, args.invoices, True, noted)    # a bad file or path ends the start here
    while True:
        started = time.monotonic()
        try:
            await run_once(engine, args.invoices, noted, unread)
        except api.AccessRefused as error:
            sys.exit(str(error))
        except (BrokenPipeError, OutputFailed):
            raise
        except websockets.InvalidStatus as error:
            if error.response.status_code in (401, 403):
                sys.exit("Bitquery refused the access token on the stream (HTTP %d)." % error.response.status_code)
            log("reconnecting: HTTP %d" % error.response.status_code)
        except Exception as error:      # boundary: one bad frame or reply must not end a payment watcher
            log("reconnecting: %s: %s" % (type(error).__name__, str(error)[:300]))
        wait = 1 if time.monotonic() - started > 60 else min(wait * 2, 30)
        await asyncio.sleep(wait)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except OutputFailed as error:
        sys.exit("%s. Stopped: start again when the output can be written." % error)
    except BrokenPipeError:
        quiet_exit()
