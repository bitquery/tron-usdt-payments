"""Joins the payment rules (match.py) and the finality rule (confirm.py). No network calls.

The caller feeds transfers and blocks. When `checks_due()` returns transfers, the caller asks the
chain where each one is now and hands the answer to `apply_checks()`.

Events (one dict each, through `emit`):
  payment_seen       a usable transfer reached an invoice address
  payment_moved      the same transfer now sits in another block; it is not final again
  payment_confirmed  its block is final and the chain still holds it
  payment_dropped    the chain no longer holds it
  invoice_expired    the expiry time passed and the amount due had not arrived (result expired or partial)
  invoice_updated    the invoice file gave the invoice a new amount or expiry
Every event carries the invoice's result and state after the event. A later event wins. Handle
events idempotently: a restart reads recent history again and repeats them."""
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from confirm import Confirmer
from match import Ledger, Transfer

MISSING_BLOCKS = 40     # a payment the chain does not show for this many blocks (2 minutes) is dropped
FALLBACK_BLOCKS = 40    # when feed and chain disagree, wait this many blocks and ask the chain again
CHECK_BATCH = 500       # transfers per chain read
EXPIRY_GRACE = timedelta(seconds=60)   # a transfer of an earlier block can arrive a little late


class OutputFailed(OSError):
    """An event could not be written. Stdout is the only record, so the caller must stop."""


def print_json(event):
    print(json.dumps(event), flush=True)


class Engine:
    def __init__(self, invoices=(), emit=print_json):
        self.ledger = Ledger(invoices)
        self.confirmer = Confirmer()
        self.emit = emit
        self.last_block = None
        self._now = datetime.fromtimestamp(0, timezone.utc)
        self._expired = set()
        self._due = {}        # Transfer.key -> (transfer, block is final)
        self._missing = {}    # Transfer.key -> block number at which the chain first did not show it
        self._fallback = {}   # Transfer.key -> (transfer, block number at which to ask the chain again)

    def sync_invoices(self, invoices):
        """Returns notes for the log, as text."""
        notes, changed = self.ledger.sync(invoices)
        for invoice in changed:
            self._expired.discard(invoice.invoice_id)
            self._report("invoice_updated", invoice, None)
        return notes

    def addresses(self):
        return self.ledger.addresses()

    def on_transfers(self, rows):
        for row in rows:
            self._take(Transfer.from_api(row))
        self._queue(self.confirmer.evaluate())

    def on_block(self, number, block_hash, parent_hash, producer, block_time):
        self.last_block = number if self.last_block is None else max(self.last_block, number)
        self._now = max(self._now, block_time)
        self._queue(self.confirmer.add_block(number, block_hash, parent_hash, producer))
        for key, (transfer, at) in list(self._fallback.items()):
            if self.last_block >= at:
                del self._fallback[key]
                self._due[key] = (transfer, True)
        for invoice in self.ledger.invoices():
            if invoice.invoice_id not in self._expired and self._now - EXPIRY_GRACE > invoice.expires_at:
                # With an incomplete history an old payment may be out of sight: say nothing.
                if invoice.history_complete and self.ledger.result(invoice.invoice_id, self._now)[0] in ("expired", "partial"):
                    self._expired.add(invoice.invoice_id)
                    self._report("invoice_expired", invoice, None)

    def checks_due(self):
        """Transfers whose place on the chain must be read now, oldest block first, one batch."""
        due = sorted((transfer for transfer, _ in self._due.values()), key=lambda t: (t.block_number, t.key))
        return due[:CHECK_BATCH]

    def apply_checks(self, transfers, on_chain):
        """`on_chain` maps Transfer.key to the Transfer as the main chain holds it now.
        Pass None when the read failed: nothing changes and the check stays due."""
        if on_chain is None:
            return
        for transfer in transfers:
            due = self._due.get(transfer.key)
            payment = self.ledger.payment(transfer.key)
            if due is None or due[0] != transfer or payment is None or payment.transfer != transfer:
                continue                      # it moved or was settled while the read was running
            now = on_chain.get(transfer.key)
            if now is None:
                first = self._missing.setdefault(transfer.key, self.last_block or 0)
                if (self.last_block or 0) - first >= MISSING_BLOCKS:
                    self._forget(transfer.key)
                    self._report("payment_dropped", self.ledger.drop(transfer.key), transfer)
            elif now.block_hash != transfer.block_hash:
                self._take(now)
                self._queue(self.confirmer.evaluate())
            elif due[1]:
                self._forget(transfer.key)
                self._report("payment_confirmed", self.ledger.confirm(transfer.key), transfer)
            else:
                # The block feed said "replaced" and the chain still holds the block. Stop trusting
                # the feed for this payment: ask the chain again after a fixed number of blocks.
                self._forget(transfer.key)
                self._fallback[transfer.key] = (transfer, (self.last_block or transfer.block_number) + FALLBACK_BLOCKS)

    def _take(self, transfer):
        added = self.ledger.add(transfer)
        if added:
            kind, invoice = added
            self._forget(transfer.key)
            self._report("payment_seen" if kind == "new" else "payment_moved", invoice, transfer)
            self.confirmer.track(transfer.block_number, transfer.block_hash)

    def _queue(self, events):
        if not events:
            return
        waiting = defaultdict(list)
        for transfer in self.ledger.unconfirmed():
            waiting[(transfer.block_number, transfer.block_hash)].append(transfer)
        for kind, number, block_hash in events:
            for transfer in waiting.get((number, block_hash), ()):
                if transfer.key not in self._fallback:
                    self._due[transfer.key] = (transfer, kind == "final")

    def _forget(self, key):
        self._due.pop(key, None)
        self._missing.pop(key, None)
        self._fallback.pop(key, None)

    def _report(self, event, invoice, transfer):
        result, state = self.ledger.result(invoice.invoice_id, self._now)
        out = {"event": event, "invoice_id": invoice.invoice_id, "address": invoice.address,
               "invoice_result": result, "invoice_state": state, "amount_due": format(invoice.amount_due, "f"),
               "history_complete": invoice.history_complete}
        if transfer:
            out.update(amount=format(transfer.amount, "f"), tx_hash=transfer.tx_hash, call_index=transfer.call_index, log_index=transfer.log_index,
                       block=transfer.block_number, block_time=transfer.block_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                       sender=transfer.sender)
        try:
            self.emit(out)
        except BrokenPipeError:
            raise
        except OSError as error:      # a full disk, for example: the event is not on record
            raise OutputFailed("an event could not be written: %s" % error) from error
