#!/usr/bin/env python3
"""Fetch the bars of any Binance market onto your own computer, as one CSV file.

    python3 fetch_bars.py BINANCE:ETHUSDT.P 15m 2025-01-01 2026-01-01 -o bars.csv

Symbol, as TradingView writes it: BINANCE:BTCUSDT is spot, BINANCE:ETHUSDT.P the USDT perpetual.
Timeframe: 1m 3m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 1w, or TradingView's 1 3 5 15 30 60 120 240 D W ...
Days are UTC; the second one is no longer in the file. Without it: up to yesterday.
The bars are Binance's own of that timeframe, none is joined from smaller ones. On a few days its archive
lacks trades: there the bars of its public API are taken if they have more volume, and a line names the days.
On Windows type py instead of python3. Python 3.8 or newer, nothing else to install.

This script downloads price data from Binance's public archive and API to your own computer. Your download and
use of it are governed by Binance's own terms: https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf,
and for bars from its API https://www.binance.com/en/terms
"""
import argparse
import concurrent.futures
import hashlib
import http.client
import io
import itertools
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal

FILES = "https://data.binance.vision/"
LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix="  # the archive's own list of its files
API = {"futures/um": "https://fapi.binance.com/fapi/v1/klines", "spot": "https://data-api.binance.vision/api/v3/klines"}
MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "6h": 360, "8h": 480, "12h": 720, "1d": 1440, "1w": 10080}
FRAMES = {**{f: f for f in MINUTES}, **{str(m): f for f, m in MINUTES.items() if m < 1440}, **{f.upper(): f for f in MINUTES if f[-1] != "m"}, "D": "1d", "W": "1w"}
say = lambda t: f"{datetime.fromtimestamp(t / 1000, timezone.utc):%Y-%m-%d %H:%M}"  # when a bar opens


class Stop(Exception):
    """Ends the run; the text is for the reader."""


def get(url, who="archive", pauses=(0, 2, 5, 13), timeout=60):
    """The answer, or None if there is no such file."""
    for pause in pauses:
        time.sleep(pause)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as reply:
                return reply.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            why = f"it answered {e.code}"
            if e.code in (403, 451) or who == "API":  # the API shuts out whoever goes on asking
                break
            if e.code in (429, 503):
                asked = str((e.headers or {}).get("Retry-After") or "")
                time.sleep(min(int(asked) if asked.isdigit() else 30, 120))
        except (OSError, http.client.HTTPException) as e:
            why = str(getattr(e, "reason", e))
    no = "gave no bars" if who == "API" and why[:3] == "it " else "can't be reached"  # an answer, or none
    raise Stop(f"Binance's {who} {no}: {why}.")


def listed(folder):
    """The archive's files that begin like this: month or day -> path."""
    text = (get(LIST + folder) or b"").decode("utf-8", "replace")
    return {re.search(r"-(\d{4}-\d\d(?:-\d\d)?)\.zip$", k).group(1): k for k in re.findall(r"<Key>([^<]+-\d\d\.zip)</Key>", text)}


def load(path):
    """One file of the archive, held against the sum that Binance publishes beside it."""
    for _ in range(2):
        data, told = get(FILES + path), (get(FILES + path + ".CHECKSUM") or b"").split()
        if data and told and hashlib.sha256(data).hexdigest() == told[0].decode("ascii", "replace").lower():
            return data
    raise Stop(f"{path.rsplit('/', 1)[1]} doesn't have the sum that Binance publishes for it. Nothing was written; try again later.")


def bars_of(data):
    """The bars of one file: the time in milliseconds, then five numbers as Binance writes them."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for line in z.read(z.namelist()[0]).decode("utf-8").splitlines():
            cell = line.split(",", 6)
            if cell[0].isdigit():  # newer files begin with a line of names; spot files since 2025 count in millionths of a second
                yield (int(cell[0]) // 1000 if len(cell[0]) > 14 else int(cell[0]), *cell[1:6])


def klines(coin, market, frame, first, last, sure=True):
    """The bars of Binance's API that open from first to before last and are over by now: time -> bar. If there have to be some (sure), an empty list is no answer."""
    url = f"{API[market]}?symbol={coin}&interval={frame}&startTime={first}&endTime={last - 1}&limit={(last - first - 1) // (MINUTES[frame] * 60_000) + 1}"
    rows = re.findall(r"\[(\d+)" + r',"([\d.]+)"' * 5, (says := (get(url, "API", (0, 2), 15) or b"").decode("ascii", "replace")))
    if not rows and (sure or says != "[]"):
        raise Stop("Binance's API doesn't know these bars.")
    over = datetime.now(timezone.utc).timestamp() * 1000 - MINUTES[frame] * 60_000
    return {int(row[0]): (int(row[0]), *row[1:]) for row in rows if int(row[0]) <= over}


def better(path, first, last, coin, market, frame, taken, short, missed):
    """The bars of one file. Where from first to last they don't add up to the API's hours, the API's bars are asked, too, and of two the one with more volume counts."""
    file, step, until = {bar[0]: bar for bar in bars_of(load(path))}, MINUTES[frame] * 60_000, 0
    bars = {t: bar for t, bar in file.items() if (t - 345_600_000 * (frame == "1w")) % step == 0}  # after an outage in February 2018 the archive's clock was late
    wide = max(step, 3_600_000)  # from one hour on the bars themselves are compared
    lack = lambda t: Decimal(hours[t][5]) - sum(Decimal(bars[s][5]) for s in range(t, t + wide, step) if s in bars)
    fuller = lambda bar, old: Decimal(bar[5]) >= Decimal(old[5]) and any(Decimal(a) != Decimal(b) for a, b in zip(bar, old))
    try:
        if missed:
            raise Stop(missed[0])  # no answer once: it isn't asked again
        hours = klines(coin, market, frame if wide == step else "1h", first, last, any(first <= t < last for t in file))
        found = hours if wide == step else {}
        for t in hours:
            if wide > step and t >= until and lack(t):
                until = t + 960 * step  # 960 bars are whole hours in every timeframe
                found.update(klines(coin, market, frame, t, min(until, last)))
    except Stop as e:
        missed.append(str(e))
        return sorted(file.values())
    new = {t: bar for t, bar in found.items() if fuller(bar, bars.get(t, (*bar[:5], "0")))}
    bars.update(new)
    taken.extend(new)
    short.extend(t for t in hours if abs(lack(t)) * 100 > Decimal(hours[t][5]) and any(t - wide <= s < t + wide for s in new))
    return sorted(bars.values())


def fetch(symbol, frame, first, last):
    """All bars that open from first to before last, in order."""
    m = re.fullmatch(r"(?:BINANCE:)?([A-Z0-9]+)(\.P)?", symbol.upper())
    if not m:
        raise Stop(f"{symbol} isn't a Binance symbol as TradingView writes it, like BINANCE:BTCUSDT or BINANCE:ETHUSDT.P.")
    coin, market = m.group(1), "futures/um" if m.group(2) else "spot"
    a, b = f"{first:%Y-%m-%d}", f"{last - timedelta(days=1):%Y-%m-%d}"
    months, days = listed(f"data/{market}/monthly/klines/{coin}/{frame}/"), {}
    for back in range(3):  # the newest months have no file of their own yet, only days
        month = f"{(last - timedelta(days=1)).replace(day=1) - timedelta(days=27 * back):%Y-%m}"
        if month > max(months, default="") and month >= a[:7]:
            days.update(listed(f"data/{market}/daily/klines/{coin}/{frame}/{coin}-{frame}-{month}"))
    if not months and not days:
        raise Stop(f"Binance's archive has no {symbol} ({'perpetual futures' if m.group(2) else 'spot'}).")
    files = [(k, p) for k, p in sorted(months.items()) if a[:7] <= k <= b[:7]] + [(k, p) for k, p in sorted(days.items()) if a <= k <= b]
    if not files:
        raise Stop(f"Binance's archive has no bars of {symbol} in these days; it has them from {min([*months, *days])} to {max([*months, *days])}.")
    print(f"Loading {len(files)} file{'s' * (len(files) > 1)} of {symbol} from data.binance.vision ...", flush=True)
    start, end, before, taken, short, missed = int(first.timestamp()) * 1000, int(last.timestamp()) * 1000, -1, [], [], []
    pool, jobs, ahead = concurrent.futures.ThreadPoolExecutor(4), [], iter(files)
    try:
        while True:
            for k, path in itertools.islice(ahead, 6 - len(jobs)):  # more would only fill the memory
                opens = day_of((k + "-01")[:10])  # a file is named after its month or its day
                closes = opens + timedelta(days=1) if len(k) > 7 else (opens + timedelta(days=32)).replace(day=1)
                jobs.append(pool.submit(better, path, max(start, int(opens.timestamp()) * 1000), min(end, int(closes.timestamp()) * 1000), coin, market, frame, taken, short, missed))
            if not jobs:
                break
            for bar in jobs.pop(0).result():
                if start <= bar[0] < end and bar[0] > before:
                    before = bar[0]
                    yield bar
    finally:
        for job in jobs:
            job.cancel()
        pool.shutdown()
    if taken:
        days = sorted({say(t)[:10] for t in taken})
        days = days if len(days) < 11 else [*days[:9], f"and {len(days) - 9} more days"]
        print(f"Bars taken from Binance's API, because the archive has them with too few trades or none: {len(taken):,}, on {', '.join(days)}.")
    if short:
        print(f"Places where trades can be missing even so, because the API lacks some as well: {len(short):,}, the first at {say(min(short))}.")
    if missed:
        print(f"{missed[0]} So {len(missed)} of {len(files)} files weren't compared with it; on a few days the archive's files lack trades.")


def day_of(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Stop(f"{text} isn't a day like 2025-01-31.") from None


def run(a):
    frame = FRAMES.get(a.timeframe)
    if not frame:
        raise Stop(f"{a.timeframe} isn't a timeframe that Binance's archive has for this script. There are: {' '.join(MINUTES)}.")
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    first, last = day_of(a.first), min(day_of(a.last) if a.last else today, today)
    if first >= last:
        raise Stop("The first day must lie before the last one, and before today.")
    name = a.output or f"{a.symbol.split(':')[-1]}_{frame}_{first:%Y-%m-%d}_{last:%Y-%m-%d}.csv"
    if os.path.exists(name) and not a.force:
        raise Stop(f"{name} is there already. Take another name with -o, or --overwrite to write over it.")
    wait = 30 - int((datetime.now(timezone.utc) - today).total_seconds())
    if last == today and wait > 0:
        print(f"Waiting {wait} second{'s' * (wait > 1)}: Binance can still add trades to yesterday's last bars.", file=sys.stderr)
        time.sleep(wait)
    step, count, holes, hole, begin, before, digest, size = MINUTES[frame] * 60_000, 0, 0, None, None, None, hashlib.sha256(), 0
    part = f"{name}.fetch_bars.part"  # a name that nobody else uses: bars.csv.part can be a browser's
    try:
        with open(part, "wb") as f:
            for bar in itertools.chain([None], fetch(a.symbol, frame, first, last)):  # None: the line of names
                line = (",".join(map(str, bar)) + "\n" if bar else "timestamp,open,high,low,close,volume\n").encode("ascii")
                f.write(line)
                digest.update(line)
                size += len(line)
                if bar:
                    if before is not None and bar[0] > before + step:
                        holes, hole = holes + (bar[0] - before) // step - 1, hole or before + step
                    begin, before, count = bar[0] if begin is None else begin, bar[0], count + 1
        if not count:
            raise Stop(f"There are no {frame} bars of {a.symbol} in these days.")
        os.replace(part, name)
    finally:
        if os.path.exists(part):
            os.remove(part)
    print(f"{count:,} bars of {a.symbol}, {frame}, from {say(begin)} to {say(before)} UTC. Missing in between: {holes:,}" + (f", the first at {say(hole)}." if holes else "."))
    if before + step < last.timestamp() * 1000:
        print("Binance's archive has no later bars for these days." + (" Week files come with the end of a month." if frame == "1w" else ""))
    print(f"File: {name}\nsha256: {digest.hexdigest()}")
    if count > 50_000 or size > 8 << 20:
        print("That is more than a PineForge server takes in one file (50,000 bars, 8 MiB): take fewer days or a longer timeframe.")
    print("Your download and use of it are governed by Binance's own terms: https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf, and for bars from its API https://www.binance.com/en/terms")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("symbol")
    p.add_argument("timeframe")
    p.add_argument("first", help="first day, like 2025-01-01")
    p.add_argument("last", nargs="?", help="first day that is no longer wanted; without it, up to yesterday")
    p.add_argument("-o", "--output", help="the file; without it, a name made of symbol, timeframe and days")
    p.add_argument("--overwrite", "--force", action="store_true", dest="force", help="write over a file of that name")
    try:
        run(p.parse_args(argv))
        return 0
    except Stop as e:
        print(f"STOPPED: {e}", file=sys.stderr)
    except OSError as e:
        print(f"STOPPED: the file can't be written: {e.strerror or e}.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Stopped by you; nothing was written.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
