"""Exercise the real command with a stand-in for the compiled downloader."""

import json
import re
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
        "asked_from_ms": 1609485600000, "append_start_ms": 1609545600000,
        "market": {"tv": "MISTUSD", "base": "MIST", "quote": "USD", "kind": "spot"},
        "volume_unit": "base", "price_step": "0.1", "size_step": "0.01",
        "gaps": [], "missing_bars": 0, "notes": [], "terms": "example.org",
    }
    monkeypatch.setattr(fetch, "_compiled", lambda: fake)
    monkeypatch.setattr(fetch, "_now", lambda: 1609677296789)
    return fake


WHEN = "2021-01-03 12:34 (UTC) "  # in front of what a run says in a log, and of nothing on a screen


@pytest.mark.parametrize("append", [False, True])
def test_percent_counts_only_the_days_asked_for(core, capsys, monkeypatch, append):
    monkeypatch.setattr(fetch.sys.stderr, "isatty", lambda: True)

    def download(request, adapter, progress):
        progress(dict(asked_from_ms=fetch._moment("2025-01-01"),
                      stop_ms=fetch._moment("2025-01-11"),
                      next_ms=fetch._moment("2025-01-02"), bars=1440))
        return core.fetch.return_value

    core.fetch.side_effect = download
    args = ["BINANCE:MISTUSD", "1m", "2017-01-01", "2025-01-11"]
    assert fetch.main(args + (["--append"] if append else [])) == 0
    assert "2025-01-02: 1,440 bars, 10 %" in capsys.readouterr().err


def test_the_line_that_renews_itself_goes_away_without_a_code(capsys, monkeypatch):
    """The older console of Windows shows such codes as letters."""
    monkeypatch.setattr(fetch.sys.stderr, "isatty", lambda: True)
    seconds = iter(range(0, 1000, 20))
    monkeypatch.setattr(fetch, "monotonic", lambda: next(seconds))
    day = 86_400_000
    progress = fetch._Progress(0, 10 * day, show_resume=True)
    for days in (2, 9, 10):
        progress(dict(next_ms=days * day, bars=days * 1440))
    progress.close()
    said = capsys.readouterr().err
    assert "\x1b" not in said and ", a minute left\r1970-01-11: 14,400 bars, 100 %  " in said
    screen = ""
    for part in said.split("\r"):
        screen = part + screen[len(part):]
    assert not screen.strip()


def test_incompatible_flags(core, capsys):
    Path("daily.csv").write_bytes(b"mine")
    with pytest.raises(SystemExit) as stop:
        fetch.main([*ARGS, "--overwrite"])
    said = capsys.readouterr()
    assert stop.value.code == 2 and not said.out
    assert "--overwrite" in said.err.split("error:")[-1] and "--append" in said.err
    assert Path("daily.csv").read_bytes() == b"mine"
    core.fetch.assert_not_called()


def test_the_guides_lines_for_every_day_can_be_typed():
    guide = (Path(__file__).parents[1] / "docs/fetch.md").read_text(encoding="utf-8")
    part = guide.split("## The same file, every day\n")[1].split("\n## ")[0]
    by_hand, = re.findall(r"^pineforge-fetch (.*)$", part, re.M)
    cron, = re.findall(
        r"^\d+ \d+ \* \* \* cd \S+ && \.venv/bin/pineforge-fetch (.*) >> fetch\.log 2>&1$",
        part, re.M,
    )
    # The folder stands by itself, so a blank in its name does no harm.
    windows, = re.findall(
        r'^\$a = New-ScheduledTaskAction -Execute cmd -Argument "/c \.venv\\Scripts\\'
        r'pineforge-fetch\.exe (.*) >> fetch\.log 2>&1" -WorkingDirectory "C:\\my prices"\n'
        r"Register-ScheduledTask btc-prices -Action \$a -Trigger "
        r"\(New-ScheduledTaskTrigger -Daily -At \d\d:\d\d\) -Force$",  # good for a second time, too
        part, re.M,
    )
    assert "%" not in cron  # cron makes a new line of it
    typed = [fetch.build_parser().parse_args(line.split()) for line in (by_hand, cron, windows)]
    for args in typed:
        assert (args.market, args.size, args.end) == ("BINANCE:BTCUSDT.P", "1m", None)
        assert args.append and args.start == typed[0].start and not args.overwrite


def test_append_help():
    text = " ".join(fetch.build_parser().format_help().split())
    assert ("--append add what is new to the end of the file; "
            "if there is none yet, load it whole") in text


@pytest.mark.parametrize("mode", ["append", "overwrite"])
def test_conflict_names_saved_option(core, capsys, mode):
    class Conflict(Exception):
        code = "lock"
        exit_code = 2

    core.FetchError = Conflict
    request = dict(market="BINANCE:OTHER", size="1m", start_ms=0, end_ms=None)
    request[mode] = True
    owner = json.dumps({"request": request})
    core.fetch.side_effect = Conflict(f"conflict: download started by {owner}")
    assert fetch.main(ARGS) == 2
    assert f"BINANCE:OTHER 1m, 1970-01-01 to now --{mode}." in capsys.readouterr().err


def test_result_and_request(core, capsys):
    assert fetch.main([*ARGS, "--json"]) == 0
    request = core.fetch.call_args.args[0]
    assert request["append"] is True and request["overwrite"] is False
    result = json.loads(capsys.readouterr().out)
    assert result["asked_from_ms"] == 1609485600000
    assert result == {k: v for k, v in core.fetch.return_value.items() if k != "append_start_ms"}
    assert fetch.main(ARGS[:-1]) == 0
    assert "append" not in core.fetch.call_args.args[0]
    assert "added" not in capsys.readouterr().out


@pytest.mark.parametrize("key", [
    "added", "changed", "bars", "first_ms", "last_ms", "sha256", "asked_from_ms",
])
def test_incomplete_result(core, capsys, key):
    del core.fetch.return_value[key]
    assert fetch.main([*ARGS, *MARKET, "--json"]) == 2
    assert not capsys.readouterr().out and not Path("steps.json").exists()


@pytest.mark.parametrize("terminal", [False, True])
def test_summary(core, capsys, monkeypatch, terminal):
    monkeypatch.setattr(fetch.sys.stdout, "isatty", lambda: terminal)
    when = "" if terminal else WHEN
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert text.startswith(f"{when}daily.csv: 1,440 bars added.")
    # Only the end was asked for again, so it can't speak for the whole file.
    assert "Nothing is missing" not in text
    assert "1 bar that was there is different at Binance now, and the file has the new one." in text
    assert "2,880 bars of 1m" in text
    assert "from 2021-01-01 00:00 to 2021-01-02 23:59" in text
    # The first day asked for may lie before the market's own. A log says that every day.
    assert ("If the market is older than this file, load the file anew with --overwrite: "
            "--append adds only at its end." in text) == terminal
    assert ("--overwrite" in text) == terminal
    assert "Price step" not in text and "example.org" not in text
    assert f"sha256 {core.fetch.return_value['sha256']}" in text
    core.fetch.return_value.update(added=0, changed=3)
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    assert ("3 bars that were there are different at Binance now, "
            "and the file has the new ones.") in text
    assert "nothing new" not in text
    core.fetch.return_value.update(changed=0, notes=["clock note"], missing_bars=2)
    assert fetch.main(ARGS) == 0
    said = capsys.readouterr()
    assert said.out == f"{when}daily.csv: nothing new since 2021-01-02 23:59 (UTC).\n"
    assert not said.err


@pytest.mark.parametrize("terminal", [False, True])
def test_an_error_in_a_log_says_when(core, capsys, monkeypatch, terminal):
    class Silent(Exception):
        code = "retry"
        exit_code = 1

    monkeypatch.setattr(fetch.sys.stderr, "isatty", lambda: terminal)
    when = "" if terminal else WHEN
    core.FetchError = Silent
    core.fetch.side_effect = Silent("FetchError: Binance doesn't answer")
    assert fetch.main(ARGS) == 1
    assert capsys.readouterr().err == f"{when}error: Binance doesn't answer.\n"
    Path("steps.json").write_text("mine")
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert capsys.readouterr().err.startswith(f"{when}error: steps.json isn't a matching")


def test_unchanged_does_not_repeat_alignment_note(core, capsys):
    core.fetch.return_value.update(added=0, changed=0)
    assert fetch.main([*ARGS[:2], "2020-01-01T00:00:30Z", *ARGS[3:]]) == 0
    said = capsys.readouterr()
    assert said.out == f"{WHEN}daily.csv: nothing new since 2021-01-02 23:59 (UTC).\n"
    assert not said.err


@pytest.mark.parametrize("as_json", [False, True])
def test_scheduled_append_has_no_progress(core, capsys, as_json):
    result = core.fetch.return_value
    result.update(missing_bars=3, gaps=[dict(a=1609545600000, b=1609545780000,
                                            count=3, kind="empty")],
                  empty_runs=[[1609545840000, 2]])

    def download(request, adapter, progress):
        progress.resumed(1000, result["first_ms"] + 999 * 60_000)
        progress(dict(next_ms=result["last_ms"] + 60_000, bars=result["bars"]))
        return result

    core.fetch.side_effect = download
    assert fetch.main(ARGS + (["--json"] if as_json else [])) == 0
    said = capsys.readouterr()
    assert not said.err
    if as_json:
        assert json.loads(said.out) == {k: v for k, v in result.items() if k != "append_start_ms"}
    else:
        assert 1 <= len(said.out.splitlines()) <= 2
        assert "1,440 bars added" in said.out and "1 bar that was there" in said.out
        assert "3 bars are missing" in said.out and "2021-01-02 00:00 to 00:02" in said.out
        assert "2021-01-02 00:04 to 00:05" in said.out and result["sha256"] in said.out
        assert "2021-01-02 23:59" in said.out and "%" not in said.out


@pytest.mark.parametrize("terminal", [True, False])
def test_first_download_keeps_full_report(core, capsys, monkeypatch, terminal):
    monkeypatch.setattr(fetch.sys.stdout, "isatty", lambda: terminal)
    del core.fetch.return_value["append_start_ms"]
    core.fetch.return_value.update(added=2880, changed=0)
    assert fetch.main(ARGS) == 0
    text = capsys.readouterr().out
    when = "" if terminal else WHEN
    assert text.startswith(f"{when}daily.csv: 2,880 bars of 1m, BINANCE:MISTUSD")
    assert "Nothing is missing." in text
    assert "Price step 0.1" in text and "example.org" in text
    assert "--overwrite" not in text and "added" not in text
    assert core.fetch.return_value["sha256"] in text


def test_market_steps(core, capsys):
    path = Path("steps.json")
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert json.loads(path.read_bytes()) == STEPS
    before = path.stat()
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns
    capsys.readouterr()
    core.fetch.return_value.update(size_step="0.005", price_step="0.01", added=0, changed=0)
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert json.loads(path.read_bytes()) == {**STEPS, "mincontract": 0.005, "mintick": 0.01}
    assert path.stat().st_ino != before.st_ino
    text = capsys.readouterr().out
    assert "steps.json has Binance's new price step, 0.01 in place of 0.1." in text
    assert "steps.json has Binance's new size step, 0.005 in place of 0.01." in text


def test_a_finer_step_written_by_hand_stays(core, capsys):
    path = Path("steps.json")
    path.write_text(json.dumps({**STEPS, "mintick": 0.001}))
    before = path.read_bytes(), path.stat().st_mtime_ns
    for price, size in (("0.1", "0.01"), ("1", "0.1")):  # today's steps, and coarser ones later
        core.fetch.return_value.update(price_step=price, size_step=size)
        assert fetch.main([*ARGS, *MARKET]) == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    said = capsys.readouterr()
    assert " step" not in said.out and not said.err


@pytest.mark.parametrize("typed", ["mistusd", "MIST-USD", "Mist-Usd"])
def test_the_same_line_works_every_day_however_the_market_is_typed(core, capsys, typed):
    """The exchange's own name and small letters are good for the first day, so for the next."""
    line = [f"BINANCE:{typed}", *ARGS[1:], *MARKET]
    for _ in range(3):
        assert fetch.main(line) == 0
        assert json.loads(Path("steps.json").read_bytes()) == STEPS
    assert not capsys.readouterr().err


@pytest.mark.parametrize("content", [
    "mine", "[]", json.dumps({**STEPS, "ticker": 7}),
    json.dumps({**STEPS, "memo": "mine"}), json.dumps({**STEPS, "mintick": True}),
    json.dumps(STEPS) + " " * 1_000_000, '{"ticker":"OTHER",' + json.dumps(STEPS)[1:],
])
def test_protect_other_files(core, content):
    path = Path("steps.json")
    path.write_text(content)
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert path.read_text() == content
    core.fetch.assert_not_called()


def test_the_market_file_of_another_market_stays_as_it_is(core, capsys):
    """Only the exchange's list says what a typed name stands for: so it is known behind it."""
    path = Path("steps.json")
    path.write_text(json.dumps({**STEPS, "ticker": "OTHER"}))
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert capsys.readouterr().err == (
        f"{WHEN}error: daily.csv is ready, but steps.json has changed or belongs to another "
        "market. Name another one.\n"
    )


def test_hardlink(core, capsys):
    Path("mine").write_text(json.dumps(STEPS))
    Path("steps.json").hardlink_to("mine")
    core.fetch.return_value.update(size_step="0.005")
    assert fetch.main([*ARGS, *MARKET]) == 0
    assert json.loads(Path("steps.json").read_bytes()) == {**STEPS, "mincontract": 0.005}
    assert Path("mine").read_text() == json.dumps(STEPS)
    text = capsys.readouterr().out
    assert "steps.json has Binance's new size step, 0.005 in place of 0.01." in text


def test_destination_changed_during_download(core, capsys):
    path = Path("steps.json")
    path.write_text(json.dumps(STEPS))

    def download(*args):
        path.write_text("mine")
        return core.fetch.return_value

    core.fetch.side_effect = download
    assert fetch.main([*ARGS, *MARKET]) == 2
    assert path.read_text() == "mine"
    said = capsys.readouterr()
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\d \d\d:\d\d \(UTC\) error: daily\.csv is ready, but steps\.json .*\.\n",
        said.err,
    )
    assert "new price step" not in said.out and "stand above" not in said.err
