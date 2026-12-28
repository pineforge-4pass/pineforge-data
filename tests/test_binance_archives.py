"""Public archive questions, their exact alternative ranges and refusal boundaries."""

import hashlib
from datetime import UTC, datetime
from io import BytesIO
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest

from pineforge_data.fetch import FetchError, binance, house
from pineforge_data.fetch._types import Market, Page

MINUTE = 60_000
DAY = 1440 * MINUTE
BINANCE = house("BINANCE")


def utc(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()) * 1000


def pair(kind):
    return {
        "id": "CLOUDUSDT", "tv": "CLOUDUSDT" + (".P" if kind == "perpetual" else ""),
        "kind": kind, "base": "CLOUD", "quote": "USDT", "price_step": "0.01",
        "size_step": "1", "volume_unit": "base", "first_ms": None, "end_ms": None,
    }


@pytest.mark.parametrize(("kind", "path"), [("spot", "spot"), ("perpetual", "futures/um")])
def test_archive_across_year_with_exact_rest_fallback_and_recheck(kind, path):
    first, middle, last = map(utc, ["2024-12-31", "2025-01-01", "2025-02-01"])
    root = f"https://data.binance.vision/data/{path}"
    market = pair(kind)
    questions = list(BINANCE.questions(market, "1m", first, last + MINUTE, False))
    head, month, tail = questions
    assert (head["a"], head["b"]) == (first, middle)
    assert head["fallback"] == list(BINANCE.questions(market, "1m", first, middle, True))
    assert head["url"] == root + "/monthly/klines/CLOUDUSDT/1m/CLOUDUSDT-1m-2024-12.zip"
    assert (month["a"], month["b"], tail["a"], tail["b"]) == (middle, last, last, last + MINUTE)
    assert month["url"] == root + "/monthly/klines/CLOUDUSDT/1m/CLOUDUSDT-1m-2025-01.zip"
    assert tail["url"] == root + "/monthly/klines/CLOUDUSDT/1m/CLOUDUSDT-1m-2025-02.zip"
    assert tail["fallback"] == list(BINANCE.questions(market, "1m", last, last + MINUTE, True))
    assert month["checksum_url"] == month["url"] + ".CHECKSUM"
    assert BINANCE.layout(month) == {
        "format": "zip_csv", "path": [], "columns": [0, 1, 2, 3, 4, 5],
        "unit": "auto", "skip": "auto", "width": 12, "witness": "end",
        "header": ["open_time", "open", "high", "low", "close", "volume"],
    }
    left, right = month["a"], month["b"]
    wire = list(BINANCE.questions(market, "1m", left, right, True))
    assert wire == month["fallback"]
    for part in wire:
        assert part["a"] == left and "checksum_url" not in part
        assert BINANCE.layout(part)["width"] == 12
        query = parse_qs(urlsplit(part["url"]).query)
        assert int(query["startTime"][0]) == left
        assert int(query["endTime"][0]) == part["b"] - 1
        assert 0 < part["b"] - left <= 1000 * MINUTE
        left = part["b"]
    assert left == right
    assert list(BINANCE.questions(market, "1m", middle, last + MINUTE, False)) == [month, tail]


def test_leap_month_restart_midday_and_short_gap_use_only_requested_bars():
    market = pair("spot")
    start, stop = utc("2024-02-01"), utc("2024-03-01")
    month, = BINANCE.questions(market, "1h", start, stop, False)
    assert month["url"].endswith("/CLOUDUSDT-1h-2024-02.zip")
    edge = stop - DAY
    split = edge - 3_600_000
    initial, = BINANCE.questions(market, "1h", split, stop, False)
    assert (initial["a"], initial["b"], initial["url"]) == (split, stop, month["url"])
    assert BINANCE.layout(initial)["format"] == "zip_csv"
    assert initial["fallback"] == list(BINANCE.questions(market, "1h", split, stop, True))
    retry, = BINANCE.questions(market, "1h", edge, stop, True)
    assert (retry["a"], retry["b"]) == (edge, stop)
    assert "fallback" not in retry


def test_sign_in_page_instead_of_data():
    first = utc("2025-01-01")
    archive, = BINANCE.questions(pair("spot"), "1m", first, first + MINUTE, False)
    for question in (archive, {**archive, "url": archive["checksum_url"]},
                     archive["fallback"][0], {"tag": "markets"}):
        page = b" \n<!DOCTYPE html><HTML>Hotel</HTML>"
        error = BINANCE.classify(question, 200, {}, page)
        assert error["kind"] == "format" and "sign in first?" in error["message"]
        assert "sign in" not in BINANCE.classify(question, 200, {}, b"broken")["message"]
    with pytest.raises(FetchError, match="sign in first"):
        binance.markets(binance.market_urls()[0], b"<html>Hotel</html>")


def test_only_an_absent_zip_may_select_another_download():
    start = utc("2025-04-01")
    archive, = BINANCE.questions(pair("spot"), "1d", start, utc("2025-05-01"), False)
    assert BINANCE.classify(archive, 404, {}, b"No such key")["kind"] == "missing"
    assert BINANCE.classify(archive, 503, {}, b"Unavailable")["kind"] == "retry"
    assert BINANCE.classify(archive, 451, {}, b"Location restricted")["kind"] == "region"
    assert BINANCE.classify(archive, 200, {}, b"<html>error</html>")["kind"] == "format"
    assert BINANCE.classify(archive, 429, {"retry-after": "500"}, b"")["seconds"] == 500
    checksum = {**archive, "url": archive["checksum_url"]}
    assert BINANCE.classify(checksum, 404, {}, b"missing")["kind"] == "format"
    assert BINANCE.classify(checksum, 200, {}, b"garbled")["kind"] == "format"
    with pytest.raises(FetchError):
        BINANCE.layout({**archive, "url": archive["url"].replace("CLOUD", "RAIN")})


def test_archive_and_checksum_envelopes_are_bound_to_the_calendar_month():
    left, right = utc("2025-05-01"), utc("2025-06-01")
    archive, = BINANCE.questions(pair("spot"), "1m", left, right, False)
    name = archive["url"].rsplit("/", 1)[1]
    stream = BytesIO()
    with ZipFile(stream, "w") as bundle:
        bundle.writestr(name.replace(".zip", ".csv"), f"{left * 1000},1,3,1,2,5\n")
    data = stream.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    body = f"{digest}  {name}\n".encode()
    checksum = {**archive, "url": archive["checksum_url"]}
    assert BINANCE.classify(archive, 200, {}, data)["kind"] == "ok"
    assert BINANCE.classify(checksum, 200, {}, body)["kind"] == "ok"
    wrong_name = body.replace(b"05.zip", b"04.zip")
    assert BINANCE.classify(checksum, 200, {}, wrong_name)["kind"] == "format"
    for question, content in ((archive, data), (checksum, body)):
        short = {**question, "b": right - DAY}
        assert BINANCE.classify(short, 200, {}, content)["kind"] == "ok"
        for bad in ({"a": left - MINUTE}, {"b": right + MINUTE}, {"b": right - 1}):
            assert BINANCE.classify({**question, **bad}, 200, {}, content)["kind"] == "format"


def test_seconds_use_daily_files_even_for_one_second_at_each_end():
    market = pair("spot")
    start, stop = utc("2024-12-31"), utc("2025-01-02")
    before, first, second, after = BINANCE.questions(
        market, "1s", start - 1000, stop + 1000, False
    )
    for item, day, left in [(before, "2024-12-30", start - 1000), (after, "2025-01-02", stop)]:
        assert item["url"].endswith(f"/daily/klines/CLOUDUSDT/1s/CLOUDUSDT-1s-{day}.zip")
        assert item["fallback"] == list(BINANCE.questions(market, "1s", left, left + 1000, True))
        assert BINANCE.layout(item)["format"] == "zip_csv"
    for item, day, left in [(first, "2024-12-31", start), (second, "2025-01-01", start + DAY)]:
        name = f"CLOUDUSDT-1s-{day}.zip"
        url = "https://data.binance.vision/data/spot/daily/klines/CLOUDUSDT/1s/" + name
        assert (item["a"], item["b"], item["url"]) == (left, left + DAY, url)
        assert item["checksum_url"] == url + ".CHECKSUM"
        assert BINANCE.layout(item)["format"] == "zip_csv"
        assert BINANCE.classify(item, 404, {}, b"")["kind"] == "missing"
        checksum = {**item, "url": item["checksum_url"]}
        assert BINANCE.classify(checksum, 404, {}, b"")["kind"] == "format"
        data = BytesIO()
        with ZipFile(data, "w") as bundle:
            bundle.writestr(name.replace(".zip", ".csv"), f"{left},1,2,1,2,3,4,5,6,7,8,9\n")
        content = data.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        assert BINANCE.classify(item, 200, {}, content)["kind"] == "ok"
        body = f"{digest}  {name}\n".encode()
        assert BINANCE.classify(checksum, 200, {}, body)["kind"] == "ok"
        wire = item["fallback"]
        assert len(wire) == 87
        assert wire == list(BINANCE.questions(market, "1s", left, left + DAY, True))
        assert wire[0]["a"] == left and wire[-1]["b"] == left + DAY
        assert all(p["b"] == q["a"] for p, q in pairwise(wire))
        assert all("fallback" not in p and "interval=1s" in p["url"] for p in wire)


@pytest.mark.parametrize("size", ["1m", "15m", "1h", "1d"])
def test_partial_perpetual_months_have_their_own_exact_fallback(size):
    market = pair("perpetual")
    start, seam, end = map(utc, ["2024-03-20", "2024-04-01", "2024-04-10"])
    if size in ("1m", "15m"):
        start += 15 * MINUTE
        end -= 30 * MINUTE
    march, april = BINANCE.questions(market, size, start, end, False)
    for item, month, a, b in [(march, "03", start, seam), (april, "04", seam, end)]:
        assert (item["a"], item["b"]) == (a, b)
        assert item["url"].endswith(f"/{size}/CLOUDUSDT-{size}-2024-{month}.zip")
        assert item["checksum_url"] == item["url"] + ".CHECKSUM"
        assert BINANCE.layout(item)["format"] == "zip_csv"
        assert BINANCE.classify(item, 404, {}, b"")["kind"] == "missing"
        checksum = {**item, "url": item["checksum_url"]}
        assert BINANCE.classify(checksum, 404, {}, b"")["kind"] == "format"
        wire = item["fallback"]
        assert wire == list(BINANCE.questions(market, size, a, b, True))
        assert wire[0]["a"] == a and wire[-1]["b"] == b
        assert all(p["b"] == q["a"] for p, q in pairwise(wire))
        assert all(BINANCE.layout(p)["format"] == "json" for p in wire)


@pytest.mark.parametrize("kind", ["spot", "perpetual"])
@pytest.mark.parametrize("size", ["3d", "1w"])
def test_no_bars_longer_than_a_day(kind, size):
    # Binance counts three-day bars from each market's own first day: those of BTCUSDT.P open two
    # days beside those of LITUSDT.P. And its week of 9 December 2019 in ETHUSDT.P shows other
    # prices and another volume than the seven days in it.
    monday = 4 * DAY
    with pytest.raises(FetchError, match=f"{size} is unavailable"):
        next(BINANCE.questions(pair(kind), size, monday, monday + 21 * DAY, True))
    assert max(BINANCE.describe()["sizes"].values()) == DAY


@pytest.mark.parametrize(("period", "size", "date", "end"), [
    ("monthly", "1s", "2024-12", "2025-01-01"),
    ("daily", "1m", "2024-12-01", "2024-12-02"),
    ("daily", "1s", "2024-12-02", "2024-12-02"),
    ("daily", "1s", "2024-12-01", "2024-12-03"),
])
def test_archive_period_date_and_range_must_agree(period, size, date, end):
    url = f"https://data.binance.vision/data/spot/{period}/klines/CLOUDUSDT/{size}/"
    url += f"CLOUDUSDT-{size}-{date}.zip"
    a, b = utc("2024-12-01"), utc(end)
    market = Market("CLOUDUSDT", "CLOUDUSDT", "CLOUD", "USDT", "spot")
    with pytest.raises(FetchError):
        binance.tag(market, Page(url, a, b, url + ".CHECKSUM"))
    item = dict(url=url, checksum_url=url + ".CHECKSUM", a=a, b=b, tag="archive:spot:CLOUDUSDT")
    with pytest.raises(FetchError):
        BINANCE.layout(item)
    assert BINANCE.classify(item, 404, {}, b"")["kind"] == "format"
