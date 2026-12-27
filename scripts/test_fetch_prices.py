#!/usr/bin/env python3
"""fetch_prices.py without a network: a small made-up archive takes the exchange's place.

    python3 -m unittest scripts/test_fetch_prices.py
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fetch_prices", HERE / "fetch_prices.py")
fp = importlib.util.module_from_spec(spec)
sys.modules["fetch_prices"] = fp
spec.loader.exec_module(fp)

HOUR = 3_600_000
START = 1_706_745_600_000  # 1 February 2024, 00:00 UTC
FEBRUARY, MARCH_1 = range(0, 174), range(174, 180)  # bars of four hours: 29 days, then one day
PATH = "futures/um/{span}/klines/MADEUPUSDT/4h/MADEUPUSDT-4h-{day}.zip"
TRADES = "futures/um/{span}/trades/MADEUPUSDT/MADEUPUSDT-trades-{day}.zip"


def line(i: int, stamp: int = 1) -> str:
    """Bar i as an archive writes it: opens at 100 + i, 2.5 up, 1 down, closes 1 higher, volume 10.25."""
    t = (START + i * 4 * HOUR) * stamp
    return f"{t},{100 + i}.00,{102 + i}.50,{99 + i}.00,{101 + i}.00,10.250,{t + 4 * HOUR * stamp - 1},0,0,0,0,0\n"


def packed(bars, head: bool = False, stamp: int = 1) -> bytes:
    """One file of the archive. The same bars give the same bytes."""
    return zipped(("open_time,open,high,low,close,volume,close_time\n" if head else "") + "".join(line(i, stamp) for i in bars))


def zipped(text: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("made-up.csv", (2024, 1, 1, 0, 0, 0)), text)
    return out.getvalue()


def sha(data) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


HEAD = "timestamp,open,high,low,close,volume\n"
# What has to come out, written down here without the script's help.
FOUR_HOURS = HEAD + "".join(f"{START + i * 4 * HOUR},{100 + i}.00,{102 + i}.50,{99 + i}.00,{101 + i}.00,10.250\n" for i in range(180))
PLAIN = HEAD + "".join(f"{START + i * 4 * HOUR},{100 + i},{102 + i}.5,{99 + i},{101 + i},10.25\n" for i in FEBRUARY)


class Archive:
    """Answers in the exchange's place, and remembers what it was asked."""

    def __init__(self, files: dict[str, bytes]):
        self.files, self.asked, self.fails = {}, [], {}
        for day, data in files.items():
            self.put(day, data)

    def url(self, day: str) -> str:
        return fp.ARCHIVE + PATH.format(span="monthly" if len(day) == 7 else "daily", day=day)

    def put(self, day: str, data: bytes, url: str = "") -> None:
        url = url or self.url(day)
        self.files[url] = data
        self.files[url + ".CHECKSUM"] = f"{sha(data)}  {url.rsplit('/', 1)[1]}\n".encode()

    def urlopen(self, url: str, timeout: float = 0):
        self.asked.append(url)
        fail = self.fails.get(url) or self.fails.get("all")
        if isinstance(fail, list):  # that many times, one after the other
            fail = fail.pop(0) if fail else None
        if isinstance(fail, int):
            raise urllib.error.HTTPError(url, fail, "no", {"Retry-After": "7"} if fail == 429 else {}, None)
        if fail:
            raise urllib.error.URLError(fail)
        if url not in self.files:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        return contextlib.closing(io.BytesIO(self.files[url]))


class FetchPrices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "prices"
        self.february, self.march = packed(FEBRUARY), packed(MARCH_1, head=True)
        self.archive = Archive({"2024-02": self.february, "2024-03-01": self.march})
        self.table(self.february, self.march)
        self.waited: list[float] = []
        for patch in (mock.patch.object(fp.urllib.request, "urlopen", self.archive.urlopen), mock.patch.object(fp.time, "sleep", self.waited.append),
                      mock.patch.object(fp, "quiet_until", 0.0)):
            patch.start()
            self.addCleanup(patch.stop)

    def table(self, february: bytes, march: bytes, four_hours: str = FOUR_HOURS) -> None:
        """What the script believes: the archive's sums and the sums of the finished files."""
        files = f"2024-02 {len(february)} {sha(february)}\n2024-03-01 {len(march)} {sha(march)}\n"
        sources = {"made-up": fp.Source(PATH, 240, files)}
        targets = (fp.Target("4h.csv", "made-up", "2024-02-01 00:00", "2024-03-01 20:00", 180, True, sha(four_hours), "made up, 4 hours"),
                   fp.Target("plain.csv", "made-up", "2024-02-01 00:00", "2024-02-29 20:00", 174, False, sha(PLAIN), "made up, February without the zeros"),
                   fp.Target("windows.csv", "made-up", "2024-02-01 00:00", "2024-02-29 20:00", 174, False, sha(PLAIN.replace("\n", "\r\n")), "the same with the other line ends", ends="\r\n"))
        for patch in (mock.patch.object(fp, "SOURCES", sources), mock.patch.object(fp, "TARGETS", targets)):
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, *files: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fp.main([str(self.folder), *files])
        return code, out.getvalue(), err.getvalue()

    def there(self) -> list[str]:
        return sorted(p.relative_to(self.folder).as_posix() for p in self.folder.rglob("*") if p.is_file() and p.name != ".gitignore")

    def assert_nothing_built(self) -> None:
        self.assertEqual([p for p in self.there() if not p.endswith(".zip")], [])

    def test_builds_every_file_and_a_second_run_asks_nothing(self):
        code, out, err = self.command()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((self.folder / "4h.csv").read_bytes().decode(), FOUR_HOURS)
        self.assertEqual((self.folder / "plain.csv").read_bytes().decode(), PLAIN)
        self.assertEqual((self.folder / "windows.csv").read_bytes().decode(), PLAIN.replace("\n", "\r\n"))
        first, second = out.splitlines()[:2]
        self.assertIn("2 files", first)
        self.assertIn(fp.TERMS, second)
        asked = len(self.archive.asked)
        code, out, _ = self.command()
        self.assertEqual((code, len(self.archive.asked)), (0, asked))
        self.assertIn("every file as expected", out)

    def test_one_named_file_only(self):
        code, _, _ = self.command("plain.csv")
        self.assertEqual((code, (self.folder / "4h.csv").exists(), (self.folder / "plain.csv").exists()), (0, False, True))
        self.assertFalse([url for url in self.archive.asked if "2024-03" in url], "only the months that this file needs")
        code, _, err = self.command("nothing.csv")
        self.assertEqual(code, 1)
        self.assertIn("4h.csv, plain.csv, windows.csv", err)

    def test_goes_on_where_it_stopped(self):
        march = self.archive.url("2024-03-01")
        self.archive.fails[march] = 500
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("1 March 2024 couldn't be loaded: the exchange answered 500.\nRun the command again, it goes on from there.", err)
        self.assertEqual(self.archive.asked.count(march), 4)
        self.assertEqual(self.there(), ["archive/MADEUPUSDT-4h-2024-02.zip"])
        del self.archive.fails[march], self.archive.asked[:]
        self.assertEqual(self.command()[0], 0)
        self.assertNotIn(self.archive.url("2024-02"), self.archive.asked)
        self.assertEqual((self.folder / "plain.csv").read_text(), PLAIN)

    def test_waits_as_long_as_the_exchange_asks(self):
        self.archive.fails[self.archive.url("2024-02")] = [429, 429]
        code, _, err = self.command()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(sum(6 < s <= 7 for s in self.waited if s > 2) >= 1, True, self.waited)
        self.assertEqual((self.folder / "4h.csv").read_text(), FOUR_HOURS)

    def test_gives_up_when_the_pause_never_ends(self):
        self.archive.fails[self.archive.url("2024-02")] = 429
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("February 2024 couldn't be loaded: the exchange asks for a pause, too many requests at once.", err)

    def test_a_month_that_the_exchange_has_changed(self):
        self.archive.put("2024-02", packed(FEBRUARY, head=True))
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("the exchange has another file for February 2024 than the one this was tested with. Nothing was built.", err)
        self.assertTrue(all(url.endswith(".CHECKSUM") for url in self.archive.asked), "no prices were loaded")
        self.assertEqual(self.there(), [])

    def test_a_file_that_arrives_damaged(self):
        url = self.archive.url("2024-02")
        self.archive.files[url] = self.february[:-1]
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("February 2024 couldn't be loaded: it arrived damaged three times.", err)
        self.assertEqual(self.there(), ["archive/MADEUPUSDT-4h-2024-03-01.zip"])

    def test_a_missing_bar(self):
        holed = packed(i for i in FEBRUARY if i != 14)
        self.archive.put("2024-02", holed)
        self.table(holed, self.march)
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("in the exchange's file for February 2024 the bar of 3 February 2024, 08:00 UTC is missing. Nothing was built.", err)
        self.assert_nothing_built()

    def test_a_bar_that_is_made_of_single_trades(self):
        """Bars 14 and 15 are empty in the archive's file; its trades have them. Trades before and behind don't count, nor those of bar 15 after number 9."""
        flat = "".join(f"{START + i * 4 * HOUR},9.00,9.00,9.00,9.00,0,0,0,0,0,0,0\n" if i in (14, 15) else line(i) for i in FEBRUARY)
        t = START + 14 * 4 * HOUR
        rows = [(1, "900.00", "5", t - 1), (2, "114.00", "4.000", t), (3, "116.50", "1.250", t + 1), (4, "113.00", "3.0", t + HOUR), (5, "115.00", "2", t + 4 * HOUR - 1),
                (6, "115.00", "10", t + 4 * HOUR), (7, "117.50", "0.050", t + 5 * HOUR), (8, "114.00", "0.1", t + 6 * HOUR), (9, "116.00", "0.1", t + 7 * HOUR), (10, "1.00", "5", t + 7 * HOUR), (11, "1.00", "5", t + 8 * HOUR)]
        trades = zipped("id,price,qty,quote_qty,time,is_buyer_maker\n" + "".join(f"{n},{p},{q},0,{at},false\n" for n, p, q, at in rows))
        self.archive.put("2024-02", zipped(flat))
        self.archive.put("2024-02-03", trades, url=fp.ARCHIVE + TRADES.format(span="daily", day="2024-02-03"))
        self.table(zipped(flat), self.march)
        sources = {**fp.SOURCES, "its-trades": fp.Source(TRADES, 0, f"2024-02-03 {len(trades)} {sha(trades)}\n2024-02-09 1 00\n")}
        spans = (("2024-02-03 08:00", "2024-02-03 12:00"),)
        with mock.patch.object(fp, "SOURCES", sources), mock.patch.object(fp, "MADE_OF_TRADES", {"made-up": ("its-trades", spans)}), \
                mock.patch.object(fp, "LAST_TRADE", {"2024-02-03 12:00": 9}):
            code, out, err = self.command()
            self.assertEqual((code, err), (0, ""))
            self.assertIn("3 files", out.splitlines()[0])
            self.assertEqual((self.folder / "4h.csv").read_bytes().decode(), FOUR_HOURS)
            self.assertEqual((self.folder / "plain.csv").read_bytes().decode(), PLAIN)
            self.assertEqual([p.day for p in fp.trades_for("made-up", START, START + 14 * 4 * HOUR - 1)], [], "earlier bars don't need the trades")

    def test_a_finished_file_that_isnt_as_expected(self):
        self.table(self.february, self.march, four_hours=FOUR_HOURS.replace("100.00", "100.01", 1))
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("4h.csv came out otherwise than it should", err)
        self.assert_nothing_built()

    def test_another_file_of_that_name_is_left_alone(self):
        self.folder.mkdir()
        (self.folder / "plain.csv").write_text("mine\n")
        code, _, err = self.command()
        self.assertEqual((code, (self.folder / "plain.csv").read_text(), self.archive.asked), (1, "mine\n", []))
        self.assertIn("is there already and is another file. It wasn't touched.", err)

    def test_a_pointer_of_git_lfs_makes_room(self):
        self.folder.mkdir()
        (self.folder / "plain.csv").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 1\n")
        self.assertEqual(self.command()[0], 0)
        self.assertEqual((self.folder / "plain.csv").read_text(), PLAIN)

    def test_git_doesnt_see_the_exchanges_files(self):
        self.assertEqual(self.command()[0], 0)
        self.assertEqual((self.folder / "archive" / ".gitignore").read_text(), "*\n")

    def test_small_files_of_somebody_elses_stay(self):
        (self.folder / "archive").mkdir(parents=True)
        (self.folder / "archive" / ".gitignore").write_text("mine\n")
        (self.folder / "plain.csv.part").write_text("a browser's\n")
        (self.folder / "plain.csv.fetch_prices.part").write_text("left behind by a run that was killed\n")
        self.assertEqual(self.command()[0], 0)
        self.assertEqual((self.folder / "archive" / ".gitignore").read_text(), "mine\n")
        self.assertEqual((self.folder / "plain.csv.part").read_text(), "a browser's\n")
        self.assertFalse((self.folder / "plain.csv.fetch_prices.part").exists())
        self.assertEqual((self.folder / "plain.csv").read_text(), PLAIN)

    def test_a_folder_that_cant_be_made(self):
        self.folder.write_text("a file, no folder\n")
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("\nSTOPPED: "), err)

    def test_no_network(self):
        self.archive.fails["all"] = "Name or service not known"
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("no connection to data.binance.vision (Name or service not known). Nothing is lost. Run the command again", err)
        self.assertLessEqual(len(self.archive.asked), 4 * 4, "four loaders, four tries, then the end: not every file in its turn")
        self.assert_nothing_built()

    def test_an_exchange_that_gives_no_file(self):
        self.archive.fails["all"] = 500
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("gives no file: the exchange answered 500. Nothing is lost.", err)

    def test_a_country_that_isnt_served(self):
        self.archive.fails["all"] = 451
        code, _, err = self.command()
        self.assertEqual(code, 1)
        self.assertIn("doesn't serve this computer (it answered 451)", err)

    def test_no_room_on_the_disk(self):
        with mock.patch.object(fp.shutil, "disk_usage", lambda p: mock.Mock(free=1000)):
            code, _, err = self.command()
        self.assertEqual((code, self.archive.asked), (1, []))
        self.assertIn("there isn't enough room on the disk", err)

    def test_spot_files_that_count_in_millionths_of_a_second(self):
        spot = packed(FEBRUARY, stamp=1000)
        self.archive.put("2024-02", spot)
        self.table(spot, self.march)
        self.assertEqual(self.command()[0], 0)
        self.assertEqual((self.folder / "4h.csv").read_text(), FOUR_HOURS)


class TheRealTable(unittest.TestCase):
    """The sums that go out with the script; no network either."""

    def test_every_file_has_its_months_without_a_gap(self):
        for t in fp.TARGETS:
            with self.subTest(t.name):
                pieces = fp.pieces_of(t.source, fp.ms(t.first), fp.ms(t.last))
                self.assertLessEqual(pieces[0].begin, fp.ms(t.first))
                for a, b in zip(pieces, pieces[1:]):
                    days = (b.begin - a.begin) // 86_400_000
                    self.assertIn(days, (28, 29, 30, 31) if len(a.day) == 7 else (1,), (a.day, b.day))
                self.assertRegex(t.sha256, "^[0-9a-f]{64}$")
                for p in pieces:
                    self.assertRegex(p.sha256, "^[0-9a-f]{64}$")
                    self.assertGreater(p.size, 0)

    def test_the_minutes_made_of_trades(self):
        """102 minutes on three days, each day with its file of trades; nothing else needs one."""
        (source, (name, spans)), = fp.MADE_OF_TRADES.items()
        minutes = [m for a, b in spans for m in range(fp.ms(a), fp.ms(b) + 1, fp.MINUTE)]
        self.assertEqual((len(minutes), len(set(minutes)), minutes), (102, 102, sorted(minutes)))
        self.assertLessEqual({fp.ms(when) for when in fp.LAST_TRADE}, set(minutes))
        whole = next(t for t in fp.TARGETS if t.name == "ohlcv_ETH-USDT-USDT_1m.csv")
        trades = fp.trades_for(source, fp.ms(whole.first), fp.ms(whole.last))
        self.assertEqual([p.day for p in trades], ["2024-10-28", "2025-01-14", "2025-01-29"])
        self.assertEqual(sorted({a[:10] for a, _ in spans}), [p.day for p in trades])
        for t in fp.TARGETS:
            if t is not whole:
                self.assertEqual(fp.trades_for(t.source, fp.ms(t.first), fp.ms(t.last)), [], t.name)

    def test_a_small_file_loads_only_what_it_needs(self):
        need = {t.name: [p.day for p in fp.pieces_of(t.source, fp.ms(t.first), fp.ms(t.last))] for t in fp.TARGETS}
        self.assertEqual(need["corpus_ohlcv_ETH-USDT-USDT_1m_sample.csv"], ["2020-01"])
        self.assertEqual((need["ETHUSDT_15.csv"][0], len(need["ETHUSDT_15.csv"])), ("2024-10", 23))
        self.assertEqual(len(need["ohlcv_ETH-USDT-USDT_1m.csv"]), 80)

    def test_the_list_asks_nobody(self):
        out = io.StringIO()
        with mock.patch.object(fp.urllib.request, "urlopen", side_effect=AssertionError("asked")), contextlib.redirect_stdout(out):
            self.assertEqual(fp.main(["--list"]), 0)
        for t in fp.TARGETS:
            self.assertIn(t.name, out.getvalue())


if __name__ == "__main__":
    unittest.main()
