import fcntl
import json
import os
import sys
import time
from pathlib import Path

SENT = Path("sent.jsonl")  # every line that went out
MINUTE = 60_000
BAR = 1 * MINUTE  # the bars of warmup.csv, as in --input-tf


def trades(start):
    """Your source: every trade from `start` on, in order, as (Unix ms, price, quantity).

    On a market that closes: only the trades of its hours, and each day's close as
    (close, None, None)."""
    ts = (start + 499) // 500 * 500
    while True:
        yield ts, 43 + (ts // 500) % 7, 1
        time.sleep(0.5)
        ts += 500


def feed(source, sent):
    sent.seek(0)
    text = sent.read()
    kept = text[: text.rfind("\n") + 1]
    sent.truncate(len(kept))  # a line that was cut off had not gone out yet
    print(kept, end="", flush=True)

    warmup = Path("warmup.csv").read_text().strip().splitlines()[-1]
    last = int(warmup.split(",")[0]) + BAR  # the first trade comes behind these bars
    known, end, seq = 0, last + MINUTE, 0
    for line in kept.splitlines():
        message = json.loads(line)
        if message["type"] == "tick":
            known = known + 1 if message["ts"] == last else 1
            last, seq = message["ts"], message["seq"]
        else:
            end = message["ts"] + MINUTE

    for ts, price, qty in source(last):
        if price is not None and float(price) <= 0:
            continue  # no trade on most markets; take this out if yours can trade there
        ts, qty = int(ts), None if qty is None else float(qty)
        if price is not None and ts == last and known:
            known -= 1  # this trade went out before the stop
            continue
        # A line that the runner refuses must not be kept: it would come again at every start.
        if price is not None and ts < max(last, end - MINUTE):
            raise ValueError(f"Time went backwards: {ts}, {price}, {qty}")
        if qty is not None and qty < 0:
            raise ValueError(f"A quantity below 0: {ts}, {price}, {qty}")
        messages = []
        if ts >= end:  # every minute before this moment is over
            end = ts // MINUTE * MINUTE + MINUTE
            messages.append({"type": "time", "ts": end - MINUTE})
        if price is not None:
            last, known, seq, price = ts, 0, seq + 1, float(price)
            messages.append({"type": "tick", "ts": ts, "seq": seq, "price": price, "qty": qty})
        for line in [json.dumps(message, allow_nan=False) for message in messages]:
            print(line, file=sent, flush=True)
            print(line, flush=True)


if __name__ == "__main__":
    with SENT.open("a+") as sent:
        try:
            fcntl.flock(sent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("my_feed.py is already running in this folder")
        try:
            feed(trades, sent)
        except (BrokenPipeError, KeyboardInterrupt):
            os._exit(0)  # the runner has stopped; every line is written
