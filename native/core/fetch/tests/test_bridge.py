"""Exercise the actual extension, loading the cargo artifact before wheel packaging."""

import importlib.util
import io
import json
import os
import zipfile

import pytest


def load_core():
    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


core = load_core()
LAYOUT = dict(format="json", path=[], columns=[0, 3, 2, 1, 4, 5], unit="s", skip=0)


@pytest.mark.parametrize("fmt", ["json", "csv", "zip_csv"])
def test_indexed_width_applies_to_every_row_before_filtering(fmt):
    spec = dict(LAYOUT, format=fmt)
    first = [0, 1, 4, 2, 3, 7, 9, 0, 1, 2, 3, 0]
    second = [60, 6, 9, 7, 8, 1, 3, 4, 5, 6, 7, 0]

    def read(rows, layout):
        if fmt == "json":
            body = json.dumps(rows).encode()
        else:
            body = "".join(",".join(map(str, row)) + "\n" for row in rows).encode()
            if fmt == "zip_csv":
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w") as archive:
                    archive.writestr("rows.csv", body)
                body = stream.getvalue()
        return core.decode(body, layout, 0, 120000, 60000, 120000)

    expected = [[0, "2", "4", "1", "3", "7"], [60000, "7", "9", "6", "8", "1"]]
    assert read([first, second], dict(spec, width=12)) == expected
    assert read([first[:6], second[:6]], spec) == expected
    extended = [*second, 0]
    assert read([extended], dict(spec, width=12)) == expected[1:]
    assert read([first, extended], dict(spec, width=12)) == expected
    for bad in [second[:6], second[:7], second[:11]]:
        for rows in [[first, bad], [bad]]:
            with pytest.raises(core.FetchError) as exc:
                read(rows, dict(spec, width=12))
            assert exc.value.code == "format"
    for width in [True, -1, 0, 5, 12.0, "12", None]:
        with pytest.raises(core.FetchError):
            read([first], dict(spec, width=width))


def test_order_spelling_clock_and_boundaries():
    body = b"[[120,1,4,2,3,7],[60,9,13,10,11,2.00E-03],[0,6,10,7,8,3],[0,6,10,7,8.0,3]]"
    first = [0, "7", "10", "6", "8", "3"]
    second = [60000, "10", "13", "9", "11", "2.00E-03"]
    assert core.decode(body, LAYOUT, 0, 120000, 60000, 180000) == [first, second]
    assert core.decode(body, LAYOUT, 0, 120000, 60000, 119999) == [first]
    assert core.decode(body, LAYOUT, 60000, 120000, 60000, 120000) == [second]
    assert core.decode(b"[]", LAYOUT, 0, 120000, 60000, 120000) == []


@pytest.mark.parametrize("body", [
    b'{"error": "wait"}', b"[[0,1,3,2,2]]", b"[[1,1,3,2,2,0]]",
    b'[[0,1,3,2,"4e-",0]]', b"[[0,1,3,2,2,1],[0,1,3,2,2,1.00000000000000001]]",
])
def test_malformed_is_not_empty(body):
    with pytest.raises(core.FetchError) as raised:
        core.decode(body, LAYOUT, 0, 60000, 60000, 60000)
    error = raised.value
    assert error.code in {"format", "conflict"} and error.exit_code == 1
    assert error.details == {"a": 0, "b": 60000}
    assert error.message == str(error) and error.message


def test_prices_outside_the_range_and_negative_volume_are_data():
    body = b"[[0,1,3,2,4,-0.5],[60,0,3,-1.00,0,1]]"
    assert core.decode(body, LAYOUT, 0, 120000, 60000, 120000) == [
        [0, "2", "3", "1", "4", "-0.5"], [60000, "-1.00", "3", "0", "0", "1"],
    ]


@pytest.mark.parametrize("step", [0, True, 1.5, 2**64])
def test_bad_step_is_an_option_error(step):
    with pytest.raises(core.FetchError) as raised:
        core.decode(b"[]", LAYOUT, 0, 60000, step, 60000)
    assert (raised.value.code, raised.value.exit_code) == ("option", 2)


@pytest.mark.parametrize("url", [
    "http://data.example.org/list", "https://outside.example.org/",
    "https://somebody@data.example.org/list", "https://data.example.org:9876/list",
])
def test_market_urls_must_match_public_adapter_hosts(url):
    class Source:
        def describe(self):
            return {"hosts": ["data.example.org"], "per_minute": 20, "concurrency": 1}

        def markets(self):
            return [{"url": url, "tag": "markets"}]

    with pytest.raises(core.FetchError) as caught:
        core.markets(Source(), "BTC")
    assert caught.value.code == "format"
    assert "URL" in caught.value.message
