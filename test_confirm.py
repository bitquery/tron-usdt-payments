import unittest

from confirm import Confirmer


def h(n, fork=0):
    return "%064x" % (n * 10 + fork)


def feed(c, start, count, producers=27, fork=0, first_parent=None):
    events = []
    for n in range(start, start + count):
        parent = first_parent if (n == start and first_parent) else h(n - 1, fork)
        events += c.add_block(n, h(n, fork), parent, "SR%d" % (n % producers))
    return events


class ConfirmTest(unittest.TestCase):
    def test_final_on_the_18th_block_after_the_payment_block(self):
        c = Confirmer(); c.track(100, h(100))
        self.assertEqual(feed(c, 100, 18), [])          # blocks 100..117: 18 producers
        self.assertEqual(feed(c, 118, 1), [("final", 100, h(100))])

    def test_a_repeated_producer_delays_it(self):
        c = Confirmer(); c.track(100, h(100))
        self.assertEqual(feed(c, 100, 30, producers=10), [])   # only 10 distinct producers ever

    def test_track_after_the_blocks_arrived(self):
        c = Confirmer(); feed(c, 100, 25)
        c.track(100, h(100))
        self.assertEqual(c.evaluate(), [("final", 100, h(100))])

    def test_reported_once(self):
        c = Confirmer(); c.track(100, h(100)); feed(c, 100, 19)
        self.assertEqual(feed(c, 119, 5), [])

    def test_block_replaced_at_the_same_height(self):
        c = Confirmer(); c.track(100, h(100)); feed(c, 100, 5)
        events = c.add_block(100, h(100, fork=1), h(99), "SR5")
        self.assertEqual(events, [("replaced", 100, h(100))])

    def test_block_replaced_seen_through_the_parent_hash(self):
        c = Confirmer(); c.track(100, h(100)); feed(c, 100, 1)
        events = c.add_block(101, h(101, fork=1), h(100, fork=1), "SR7")
        self.assertEqual(events, [("replaced", 100, h(100))])

    def test_producers_before_a_replacement_do_not_count(self):
        c = Confirmer(); c.track(100, h(100)); feed(c, 100, 15)           # 15 producers on the old chain
        feed(c, 105, 3, fork=1, first_parent=h(104))                        # blocks 105.. replaced
        self.assertEqual(feed(c, 108, 10, fork=1), [])                      # 100..104 + 105..117 = 18 producers
        self.assertEqual(feed(c, 118, 1, fork=1), [("final", 100, h(100))])

    def test_payment_block_never_seen_on_the_block_feed(self):
        c = Confirmer(); c.track(100, h(100))
        self.assertEqual(feed(c, 101, 18), [])           # 18 producers above an unseen block
        self.assertEqual(feed(c, 119, 1), [("final", 100, h(100))])


    def test_a_block_with_no_producer_is_not_counted(self):
        c = Confirmer(); c.track(100, h(100))
        events = []
        for n in range(100, 119):                        # 19 blocks: 18 named producers and one empty
            events += c.add_block(n, h(n), h(n - 1), None if n == 110 else "SR%d" % n)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
