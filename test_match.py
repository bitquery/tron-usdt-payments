import json, os, tempfile, unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import match
from match import Invoice, Ledger, Transfer, USDT

HERE = os.path.dirname(os.path.abspath(__file__))
ADDR = "TGp8WySFf3zVVNBoeheDUcouTUiL5igwdP"
OTHER = "TE1vbfEV8k59yLKXYajmAB8sLiPj5JRL1b"
T0 = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name + ".json")) as f:
        return json.load(f)


def transfer(amount, n=1, minutes=1, receiver=ADDR, **kw):
    base = dict(contract=USDT, tx_hash="%064x" % n, call_index=0, log_index=0, block_number=1000 + n,
                block_hash="%064x" % (5000 + n), block_time=T0 + timedelta(minutes=minutes), sender=OTHER,
                receiver=receiver, amount=Decimal(amount), success=True, tx_success=True)
    base.update(kw)
    return Transfer(**base)


def ledger(due="100"):
    return Ledger([Invoice("inv-1", ADDR, Decimal(due), T0, T0 + timedelta(minutes=30))])


class AddressTest(unittest.TestCase):
    def test_real_addresses_pass(self):
        self.assertTrue(match.valid_address(USDT))
        self.assertTrue(match.valid_address(ADDR))

    def test_lowercased_hex_and_typo_fail(self):
        self.assertFalse(match.valid_address(USDT.lower()))
        self.assertFalse(match.valid_address("41a614f803b6fd780986a42c78ec9c7f77e6ded13c"))
        self.assertFalse(match.valid_address(USDT[:-1] + "u"))
        self.assertFalse(match.valid_address(""))


class ParseTest(unittest.TestCase):
    def test_one_transaction_with_45_transfers_has_45_keys(self):
        rows = [Transfer.from_api(r) for r in fixture("multi_transfer_tx")]
        self.assertEqual(len(rows), 45)
        self.assertEqual(len({t.key for t in rows}), 45)
        self.assertEqual(len({t.tx_hash for t in rows}), 1)
        self.assertIsInstance(rows[0].amount, Decimal)
        self.assertIsInstance(rows[0].block_number, int)

    def test_failed_transfer_is_rejected(self):
        t = Transfer.from_api(fixture("failed_transfer")[0])
        self.assertGreater(t.amount, 0)
        self.assertEqual(match.reject_reason(t), "failed")

    def test_token_with_the_usdt_name_is_rejected(self):
        t = Transfer.from_api(fixture("lookalike_token")[0])
        self.assertEqual(match.reject_reason(t), "wrong_contract")

    def test_zero_amount_is_rejected(self):
        self.assertEqual(match.reject_reason(transfer("0")), "zero_amount")

    def test_failed_transaction_with_successful_transfer_flag_is_rejected(self):
        self.assertEqual(match.reject_reason(transfer("5", tx_success=False)), "failed")


class StreamAmountTest(unittest.TestCase):
    """The stream sends amounts in a float format; a query sends six places."""

    def parsed(self, amount):
        row = json.loads(json.dumps(fixture("multi_transfer_tx")[0]))
        row["Transfer"]["Amount"] = amount
        return Transfer.from_api(row).amount

    def test_float_noise_is_rounded_to_six_places(self):
        self.assertEqual(self.parsed("16.697240999999998"), Decimal("16.697241"))

    def test_e_notation_is_read(self):
        self.assertEqual(self.parsed("2.4495e+06"), Decimal("2449500"))
        self.assertEqual(self.parsed("20"), self.parsed("20.000000"))

    def test_stream_amount_pays_an_exact_invoice(self):
        row = json.loads(json.dumps(fixture("multi_transfer_tx")[0]))
        row["Transfer"]["Amount"] = "16.697240999999998"
        t = Transfer.from_api(row)
        book = Ledger()
        book.sync([Invoice("i", t.receiver, Decimal("16.697241"), t.block_time - timedelta(minutes=5),
                           t.block_time + timedelta(hours=1))])
        _, invoice = book.add(t)
        self.assertEqual(book.result(invoice.invoice_id, t.block_time)[0], "paid")


class LedgerTest(unittest.TestCase):
    def result(self, lg, minutes=10):
        return lg.result("inv-1", now=T0 + timedelta(minutes=minutes))

    def test_unpaid_then_expired(self):
        lg = ledger()
        self.assertEqual(self.result(lg), ("unpaid", None))
        self.assertEqual(self.result(lg, minutes=31), ("expired", None))

    def test_exact_payment_in_decimal(self):
        lg = ledger("0.3")
        lg.add(transfer("0.1", 1)); lg.add(transfer("0.2", 2))
        self.assertEqual(self.result(lg), ("paid", "seen"))

    def test_short_payment_is_partial(self):
        lg = ledger(); lg.add(transfer("99.999999"))
        self.assertEqual(self.result(lg), ("partial", "seen"))

    def test_overpaid(self):
        lg = ledger(); lg.add(transfer("100.5"))
        self.assertEqual(self.result(lg), ("overpaid", "seen"))

    def test_second_payment_after_full_payment(self):
        lg = ledger(); lg.add(transfer("100", 1)); lg.add(transfer("100", 2, minutes=5))
        self.assertEqual(self.result(lg), ("extra_payment", "seen"))

    def test_late_payment(self):
        lg = ledger(); lg.add(transfer("100", minutes=45))
        self.assertEqual(self.result(lg, minutes=50), ("paid_late", "seen"))

    def test_late_top_up(self):
        lg = ledger(); lg.add(transfer("60", 1)); lg.add(transfer("40", 2, minutes=45))
        self.assertEqual(self.result(lg, minutes=50), ("paid_late", "seen"))

    def test_dust_is_recorded_and_changes_nothing(self):
        lg = ledger(); lg.add(transfer("0.000001"))
        self.assertEqual(self.result(lg), ("unpaid", None))
        self.assertEqual(len(lg.invoices()[0].payments), 1)

    def test_repeat_delivery_changes_nothing(self):
        lg = ledger("100")
        self.assertEqual(lg.add(transfer("60"))[0], "new")
        self.assertIsNone(lg.add(transfer("60")))
        self.assertEqual(self.result(lg), ("partial", "seen"))

    def test_other_receiver_and_rejected_transfers_are_ignored(self):
        lg = ledger()
        self.assertFalse(lg.add(transfer("100", receiver=OTHER)))
        self.assertFalse(lg.add(transfer("100", success=False)))
        self.assertFalse(lg.add(transfer("100", contract="TR7AjTckQqz6wifAdW8DsbbFr5eXkm8Kqv")))
        self.assertEqual(self.result(lg), ("unpaid", None))

    def test_confirmed_only_when_every_counted_payment_is(self):
        lg = ledger(); a, b = transfer("60", 1), transfer("40", 2)
        lg.add(a); lg.add(b); lg.confirm(a.key)
        self.assertEqual(self.result(lg), ("paid", "seen"))
        lg.confirm(b.key)
        self.assertEqual(self.result(lg), ("paid", "confirmed"))

    def test_dropped_payment_goes_back_to_unpaid(self):
        lg = ledger(); t = transfer("100"); lg.add(t); lg.drop(t.key)
        self.assertEqual(self.result(lg), ("unpaid", None))

    def test_same_transfer_in_another_block_replaces_the_old_one(self):
        lg = ledger(); t = transfer("100"); lg.add(t)
        again = replace(t, block_hash="%064x" % 9, block_number=t.block_number + 1)
        self.assertEqual(lg.add(again)[0], "moved")
        self.assertEqual(lg.payment(t.key).transfer, again)

    def test_a_confirmed_payment_never_moves(self):
        lg = ledger(); t = transfer("100"); lg.add(t); lg.confirm(t.key)
        self.assertIsNone(lg.add(replace(t, block_hash="%064x" % 9)))
        self.assertEqual(self.result(lg), ("paid", "confirmed"))

    def test_transfer_older_than_the_invoice_is_not_a_payment(self):
        lg = ledger()
        self.assertIsNone(lg.add(transfer("100", minutes=-2)))
        self.assertIsNone(lg.add(transfer("100", 3, block_time=T0 - timedelta(seconds=11))))
        self.assertEqual(self.result(lg), ("unpaid", None))
        self.assertEqual(lg.add(transfer("100", 2, block_time=T0 - timedelta(seconds=5)))[0], "new")   # clock slack

    def test_order_inside_one_block_does_not_change_the_result(self):
        for first, second in ((1, 2), (2, 1)):
            lg = ledger()
            lg.add(transfer("100", first, block_number=2000, block_time=T0 + timedelta(minutes=1)))
            lg.add(transfer("100", second, block_number=2000, block_time=T0 + timedelta(minutes=1)))
            self.assertEqual(self.result(lg), ("overpaid", "seen"))

    def test_dropped_payment_can_be_added_again(self):
        lg = ledger(); t = transfer("100"); lg.add(t); lg.drop(t.key)
        self.assertEqual(lg.add(t)[0], "new")

    def test_self_transfer_is_ignored(self):
        lg = ledger()
        self.assertIsNone(lg.add(transfer("100", sender=ADDR)))

    def test_sync_changes_amount_and_expiry_and_never_created_at(self):
        lg = ledger()
        notes, changed = lg.sync([Invoice("inv-1", ADDR, Decimal("250"), T0 + timedelta(minutes=5), T0 + timedelta(hours=2))])
        inv = lg.invoices()[0]
        self.assertEqual((inv.amount_due, inv.created_at, inv.expires_at), (Decimal("250"), T0, T0 + timedelta(hours=2)))
        self.assertEqual((len(notes), changed), (1, [inv]))

    def test_unconfirmed_lists_blocks_to_watch(self):
        lg = ledger(); t = transfer("100"); lg.add(t)
        self.assertEqual(lg.unconfirmed(), [t])
        lg.confirm(t.key)
        self.assertEqual(lg.unconfirmed(), [])


class LoadTest(unittest.TestCase):
    def write(self, text):
        f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False); f.write(text); f.close()
        self.addCleanup(os.unlink, f.name); return f.name

    def test_expiry_before_creation_stops_the_load(self):
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25,2026-12-02T00:00:00Z,2026-12-01T00:00:00Z\n" % ADDR)
        with self.assertRaises(ValueError): match.load_invoices(p)

    def test_binary_file_stops_the_load(self):
        f = tempfile.NamedTemporaryFile("wb", suffix=".csv", delete=False); f.write(b"\xff\xfe\x00\x00garbage\x00"); f.close()
        self.addCleanup(os.unlink, f.name)
        with self.assertRaises(ValueError): match.load_invoices(f.name)

    def test_loads(self):
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25.50,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % ADDR)
        inv = match.load_invoices(p)[0]
        self.assertEqual(inv.amount_due, Decimal("25.50"))
        self.assertEqual(inv.expires_at, datetime(2026, 12, 2, tzinfo=timezone.utc))
        self.assertEqual(inv.created_at, datetime(2026, 12, 1, tzinfo=timezone.utc))

    def test_bad_address_stops_the_load(self):
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % ADDR.lower())
        with self.assertRaises(ValueError): match.load_invoices(p)

    def test_invoice_id_used_twice_stops_the_load(self):
        row = "%s,inv-1,25,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n"
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n" + row % ADDR + row % OTHER)
        with self.assertRaises(ValueError): match.load_invoices(p)

    def test_expiry_without_a_zone_stops_the_load(self):
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25,2026-12-01T00:00:00Z,2026-12-02T06:30:00\n" % ADDR)
        with self.assertRaises(ValueError): match.load_invoices(p)

    def test_bad_amounts_stop_the_load(self):
        for bad in ("Infinity", "NaN", "0.001", "-5", "abc", "", "25.1234567"):
            p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,%s,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % (ADDR, bad))
            with self.assertRaises(ValueError, msg=bad): match.load_invoices(p)

    def test_missing_column_short_row_and_byte_order_mark(self):
        with self.assertRaises(ValueError): match.load_invoices(self.write("address,invoice_id,amount_due,expires_at\n"))
        with self.assertRaises(ValueError):
            match.load_invoices(self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1\n" % ADDR))
        ok = self.write("\ufeffaddress,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % ADDR)
        self.assertEqual(len(match.load_invoices(ok)), 1)

    def test_api_time_without_a_zone_is_utc(self):
        self.assertEqual(match.parse_time("2026-12-01T06:30:00"), datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc))

    def test_address_used_twice_stops_the_load(self):
        row = "%s,inv-%d,25,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n"
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n" + row % (ADDR, 1) + row % (ADDR, 2))
        with self.assertRaises(ValueError): match.load_invoices(p)


    def test_amount_due_takes_plain_ascii_numbers_only(self):
        for bad in ("\uff12\uff15", "1_0", "1E+2", "+5", ".5", "NaN"):
            p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,%s,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % (ADDR, bad))
            with self.assertRaises(ValueError, msg=repr(bad)): match.load_invoices(p)

    def test_a_time_that_overflows_is_a_bad_row(self):
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n%s,inv-1,25,2026-12-01T00:00:00Z,9999-12-31T23:59:59-01:00\n" % ADDR)
        with self.assertRaises(ValueError): match.load_invoices(p)

    def test_an_error_names_the_line_in_the_file(self):
        good = "%s,inv-1,25,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % ADDR
        p = self.write("address,invoice_id,amount_due,created_at,expires_at\n" + good + "\n\n" + "%s,inv-2,abc,2026-12-01T00:00:00Z,2026-12-02T00:00:00Z\n" % OTHER)
        with self.assertRaises(ValueError) as caught: match.load_invoices(p)
        self.assertIn("line 5", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
