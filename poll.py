"""Check invoices by query, with no stream. Runs on any Bitquery plan, including the trial.

    python3 poll.py invoices.csv --interval 15 >> events.jsonl

Each cycle is one API call. Cycles with a payment waiting for its final check make one more.
Prints one JSON line per event to stdout (see engine.py) and notes to stderr. Stop it with Ctrl-C."""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import api
from engine import Engine, OutputFailed
from match import load_invoices, parse_time

# Each read starts this many blocks (5 minutes) back, for a row the API stores late. In our 24-hour
# capture one block's transfers arrived 136 seconds after the block. The ledger ignores repeats.
OVERLAP_BLOCKS = 100
BLOCK_SECONDS = 3
WINDOW = timedelta(hours=47)       # the realtime dataset holds about 48 hours
MARGIN_BLOCKS = 40


def log(text):
    print("%s %s" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), text), file=sys.stderr, flush=True)


def feed(engine, rows, blocks):
    """Hand one reply to the engine."""
    engine.on_transfers(rows)
    for b in blocks:
        engine.on_block(int(b["Block"]["Number"]), b["Block"]["Hash"], b["Block"]["ParentHash"],
                        b["Witness"]["Address"], parse_time(b["Block"]["Time"]))


def load_table(engine, path, starting, noted):
    """Read the invoice file into the engine and return the invoices that are new.
    A bad file stops a start and is skipped while running. `noted` remembers what was logged."""
    def note(text):
        if text not in noted:
            noted.add(text)
            log(text)
    try:
        invoices = load_invoices(path)
    except (ValueError, OSError) as error:
        if starting:
            sys.exit("%s: %s" % (path, error))
        note("invoice file not loaded, the table in memory stays: %s" % error)
        return []
    oldest = datetime.now(timezone.utc) - WINDOW
    known = set(engine.addresses())
    room = api.MAX_ADDRESSES - len(known)
    usable = []
    for invoice in invoices:
        if invoice.address not in known:
            if room <= 0:
                text = ("the table is full: one process watches %d addresses, counted since start. "
                        "Invoice %s is NOT watched. Take settled invoices out of the file and restart."
                        % (api.MAX_ADDRESSES, invoice.invoice_id))
                if starting:
                    sys.exit(text)
                note(text)
                continue
            room -= 1
            if invoice.created_at < oldest:
                invoice.history_complete = False
                note("invoice %s was created more than %d hours ago: transfers before %s are out of reach, so "
                     "its result may be incomplete" % (invoice.invoice_id, WINDOW.total_seconds() // 3600,
                                                       oldest.strftime("%Y-%m-%dT%H:%MZ")))
        usable.append(invoice)
    for text in engine.sync_invoices(usable):
        note(text)
    watched = set(engine.addresses())      # the ledger refuses an invoice whose id is loaded with another address
    return [i for i in usable if i.address not in known and i.address in watched]


def start_block(invoices, head):
    """The block to read from so that every reachable payment of these invoices is seen."""
    if not invoices:
        return head
    age = min(datetime.now(timezone.utc) - min(i.created_at for i in invoices), WINDOW)
    return head - max(0, int(age.total_seconds() // BLOCK_SECONDS)) - MARGIN_BLOCKS


def quiet_exit():
    """Leave after the reader of stdout went away, with no traceback from the interpreter's own flush."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except OSError:
        pass
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("invoices", help="CSV file: address, invoice_id, amount_due, created_at, expires_at")
    parser.add_argument("--interval", type=float, default=15, help="seconds between calls, 1 to 100 (default 15)")
    parser.add_argument("--cycles", type=int, help="stop after this many calls (for tests)")
    args = parser.parse_args()
    if not 1 <= args.interval <= 100:
        parser.error("--interval must be between 1 and 100 seconds: the finality count needs every block")

    engine, noted = Engine(), set()
    unread = load_table(engine, args.invoices, True, noted)    # invoices whose history is not read yet
    next_block, done = None, 0
    while args.cycles is None or done < args.cycles:
        try:
            if done:                                           # every cycle after the first reads the file again
                unread += load_table(engine, args.invoices, False, noted)
            if not engine.addresses():
                if "empty" not in noted:
                    noted.add("empty")
                    log("no invoice to watch: waiting for the invoice file to change")
            else:
                head = engine.last_block if engine.last_block is not None else api.head_block()
                first = head if next_block is None else next_block
                if unread:
                    first = min(first, start_block(unread, head))
                feed(engine, *api.fetch(first, engine.addresses()))
                unread = []                                    # cleared only after a read that worked
                due = engine.checks_due()
                if due:
                    engine.apply_checks(due, api.on_chain(due))
                if engine.last_block is not None:
                    next_block = engine.last_block - OVERLAP_BLOCKS
        except api.AccessRefused as error:
            sys.exit(str(error))
        except (BrokenPipeError, OutputFailed):
            raise
        except Exception as error:      # boundary: one bad reply must not end a payment watcher
            log("call failed, trying again: %s: %s" % (type(error).__name__, str(error)[:300]))
        done += 1
        if args.cycles is None or done < args.cycles:
            time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except OutputFailed as error:
        sys.exit("%s. Stopped: start again when the output can be written." % error)
    except BrokenPipeError:
        quiet_exit()
