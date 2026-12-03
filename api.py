"""Bitquery calls for the Tron USDT listener. The access token comes from BITQUERY_TOKEN."""
import json
import os
import sys
import urllib.error
import urllib.request

from match import Transfer, USDT

HTTP_URL = "https://streaming.bitquery.io/graphql"
WS_URL = "wss://streaming.bitquery.io/graphql"
MAX_ADDRESSES = 10_000     # largest list the API takes in one filter
MAX_ROWS = 25_000          # a query with no limit stops here and reports no error, so always send a limit
FIELDS = ("Block{Number Time Hash} Transaction{Hash} TransactionStatus{Success} "
          "Transfer{Amount Sender Receiver Success CallIndex LogIndex Currency{SmartContract}}")
BLOCK_FIELDS = "Block{Number Time Hash ParentHash} Witness{Address}"
# The API leaves failed transfers out by default. Ask for successful ones in so many words.
REAL_USDT = 'Success:true Currency:{SmartContract:{is:"%s"}}' % USDT


class AccessRefused(Exception):
    """Bitquery refused the access token."""


def token():
    value = os.environ.get("BITQUERY_TOKEN")
    if not value:
        raise AccessRefused("Set BITQUERY_TOKEN to your Bitquery access token.")
    return value


def post(query):
    request = urllib.request.Request(HTTP_URL, data=json.dumps({"query": query}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + token()})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            body = json.load(reply)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise AccessRefused("Bitquery refused the access token (HTTP %d)." % error.code)
        raise
    if body.get("errors") or not (body.get("data") or {}).get("Tron"):   # a GraphQL error arrives with HTTP 200
        raise RuntimeError("Bitquery error: " + json.dumps(body.get("errors"))[:500])
    return body["data"]["Tron"]


def subscription(addresses):
    """One subscription for both cubes: transfers of real USDT to `addresses`, and every block.
    Each frame carries one cube; the other list is empty. A stream of every USDT transfer is about
    1 MB a minute, so the filter names the deposit addresses."""
    addresses = list(addresses)
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError("one subscription takes %d addresses and the table has %d" % (MAX_ADDRESSES, len(addresses)))
    blocks = "Blocks { %s }" % BLOCK_FIELDS
    if not addresses:
        return "subscription { Tron { %s } }" % blocks
    return "subscription { Tron { Transfers(where:{Transfer:{%s Receiver:{in:%s}}}) { %s } %s } }" % (
        REAL_USDT, json.dumps(addresses), FIELDS, blocks)


def fetch(first_block, addresses, block_count=40):
    """Transfers of real USDT to `addresses` from `first_block` on, and the newest blocks.
    Returns (transfer rows, block rows oldest first). Reads page after page until nothing is left."""
    addresses = list(addresses)
    newest = "Blocks(limit:{count:%d} orderBy:{descending:Block_Number}) { %s }" % (block_count, BLOCK_FIELDS)
    rows, blocks = [], None
    for chunk_start in range(0, len(addresses), MAX_ADDRESSES):
        chunk, start, retries = json.dumps(addresses[chunk_start:chunk_start + MAX_ADDRESSES]), first_block, 0
        while True:
            where = 'Block:{Number:{ge:"%d"}} Transfer:{%s Receiver:{in:%s}}' % (start, REAL_USDT, chunk)
            data = post("{ Tron { rows: Transfers(limit:{count:%d} orderBy:{ascending:Block_Number} where:{%s}) { %s } "
                        "total: Transfers(where:{%s}) { n: count } %s } }" % (MAX_ROWS, where, FIELDS, where, newest))
            page, blocks = data["rows"], data["Blocks"]
            if not data.get("total") and len(page) >= MAX_ROWS:
                raise RuntimeError("a full page came with no count, so the read may be cut short")
            total = int(data["total"][0]["n"]) if data.get("total") else 0
            if len(page) < min(total, MAX_ROWS):
                # The rows and the count are two reads. A row stored between them makes them differ.
                retries += 1
                if retries > 3:
                    raise RuntimeError("the rows and their count still differ after %d reads" % retries)
                continue
            rows += page
            if total <= len(page):
                break
            retries = 0
            last = int(page[-1]["Block"]["Number"])
            if last == start:
                raise RuntimeError("block %d holds more than %d transfers to the table's addresses" % (start, MAX_ROWS))
            start = last          # read that block again in full; the ledger ignores repeats
    if blocks is None:            # an empty table: only the blocks
        blocks = post("{ Tron { %s } }" % newest)["Blocks"]
    return rows, sorted(blocks, key=lambda b: int(b["Block"]["Number"]))


def head_block():
    return int(post("{ Tron { Blocks(limit:{count:1} orderBy:{descending:Block_Number}) { Block{Number} } } }")
               ["Blocks"][0]["Block"]["Number"])


def on_chain(transfers):
    """Where the main chain holds each transfer now: {Transfer.key: Transfer}. A transfer that is
    missing from the answer is not on the main chain as a successful transfer. Pass one batch
    (engine.CHECK_BATCH transfers) per call.
    Returns None when the read failed, whatever the reason: a failed read must change nothing."""
    try:
        hashes = sorted({t.tx_hash for t in transfers})
        receivers = sorted({t.receiver for t in transfers})
        where = "Transaction:{Hash:{in:%s}} Transfer:{%s Receiver:{in:%s}}" % (
            json.dumps(hashes), REAL_USDT, json.dumps(receivers))
        data = post("{ Tron(select_blocks: trunk) { rows: Transfers(limit:{count:%d} where:{%s}) { %s } "
                    "total: Transfers(where:{%s}) { n: count } } }" % (MAX_ROWS, where, FIELDS, where))
        if int(data["total"][0]["n"]) > len(data["rows"]):
            raise RuntimeError("the reply was cut short")
        found = [Transfer.from_api(row) for row in data["rows"]]
        return {t.key: t for t in found if t.success and t.tx_success}
    except AccessRefused:
        raise
    except Exception as error:      # boundary: network, HTTP, JSON and shape errors all mean "not known"
        print("chain check failed: %s: %s" % (type(error).__name__, str(error)[:200]), file=sys.stderr, flush=True)
        return None
