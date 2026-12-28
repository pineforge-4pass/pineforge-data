"""Exercise saved and newly settled ends over a private loopback catalogue clock."""
import importlib.util
import io
import json
import os
import zipfile
from email.utils import formatdate
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pineforge_data.cli import fetch as command
from pineforge_data.fetch import house

MINUTE = 60_000
OLD = 1_738_368_000_000  # A month boundary.
START = OLD - 301 * MINUTE
LATER = OLD + 10 * MINUTE


@pytest.fixture
def origin(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    return core, loopback


def test_a_bar_from_the_future_is_refused_with_a_way_out(monkeypatch, tmp_path, origin):
    core, loopback = origin
    adapter = house("COINBASE")
    monkeypatch.setattr(adapter.source, "HOSTS", ["localhost"])
    monkeypatch.setattr(adapter.source, "_PRODUCTS", "https://localhost/products")
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    path = tmp_path / "daily.csv"
    rows = "".join(f"{ms},2,5,1,4,1\n" for ms in (OLD, 4_070_908_800_000))
    path.write_text("timestamp,open,high,low,close,volume\n" + rows)
    old = path.read_bytes()
    req = dict(market="COINBASE:MISTUSD", size="1h", start_ms=OLD, end_ms=None,
               output=str(path), append=True, overwrite=False)
    with loopback.server({"/products": (200, [product])}), pytest.raises(core.FetchError) as bad:
        core.fetch(req, adapter)
    assert bad.value.exit_code == 2 and path.read_bytes() == old
    assert str(bad.value) == (
        f"{path} goes to 2099-01-01 00:00 (UTC) already, and that bar isn't over yet. It stays as "
        "it is. Take that row out, or load the file anew with --overwrite."
    )


@pytest.mark.parametrize("case", [
    "append", "resume", "stale", "wrong", "half", "shorter", "alias", "flags",
    "added", "changed", "torn", "grid",
])
def test_append(monkeypatch, tmp_path, origin, case):
    core, loopback = origin
    adapter = house("COINBASE")
    source = adapter.source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    replies = {"/products": (200, [product])}
    path = tmp_path / "daily.csv"
    header = b"timestamp,open,high,low,close,volume\n"
    hour = 3_600_000

    def stamp(i):
        return OLD + i * hour

    def line(i, close=4):
        return f"{stamp(i)},2,5,1,{close},{0 if i in (0, 32) else i+1}\n".encode()

    prefix = header + line(0) + line(22) + line(23)
    old = prefix + b"".join(line(i, 3 if i == 47 else 4)
                           for i in range(24, 48) if i not in (30, 41))
    if case == "torn":
        old = old[:-1]
    if case == "grid":
        old = old.replace(str(stamp(22)).encode(), str(stamp(22) + MINUTE).encode())
    path.write_bytes(old)
    req = dict(market="COINBASE:MISTUSD", size="1h", start_ms=stamp(-500),
               end_ms=stamp(47 if case == "shorter" else 355), output=str(path),
               append=True, overwrite=case == "flags")
    urls = []
    for a, b in [(24, 48), (48, 347), (347, 355)]:
        url = urlsplit(source._url("MIST-USD", hour, stamp(a), stamp(b)))
        urls.append(url.path + "?" + url.query)
        # The venue omitted 31, filled 30, revised 47 and has less volume at 33.
        # The half case matches only 10 (36 through 46 except 41) of 21 shared bars.
        replies[urls[-1]] = (200, [
            [stamp(i) // 1000, 1, 5, 2, 2 if case == "wrong" or (case == "half" and i < 36)
             else 4, 1 if i == 33 else 0 if i == 32 else i + 1]
            for i in range(a, b) if i not in (31, 41, 100)
        ])
    with loopback.server(replies) as calls:
        if case in ("flags", "shorter", "wrong", "half", "torn", "grid"):
            with pytest.raises(core.FetchError) as bad:
                core.fetch(req, adapter)
            assert bad.value.exit_code == 2 and path.read_bytes() == old
            assert calls == ([] if case == "flags" else ["/products"] + (
                [urls[0], urls[0]] if case in ("wrong", "half") else []))
            if case in ("wrong", "half"):
                assert "doesn't look like COINBASE:MISTUSD in 1h" in str(bad.value)
                # Nothing was traded in the hour of 32, so 21 of the 22 bars judge.
                same, are = ("only 10", "are") if case == "half" else ("none", "is")
                words = f"in 1h: {same} of its last 21 bars with a trade {are} what Coinbase has."
                assert words in str(bad.value)
            if case == "torn":
                assert "its last line has no line end, so it may be cut off" in str(bad.value)
            if case == "grid":
                assert "line 3 begins at 2025-02-01 22:01, and no bar of 1h does" in str(bad.value)
            if case == "shorter":
                assert str(bad.value).endswith("goes to 2025-02-02 23:00 (UTC) already, past the "
                                               "last day that you named. It stays as it is.")
            # An unaccepted market must not claim this file against the
            # corrected command or leave a half download behind.
            assert list(tmp_path.iterdir()) == [path]
            return
        if case != "append":
            def cut(update):
                if update["next_ms"] == stamp(347):
                    raise KeyboardInterrupt
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
            assert path.read_bytes() == old
            assert calls == ["/products", urls[0], urls[0], urls[1], urls[1]]
            calls.clear()
            if case in ("stale", "alias", "added", "changed"):
                part = tmp_path / "daily.csv.fetching"
                note = tmp_path / "daily.csv.fetching.json"
                if case == "alias":
                    part.rename(tmp_path / "saved")
                    part.hardlink_to(path)
                elif case == "stale":
                    path.write_bytes(old.replace(b",2,5,", b",3,5,", 1))
                else:
                    envelope = json.loads(note.read_bytes())
                    record = envelope["fetch_v1"]
                    record["checkpoint"][case] = 2**64 - 1
                    body = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
                    envelope["sha256"] = sha256(body).hexdigest()
                    note.write_text(json.dumps(envelope))
                saved = path.read_bytes(), part.read_bytes(), note.read_bytes()
                with pytest.raises(core.FetchError) as bad:
                    core.fetch(req, adapter)
                if case != "alias":
                    assert f"Move {part} and {note} away" in str(bad.value)
                if case == "stale":
                    assert f"{path} has changed since the last start was stopped. Move" in str(
                        bad.value)
                assert calls == ["/products"]
                assert (path.read_bytes(), part.read_bytes(), note.read_bytes()) == saved
                return
        updates = []
        result = core.fetch(req, adapter, updates.append)
        assert calls == (["/products", urls[2]] if case == "resume" else
                         ["/products", urls[0], urls[0], urls[1], urls[1], urls[2]])
        expected = prefix + b"".join(line(i) for i in range(24, 355) if i not in (41, 100))
        assert path.read_bytes() == expected and result["sha256"] == sha256(expected).hexdigest()
        assert (result["added"], result["changed"], result["bars"]) == (307, 1, 332)
        assert result["first_ms"] == OLD and result["last_ms"] == stamp(354)
        assert result["empty_bars"] == 0 and result["empty_runs"] == []
        assert result["missing_bars"] == 1 and result["gaps"] == []
        assert result["asked_from_ms"] == stamp(24) and result["append_start_ms"] == stamp(48)
        assert updates and all(u["asked_from_ms"] == stamp(24) and u["stop_ms"] == stamp(355)
                               for u in updates)


@pytest.mark.parametrize("case", [
    "resume", "json", "callback", "edited", "short", "lost", "damaged", "published-edit",
    "behind", "behind-edited",
])
def test_resume_words(monkeypatch, tmp_path, capsys, origin, case, coinbase_opening):
    core, loopback = origin
    adapter = house("COINBASE")
    source = adapter.source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    monkeypatch.setattr(command, "_compiled", lambda: core)
    monkeypatch.setattr(command, "house", lambda name: adapter)
    monkeypatch.chdir(tmp_path)
    now = OLD
    monkeypatch.setattr(loopback.Origin, "date_time_string",
                        lambda self: formatdate(now // 1000 + 35, usegmt=True))
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    start = OLD - 3 * MINUTE
    opening = coinbase_opening(start)
    replies = {"/products": (200, [product]), **opening}
    # The saved page ends with an empty minute. Its cursor isn't the last bar.
    for a, b in [(start, OLD), (OLD - MINUTE, OLD), (OLD, LATER), (start, LATER)]:
        url = urlsplit(source._url("MIST-USD", MINUTE, a, b))
        rows = [[t // 1000, 1, 5, 2, 4, 1] for t in range(a, b, MINUTE) if t != OLD - MINUTE]
        replies[url.path + "?" + url.query] = (200, rows)
    path = Path("mist.csv")
    part, note = Path("mist.csv.fetching"), Path("mist.csv.fetching.json")
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=start, end_ms=None, output=str(path))
    args = [req["market"], "1m", "2025-01-31T23:57Z", "-o", str(path)]

    def cut(update):
        assert update["next_ms"] == OLD
        raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        now = LATER
        calls.clear()
        if case.startswith("behind"):
            now = OLD - 2 * MINUTE
            if case == "behind-edited":
                part.write_bytes(b"x" + part.read_bytes()[1:])
            saved = part.read_bytes(), note.read_bytes()
            assert command.main(args) == 2
            said = capsys.readouterr()
            assert not said.out and calls == ["/products", *opening]
            assert (part.read_bytes(), note.read_bytes()) == saved and not path.exists()
            if case == "behind-edited":
                assert "was changed since. Move " in said.err and "clock" not in said.err
                return
            assert said.err == (
                "error: Coinbase's clock says 2025-01-31 23:58 (UTC), and what is here already "
                "goes up to 2025-02-01 00:00. Start the same command again in some minutes; "
                "what has come stays.\n"
            )
            now = LATER
            assert command.main(args) == 0
            assert command.main([*args[:-1], "fresh.csv"]) == 0
            assert path.read_bytes() == Path("fresh.csv").read_bytes()
            return
        if case in ("resume", "json", "callback"):
            if case == "callback":
                updates = []
                core.fetch(req, adapter, updates.append)
                assert len(updates) == 1 and updates[0]["next_ms"] == LATER
            else:
                assert command.main(args + (["--json"] if case == "json" else [])) == 0
                said = capsys.readouterr()
                if case == "json":
                    assert json.loads(said.out)["bars"] == 12 and "Going on" not in said.err
                else:
                    assert said.err.splitlines()[0] == (
                        "2 bars are here already, up to 2025-01-31 23:58 (UTC). "
                        "Going on from there."
                    )
                    assert said.err.count("Going on") == 1
            assert command.main([*args[:-1], "fresh.csv"]) == 0
            assert "Going on" not in capsys.readouterr().err
            assert path.read_bytes() == Path("fresh.csv").read_bytes()
            return
        reason = "This download can't safely go on."
        if case == "lost":
            note.rename("lost.json")
            reason = f"The note {note} for the half file {part} is missing."
        elif case == "damaged":
            note.write_bytes(b"{")
        elif case == "published-edit":
            envelope = json.loads(note.read_bytes())
            record = envelope["fetch_v1"]
            record["publishing"] = True
            data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
            envelope["sha256"] = sha256(data).hexdigest()
            note.write_text(json.dumps(envelope))
            part.rename(path)
            path.write_bytes(b"x" + path.read_bytes()[1:])
        else:
            data = part.read_bytes()
            part.write_bytes(data[:-1] if case == "short" else b"x" + data[1:])
            reason = "The half file mist.csv.fetching was changed since."
        saved = {p: p.read_bytes() for p in tmp_path.iterdir()}
        assert command.main(args) == 2
        assert capsys.readouterr().err == (
            f"error: {reason} Move {part} and {note} away, then start again.\n"
        )
        assert calls == (["/products"] if case == "damaged" else ["/products", *opening])
        assert {p: p.read_bytes() for p in tmp_path.iterdir()} == saved


@pytest.mark.parametrize("case", [
    "first", "last", "twice", "published", "ended", "named", "quiet", "rollback", "unverified",
    "behind-partial", "behind-plan",
])
def test_resume_end(monkeypatch, tmp_path, origin, case, coinbase_opening):
    core, loopback = origin
    adapter = house("COINBASE")
    source = adapter.source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    now = OLD

    def clock(handler, timestamp=None):
        return formatdate(now // 1000 + 35, usegmt=True)

    monkeypatch.setattr(loopback.Origin, "date_time_string", clock)
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    opening = coinbase_opening(START)
    replies = {"/products": (200, [product]), **opening}
    retired = OLD - MINUTE
    if case == "ended":
        listing = adapter.read_markets

        def ended(*args):
            result = listing(*args)
            result["items"][0]["end_ms"] = retired
            return result

        monkeypatch.setattr(adapter, "read_markets", ended)
    path = tmp_path / "download.csv"
    part = tmp_path / "download.csv.fetching"
    note = tmp_path / "download.csv.fetching.json"
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=START,
               end_ms=OLD if case == "named" else None, output=str(path))
    gap = OLD + 4 * MINUTE if case == "quiet" else None
    for a in (START, START + 299 * MINUTE, OLD):
        for b in (START + 299 * MINUTE, retired, OLD, LATER):
            if not a < b <= a + 299 * MINUTE:
                continue
            url = urlsplit(source._url("MIST-USD", MINUTE, a, b))
            rows = [[t // 1000, 1, 5, 2, 4, (t - START) // MINUTE + 1]
                    for t in range(a, b, MINUTE) if t != gap]
            replies[url.path + "?" + url.query] = (200, rows)

    def cut(update):
        if case in ("first", "behind-partial", "behind-plan") or update["next_ms"] == (
            retired if case == "ended" else OLD
        ):
            raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        assert not path.exists()
        original = part.read_bytes(), note.read_bytes()
        envelope = json.loads(original[1])
        record = envelope["fetch_v1"]
        assert record["checkpoint"]["end_ms"] == OLD
        assert record["checkpoint"]["plan_complete"] == (case not in (
            "first", "behind-partial", "behind-plan"
        ))
        if case.startswith("behind-"):
            calls.clear()
            now = OLD - (4 if case == "behind-partial" else 1) * MINUTE
            with pytest.raises(core.FetchError) as refusal:
                core.fetch(req, adapter)
            assert refusal.value.exit_code == 2
            expected = ("23:56 (UTC), and what is here already goes up to 23:58."
                        if case == "behind-partial" else
                        "23:59 (UTC), and the saved end is 2025-02-01 00:00.")
            assert expected in str(refusal.value) and "Move " not in str(refusal.value)
            assert calls == ["/products", *opening]
            assert (part.read_bytes(), note.read_bytes()) == original
        # A clock correction moves the settled minute back, but the saved close has passed.
        now = OLD - 10_000 if case == "rollback" else LATER
        if case == "twice":
            def interrupt(*args):
                raise KeyboardInterrupt

            with monkeypatch.context() as patch:
                patch.setattr(adapter, "questions", interrupt)
                with pytest.raises(KeyboardInterrupt):
                    core.fetch(req, adapter)
            assert (part.read_bytes(), note.read_bytes()) == original
        calls.clear()

        def progress(update):
            assert update["next_ms"] > START

        def unexpected_resume(*args):
            pytest.fail("No continuation for an unverified or published download")

        if case in ("published", "unverified"):
            progress.resumed = unexpected_resume
            if case == "published":
                record["publishing"] = True
            else:
                record["checkpoint"]["plan_complete"] = False
            digest = sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
            envelope["sha256"] = digest.hexdigest()
            note.write_bytes(json.dumps(envelope).encode())
            if case == "unverified":
                saved = note.read_bytes()
                with pytest.raises(core.FetchError, match="can't safely go on"):
                    core.fetch(req, adapter, progress)
                assert calls == ["/products", *opening] and not path.exists()
                assert (part.read_bytes(), note.read_bytes()) == (original[0], saved)
                return
            part.rename(path)
            before = path.stat()
        result = core.fetch(req, adapter, progress)
        assert not part.exists() and not note.exists()
        if case in ("published", "rollback"):
            assert calls == ["/products", *opening] and path.read_bytes() == original[0]
            if case == "published":
                after = path.stat()
                assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
            assert result["end_ms"] == OLD
            return
        fresh = tmp_path / "fresh.csv"
        other = core.fetch(dict(req, output=str(fresh)), adapter)
        assert result["end_ms"] == (OLD if case == "named" else LATER)
        assert result["bars"] == (301 if case == "named" else 300 if case == "ended"
                                  else 310 if case == "quiet" else 311)
        assert result["missing_bars"] == (11 if case == "ended" else int(case == "quiet"))
        for field in ("end_ms", "stop_ms", "bars", "missing_bars", "gaps", "sha256"):
            assert result[field] == other[field]
        assert path.read_bytes() == fresh.read_bytes()


def test_resume_across_archives(monkeypatch, tmp_path, origin):
    core, loopback = origin
    adapter = house("BINANCE")
    source = adapter.source
    spot, perp = "https://localhost/api/v3/", "https://localhost/fapi/v1/"
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_SPOT", spot)
    monkeypatch.setattr(source, "_PERP", perp)
    monkeypatch.setattr(source, "_FILES", "https://localhost/data/")
    monkeypatch.setattr(source, "_KLINES", {"spot": spot + "klines", "perpetual": perp + "klines"})
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    item = dict(symbol="MISTUSD", baseAsset="MIST", quoteAsset="USD", status="TRADING",
                isSpotTradingAllowed=True, filters=[dict(filterType="PRICE_FILTER", tickSize="1"),
                                                   dict(filterType="LOT_SIZE", stepSize="1")])
    start = OLD - 11 * MINUTE
    cut_at = OLD - MINUTE
    now = cut_at

    def clock(handler, timestamp=None):
        return formatdate(now // 1000 + 35, usegmt=True)

    monkeypatch.setattr(loopback.Origin, "date_time_string", clock)
    rows = [[t, "3", "5", "1", "4", str(i + 1), t + MINUTE - 1, "4", 1, "1", "4", "0"]
            for i, t in enumerate(range(start, LATER, MINUTE))]
    monthly = "/data/spot/monthly/klines/MISTUSD/1m/MISTUSD-1m-2025-"
    jan, feb = monthly + "01.zip", monthly + "02.zip"
    base = "/api/v3/klines?symbol=MISTUSD&interval=1m&startTime="
    replies = {
        "/api/v3/exchangeInfo": (200, {"symbols": [item]}),
        "/fapi/v1/exchangeInfo": (200, {"symbols": []}),
        base + "0&limit=1": (200, rows[:1]), jan: (404, {}), feb: (404, {}),
    }
    for a, b in [(start, cut_at), (cut_at, OLD), (start, OLD), (OLD, LATER), (cut_at, LATER)]:
        page = f"{base}{a}&endTime={b - 1}&limit={(b - a) // MINUTE}"
        replies[page] = 200, [row for row in rows if a <= row[0] < b]

    binary = {}
    get = loopback.Origin.do_GET

    def serve(handler):
        if handler.path not in binary:
            return get(handler)
        handler.server.calls.append(handler.path)
        body = binary[handler.path]
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "resumed.csv"
    fresh = tmp_path / "fresh.csv"
    req = dict(market="BINANCE:MISTUSD", size="1m", start_ms=start, end_ms=None, output=str(path))

    def cut(update):
        assert update["next_ms"] == cut_at
        raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        assert jan in calls and not path.exists()
        calls.clear()
        now = LATER
        # January's archive is published between the two invocations.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr(Path(jan).stem + ".csv", "".join(
                ",".join(map(str, row)) + "\n" for row in rows if row[0] < OLD
            ))
        binary[jan] = buf.getvalue()
        digest = sha256(binary[jan]).hexdigest()
        binary[jan + ".CHECKSUM"] = f"{digest}  {Path(jan).name}\n".encode()
        result = core.fetch(req, adapter)
        assert result["end_ms"] == LATER
        assert jan + ".CHECKSUM" in calls and feb in calls
        other = core.fetch(dict(req, output=str(fresh)), adapter)
        daily = tmp_path / "daily.csv"
        core.fetch(dict(req, output=str(daily), end_ms=cut_at), adapter)
        calls.clear()
        appended = core.fetch(dict(req, output=str(daily), append=True), adapter)
        assert jan + ".CHECKSUM" in calls and feb in calls
        assert daily.read_bytes() == fresh.read_bytes()
        assert appended["added"] == (LATER - cut_at) // MINUTE
        assert appended["changed"] == 0
    assert result["bars"] == len(rows)
    for field in ("end_ms", "stop_ms", "bars", "missing_bars", "gaps", "sha256"):
        assert result[field] == other[field]
    assert path.read_bytes() == fresh.read_bytes()
