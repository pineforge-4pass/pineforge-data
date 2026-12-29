"""Check the copyable guide, its manual bar, and the example trade stream offline."""

import csv
import json
import re
import runpy
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import redirect_stdout
from io import StringIO
from itertools import accumulate, islice
from pathlib import Path
from typing import Any
from unittest.mock import call, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "live-own-stream.md"
EXAMPLE = ROOT / "examples" / "own-stream"
KEPT = Path("sent.jsonl")


def _run_options(page: str, *, piped: bool = False) -> dict[str, str]:
    prefix = "python3 my_feed.py | " if piped else ""
    pattern = rf"^```sh\n{re.escape(prefix)}(pineforge-live run .*?)^```$"
    (command,) = re.findall(pattern, page, re.M | re.S)
    executable, action, *arguments = shlex.split(command.replace("\\\n", ""))
    assert (executable, action) == ("pineforge-live", "run")
    options: dict[str, str] = {}
    facts = []
    args = iter(arguments)
    for arg in args:
        if arg == "--syminfo":
            facts.append(next(args))
        else:
            key, equals, value = arg.partition("=")
            assert key not in options, f"duplicate option: {key}"
            options[key] = value if equals else next(args)
    assert sorted(facts) == ["currency=USD", "mincontract=1", "mintick=1", "pointvalue=1"]
    assert options == {
        "--strategy": "strategy.so",
        "--warmup": "warmup.csv",
        "--input-tf": "1",
        "--script-tf": "1",
        "--mode": "ticks",
        "--symbol": "MADE:WAVE",
        "--timezone": "UTC",
        "--session": "24x7",
        "--ledger": "stream.sqlite" if piped else "live.sqlite",
        "--feed": "-",
        **({} if piped else {"--report-jsonl": "delta"}),
    }
    return options


def test_build_and_stream_commands() -> None:
    page = GUIDE.read_text(encoding="utf-8")
    assert "build.py" not in page and not (EXAMPLE / "build.py").exists()
    shell = "".join(re.findall(r"^```sh\n(.*?)^```$", page, re.M | re.S))
    # The image builds into an empty folder alone, so a second build needs a new one.
    build = r"""library=$(mktemp -d) &&
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/observe.pine:/in/strategy.pine:ro" \
  -v "$PWD/warmup.csv:/in/ohlcv.csv:ro" \
  -v "$library:/library" \
  -e PINEFORGE_BUILD_ONLY=1 -e PINEFORGE_WORK_DIR=/library \
  ghcr.io/pineforge-4pass/pineforge-release:2.0.2 &&
cp "$library/strategy.so" strategy.so
"""
    assert build in shell
    _run_options(page, piped=True)


def _observed(start: int, period: int, messages: list[dict[str, Any]]) -> str | None:
    prices = []
    volume = 0
    previous = start
    for index, message in enumerate(messages, 1):
        ts = message["ts"]
        assert type(ts) is int and ts >= previous
        previous = ts
        if message["type"] == "time":
            assert set(message) == {"type", "ts"} and index == len(messages)
            if ts < start + period:
                return None
            assert ts == start + period
            values = prices[0], max(prices), min(prices), prices[-1], volume
            return f"[INFO] OBSERVED {start} " + "/".join(map(str, values))
        assert set(message) == {"type", "ts", "seq", "price", "qty"}
        assert message["type"] == "tick" and ts < start + period
        assert type(message["seq"]) is int and message["seq"] == index
        assert all(type(message[k]) is int and message[k] > 0 for k in ("price", "qty"))
        prices.append(message["price"])
        volume += message["qty"]
    return None


def test_own_stream_command_and_confirmed_bar() -> None:
    page = GUIDE.read_text(encoding="utf-8")
    options = _run_options(page)
    for language, filename in (
        ("pine", "observe.pine"),
        ("csv", "warmup.csv"),
        ("python", "my_feed.py"),
    ):
        (sample,) = re.findall(rf"^```{language}\n(.*?)^```$", page, re.M | re.S)
        assert sample == (EXAMPLE / filename).read_text(encoding="utf-8")
    period = int(options["--input-tf"]) * 60_000
    with (EXAMPLE / options["--warmup"]).open(encoding="utf-8", newline="") as stream:
        header, warmup = csv.reader(stream)
    assert header == ["timestamp", "open", "high", "low", "close", "volume"]
    timestamp, opening, high, low, close, volume = map(int, warmup)
    assert timestamp % period == 0 and volume >= 0
    assert 0 < low <= min(opening, close) <= max(opening, close) <= high
    start = timestamp + period

    (feed,) = re.findall(r"^```jsonl\n(.*?)^```$", page, re.M | re.S)
    assert feed == (EXAMPLE / "runner.jsonl").read_text(encoding="utf-8")
    messages = [json.loads(line) for line in feed.splitlines()]
    assert len(messages) == 5 and messages[0]["ts"] == start
    observed = _observed(start, period, messages)
    assert observed is not None
    outputs = re.findall(r"^```text\n(.*?)^```$", page, re.M | re.S)
    assert [
        line
        for block in outputs
        for line in block.splitlines()
        if line.startswith("[INFO] OBSERVED ")
    ] == [observed]

    *ticks, proof = messages
    assert _observed(start, period, ticks) is None
    assert _observed(start, period, [*ticks, dict(proof, ts=proof["ts"] - 1)]) is None
    changed = [
        dict(tick, price=price, qty=i)
        for i, (tick, price) in enumerate(zip(ticks, [30, 20, 90, 40], strict=True), 1)
    ]
    assert _observed(start, period, [*changed, proof]) == f"[INFO] OBSERVED {start} 30/90/20/40/10"


Trade = tuple[int, int | None, int | None]


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pytest.importorskip("fcntl", reason="the runner is for Linux")
    shutil.copy(EXAMPLE / "warmup.csv", tmp_path)
    monkeypatch.chdir(tmp_path)  # the program keeps its lines in the folder that it runs in
    with patch("time.sleep", side_effect=AssertionError("feed started on import")):
        return runpy.run_path(str(EXAMPLE / "my_feed.py"))


def _feed(program: dict[str, Any], *trades: Trade) -> str:
    """What goes out for a source that has these trades."""

    def source(start: int) -> Iterator[Trade]:
        yield from (trade for trade in trades if trade[0] >= start)

    with KEPT.open("a+") as sent, redirect_stdout(StringIO()) as output:
        program["feed"](source, sent)
    return output.getvalue()


def _tick(ts: int, seq: int, price: float, qty: float | None) -> dict[str, Any]:
    return {"type": "tick", "ts": ts, "seq": seq, "price": price, "qty": qty}


@pytest.mark.parametrize("last,bar,first", [(660_000, 1, 720_000), (1_800_000, 5, 2_100_000)])
def test_the_program_begins_behind_the_warmup(
    program: dict[str, Any], last: int, bar: int, first: int,
) -> None:
    Path("warmup.csv").write_text(f"timestamp,open\n0,41\n{last},41,45,40,43,7\n")
    program["feed"].__globals__["BAR"] = bar * program["MINUTE"]
    asked = []
    with KEPT.open("a+") as sent:
        program["feed"](lambda start: iter(asked.append(start) or []), sent)
    assert asked == [first]


def test_invented_trades_follow_source_time(program: dict[str, Any]) -> None:
    with patch("time.sleep") as sleep:
        rows = list(islice(program["trades"](720_000), 121))
        # A source is asked from the last trade that went out, and that one comes again.
        assert next(program["trades"](rows[60][0])) == rows[60]
    assert [ts for ts, _, _ in rows] == list(range(720_000, 780_001, 500))
    assert all(price > 0 and qty > 0 for _, price, qty in rows)
    assert sleep.call_args_list == [call(0.5)] * 120


def test_each_line_goes_out_and_is_kept_at_once(program: dict[str, Any]) -> None:
    output = StringIO()
    flushed: list[tuple[int, str]] = []
    with (
        KEPT.open("a+") as sent,
        redirect_stdout(output),
        patch.object(output, "flush", lambda: flushed.append(
            (output.tell(), KEPT.read_text() if output.tell() else ""))),
    ):
        program["feed"](lambda start: iter(
            [(720_000, 19, 4), (779_999, 23, 7), (780_000, 13, 1), (840_123, 41, 6)]), sent)
    lines = output.getvalue().splitlines(keepends=True)
    assert all(line.endswith("\n") for line in lines)
    assert [size for size, _ in flushed] == [0, *accumulate(map(len, lines))]
    # A line is on the disk before the runner sees it.
    assert all(kept == output.getvalue()[:size] for size, kept in flushed)
    assert [json.loads(line) for line in lines] == [
        _tick(720_000, 1, 19, 4), _tick(779_999, 2, 23, 7),
        {"type": "time", "ts": 780_000}, _tick(780_000, 3, 13, 1),
        {"type": "time", "ts": 840_000}, _tick(840_123, 4, 41, 6),
    ]


def test_minutes_without_a_trade_are_over_too(program: dict[str, Any]) -> None:
    sent = _feed(program, (720_000, 19, 4), (965_000, 23, 7), (966_000, 24, 1))
    assert [json.loads(line) for line in sent.splitlines()] == [
        _tick(720_000, 1, 19, 4), {"type": "time", "ts": 960_000},
        _tick(965_000, 2, 23, 7), _tick(966_000, 3, 24, 1),
    ]


def test_a_source_can_say_that_everything_up_to_the_bell_has_come(program: dict[str, Any]) -> None:
    sent = _feed(
        program, (720_000, 19, 4), (780_000, None, None), (780_500, 23, 7), (781_000, None, None),
        (965_500, None, None), (965_600, 24, 1),
    )
    assert [json.loads(line) for line in sent.splitlines()] == [
        _tick(720_000, 1, 19, 4), {"type": "time", "ts": 780_000}, _tick(780_500, 2, 23, 7),
        {"type": "time", "ts": 960_000}, _tick(965_600, 3, 24, 1),
    ]


def test_wherever_it_stops_the_next_start_sends_the_same_lines(program: dict[str, Any]) -> None:
    trades: list[Trade] = [
        (720_000, 19, 4), (720_000, 19, 4), (720_000, 20, 1), (779_000, 23, 7),
        (781_000, 13, 1), (781_000, 13, 1), (781_000, 14, 2), (840_000, None, None),
        (966_000, 15, 3), (967_000, 16, 1),
    ]
    whole = _feed(program, *trades)
    # Nine trades, and the ends of the minutes before 780000, 840000 and 960000.
    assert whole.count("\n") == 9 + 3 and KEPT.read_text() == whole
    for stopped in range(len(whole) + 1):  # also between two trades of the same millisecond
        KEPT.write_text(whole[:stopped])
        assert _feed(program, *trades) == whole and KEPT.read_text() == whole


def test_the_program_ends_without_a_word_when_the_runner_has_stopped(
    program: dict[str, Any],
) -> None:
    command = [sys.executable, program["__file__"]]
    feed = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert feed.stdout is not None and feed.stderr is not None
    first = feed.stdout.readline()
    # The same command in a second window leaves the lines of the first one alone.
    second = subprocess.run(command, capture_output=True, timeout=20)
    assert (second.returncode, second.stdout) == (1, b"")
    assert second.stderr == b"my_feed.py is already running in this folder\n"
    feed.stdout.close()
    assert feed.stderr.read() == b"" and feed.wait(timeout=20) == 0
    assert KEPT.read_bytes().startswith(first) and KEPT.read_bytes().count(first) == 1


@pytest.mark.parametrize("odd,words", [
    ((720_499, 42, 1), "backwards"), ((779_999, 42, 1), "backwards"),
    ((780_100, 42, -1), "below 0"),
    ((780_100, float("nan"), 1), "not JSON"), ((780_100, 42, float("inf")), "not JSON"),
])
def test_what_the_runner_would_refuse_is_not_kept(
    program: dict[str, Any], odd: Any, words: str,
) -> None:
    good: list[Trade] = [(720_000, 51, 8), (720_500, 60, 2), (780_000, None, None)]
    with pytest.raises(ValueError, match=words):
        _feed(program, *good, odd)  # the second one comes too late for the bell
    lines = [json.loads(line) for line in KEPT.read_text().splitlines()]
    expected = [_tick(720_000, 1, 51, 8), _tick(720_500, 2, 60, 2), {"type": "time", "ts": 780_000}]
    assert lines == expected
    # Once the source is mended, the same command goes on.
    sent = _feed(program, *good, (780_100, 42, 1))
    assert [json.loads(line) for line in sent.splitlines()] == [
        *expected, _tick(780_100, 3, 42, 1),
    ]


def test_a_trade_at_zero_is_left_out_wherever_it_stops(program: dict[str, Any]) -> None:
    # In front of a real trade of the same millisecond it must not pass for that one after a stop.
    trades: list[Trade] = [
        (720_000, 19, 4), (720_500, 0, 9), (720_500, 21, 2), (720_500, -3, 9), (721_000, 22, 1),
    ]
    whole = _feed(program, *trades)
    assert [json.loads(line) for line in whole.splitlines()] == [
        _tick(720_000, 1, 19, 4), _tick(720_500, 2, 21, 2), _tick(721_000, 3, 22, 1),
    ]
    for stopped in range(len(whole) + 1):
        KEPT.write_text(whole[:stopped])
        assert _feed(program, *trades) == whole


def test_numbers_that_come_as_text_go_out_as_numbers(program: dict[str, Any]) -> None:
    rows: list[Any] = [("720000", "0.1", "3"), (720_500.75, "43.5", None), (720_501, 44, 0)]
    with KEPT.open("a+") as sent, redirect_stdout(StringIO()) as output:
        program["feed"](lambda start: iter(rows), sent)
    lines = [json.loads(line) for line in output.getvalue().splitlines()]
    assert lines == [
        _tick(720_000, 1, 0.1, 3), _tick(720_500, 2, 43.5, None), _tick(720_501, 3, 44, 0),
    ]
    assert all(type(line["ts"]) is int for line in lines)
