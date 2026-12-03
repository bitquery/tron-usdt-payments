"""Tests for the API paging and the invoice table loader. No network: the API call is replaced."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import api
import poll
from engine import Engine
from test_engine import ADDR, OTHER, row


def fake_post(pages):
    pages, queries = list(pages), []

    def post(query):
        queries.append(query)
        return pages.pop(0)
    return post, queries


class FetchTest(unittest.TestCase):
    def fetch(self, pages):
        saved = api.post
        api.post, queries = fake_post(pages)
        self.addCleanup(setattr, api, "post", saved)
        return api.fetch(100, [ADDR]), queries

    def test_a_full_page_with_no_count_is_a_failed_read(self):
        full = [row("1.000000", 100 + i // 1000, n=i) for i in range(api.MAX_ROWS)]
        with self.assertRaises(RuntimeError):
            self.fetch([{"rows": full, "Blocks": []}])

    def test_a_count_one_ahead_of_the_rows_is_read_again(self):
        one, two = [row("1.000000", 100)], [row("1.000000", 100), row("1.000000", 100, n=2)]
        (rows, _), queries = self.fetch([{"rows": one, "total": [{"n": "2"}], "Blocks": []},
                                         {"rows": two, "total": [{"n": "2"}], "Blocks": []}])
        self.assertEqual((len(rows), len(queries)), (2, 2))

    def test_a_second_page_starts_at_the_last_block_of_the_first(self):
        full = [row("1.000000", 100 + i // 1000, n=i) for i in range(api.MAX_ROWS)]
        rest = [row("1.000000", 124, n=i) for i in range(24000, 25001)]
        (rows, _), queries = self.fetch([{"rows": full, "total": [{"n": "25001"}], "Blocks": []},
                                         {"rows": rest, "total": [{"n": "1001"}], "Blocks": []}])
        self.assertIn('ge:"124"', queries[1])
        self.assertEqual(len({r["Transaction"]["Hash"] for r in rows}), 25001)


class LoadTableTest(unittest.TestCase):
    def table(self, *lines):
        f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False)
        f.write("address,invoice_id,amount_due,created_at,expires_at\n" + "".join(lines))
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def line(self, address, invoice_id):
        now = datetime.now(timezone.utc)
        return "%s,%s,100,%s,%s\n" % (address, invoice_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                      (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_a_refused_invoice_is_not_returned_as_new(self):
        engine, noted = Engine(emit=lambda event: None), set()
        saved = poll.log
        poll.log = lambda text: None
        self.addCleanup(setattr, poll, "log", saved)
        first = poll.load_table(engine, self.table(self.line(ADDR, "inv-1")), True, noted)
        self.assertEqual([i.invoice_id for i in first], ["inv-1"])
        # The file now gives the loaded id another address. The ledger refuses the row.
        again = poll.load_table(engine, self.table(self.line(OTHER, "inv-1")), False, noted)
        self.assertEqual(again, [])
        self.assertEqual(engine.addresses(), [ADDR])


if __name__ == "__main__":
    unittest.main()
