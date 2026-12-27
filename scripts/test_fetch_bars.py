#!/usr/bin/env python3
"""fetch_bars.py without a network: a small made-up archive and a made-up API take Binance's place.

    python3 -m unittest scripts/test_fetch_bars.py
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import sys
import tempfile
import threading
import unittest
import urllib.error
import warnings
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fetch_bars", HERE / "fetch_bars.py")
fb = importlib.util.module_from_spec(spec)
sys.modules["fetch_bars"] = fb
spec.loader.exec_module(fb)

HOUR = 3_600_000
FIRST = datetime(2024, 1, 1, tzinfo=timezone.utc)  # a Monday
NOW = datetime(2024, 3, 5, 9, 30, tzinfo=timezone.utc)
NAMES = "timestamp,open,high,low,close,volume\n"
SIZES = {0.25: "15m", 1: "1h", 168: "1w"}  # a bar's hours -> its name
API = {"spot": "https://data-api.binance.vision/api/v3/klines?", "futures/um": "https://fapi.binance.com/fapi/v1/klines?"}
TAKEN = "Bars taken from Binance's API, because the archive has them with too few trades or none: "
SHORT = "Places where trades can be missing even so, because the API lacks some as well: "
FLAT = "599.25,599.25,599.25,599.25,0.00000000"  # hour 500 without a trade: four times the last price, no volume


def at(when: datetime) -> int:
    return int(when.timestamp()) * 1000


def numbers(i: float, hours: float = 1) -> str:
    """Bar i, counted in hours from 1 January 2024: opens at 100 + i, half up, half down, volume 1.25; a quarter of an hour has a quarter of that."""
    return f"{100 + i:.2f},{100.5 + i:.2f},{99.5 + i:.2f},{100.25 + i:.2f},{1.25 * min(hours, 1):.8f}"


def times(hours: float, first: int = 0, last: int = 24 * 65):
    """The hours at which bars of this length open, from first to before last."""
    return [quarter / 4 for quarter in range(4 * first, 4 * last, int(4 * hours))]


class Archive:
    """Binance's archive with the hours (or quarters, or weeks) of 1 January to 4 March 2024; January and February as months, March as days.

    Binance's API has the same bars. What one of the two has otherwise stands in cut (hour -> numbers) and in api ((size, hour) -> numbers); None: not at all."""

    def __init__(self, hours: float = 1, skip=(), stamp: int = 1, cut=None, api=None, late=()):
        self.files, self.asked, self.fail, self.skip, self.api, self.says = {}, [], None, skip, api or {}, None
        frame, days = SIZES[hours], {}
        for i in times(hours):
            when, text = FIRST + timedelta(hours=i), (cut or {}).get(i, numbers(i, hours))
            if i not in skip and text:
                opens = at(when) + (1_694_000 if i in late else 0)
                days.setdefault(f"{when:%Y-%m-%d}", []).append(f"{opens * stamp},{text},0,0,0,0,0,0\n")
        for market in ("spot", "futures/um"):
            for month in ("2024-01", "2024-02"):
                self.put(f"data/{market}/monthly/klines/MADEUPUSDT/{frame}/MADEUPUSDT-{frame}-{month}.zip", month, days)
            for day in ("2024-03-01", "2024-03-02", "2024-03-03", "2024-03-04") if hours <= 1 else ():  # no week files for days
                self.put(f"data/{market}/daily/klines/MADEUPUSDT/{frame}/MADEUPUSDT-{frame}-{day}.zip", day, days)

    def put(self, path, span, days):
        rows = "open_time,open,high,low,close,volume,close_time\n" if span > "2024-01" else ""
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("made-up.csv", rows + "".join(row for day in sorted(days) if day.startswith(span) for row in days[day]))
        self.files[path] = out.getvalue()
        self.files[path + ".CHECKSUM"] = f"{hashlib.sha256(out.getvalue()).hexdigest()}  {path.rsplit('/', 1)[1]}\n".encode()

    def urlopen(self, url, timeout=0):
        self.asked.append(url)
        error = self.fail(url) if self.fail else None
        if error:
            raise error
        if url.startswith(tuple(API.values())):
            return contextlib.closing(io.BytesIO(self.klines(url) if self.says is None else self.says))
        if url.startswith(fb.LIST):
            keys = [k for k in self.files if k.startswith(url[len(fb.LIST):])]
            return contextlib.closing(io.BytesIO(("<ListBucketResult>" + "".join(f"<Contents><Key>{k}</Key></Contents>" for k in keys) + "</ListBucketResult>").encode()))
        data = self.files.get(url[len(fb.FILES):])
        if data is None:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        return contextlib.closing(io.BytesIO(data))

    def klines(self, url) -> bytes:
        """The API's answer as the real one gives it: the bars that open from startTime to endTime, both included, and never more than limit."""
        ask = dict(part.split("=") for part in url.split("?")[1].split("&"))
        if ask["symbol"] != "MADEUPUSDT" or not 1 <= int(ask["limit"]) <= 1000:
            raise urllib.error.HTTPError(url, 400, "bad request", {}, None)
        rows, hours = [], next(h for h, size in SIZES.items() if size == ask["interval"])
        first, last = ((int(ask[name]) - at(FIRST)) / HOUR for name in ("startTime", "endTime"))
        for i in times(hours):
            if first <= i <= last and i not in self.skip:
                opens, text = at(FIRST) + int(i * HOUR), self.api.get((ask["interval"], i), numbers(i, hours))
                rows += [f'[{opens},"' + text.replace(",", '","') + f'",{opens},"0",1,"0","0","0"]'] if text else []
        return ("[" + ",".join(rows[: int(ask["limit"])]) + "]").encode()

    def questions(self):
        """What the API was asked: the sizes, in order."""
        return [url.split("interval=")[1].split("&")[0] for url in self.asked if url.startswith(tuple(API.values()))]


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


class FetchBars(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.archive = Archive()
        for patch in (mock.patch.object(fb.urllib.request, "urlopen", lambda url, timeout=0: self.archive.urlopen(url)), mock.patch.object(fb.time, "sleep", lambda s: None),
                      mock.patch.object(fb, "datetime", Clock)):
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, *words: str, name: str = "bars.csv"):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            warnings.simplefilter("ignore")  # as in everybody's Python; the test runner turns them on
            code = fb.main([*words, "-o", str(self.folder / name)])
        path = self.folder / name
        return code, out.getvalue(), err.getvalue(), path.read_bytes().decode() if path.exists() else None

    def whole(self, first: int, last: int, hours: float = 1, other=None) -> str:
        """The file with the bars from hour first to before hour last; other: those that aren't as they should be."""
        bars = {i: (other or {}).get(i, numbers(i, hours)) for i in times(hours, first, last)}
        return NAMES + "".join(f"{at(FIRST) + int(i * HOUR)},{text}\n" for i, text in bars.items() if text)

    def refused(self, words: str, says: str):
        code, _, err, text = self.command(*words.split())
        self.assertEqual((code, text), (1, None))
        self.assertIn(says, err)
        self.assertEqual(err.count("\n"), 1, "one sentence, one line")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_months_and_the_days_of_the_running_month(self):
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1h", "2024-01-31", "2024-03-03")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(text, NAMES + "".join(f"{at(FIRST) + i * HOUR},{numbers(i)}\n" for i in range(30 * 24, 62 * 24)))
        self.assertIn("768 bars of BINANCE:MADEUPUSDT.P, 1h, from 2024-01-31 00:00 to 2024-03-02 23:00 UTC. Missing in between: 0.", out)
        self.assertIn("sha256: " + hashlib.sha256(text.encode()).hexdigest(), out)
        terms = "https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf, and for bars from its API https://www.binance.com/en/terms"
        self.assertTrue(out.rstrip().endswith(terms))
        self.assertIn(terms, " ".join(fb.__doc__.split()))
        self.assertTrue(all("/futures/um/" in url or url.startswith(API["futures/um"]) for url in self.archive.asked))

    def test_spot_and_tradingviews_numbers(self):
        _, _, _, a = self.command("BINANCE:MADEUPUSDT", "60", "2024-02-01", "2024-02-03")
        self.assertTrue(all("/spot/" in url or url.startswith(API["spot"]) for url in self.archive.asked))
        _, _, _, b = self.command("madeupusdt", "1H", "2024-02-01", "2024-02-03", name="b.csv")
        self.assertEqual((a, a.count("\n")), (b, 49))

    def test_without_a_last_day_it_goes_to_yesterday(self):
        code, out, _, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-03-01")
        self.assertEqual((code, text.count("\n")), (0, 1 + 4 * 24))
        self.assertIn("to 2024-03-04 23:00 UTC", out)

    def test_in_the_first_seconds_of_a_day_it_waits_for_yesterdays_last_bars(self):
        """Binance can still add trades to a bar for some seconds behind its end."""
        for second, last, waits in ((0, None, [30]), (4, None, [26]), (29, None, [1]), (30, None, []), (4, "2024-03-05", [26]), (4, "2024-03-04", [])):
            slept, words = [], ["BINANCE:MADEUPUSDT", "1h", "2024-03-01", *([last] if last else [])]
            early = datetime(2024, 3, 5, 0, 0, second, tzinfo=timezone.utc)
            with self.subTest(second=second, last=last), mock.patch.object(Clock, "now", lambda tz=None: early), mock.patch.object(fb.time, "sleep", slept.append):
                code, _, err, text = self.command(*words, name=f"{second}-{last}.csv")
                self.assertEqual((code, [s for s in slept if s]), (0, waits))
                self.assertEqual(text.count("\n"), 1 + (3 if last == "2024-03-04" else 4) * 24)
                self.assertEqual(err, f"Waiting {waits[0]} seconds: Binance can still add trades to yesterday's last bars.\n".replace("1 seconds", "1 second") if waits else "")

    def test_weeks_are_the_archives_own_and_end_with_the_last_whole_month(self):
        self.archive = Archive(hours=168)
        code, out, _, text = self.command("BINANCE:MADEUPUSDT", "W", "2024-01-03")
        self.assertEqual((code, text), (0, NAMES + "".join(f"{at(FIRST) + w * 168 * HOUR},{numbers(w * 168)}\n" for w in range(1, 9))))
        self.assertIn("Binance's archive has no later bars for these days. Week files come with the end of a month.", out)

    def test_missing_bars_are_counted(self):
        self.archive = Archive(skip=(800, 801, 900))
        code, out, _, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-02-01", "2024-03-01")
        self.assertEqual((code, text.count("\n")), (0, 1 + 29 * 24 - 3))
        self.assertIn("Missing in between: 3, the first at 2024-02-03 08:00.", out)

    def test_bars_that_lack_their_trades_come_from_the_api(self):
        self.archive = Archive(cut={500: FLAT, 501: FLAT, 502: "602.10,602.50,602.00,602.25,0.20000000"})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1h", "2024-01-01", "2024-03-02")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 61 * 24)))
        self.assertIn(TAKEN + "3, on 2024-01-21.\n", out)
        self.assertEqual(self.archive.questions(), ["1h"] * 3, "one question for each file")

    def test_bars_that_are_only_cut_are_found_by_their_hour(self):
        """In January 2025 not one bar of 15 minutes was empty, but some had a third of their volume."""
        self.archive = Archive(0.25, cut={300.25: "400.25,400.30,400.20,400.30,0.10000000", 650: "750.00,750.50,749.50,750.10,0.31000000"})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-01", "2024-02-01")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 31 * 24, 0.25)))
        self.assertIn(TAKEN + "2, on 2024-01-13, 2024-01-28.\n", out)
        self.assertEqual(self.archive.questions(), ["1h", "15m", "15m"], "the month's hours, then the two stretches that don't add up")

    def test_of_two_bars_the_one_with_more_volume_stays(self):
        """On 27 March 2024 the API was the one that lacked trades: then there is nothing to say about the file."""
        less = "600.00,600.10,599.90,600.10,0.10000000"
        for hours in (1, 0.25):
            self.archive = Archive(hours, api={("1h", 500): less, ("15m", 500): less})
            code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", SIZES[hours], "2024-01-21", "2024-01-23", name=f"{hours}.csv")
            self.assertEqual((code, err, text), (0, "", self.whole(480, 528, hours)))
            self.assertNotIn("Binance's API", out)

    def test_an_evening_on_which_both_lack_trades_is_named(self):
        """28 October 2024: in the hour in which the archive's trades begin again, the API's end. Each has a part of one bar, and nothing says that the two parts make it whole."""
        begins, ends = "601.00,601.20,600.90,601.10,0.30000000", "601.15,601.50,601.10,601.25,0.95000000"
        self.archive = Archive(cut={500: FLAT, 501: ends}, api={("1h", 501): begins})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1h", "2024-01-21", "2024-01-23")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, other={501: ends})), "the part with more volume")
        self.assertIn(TAKEN + "1, on 2024-01-21.\n" + SHORT + "1, the first at 2024-01-21 21:00.\n", out)
        less = "600.25,600.30,600.20,600.30,0.00500000"  # the API's quarter isn't whole either, only its hour is
        self.archive = Archive(0.25, cut={500.25: FLAT}, api={("15m", 500.25): less})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-21", "2024-01-23", name="quarters.csv")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, 0.25, other={500.25: less})))
        self.assertIn(TAKEN + "1, on 2024-01-21.\n" + SHORT + "1, the first at 2024-01-21 20:00.\n", out)

    def test_a_trade_that_the_api_counts_in_another_bar_is_no_loss(self):
        """The API's small bars can differ from its hour by a trade at the edge: a thousandth of the hour isn't worth a word."""
        almost = numbers(500.25, 0.25).replace("0.31250000", "0.31150000")
        self.archive = Archive(0.25, cut={500: FLAT}, api={("15m", 500.25): almost})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-21", "2024-01-23")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, 0.25)))
        self.archive = Archive(0.25, cut={500: FLAT, 500.25: FLAT}, api={("15m", 500.25): almost})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-21", "2024-01-23", name="two.csv")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, 0.25, other={500.25: almost})))
        self.assertIn(TAKEN + "2, on 2024-01-21.\n", out)
        self.assertNotIn(SHORT, out)

    def test_with_the_same_volume_the_apis_prices_count(self):
        """The first bar behind a stretch can have all its trades and still open at the price from before it."""
        self.archive = Archive(0.25, cut={500: FLAT, 500.25: "599.25," + numbers(500.25, 0.25).split(",", 1)[1]})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-21", "2024-01-23")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, 0.25)))
        self.assertIn(TAKEN + "2, on 2024-01-21.\n", out)

    def test_bars_that_the_archive_doesnt_have_at_all(self):
        self.archive = Archive(0.25, cut={500 + n / 4: None for n in range(6)})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT", "15m", "2024-01-21", "2024-01-23")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, 0.25)))
        self.assertIn(TAKEN + "6, on 2024-01-21.\n", out)
        self.assertIn("Missing in between: 0.", out)

    def test_days_that_the_archive_doesnt_have_asked_for_by_themselves(self):
        """The quarters of an hour of SOLUSDT.P end on 25 February in the archive's month of February 2022."""
        for hours, count in ((0.25, 192), (1, 48)):
            self.archive = Archive(hours, cut={480 + n * hours: None for n in range(count)})
            code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", SIZES[hours], "2024-01-21", "2024-01-23", name=f"{hours}.csv")
            self.assertEqual((code, err, text), (0, "", self.whole(480, 528, hours)))
            self.assertIn(TAKEN + f"{count}, on 2024-01-21, 2024-01-22.\n", out)

    def test_days_of_which_the_api_has_none_either(self):
        """Before a market began."""
        self.archive = Archive(skip=range(480, 528))
        code, out, err, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-21", "2024-01-23")
        self.assertEqual((code, text), (1, None))
        self.assertIn("There are no 1h bars of BINANCE:MADEUPUSDT in these days.", err)
        self.assertNotIn("Binance's API", out + err)

    def test_bars_behind_an_outage_whose_clock_is_late(self):
        """From 9 to 11 February 2018 the times in Binance's spot files are 28 minutes and 14 seconds late."""
        for hours in (0.25, 1):
            late = times(hours, 480, 500)
            self.archive = Archive(hours, late=late)
            code, out, err, text = self.command("BINANCE:MADEUPUSDT", SIZES[hours], "2024-01-20", "2024-01-25", name=f"{hours}.csv")
            self.assertEqual((code, err, text), (0, "", self.whole(19 * 24, 24 * 24, hours)))
            self.assertIn(TAKEN + f"{len(late)}, on 2024-01-21.\n", out)
            own = sorted((at(FIRST) + int(i * HOUR) + (1_694_000 if i in late else 0), numbers(i, hours)) for i in times(hours, 19 * 24, 24 * 24))
            for silent in ("interval=", "interval=15m"):  # no answer at all; the hours, but not the bars behind them
                with self.subTest(hours=hours, silent=silent):
                    self.archive = Archive(hours, late=late)
                    self.archive.fail = lambda url: urllib.error.HTTPError(url, 403, "no", {}, None) if silent in url else None
                    code, out, err, text = self.command("BINANCE:MADEUPUSDT", SIZES[hours], "2024-01-20", "2024-01-25", name=f"{hours}-{silent[-3:]}.csv")
                    if silent == "interval=" or hours < 1:
                        self.assertEqual((code, err, text), (0, "", NAMES + "".join(f"{t},{bar}\n" for t, bar in own)), "the archive's bars stay as they are")

    def test_weeks_that_are_left_out_at_the_edge_of_a_month(self):
        """The archive's month files of weeks lack some altogether, often the last week or the first of a month."""
        self.archive = Archive(168, cut={4 * 168: None, 5 * 168: None})  # 29 January and 5 February
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1w", "2024-01-01", "2024-03-01")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 60 * 24, 168)))
        self.assertIn(TAKEN + "2, on 2024-01-29, 2024-02-05.\n", out)
        self.assertIn("Missing in between: 0.", out)

    def test_a_week_that_isnt_over_yet_isnt_taken(self):
        """The API has the running week, too, with the trades up to now."""
        self.archive = Archive(168, cut={8 * 168: None})  # 26 February
        with mock.patch.object(Clock, "now", lambda tz=None: datetime(2024, 3, 1, 9, 30, tzinfo=timezone.utc)):
            code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1w", "2024-01-01")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 8 * 168, 168)))
        self.assertNotIn("Binance's API", out)

    def test_days_in_which_no_week_begins(self):
        self.archive = Archive(168)
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1w", "2024-01-31", "2024-02-02")
        self.assertEqual((code, text), (1, None))
        self.assertNotIn("Binance's API", out + err)
        self.assertIn("There are no 1w bars of BINANCE:MADEUPUSDT.P in these days.", err)

    def test_a_bar_without_a_trade_in_both_stays_as_it_is(self):
        """On 24 March 2023 the exchange itself stood still."""
        self.archive = Archive(cut={500: FLAT, 510: None}, api={("1h", 500): FLAT, ("1h", 510): FLAT})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-21", "2024-01-23")
        self.assertEqual((code, err, text), (0, "", self.whole(480, 528, other={500: FLAT, 510: None})))
        self.assertNotIn("Binance's API", out)
        self.assertIn("Missing in between: 1, the first at 2024-01-22 06:00.", out)

    def test_what_adds_up_stays_to_the_byte(self):
        """Even if the API writes the same numbers in another form: 1.25 for 1.25000000."""
        short = {(size, i): numbers(i, hours).rstrip("0") for hours, size in SIZES.items() for i in times(hours)}
        for symbol, market in (("BINANCE:MADEUPUSDT", "spot"), ("BINANCE:MADEUPUSDT.P", "futures/um")):
            for hours in (1, 0.25):
                self.archive = Archive(hours, api=short)
                code, out, err, text = self.command(symbol, SIZES[hours], "2024-01-01", "2024-03-01", name=f"{symbol[8:]}-{hours}.csv")
                self.assertEqual((code, err, text), (0, "", self.whole(0, 60 * 24, hours)))
                self.assertNotIn("Binance's API", out)
                self.assertEqual(self.archive.questions(), ["1h"] * 2)
                self.assertTrue(all(url.startswith(API[market]) for url in self.archive.asked if "interval=" in url))

    def test_the_api_is_asked_about_the_wanted_days_only(self):
        self.archive = Archive(cut={500: FLAT})
        code, out, _, text = self.command("BINANCE:MADEUPUSDT.P", "1h", "2024-01-24", "2024-01-26")
        self.assertEqual((code, text), (0, self.whole(23 * 24, 25 * 24)))
        self.assertNotIn("Binance's API", out)
        self.assertIn(f"{API['futures/um']}symbol=MADEUPUSDT&interval=1h&startTime={at(FIRST) + 552 * HOUR}&endTime={at(FIRST) + 600 * HOUR - 1}&limit=48", self.archive.asked)

    def test_a_whole_month_that_doesnt_add_up_takes_few_questions(self):
        self.archive = Archive(0.25, cut={hour + 0.5: "1.00,1.00,1.00,1.00,0.01000000" for hour in range(31 * 24)})
        code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-01", "2024-02-01")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 31 * 24, 0.25)))
        self.assertEqual(self.archive.questions(), ["1h"] + ["15m"] * 4)
        self.assertIn(TAKEN + "744, on 2024-01-01, 2024-01-02, 2024-01-03,", out)
        self.assertIn(", 2024-01-09, and 22 more days.\n", out)

    def test_without_an_answer_of_the_api_the_archives_bars_stay(self):
        lost = {500: FLAT, 1000: None}
        refusal = lambda code: urllib.error.HTTPError(API["futures/um"], code, "no", {"Retry-After": "7"}, None)
        cases = [(f"Binance's API gave no bars: it answered {code}.", refusal(code), None, 4) for code in (400, 403, 418, 429, 451)]
        cases += [("Binance's API can't be reached: Name or service not known.", urllib.error.URLError("Name or service not known"), None, 8)]
        cases += [("Binance's API can't be reached: timed out.", TimeoutError("timed out"), None, 8)]
        cases += [("Binance's API doesn't know these bars.", None, says, 4) for says in (b"", b"[]", b"<html>Sign in to this network</html>", b'{"code":-1121,"msg":"Invalid symbol."}', b"\xff\x00")]
        for n, (why, error, says, most) in enumerate(cases):
            with self.subTest(why=why, says=says):
                self.archive = Archive(cut=lost)
                self.archive.fail, self.archive.says = lambda url: error if "interval=" in url else None, says
                code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "1h", "2024-01-01", name=f"{n}.csv")
                self.assertEqual((code, err, text), (0, "", self.whole(0, 64 * 24, other=lost)))
                self.assertIn(why + " So 6 of 6 files weren't compared with it; on a few days the archive's files lack trades.\n", out)
                self.assertNotIn(TAKEN, out)
                self.assertLessEqual(len(self.archive.questions()), most, "it isn't asked again for every file")

    def test_what_was_compared_before_the_api_falls_silent_is_kept(self):
        self.archive = Archive(0.25, cut={500: FLAT, 1000: FLAT, 1300: FLAT})
        self.archive.fail = lambda url: urllib.error.HTTPError(url, 429, "no", {}, None) if "interval=15m" in url and self.archive.questions().count("15m") > 2 else None
        pool = fb.concurrent.futures.ThreadPoolExecutor
        with mock.patch.object(fb.concurrent.futures, "ThreadPoolExecutor", lambda n: pool(1)):  # one after the other
            code, out, err, text = self.command("BINANCE:MADEUPUSDT.P", "15m", "2024-01-01", "2024-03-01")
        self.assertEqual((code, err, text), (0, "", self.whole(0, 60 * 24, 0.25, other={1000: FLAT, 1300: FLAT})), "January is healed, February stays whole as the archive has it")
        self.assertIn(TAKEN + "1, on 2024-01-21.\n", out)
        self.assertIn("Binance's API gave no bars: it answered 429. So 1 of 2 files weren't compared with it; on a few days the archive's files lack trades.\n", out)

    def test_spot_files_that_count_in_millionths_of_a_second(self):
        _, _, _, plain = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01", "2024-01-05")
        self.archive = Archive(stamp=1000)
        _, _, _, fine = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01", "2024-01-05", name="fine.csv")
        self.assertEqual(plain, fine)

    def test_more_than_a_server_takes_is_written_all_the_same(self):
        with mock.patch.dict(fb.MINUTES, {"1h": 60}), mock.patch.object(fb, "fetch", lambda *a: ((at(FIRST) + i * HOUR, "1", "1", "1", "1", "1") for i in range(50_001))):
            code, out, _, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01")
        self.assertEqual((code, text.count("\n")), (0, 50_002))
        self.assertIn("more than a PineForge server takes in one file", out)

    def test_an_existing_file_stays(self):
        (self.folder / "bars.csv").write_text("mine\n")
        code, _, err, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01", "2024-01-02")
        self.assertEqual((code, text, self.archive.asked), (1, "mine\n", []))
        self.assertIn("is there already", err)
        for word in ("--overwrite", "--force"):  # --force is the older word
            (self.folder / "bars.csv").write_text("mine\n")
            code, _, _, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01", "2024-01-02", word)
            self.assertEqual((code, text.count("\n")), (0, 25))

    def test_a_half_loaded_file_of_somebody_elses_stays(self):
        (self.folder / "bars.csv.part").write_text("a browser's\n")
        (self.folder / "bars.csv.fetch_bars.part").write_text("left behind by a run that was killed\n")
        self.assertEqual(self.command("BINANCE:MADEUPUSDT", "1h", "2024-01-01", "2024-01-02")[0], 0)
        self.assertEqual((self.folder / "bars.csv.part").read_text(), "a browser's\n")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["bars.csv", "bars.csv.part"])

    def test_what_cant_be_had_is_said_in_one_sentence(self):
        self.refused("BINANCE:NOSUCHUSDT.P 1h 2024-01-01", "Binance's archive has no BINANCE:NOSUCHUSDT.P (perpetual futures).")
        self.refused("BYBIT:MADEUPUSDT 1h 2024-01-01", "BYBIT:MADEUPUSDT isn't a Binance symbol as TradingView writes it")
        self.refused("BINANCE:MADEUPUSDT 1h 2020-01-01 2020-02-01", "has no bars of BINANCE:MADEUPUSDT in these days; it has them from 2024-01 to 2024-02.")
        self.refused("BINANCE:MADEUPUSDT 1M 2024-01-01", "1M isn't a timeframe that Binance's archive has for this script.")
        self.refused("BINANCE:MADEUPUSDT 1h 2024-13-01", "2024-13-01 isn't a day like 2025-01-31.")
        self.refused("BINANCE:MADEUPUSDT 1h 2024-02-01 2024-02-01", "The first day must lie before the last one")

    def test_a_sum_that_doesnt_fit(self):
        path = "data/spot/monthly/klines/MADEUPUSDT/1h/MADEUPUSDT-1h-2024-01.zip"
        self.archive.files[path] = self.archive.files[path][:-1]
        self.refused("BINANCE:MADEUPUSDT 1h 2024-01-01 2024-01-02", "MADEUPUSDT-1h-2024-01.zip doesn't have the sum that Binance publishes for it. Nothing was written")

    def test_no_network_and_no_service(self):
        self.archive.fail = lambda url: urllib.error.URLError("Name or service not known")
        self.refused("BINANCE:MADEUPUSDT 1h 2024-01-01", "Binance's archive can't be reached: Name or service not known.")
        self.archive.fail = lambda url: urllib.error.HTTPError(url, 451, "no", {}, None)
        self.refused("BINANCE:MADEUPUSDT 1h 2024-01-01", "Binance's archive can't be reached: it answered 451.")

    def test_a_refusal_in_the_middle_ends_the_run(self):
        def fail(url):
            if url.endswith(".zip"):
                if not url.endswith("2024-01.zip"):
                    threading.Event().wait(0.3)  # the first file's refusal comes first
                return urllib.error.HTTPError(url, 451, "no", {}, None)

        self.archive.fail = fail
        self.refused("BINANCE:MADEUPUSDT 1h 2024-01-01", "Binance's archive can't be reached: it answered 451.")
        self.assertLessEqual(sum(url.endswith(".zip") for url in self.archive.asked), 5, "of the six files the last one isn't asked for any more")

    def test_small_enough_for_an_answer(self):
        text = (HERE / "fetch_bars.py").read_text(encoding="ascii")
        self.assertLess(len(text.splitlines()), 250)


if __name__ == "__main__":
    unittest.main()
