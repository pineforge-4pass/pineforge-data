#!/usr/bin/env python3
"""fetch_bars.py without a network: a small made-up archive takes Binance's place.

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


def at(when: datetime) -> int:
    return int(when.timestamp()) * 1000


def numbers(i: int) -> str:
    """Bar i, counted in hours from 1 January 2024: opens at 100 + i, half up, half down, volume 1.25."""
    return f"{100 + i}.00,{100 + i}.50,{99 + i}.50,{100 + i}.25,1.25000000"


class Archive:
    """Binance's archive with the hours (or weeks) of 1 January to 4 March 2024; January and February as months, March as days."""

    def __init__(self, hours: int = 1, skip=(), stamp: int = 1):
        self.files, self.asked, self.fail = {}, [], None
        frame = {1: "1h", 168: "1w"}[hours]
        for market in ("spot", "futures/um"):
            for month in ("2024-01", "2024-02"):
                self.put(f"data/{market}/monthly/klines/MADEUPUSDT/{frame}/MADEUPUSDT-{frame}-{month}.zip", month, hours, skip, stamp)
            for day in ("2024-03-01", "2024-03-02", "2024-03-03", "2024-03-04") if hours == 1 else ():  # no week files for days
                self.put(f"data/{market}/daily/klines/MADEUPUSDT/{frame}/MADEUPUSDT-{frame}-{day}.zip", day, hours, skip, stamp)

    def put(self, path, span, hours, skip, stamp):
        rows = "open_time,open,high,low,close,volume,close_time\n" if span > "2024-01" else ""
        for i in range(0, 24 * 65, hours):
            when = FIRST + timedelta(hours=i)
            if f"{when:%Y-%m-%d}".startswith(span) and i not in skip:
                rows += f"{at(when) * stamp},{numbers(i)},0,0,0,0,0,0\n"
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("made-up.csv", rows)
        self.files[path] = out.getvalue()
        self.files[path + ".CHECKSUM"] = f"{hashlib.sha256(out.getvalue()).hexdigest()}  {path.rsplit('/', 1)[1]}\n".encode()

    def urlopen(self, url, timeout=0):
        self.asked.append(url)
        error = self.fail(url) if self.fail else None
        if error:
            raise error
        if url.startswith(fb.LIST):
            keys = [k for k in self.files if k.startswith(url[len(fb.LIST):])]
            return contextlib.closing(io.BytesIO(("<ListBucketResult>" + "".join(f"<Contents><Key>{k}</Key></Contents>" for k in keys) + "</ListBucketResult>").encode()))
        data = self.files.get(url[len(fb.FILES):])
        if data is None:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        return contextlib.closing(io.BytesIO(data))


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
        self.assertTrue(out.rstrip().endswith("https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf"))
        self.assertTrue(all("/futures/um/" in url for url in self.archive.asked))

    def test_spot_and_tradingviews_numbers(self):
        _, _, _, a = self.command("BINANCE:MADEUPUSDT", "60", "2024-02-01", "2024-02-03")
        self.assertTrue(all("/spot/" in url for url in self.archive.asked))
        _, _, _, b = self.command("madeupusdt", "1H", "2024-02-01", "2024-02-03", name="b.csv")
        self.assertEqual((a, a.count("\n")), (b, 49))

    def test_without_a_last_day_it_goes_to_yesterday(self):
        code, out, _, text = self.command("BINANCE:MADEUPUSDT", "1h", "2024-03-01")
        self.assertEqual((code, text.count("\n")), (0, 1 + 4 * 24))
        self.assertIn("to 2024-03-04 23:00 UTC", out)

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
        self.assertLess(len(text.splitlines()), 200)


if __name__ == "__main__":
    unittest.main()
