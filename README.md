# USDT payment listener for Tron (TRC-20): accept USDT with no node

Two Python scripts that mark an invoice paid when real USDT (TRC-20) arrives at its deposit address on Tron. They are the listening part of a USDT payment gateway: they watch, check and confirm, and they hold no keys. They read the chain through the [Bitquery Tron USDT API](https://bitquery.io/blockchains/tron-blockchain-api), so you run no Tron node.

- `listener.py` uses a WebSocket stream. It needs a Bitquery plan with streams.
- `poll.py` does the same job with one query every 15 seconds. It runs on any plan, including the trial.

Guide with the measurements: [USDT Payment Gateway on Tron: A Python Listener, No Node](https://bitquery.io/blog/usdt-payment-gateway-tron)

## How the USDT payment listener works

1. Reads a table of invoices: one deposit address per invoice.
2. Watches transfers of the real USDT contract, `TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t`, to those addresses.
3. Reports `payment_seen` when a transfer arrives. The listener sees a transfer about one second after its block, and the poller up to one interval plus about two seconds later.
4. Reports `payment_confirmed` 55 to 62 seconds after the block in our live runs, and up to one interval later with the poller. By then 19 distinct block producers have produced a block at that height or above, and the chain still holds the transfer.
5. Tells you the result for the invoice: `unpaid`, `partial`, `paid`, `overpaid`, `extra_payment`, `paid_late` or `expired`.

It never holds keys. It creates no addresses, signs nothing and moves no funds.

## Quick start

```bash
git clone https://github.com/bitquery/tron-usdt-payments && cd tron-usdt-payments
```

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

[Sign up for Bitquery](https://account.bitquery.io/auth/signup) and create an access token in your account. Then:

```bash
export BITQUERY_TOKEN=your_access_token
```

```bash
cp invoices.example.csv invoices.csv
```

Open `invoices.csv`, put your own deposit addresses in it, and set `created_at` to the current UTC time. The two example addresses are made up and receive nothing. An invoice created more than 47 hours ago is watched from 47 hours back, so an old `created_at` on a busy address reads two days of history.

```bash
python3 poll.py invoices.csv >> events.jsonl
```

```bash
python3 listener.py invoices.csv >> events.jsonl
```

Python 3.10 or newer. `poll.py` needs no package; `listener.py` needs `websockets` 14 or newer.

Stop either script with Ctrl-C. Standard output is the only record of the events, so write it to a file and keep the file open to the script. `poll.py` takes `--interval SECONDS` (1 to 100, default 15).

Exit codes: 0 after Ctrl-C; 1 for a bad invoice file at start, more than 10,000 invoices at start, a refused access token, a closed output, or an event that cannot be written (a full disk, for example); 2 for a wrong command line. Any other error is logged to stderr and the script tries again.

For a first test with no customer, put a busy address in the file, for example an exchange deposit address you see in a block explorer, with `created_at` set to now.

## The invoice file

```csv
address,invoice_id,amount_due,created_at,expires_at
TGp8WySFf3zVVNBoeheDUcouTUiL5igwdP,order-1001,225.659,2026-12-01T06:00:00Z,2026-12-31T23:59:59Z
```

The addresses and the transaction hash in the examples are made up.

| Column | Rule |
| --- | --- |
| `address` | A base58 Tron address that starts with `T`. One address per invoice. A hex or lowercased address is refused. |
| `invoice_id` | Your own id. Used once. |
| `amount_due` | USDT as a plain number such as `25` or `25.50`: 0.01 or more, at most six decimal places. |
| `created_at` | UTC time with a zone and whole seconds, for example `2026-12-01T07:00:00Z`. A transfer in a block more than 10 seconds earlier is not a payment of this invoice. The 10 seconds allow for a difference between your clock and the chain's. |
| `expires_at` | UTC time with a zone, after `created_at`. |

Rules for running:

- **Add the invoice to the file before you show the address to the customer.** The scripts read the file again when it changes.
- **Replace the file in one step** (write a new file, then rename it over the old one). A file that cannot be read is skipped with a note, and the table in memory stays.
- A known invoice takes a new `amount_due` or `expires_at` from the file, and the script prints `invoice_updated`. A changed `created_at` is ignored until a restart. Nothing is removed while a script runs. Restart to drop rows. Use each address for one invoice: a transfer in the 10 seconds before a new invoice's `created_at` counts for the new invoice.
- The scripts read live data, which holds about 48 hours. An invoice created more than 47 hours ago is still watched, but its older transfers are out of reach: its events carry `history_complete: false`, and it gets no expiry event. Take settled invoices out of the file.
- One process watches up to 10,000 addresses, counted over every invoice loaded since start. Beyond that, a new invoice is not watched and a note says so.

## Payment events and invoice results

One JSON object per line on stdout. Notes and errors go to stderr.

```json
{"event": "payment_seen", "invoice_id": "order-1001", "address": "TGp8WySFf3zVVNBoeheDUcouTUiL5igwdP", "invoice_result": "paid", "invoice_state": "seen", "amount_due": "225.659", "history_complete": true, "amount": "225.659000", "tx_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "call_index": 0, "log_index": 0, "block": 88477183, "block_time": "2026-12-01T06:18:45Z", "sender": "TE1vbfEV8k59yLKXYajmAB8sLiPj5JRL1b"}
```

| `event` | Meaning |
| --- | --- |
| `payment_seen` | A transfer that passed the checks reached an invoice address, dust included. Not final yet. |
| `payment_confirmed` | The transfer's block is final and the chain still holds the transfer. |
| `payment_moved` | The same transfer now sits in another block. The transfer waits for a final block again. |
| `payment_dropped` | The chain did not show the transfer for 40 blocks (2 minutes). If the transfer lands in a later block, it is seen again. |
| `invoice_expired` | 60 seconds after `expires_at`, the amount due had not arrived. The result is `expired` or `partial`. A later payment can still follow. |
| `invoice_updated` | The invoice file gave the invoice a new `amount_due` or `expires_at`. |

| `invoice_result` | Meaning |
| --- | --- |
| `unpaid` | Nothing counted so far. |
| `partial` | Less than `amount_due` arrived. |
| `paid` | Exactly `amount_due` arrived by `expires_at`. |
| `overpaid` | More than `amount_due` arrived, and the invoice was complete in its last paying block. |
| `extra_payment` | The invoice was complete, and a transfer arrived in a later block. |
| `paid_late` | The total reached `amount_due` only with transfers after `expires_at`. |
| `expired` | Nothing counted, and the expiry time has passed. |

`invoice_state` is `null` while no payment is counted, `seen` until every counted payment is confirmed, then `confirmed`. Once an invoice is complete, the state covers the payments up to the block that completed it, so a later transfer cannot turn a confirmed invoice back to `seen`. `amount` always has six decimal places.

**Read the events as a log where the later event wins, and handle them idempotently.** The scripts keep no file of their own. On start they read the history of the invoices in the file again, back to the oldest `created_at`, and print the events again.

Release goods when `invoice_result` is `paid`, `overpaid` or `extra_payment` and `invoice_state` is `confirmed`. A confirmed part payment reads `partial` and `confirmed`.

## What does not count as a payment

- A transfer of any other token. 482 token contracts on Tron carried the USDT name in November 2026. The scripts match the full contract address.
- A failed transfer. The Bitquery API leaves failed transfers out unless a query asks for them, and the scripts ask for successful ones in so many words.
- A transfer of zero, a transfer from the address to itself, and a transfer in a block more than 10 seconds older than `created_at`.
- A transfer under 0.01 USDT is recorded and changes no result (`DUST_FLOOR` in `match.py`).

## Confirmations: when a Tron payment is final

Tron treats a block as final when 19 of its 27 block producers have produced a block at that height or above. The API has no "final" field, so `confirm.py` counts distinct producers from the block feed. When the count reaches 19, the script asks the API where the transfer is on the main chain (`select_blocks: trunk`). It confirms the payment only if the transfer is still in the same block. A read that fails changes nothing and is tried again.

In our 24-hour run on 1 to 2 December 2026, 18 further blocks brought the count to 19 on every one of 28,202 blocks, a median 54.5 seconds after the block's timestamp. No replaced block appeared in that run, so the "moved" and "dropped" paths are tested only by unit tests.

## Cost on Bitquery

Each query cost 5 points in our test on 1 December 2026. `poll.py` makes one query per cycle, one more at the start, one more per 25,000 rows, and one more in a cycle with a payment waiting for its final check. `listener.py` holds one stream, billed by time and data. It also makes queries: four at the first start, three reads at each reconnect, three reads each time the address list changes, one read every 5 minutes, and one per batch of payments that reach their final check. See [Bitquery pricing](https://bitquery.io/pricing).

## Tests

```bash
python3 -m unittest test_match test_confirm test_engine test_run
```

## Limits

- No end-to-end payment was sent in testing. The scripts were checked against real transfers to busy addresses and against a replay of a 24-hour capture.
- The time from a customer's broadcast to the block is not measured here. Tron schedules a block every 3 seconds.
- Each read by query goes back 100 blocks (5 minutes). A transfer that the API stores later than that is missed until a restart. In our 24-hour capture, the latest block's transfers arrived 136 seconds after the block.
- The scripts keep no state file. Memory grows with every invoice loaded since start, and an invoice with many thousands of payments is slow.
- Tether can freeze an address. A frozen deposit address cannot send its USDT.
- Moving USDT out of a deposit address needs TRX, or energy, on that address.
- For payments older than the live window, see the Tron datasets in the [Bitquery Data Store](https://bitquery.io/datastore).
- This is example code. Review it before you put money behind it.

## Files

- `match.py`: the payment rules. No network.
- `confirm.py`: the finality count. No network.
- `engine.py`: joins the two and emits events. No network.
- `api.py`: the Bitquery queries and the subscription.
- `poll.py`, `listener.py`: the two ways to run it.
- `test_*.py`, `fixtures/`: 82 tests. Three of them run on real rows from the chain.
- `usdt_name_tokens_2026-11.csv`: the 553 token contracts on Tron whose symbol or name read as USDT in November 2026 (482 `same_name`, 71 `contains`), with their transfer counts. The file records names as written on chain and makes no claim about any token's purpose. Contact handles inside five names are replaced with `[contact removed]`.

## Related

- [USDT Payment Gateway on Tron: A Python Listener, No Node](https://bitquery.io/blog/usdt-payment-gateway-tron)
- [Bitquery Tron API](https://bitquery.io/blockchains/tron-blockchain-api)
- [USDT TRC-20 API docs](https://docs.bitquery.io/docs/blockchain/Tron/usdt-trc20-api/)
- [Tron transfers API docs](https://docs.bitquery.io/docs/blockchain/Tron/tron-transfers/)

## License

MIT
