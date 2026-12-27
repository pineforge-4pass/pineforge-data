"""Exercise the real command with a stand-in for the compiled downloader."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from pineforge_data.cli import fetch

ARGS = ["BINANCE:MISTUSD", "1m", "2020-01-01", "-o", "daily.csv", "--append"]
MARKET = ["--market-file", "steps.json"]
STEPS = {
    "ticker": "MISTUSD", "type": "crypto", "timezone": "UTC", "session": "24x7",
    "basecurrency": "MIST", "currency": "USD", "mintick": 0.1, "mincontract": 0.01,
    "pointvalue": 1,
}


@pytest.fixture
def core(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake = Mock()
    fake.fetch.return_value = {
        "added": 1440, "changed": 1, "bars": 2880, "first_ms": 1609459200000,
        "last_ms": 1609631940000, "sha256": "bc" * 32, "file": "daily.csv",
        "market": {"tv": "MISTUSD", "base": "MIST", "quote": "USD", "kind": "spot"},
        "volume_unit": "base", "price_step": "0.1", "size_step": "0.01",
        "gaps": [], "missing_bars": 0, "notes": [], "terms": "example.org",
    }
    monkeypatch.setattr(fetch, "_compiled", lambda: fake)
    return fake


def test_incompatible_flags(core, capsys):
    Path("daily.csv").write_bytes(b"mine")
    with pytest.raises(SystemExit) as stop:
        fetch.main([*ARGS, "--overwrite"])
    said = capsys.readouterr()
    assert stop.value.code == 2 and not said.out
    assert "--overwrite" in said.err.split("error:")[-1] and "--append" in said.err
    assert Path("daily.csv").read_bytes() == b"mine"
    core.fetch.assert_not_called()


def test_result_and_request(core, capsys):
    assert fetch.main([*ARGS, "--json"]) == 0
    request = core.fetch.call_args.args[0]
    assert request["append"] is True and request["overwrite"] is False
    assert json.loads(capsys.readouterr().out) == core.fetch.return_value
    assert fetch.main(ARGS[:-1]) == 0
    assert "append" not in core.fetch.call_args.args[0]
    assert "added" not in capsys.readouterr().out


@pytest.mark.parametrize("key", ["added", "changed", "bars", "first_ms", "last_ms", "sha256"])
def test_incomplete_result(core, capsys, key):
    del core.fetch.return_value[key]
    assert fetch.main([*ARGS, *MARKET, "--json"]) == 2
    assert not capsys.readouterr().out and not Path("steps.json").exists()


def test_summary(core, capsys):
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert "1,440 bars added" in text and "1 bar changed" in text
    assert "2,880 bars of 1m" in text
    assert "from 2021-01-01 00:00 to 2021-01-02 23:59" in text
    core.fetch.return_value.update(added=0)
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert "1 bar changed" in text and "nothing new" not in text
    core.fetch.return_value.update(changed=0)
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert "nothing new since 2021-01-02 23:59 (UTC)" in text
    assert "file begins on 2021-01-01 00:00" in text


@pytest.mark.parametrize("as_json", [False, True])
def test_scheduled_append_has_no_progress(core, capsys, as_json):
    result = core.fetch.return_value
    result.update(missing_bars=3, gaps=[dict(a=1609462800000, b=1609462980000,
                                            count=3, kind="empty")])

    def download(request, adapter, progress):
        progress.resumed(1000, result["first_ms"] + 999 * 60_000)
        progress(dict(next_ms=result["last_ms"] + 60_000, bars=result["bars"]))
        return result

    core.fetch.side_effect = download
    assert fetch.main(ARGS + (["--json"] if as_json else [])) == 0
    said = capsys.readouterr()
    assert not said.err
    if as_json:
        assert json.loads(said.out) == result
    else:
        assert 1 <= len(said.out.splitlines()) <= 2
        assert "1,440 bars added" in said.out and "1 bar changed" in said.out
        assert "3" in said.out and "missing" in said.out
        assert "2021-01-02 23:59" in said.out and "%" not in said.out


def test_append_terminal_keeps_full_report(core, capsys, monkeypatch):
    monkeypatch.setattr(fetch.sys.stdout, "isatty", lambda: True)
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert "Price step 0.1" in text and "example.org" in text
    assert core.fetch.return_value["sha256"] in text


def test_market_steps(core):
    path = Path("steps.json")
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert json.loads(path.read_bytes()) == STEPS
    before = path.stat()
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns
    core.fetch.return_value.update(size_step="0.005")
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert json.loads(path.read_bytes()) == {**STEPS, "mincontract": 0.005}
    assert path.stat().st_ino != before.st_ino


@pytest.mark.parametrize("content", [
    "mine", "[]", json.dumps({**STEPS, "ticker": "OTHER"}),
    json.dumps({**STEPS, "memo": "mine"}), json.dumps({**STEPS, "mintick": True}),
    json.dumps(STEPS) + " " * 1_000_000, '{"ticker":"OTHER",' + json.dumps(STEPS)[1:],
])
def test_protect_other_files(core, content):
    path = Path("steps.json")
    path.write_text(content)
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert path.read_text() == content
    core.fetch.assert_not_called()


def test_hardlink(core):
    Path("mine").write_text(json.dumps(STEPS))
    Path("steps.json").hardlink_to("mine")
    assert fetch.main([*ARGS, *MARKET]) == 2
    core.fetch.assert_not_called()


def test_destination_changed_during_download(core):
    path = Path("steps.json")
    path.write_text(json.dumps(STEPS))

    def download(*args):
        path.write_text("mine")
        return core.fetch.return_value

    core.fetch.side_effect = download
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert path.read_text() == "mine"
