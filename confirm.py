"""When is a Tron block final? Tron's rule: a block is solidified once 19 distinct block producers
(of 27) have produced a block at that height or above. The API has no "solidified" field, so this
module counts producers from the block feed and notices when a block is replaced."""

PRODUCERS_NEEDED = 19
KEEP_BLOCKS = 400


class Confirmer:
    def __init__(self):
        self.needed = PRODUCERS_NEEDED
        self._chain = {}       # block number -> (hash, producer)
        self._tracked = set()  # (block number, block hash) of payments still waiting

    def track(self, number, block_hash):
        """Watch the block of a payment. The answer comes from the next add_block() or evaluate()."""
        self._tracked.add((number, block_hash))

    def evaluate(self):
        """Events for tracked blocks, from the blocks already fed."""
        return self._evaluate({})

    def add_block(self, number, block_hash, parent_hash, producer):
        """Feed one block. Returns a list of ("final" | "replaced", number, hash) for tracked blocks."""
        removed = {}
        known = self._chain.get(number)
        if known and known[0] != block_hash:
            removed.update(self._cut_from(number))
        parent = self._chain.get(number - 1)
        if parent and parent[0] != parent_hash:
            removed.update(self._cut_from(number - 1))
        if producer:           # a block row with no producer adds nothing to the count
            self._chain[number] = (block_hash, producer)
        for old in [n for n in self._chain if n < number - KEEP_BLOCKS]:
            del self._chain[old]
        return self._evaluate(removed)

    def _cut_from(self, number):
        gone = {n: v[0] for n, v in self._chain.items() if n >= number}
        for n in gone:
            del self._chain[n]
        return gone

    def _evaluate(self, removed):
        events = []
        if not self._tracked:
            return events
        # Distinct producers at or above each height, built once from the newest block down.
        producers, at_or_above = set(), {}
        for n in sorted(self._chain, reverse=True):
            producers.add(self._chain[n][1])
            at_or_above[n] = len(producers)
        heights = sorted(at_or_above)
        for number, block_hash in sorted(self._tracked):
            known = self._chain.get(number)
            if removed.get(number) == block_hash or (known and known[0] != block_hash):
                events.append(("replaced", number, block_hash))
                continue
            first = next((n for n in heights if n >= number), None) if number not in at_or_above else number
            if first is not None and at_or_above[first] >= self.needed:
                events.append(("final", number, block_hash))
        for _, number, block_hash in events:
            self._tracked.discard((number, block_hash))
        return events
