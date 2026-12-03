import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from engine import CHECK_BATCH, Engine, FALLBACK_BLOCKS, MISSING_BLOCKS, OutputFailed
from match import Invoice, Transfer, USDT

ADDR = "TGp8WySFf3zVVNBoeheDUcouTUiL5igwdP"
OTHER = "TE1vbfEV8k59yLKXYajmAB8sLiPj5JRL1b"
T0 = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


def h(n, fork=0):
    return "%064x" % (n * 10 + fork)


def when(block):
    return T0 + timedelta(seconds=3 * (block - 100))


def row(amount, block, n=1, receiver=ADDR, fork=0):
    return {"Block": {"Number": str(block), "Hash": h(block, fork), "Time": when(block).isoformat()},
            "Transaction": {"Hash": "%064x" % n}, "TransactionStatus": {"Success": True},
            "Transfer": {"Amount": amount, "Sender": USDT, "Receiver": receiver, "Success": True, "CallIndex": "0",
                         "LogIndex": "0", "Currency": {"SmartContract": USDT}}}


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.engine = Engine([Invoice("inv-1", ADDR, Decimal("100"), T0, T0 + timedelta(minutes=30))],
                             emit=self.events.append)

    def blocks(self, start, count, fork=0, first_parent=None):
        for n in range(start, start + count):
            parent = first_parent if (n == start and first_parent) else h(n - 1, fork)
            self.engine.on_block(n, h(n, fork), parent, "SR%d" % (n % 27), when(n))

    def settle(self, found="same"):
        """Answer the due checks: "same" = the chain holds each transfer where the ledger has it."""
        due = self.engine.checks_due()
        if found == "same":
            found = {t.key: t for t in due}
        self.engine.apply_checks(due, found)
        return due

    def names(self):
        return [(e["event"], e["invoice_result"], e["invoice_state"]) for e in self.events]

    def test_seen_then_confirmed_after_19_producers_and_a_chain_check(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.assertEqual(self.names(), [("payment_seen", "paid", "seen")])
        self.blocks(100, 18)
        self.assertEqual(self.engine.checks_due(), [])
        self.blocks(118, 1)
        self.assertEqual(len(self.engine.checks_due()), 1)
        self.assertEqual(len(self.events), 1)            # nothing is confirmed before the chain was asked
        self.settle()
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))
        self.assertEqual(self.engine.checks_due(), [])

    def test_repeat_rows_emit_once(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.engine.on_transfers([row("100.000000", 100)])
        self.assertEqual(len(self.events), 1)

    def test_one_check_covers_all_payments_due(self):
        self.engine.on_transfers([row("40.000000", 100, n=1), row("60.000000", 100, n=2)])
        self.blocks(100, 19)
        self.assertEqual(len(self.settle()), 2)
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))

    def test_a_failed_read_changes_nothing_and_stays_due(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 19)
        self.settle(found=None)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(len(self.engine.checks_due()), 1)
        self.settle()
        self.settle()
        self.assertEqual([n[0] for n in self.names()], ["payment_seen", "payment_confirmed"])   # confirmed once

    def test_replaced_block_then_the_same_transfer_in_the_new_block(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 3)
        self.engine.on_block(100, h(100, 1), h(99), "SR%d" % (100 % 27), when(100))        # block 100 replaced
        self.assertEqual(len(self.engine.checks_due()), 1)
        self.engine.on_transfers([row("100.000000", 100, fork=1)])           # the transfer, re-included
        self.assertEqual(self.names()[-1], ("payment_moved", "paid", "seen"))
        self.assertEqual(self.engine.checks_due(), [])
        self.blocks(101, 18, fork=1)
        self.settle()
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))

    def test_new_block_row_arrives_before_the_block_frame(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 2)
        self.engine.on_transfers([row("100.000000", 100, fork=1)])           # row first
        self.engine.on_block(100, h(100, 1), h(99), "SR%d" % (100 % 27), when(100))   # then the replacing block
        for n in range(101, 101 + FALLBACK_BLOCKS + 3):
            self.blocks(n, 1, fork=1)
            self.settle()
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))

    def test_feed_and_chain_disagree_costs_two_reads_not_one_per_block(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 2)
        reads = 0
        for n in range(102, 102 + FALLBACK_BLOCKS + 5):
            self.engine.on_block(100, h(100, 1), h(99), "SRx", when(100))    # a losing block keeps arriving
            self.engine.on_block(100, h(100), h(99), "SR%d" % (100 % 27), when(100))
            self.blocks(n, 1)
            if self.engine.checks_due():
                reads += 1
                self.settle()
        self.assertEqual(reads, 2)
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))

    def test_checks_come_in_batches(self):
        self.engine.on_transfers([row("1.000000", 100, n=i) for i in range(1, CHECK_BATCH + 50)])
        self.blocks(100, 19)
        self.assertEqual(len(self.engine.checks_due()), CHECK_BATCH)
        self.settle()
        self.assertEqual(len(self.engine.checks_due()), 49)

    def test_chain_check_finds_the_transfer_in_another_block(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 19)
        (old,) = self.engine.checks_due()
        moved = replace(old, block_number=101, block_hash=h(101, 1), block_time=when(101))
        self.engine.apply_checks([old], {old.key: moved})
        self.assertEqual(self.names()[-1], ("payment_moved", "paid", "seen"))
        self.assertEqual(self.engine.ledger.payment(old.key).transfer, moved)

    def test_one_empty_answer_does_not_drop_a_payment(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 19)
        self.settle(found={})
        self.assertEqual(len(self.events), 1)
        self.settle()                                                        # the chain shows it again
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))

    def test_missing_for_two_minutes_drops_it_and_it_can_come_back(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 19)
        self.settle(found={})
        self.blocks(119, MISSING_BLOCKS)
        self.settle(found={})
        self.assertEqual(self.names()[-1], ("payment_dropped", "unpaid", None))
        self.assertEqual(self.engine.checks_due(), [])
        self.engine.on_transfers([row("100.000000", 170)])                   # same transfer, later block
        self.assertEqual(self.names()[-1], ("payment_seen", "paid", "seen"))

    def test_feed_says_replaced_and_chain_disagrees(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 1)
        self.engine.on_block(101, h(101, 1), h(100, 1), "SR9", when(101))    # parent hash differs
        self.settle()                                                        # chain: still in block 100
        self.assertEqual(len(self.events), 1)                                # not confirmed, not dropped

    def test_no_expiry_event_inside_the_grace_minute(self):
        self.engine.on_block(700, h(700), h(699), "SR1", T0 + timedelta(minutes=30, seconds=30))
        self.assertEqual(self.events, [])

    def test_expired_is_reported_once(self):
        self.blocks(100, 2)
        self.engine.on_block(800, h(800), h(799), "SR1", T0 + timedelta(minutes=32))
        self.engine.on_block(801, h(801), h(800), "SR2", T0 + timedelta(minutes=33))
        self.assertEqual(self.names(), [("invoice_expired", "expired", None)])

    def test_dust_does_not_silence_expired(self):
        self.engine.on_transfers([row("0.001000", 100)])
        self.engine.on_block(800, h(800), h(799), "SR1", T0 + timedelta(minutes=32))
        self.assertEqual(self.names()[-1][0], "invoice_expired")

    def test_table_sync_adds_updates_and_refuses(self):
        refused = self.engine.sync_invoices([
            Invoice("inv-1", ADDR, Decimal("250"), T0, T0 + timedelta(minutes=60)),      # amount changed
            Invoice("inv-2", OTHER, Decimal("5"), T0, T0 + timedelta(minutes=30)),       # new
            Invoice("inv-3", ADDR, Decimal("5"), T0, T0 + timedelta(minutes=30))])       # address taken
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.names()[0], ("invoice_updated", "unpaid", None))
        self.assertEqual(sorted(self.engine.addresses()), sorted([ADDR, OTHER]))
        self.engine.on_transfers([row("100.000000", 100)])
        self.assertEqual(self.names()[-1], ("payment_seen", "partial", "seen"))

    def test_a_partly_paid_invoice_also_gets_an_expiry_event(self):
        self.engine.on_transfers([row("40.000000", 100)])
        self.engine.on_block(800, h(800), h(799), "SR1", T0 + timedelta(minutes=32))
        self.assertEqual(self.names()[-1], ("invoice_expired", "partial", "seen"))

    def test_no_expiry_event_when_the_history_is_incomplete(self):
        self.engine.ledger.invoices()[0].history_complete = False
        self.engine.on_block(800, h(800), h(799), "SR1", T0 + timedelta(minutes=32))
        self.assertEqual(self.events, [])

    def test_a_longer_expiry_from_the_file_allows_a_second_expiry_event(self):
        self.engine.on_block(800, h(800), h(799), "SR1", T0 + timedelta(minutes=32))
        self.engine.sync_invoices([Invoice("inv-1", ADDR, Decimal("100"), T0, T0 + timedelta(minutes=60))])
        self.engine.on_block(1500, h(1500), h(1499), "SR2", T0 + timedelta(minutes=62))
        self.assertEqual([n[0] for n in self.names()], ["invoice_expired", "invoice_updated", "invoice_expired"])

    def test_events_say_whether_the_history_is_complete_and_carry_the_log_index(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.assertIs(self.events[0]["history_complete"], True)
        self.assertEqual(self.events[0]["log_index"], 0)

    def test_last_block_follows_the_feed(self):
        self.blocks(100, 5)
        self.assertEqual(self.engine.last_block, 104)


    def test_a_later_transfer_does_not_turn_a_confirmed_invoice_back_to_seen(self):
        self.engine.on_transfers([row("100.000000", 100)])
        self.blocks(100, 19)
        self.settle()
        self.assertEqual(self.names()[-1], ("payment_confirmed", "paid", "confirmed"))
        self.engine.on_transfers([row("0.010000", 125, n=2)])       # anyone can send one cent
        self.assertEqual(self.names()[-1], ("payment_seen", "extra_payment", "confirmed"))

    def test_an_expiry_at_the_end_of_time_does_not_stop_the_engine(self):
        engine = Engine([Invoice("inv-1", ADDR, Decimal("100"), T0, datetime.max.replace(tzinfo=timezone.utc))],
                        emit=self.events.append)
        engine.on_transfers([row("100.000000", 100)])
        for n in range(100, 119):
            engine.on_block(n, h(n), h(n - 1), "SR%d" % (n % 27), when(n))
        self.assertEqual(len(engine.checks_due()), 1)

    def test_an_event_that_cannot_be_written_stops_the_caller(self):
        def full_disk(event):
            raise OSError(28, "No space left on device")
        engine = Engine([Invoice("inv-1", ADDR, Decimal("100"), T0, T0 + timedelta(minutes=30))], emit=full_disk)
        with self.assertRaises(OutputFailed):
            engine.on_transfers([row("100.000000", 100)])

    def test_a_broken_pipe_stays_a_broken_pipe(self):
        def closed(event):
            raise BrokenPipeError()
        engine = Engine([Invoice("inv-1", ADDR, Decimal("100"), T0, T0 + timedelta(minutes=30))], emit=closed)
        with self.assertRaises(BrokenPipeError):
            engine.on_transfers([row("100.000000", 100)])

    def test_a_bad_amount_from_the_api_pays_nothing(self):
        self.engine.on_transfers([row("NaN", 100), row("Infinity", 100, n=2)])
        self.assertEqual(self.events, [])
        with self.assertRaises(ValueError):
            self.engine.on_transfers([dict(row("1", 100), Transfer=dict(row("1", 100)["Transfer"], Amount=0.1))])


if __name__ == "__main__":
    unittest.main()
