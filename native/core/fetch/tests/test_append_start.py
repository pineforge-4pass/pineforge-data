"""First downloads can switch modes; an append must still own its original file."""
import importlib.util
import json
import os
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pineforge_data.fetch import house

HEADER = b"timestamp,open,high,low,close,volume\n"
START = 1_738_368_000_000
MINUTE = 60_000
END = 315


def stamp(i):
    return START + i * MINUTE


def csv(stop):
    # The last minute on page one is quiet. Its cursor is past the last row.
    return HEADER + b"".join(
        f"{stamp(i)},2,5,1,4,{i + 1}\n".encode() for i in range(stop) if i != 298
    )


@pytest.mark.parametrize("case", [
    "header", "header-cut", "header-edited", "header-gone",
    "plain-to-append", "append-to-plain", "existing-to-plain", "edited-at-work", "gone-at-work",
])
def test_append_start(monkeypatch, tmp_path, coinbase_opening, case):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("COINBASE")
    source = adapter.source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    opening = coinbase_opening(START)
    replies = {"/products": (200, [product]), **opening}
    pages = {}
    for a, b in [(0, 299), (298, 299), (299, END), (0, 10), (10, 309), (309, END),
                 (0, 11), (11, 310), (310, END)]:
        url = urlsplit(source._url("MIST-USD", MINUTE, stamp(a), stamp(b)))
        pages[a] = url.path + "?" + url.query
        replies[pages[a]] = (200, [
            [stamp(i) // 1000, 1, 5, 2, 4, i + 1] for i in range(a, b) if i != 298
        ])

    path = tmp_path / "daily.csv"
    part = tmp_path / "daily.csv.fetching"
    note = tmp_path / "daily.csv.fetching.json"
    fresh = tmp_path / "fresh.csv"
    plain = dict(market="COINBASE:MISTUSD", size="1m", start_ms=START,
                 end_ms=stamp(END), output=str(path))
    append = dict(plain, append=True)
    existing = case == "existing-to-plain" or case.endswith("at-work")
    original = csv(10) if existing else HEADER if case.startswith("header") else None
    if original is not None:
        path.write_bytes(original)
    cursor = 309 if existing else 299

    def cut(update):
        assert (update["next_ms"], update["bars"]) == (stamp(cursor), cursor - 1)
        raise KeyboardInterrupt

    def someone_else(update):
        if case == "gone-at-work":
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(csv(11))

    with loopback.server(replies) as calls:
        if case.endswith("at-work"):
            theirs = csv(11) if case == "edited-at-work" else None
            again = ("has changed since the last start was stopped" if theirs else
                     "was there when the last start was stopped, and now it is gone")
            for words in ("was changed while this command was at work", again):
                with pytest.raises(core.FetchError) as refusal:
                    core.fetch(append, adapter, someone_else)
                # Not a stop that the same command could go on from.
                assert (refusal.value.code, refusal.value.exit_code) == ("option", 2)
                assert str(refusal.value).endswith(
                    f"{path} {words}. Move {part} and {note} away, then start again."
                )
                assert (path.read_bytes() if path.exists() else None) == theirs
            part.unlink()
            note.unlink()
            calls.clear()
            core.fetch(append, adapter)
            assert path.read_bytes() == csv(END)
            return
        if case != "header":
            with pytest.raises(KeyboardInterrupt):
                core.fetch(plain if case == "plain-to-append" else append, adapter, cut)
            assert (path.read_bytes() if path.exists() else None) == original
            assert part.read_bytes() == csv(cursor)
            checkpoint = json.loads(note.read_bytes())["fetch_v1"]["checkpoint"]
            assert checkpoint["next_ms"] == stamp(cursor)
            assert checkpoint["bars"] == cursor - 1 and checkpoint["missing_bars"] == 1
            calls.clear()
            if case in ("header-edited", "header-gone", "existing-to-plain"):
                if case == "header-edited":
                    path.write_bytes(csv(1))
                if case == "header-gone":
                    path.rename(tmp_path / "moved.csv")
                saved = {p: p.read_bytes() for p in tmp_path.iterdir()}
                with pytest.raises(core.FetchError) as refusal:
                    core.fetch(plain if existing else append, adapter)
                assert refusal.value.exit_code == 2
                assert refusal.value.code == ("lock" if existing else "option")
                assert calls == ["/products"]
                assert {p: p.read_bytes() for p in tmp_path.iterdir()} == saved
                if not existing:
                    what = ("has changed since the last start was stopped"
                            if case == "header-edited" else
                            "was there when the last start was stopped, and now it is gone")
                    assert f"{path} {what}. Move" in str(refusal.value)
                    return
                calls.clear()

        retry = plain if case == "append-to-plain" else append
        result = core.fetch(retry, adapter)
        if case != "header":
            assert calls == ["/products", *([] if existing else opening), pages[cursor]]
        assert not part.exists() and not note.exists()
        other = core.fetch(dict(plain, output=str(fresh)), adapter)
        expected = csv(END)
        assert path.read_bytes() == fresh.read_bytes() == expected
        assert result["sha256"] == other["sha256"] == sha256(expected).hexdigest()
        assert result["first_ms"] == START and result["last_ms"] == stamp(END - 1)
        assert result["next_ms"] == result["end_ms"] == stamp(END)
        assert (result["bars"], result["missing_bars"], result["gaps"]) == (END - 1, 1, [])
        if retry is append:
            assert (result["added"], result["changed"]) == (END - 1 - (10 if existing else 0), 0)
        else:
            assert "added" not in result and "changed" not in result
