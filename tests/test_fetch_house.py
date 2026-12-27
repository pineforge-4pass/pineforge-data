"""Exercise the public callbacks without a network, native module or price files."""

import json
from types import ModuleType

import pytest

from pineforge_data.fetch._types import FetchError, Market, Page

ORIGIN = "https://example.org"
TINY = "0.00000000000000000000000000001"


def catalogue(url, body):
    data = json.loads(body)
    return [Market(**row) for row in data["rows"]], (
        url + "?after=" + data["cursor"] if data.get("cursor") else None
    )


def direct(market, size, start, stop):
    for opening in range(start, stop, 120000):
        yield Page(f"{ORIGIN}/{market.symbol}/{size}/{opening}", opening, min(opening+120000, stop))


def archive(market, size, start, stop):
    url = f"{ORIGIN}/{market.kind}/{size}/{start}-{stop}.zip"
    yield Page(url, start, stop, url + ".sum")


def check(status, headers, body):
    if status == 429:
        raise FetchError("wait", "Slow down", wait=float(headers["retry-after"]))
    if status == 451:
        raise FetchError("country", body.decode())
    if not 200 <= status < 300 or not body:
        raise FetchError("retry", f"Response {status} is not usable.")


@pytest.fixture
def source():
    module = ModuleType("example")
    vars(module).update(
        NAME="EXAMPLE", TITLE="ExAmple", SIZES={"1m": 60000, "1w": 604800000},
        WARNING="Native sizes only.",
        ANCHOR_MS={"1w": 345600000}, TERMS=ORIGIN + "/terms", QUIET=True,
        PER_MINUTE=90, CONCURRENCY=2, HOSTS=["example.org"],
        market_urls=lambda: [ORIGIN + "/list"], markets=catalogue,
        sizes_for=lambda m: ["1m"] if m.kind == "perpetual" else ["1m", "1w"],
        pages=direct, archive_pages=archive, check=check,
        tag=lambda market, page: market.kind + (":zip" if page.checksum_url else ":api"),
        layout=lambda q: {"format": "zip_csv" if q["tag"].endswith(":zip") else "json"},
    )
    return module


def listing(**edits):
    return {
        "symbol": "ICE-USD", "ticker": "ICEUSD.P", "base": "ICE", "quote": "USD",
        "kind": "perpetual", "price_step": TINY, "size_step": "0.001250", **edits,
    }


def test_paged_market_facts_and_independent_descriptions(source):
    from pineforge_data.fetch._house import House

    provider = House(source)
    description = provider.describe()
    assert description == {
        "name": "EXAMPLE", "title": "ExAmple", "sizes": {"1m": 60000, "1w": 604800000},
        "terms": ORIGIN + "/terms",
        "quiet": True, "volume_unit": "base", "per_minute": 90, "concurrency": 2,
        "hosts": ["example.org"], "notes": ["Native sizes only."], "anchor_ms": {"1w": 345600000},
    }
    description["sizes"].clear()
    assert provider.describe()["sizes"]["1m"] == 60000
    assert provider.notes("1m") == ["Native sizes only."]
    question, = provider.markets()
    assert question["url"] == ORIGIN + "/list"
    body = json.dumps({"rows": [listing(stop_ms=600000)], "cursor": "new"}).encode()
    page = provider.read_markets(question, {}, body)
    assert page["next"]["url"] == ORIGIN + "/list?after=new"
    assert page["items"] == [{
        "id": "ICE-USD", "tv": "ICEUSD.P", "base": "ICE", "quote": "USD", "kind": "perpetual",
        "price_step": TINY, "size_step": "0.001250", "first_ms": None, "end_ms": 600000,
        "volume_unit": "base", "sizes": ["1m"],
    }]
    assert provider.read_markets(page["next"], {}, b'{"rows":[]}') == {"items": [], "next": None}


@pytest.mark.parametrize("bad", [None, 0.01, "-1", "0", "NaN", "1_0", "Infinity"])
def test_steps_must_be_exact_positive_text(source, bad):
    from pineforge_data.fetch._house import House

    provider = House(source)
    for key in ("price_step", "size_step"):
        body = json.dumps({"rows": [listing(), listing(**{key: bad})]}).encode()
        with pytest.raises(FetchError, match="step"):
            provider.read_markets(provider.markets()[0], {}, body)


def test_archive_fallback_and_gap_recheck_cover_the_same_stretch(source):
    from pineforge_data.fetch._house import House

    provider = House(source)
    body = json.dumps({"rows": [listing()]}).encode()
    market, = provider.read_markets(provider.markets()[0], {}, body)["items"]
    saved, = provider.questions(market, "1m", 60000, 240000, False)
    assert saved["checksum_url"] == saved["url"] + ".sum"
    assert provider.layout(saved)["format"] == "zip_csv"
    direct_pages = list(provider.questions(market, "1m", 60000, 240000, True))
    assert saved["fallback"] == direct_pages
    assert [(p["a"], p["b"], p["tag"]) for p in direct_pages] == [
        (60000, 180000, "perpetual:api"), (180000, 240000, "perpetual:api"),
    ]
    assert provider.layout(direct_pages[0])["format"] == "json"
    with pytest.raises(FetchError):
        list(provider.questions(market, "1w", 0, 604800000, False))


def test_failures_and_request_identity_survive_translation(source):
    from pineforge_data.fetch._house import House

    def identity(question, body):
        if json.loads(body)["symbol"] != question["tag"]:
            raise FetchError("form", "Wrong symbol.")

    source.check_identity = identity
    provider = House(source)
    question = {"url": ORIGIN + "/prices", "tag": "SKY"}
    assert provider.classify(question, 200, {}, b'{"symbol":"SKY"}') == {"kind": "ok"}
    assert provider.classify(question, 200, {}, b'{"symbol":"INK"}')["kind"] == "format"
    assert provider.classify(question, 429, {"retry-after": "5.1"}, b"") == {
        "kind": "wait", "seconds": 6, "message": "Slow down",
    }
    assert provider.classify(question, 451, {}, b"Unavailable here") == {
        "kind": "region", "message": "Unavailable here",
    }
    assert provider.classify(question, 503, {}, b"")["kind"] == "retry"
