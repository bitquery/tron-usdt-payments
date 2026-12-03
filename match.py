"""Rules that decide whether a USDT transfer on Tron pays an invoice. No network calls."""
import csv
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"   # Tether USD on Tron. Match the whole address.
DUST_FLOOR = Decimal("0.01")                   # smaller transfers are recorded and change nothing
# USDT has six decimals. A query sends "16.697241"; the stream can send "16.697240999999998" or "2.4495e+06".
SIX_PLACES = Decimal("0.000001")
CREATED_SLACK = timedelta(seconds=10)          # your clock and the chain's clock can differ a little
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def valid_address(text):
    """True for a base58check Tron address. The API returns no rows and no error for any other form."""
    if len(text) != 34 or not text.startswith("T") or any(c not in _B58 for c in text):
        return False
    n = 0
    for c in text:
        n = n * 58 + _B58.index(c)
    raw = n.to_bytes(25, "big")
    return raw[0] == 0x41 and hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] == raw[21:]


def parse_time(text, require_zone=False):
    """ISO time to UTC. A time with no zone is read as UTC, or refused when require_zone is set."""
    moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if moment.tzinfo is None:
        if require_zone:
            raise ValueError("%r has no time zone; write it as 2026-12-02T00:00:00Z" % text)
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True)
class Transfer:
    contract: str
    tx_hash: str
    call_index: int
    log_index: int
    block_number: int
    block_hash: str
    block_time: datetime
    sender: str
    receiver: str
    amount: Decimal
    success: bool
    tx_success: bool

    @property
    def key(self):
        """One transaction can hold many transfers, so the hash alone is not a key."""
        return (self.tx_hash, self.call_index, self.log_index)

    @classmethod
    def from_api(cls, row):
        t, b = row["Transfer"], row["Block"]
        return cls(contract=t["Currency"]["SmartContract"], tx_hash=row["Transaction"]["Hash"],
                   call_index=int(t["CallIndex"]), log_index=int(t["LogIndex"]), block_number=int(b["Number"]),
                   block_hash=b["Hash"], block_time=parse_time(b["Time"]), sender=t["Sender"], receiver=t["Receiver"],
                   amount=_amount(t["Amount"]), success=t["Success"] is True,
                   tx_success=row["TransactionStatus"]["Success"] is True)


def _amount(text):
    """The API sends an amount as text. A JSON number would already have lost digits."""
    if not isinstance(text, str):
        raise ValueError("the amount %r is not text" % (text,))
    value = Decimal(text)
    return value.quantize(SIX_PLACES) if value.is_finite() else value


def reject_reason(transfer):
    """Why a transfer can never pay an invoice, or None."""
    if transfer.contract != USDT:
        return "wrong_contract"
    if not (transfer.success and transfer.tx_success):
        return "failed"
    if not transfer.amount.is_finite():
        return "bad_amount"
    if transfer.amount <= 0:
        return "zero_amount"
    if transfer.sender == transfer.receiver:
        return "self_transfer"
    return None


@dataclass
class Payment:
    transfer: Transfer
    confirmed: bool = False


@dataclass
class Invoice:
    invoice_id: str
    address: str
    amount_due: Decimal
    created_at: datetime     # transfers in earlier blocks are not payments of this invoice
    expires_at: datetime
    payments: dict = field(default_factory=dict)   # Transfer.key -> Payment
    history_complete: bool = True   # False when the invoice is older than the data the scripts can read


COLUMNS = ("address", "invoice_id", "amount_due", "created_at", "expires_at")
DECIMALS = 6   # USDT on Tron has six decimal places


def load_invoices(path):
    """Read address, invoice_id, amount_due, created_at, expires_at.
    Any bad row raises ValueError: no row is skipped."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return _read_invoices(csv.DictReader(f), path)
    except (csv.Error, UnicodeDecodeError) as error:
        raise ValueError("%s is not a readable CSV file: %s" % (path, error))


def _read_invoices(reader, path):
    invoices, addresses, ids = [], set(), set()
    if not reader.fieldnames or any(c not in reader.fieldnames for c in COLUMNS):
        raise ValueError("%s needs the columns %s" % (path, ", ".join(COLUMNS)))
    for row in reader:
        line = reader.line_num
        if any(row[c] is None for c in COLUMNS):
            raise ValueError("line %d: a column is missing" % line)
        address, invoice_id = row["address"].strip(), row["invoice_id"].strip()
        if not valid_address(address):
            raise ValueError("line %d: %r is not a base58 Tron address" % (line, address))
        if address in addresses:
            raise ValueError("line %d: address %s is used by two invoices" % (line, address))
        if not invoice_id or invoice_id in ids:
            raise ValueError("line %d: invoice_id %r is empty or used twice" % (line, invoice_id))
        if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", row["amount_due"].strip()):
            raise ValueError("line %d: amount_due %r is not a plain number such as 25 or 25.50" % (line, row["amount_due"]))
        due = Decimal(row["amount_due"].strip())
        if due < DUST_FLOOR or -due.as_tuple().exponent > DECIMALS:
            raise ValueError("line %d: amount_due must be %s or more, with at most %d decimal places"
                             % (line, DUST_FLOOR, DECIMALS))
        try:
            created = parse_time(row["created_at"], require_zone=True)
            expires = parse_time(row["expires_at"], require_zone=True)
        except (ValueError, OverflowError) as error:
            raise ValueError("line %d: %s" % (line, error))
        if expires <= created:
            raise ValueError("line %d: expires_at must be after created_at" % line)
        addresses.add(address)
        ids.add(invoice_id)
        invoices.append(Invoice(invoice_id, address, due, created, expires))
    return invoices


class Ledger:
    """Invoices by deposit address, and the transfers that reached them."""

    def __init__(self, invoices=()):
        self._by_address = {}
        self._by_id = {}
        self._owner = {}     # Transfer.key -> the invoice that holds the payment
        self.sync(invoices)

    def sync(self, invoices):
        """Take a fresh copy of the table. New invoices are added. A known invoice gets its new
        amount and expiry. Nothing is removed while running, and created_at never changes.
        Returns (notes for the log, invoices whose amount or expiry changed)."""
        notes, changed = [], []
        for new in invoices:
            known = self._by_id.get(new.invoice_id)
            if known is None and new.address not in self._by_address:
                self._by_id[new.invoice_id] = self._by_address[new.address] = new
            elif known is not None and known.address == new.address:
                if new.created_at != known.created_at:
                    notes.append("invoice %s: a changed created_at is ignored while running; restart to apply it"
                                 % new.invoice_id)
                if (new.amount_due, new.expires_at) != (known.amount_due, known.expires_at):
                    known.amount_due, known.expires_at = new.amount_due, new.expires_at
                    changed.append(known)
            else:
                notes.append("invoice %s ignored: its address or id belongs to another invoice already loaded"
                             % new.invoice_id)
        return notes, changed

    def invoices(self):
        return list(self._by_id.values())

    def addresses(self):
        return list(self._by_address)

    def payment(self, key):
        invoice = self._owner.get(key)
        return invoice.payments[key] if invoice else None

    def add(self, transfer):
        """Record a transfer. Returns ("new", invoice) for a usable transfer seen for the first time,
        ("moved", invoice) when a known, unconfirmed transfer now sits in another block, else None.
        A confirmed payment is final and never moves."""
        invoice = self._by_address.get(transfer.receiver)
        if invoice is None or reject_reason(transfer) or transfer.block_time < invoice.created_at - CREATED_SLACK:
            return None
        known = invoice.payments.get(transfer.key)
        if known is None:
            invoice.payments[transfer.key] = Payment(transfer)
            self._owner[transfer.key] = invoice
            return "new", invoice
        if known.transfer.block_hash != transfer.block_hash and not known.confirmed:
            invoice.payments[transfer.key] = Payment(transfer)
            return "moved", invoice
        return None

    def confirm(self, key):
        invoice = self._owner.get(key)
        if invoice:
            invoice.payments[key].confirmed = True
        return invoice

    def drop(self, key):
        """Remove a payment that is no longer on the chain. If it comes back, add() takes it as new."""
        invoice = self._owner.pop(key, None)
        if invoice:
            del invoice.payments[key]
        return invoice

    def unconfirmed(self):
        return [p.transfer for i in self._by_id.values() for p in i.payments.values() if not p.confirmed]

    def result(self, invoice_id, now):
        """(result, state). result: unpaid, partial, paid, overpaid, extra_payment, paid_late, expired.
        state: None with no counted payment, else seen or confirmed. For a complete invoice the
        state covers the payments up to the block that completed it, so a later transfer cannot
        turn a confirmed invoice back to seen. Expiry uses block time."""
        invoice = self._by_id[invoice_id]
        counted = sorted((p for p in invoice.payments.values() if p.transfer.amount >= DUST_FLOOR),
                         key=lambda p: (p.transfer.block_number, p.transfer.key))
        if not counted:
            return ("expired" if now > invoice.expires_at else "unpaid"), None
        state = "confirmed" if all(p.confirmed for p in counted) else "seen"
        # Add up block by block, so the order of two transfers inside one block cannot change the result.
        running, done_block = Decimal(0), None
        for p in counted:
            if p.transfer.block_time > invoice.expires_at:
                continue
            if done_block is not None and p.transfer.block_number > done_block:
                break
            running += p.transfer.amount
            if running >= invoice.amount_due and done_block is None:
                done_block = p.transfer.block_number
        if done_block is not None:
            paying = [p for p in counted
                      if p.transfer.block_time <= invoice.expires_at and p.transfer.block_number <= done_block]
            state = "confirmed" if all(p.confirmed for p in paying) else "seen"
            if any(p.transfer.block_number > done_block for p in counted):
                return "extra_payment", state
            return ("overpaid" if running > invoice.amount_due else "paid"), state
        total = sum(p.transfer.amount for p in counted)
        return ("paid_late" if total >= invoice.amount_due else "partial"), state
