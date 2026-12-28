"""A run started by the clock at the end of a bar gets that bar, and gets it whole."""

import asyncio
import signal
import sys
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from pineforge_data import CcxtProvider
from pineforge_data.cli import backtest

SECOND = 1_000
HOUR = 3_600 * SECOND
ENDED = int(datetime.fromisoformat("2026-12-28T00:00+00:00").timestamp()) * SECOND
FINAL, EARLY = [10.0, 12.0, 9.0, 11.0, 5.0], [10.0, 10.5, 9.0, 10.5, 1.0]


class Exchange:
    """Adds trades to a bar until eleven seconds behind its end."""

    id = "made"
    has: Mapping[str, object] = {"fetchOHLCV": True}

    def __init__(self, now: int, step: int) -> None:
        self.now, self.step = now, step

    def milliseconds(self) -> int:
        return self.now

    def parse_timeframe(self, _timeframe: str) -> float:
        return self.step / SECOND

    async def load_markets(self, *_args: object) -> Mapping[str, Mapping[str, object]]:
        market = {"id": "BTCUSDT", "symbol": "BTC/USDT", "base": "BTC", "quote": "USDT"}
        return {"BTC/USDT": {**market, "type": "spot", "precision": {"price": 0.01}}}

    async def fetch_ohlcv(
        self, _symbol: str, _timeframe: str, since: int, limit: int, _params: Mapping[str, object]
    ) -> Sequence[Sequence[object]]:
        first = ENDED - 100 * self.step
        times = [time for time in range(first, self.now + 1, self.step) if time >= since]
        final = self.now - self.step - 11 * SECOND
        return [[time, *(FINAL if time <= final else EARLY)] for time in times[:limit]]


@pytest.fixture
def started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Any:
    pine = tmp_path / "strategy.pine"
    pine.write_text('//@version=6\nstrategy("X")\n', encoding="utf-8")
    received: list[Any] = []

    def capture(_runtime: object, _pine: str, bars: list[Any], **_more: object) -> dict[str, Any]:
        received.extend(bars)
        return {"runtime": {}, "backtest": {}}

    def start(
        timeframe: str, step: int, seconds: int, end: int, *, back: int = 10, late: int = 0
    ) -> tuple[list[Any], float, str]:
        exchange = Exchange(ENDED + seconds * SECOND, step)
        slept: list[float] = []

        async def sleep(wait: float) -> None:
            assert not slept, "it waits a second time"
            slept.append(wait)
            exchange.now += round(wait * SECOND) + late * SECOND

        monkeypatch.setattr(asyncio, "sleep", sleep)
        monkeypatch.setattr(
            backtest, "create_provider", lambda *_, **__: CcxtProvider("made", exchange=exchange)
        )
        monkeypatch.setattr(backtest.DockerBacktestRuntime, "run", capture)
        monkeypatch.delenv("PINEFORGE_SERVER_URL", raising=False)
        received.clear()
        words = f"--provider ccxt --venue made --symbol BTC/USDT --timeframe {timeframe}"
        times = ["--start", str(ENDED - back * step), "--end", str(end)]
        assert backtest.main([*words.split(), *times, "--pine", str(pine)]) == 0
        return list(received), sum(slept), capsys.readouterr().err

    return start


@pytest.mark.parametrize(("timeframe", "step"), [("4h", 4 * HOUR), ("1d", 24 * HOUR)])
@pytest.mark.parametrize("seconds", [0, 5, 29, 30])
@pytest.mark.parametrize("ahead", [False, True])
def test_the_bar_that_has_just_ended_is_there_and_whole(
    started: Any, timeframe: str, step: int, seconds: int, ahead: bool
) -> None:
    end = ENDED + (100 * step if ahead else seconds * SECOND)
    bars, slept, said = started(timeframe, step, seconds, end)

    assert [bar.timestamp_ms for bar in bars] == [ENDED - n * step for n in range(10, 0, -1)]
    assert {(bar.close, bar.volume) for bar in bars} == {(11.0, 5.0)}
    waiting = 30 - seconds
    assert 0 <= slept - waiting < 1  # a timer can end a little early
    line = f"Waiting {waiting} second{'s' * (waiting > 1)}: the exchange can still add trades to"
    assert said.count("Waiting") == said.count(line) == (waiting > 0)
    assert "just ended" not in said and "no bars came" not in said


@pytest.mark.parametrize(("timeframe", "step"), [("1s", 1), ("15s", 15), ("30s", 30)])
@pytest.mark.parametrize("ahead", [False, True])
def test_bars_shorter_than_the_wait_end_with_the_last_final_one(
    started: Any, timeframe: str, step: int, ahead: bool
) -> None:
    end = ENDED + 7 * SECOND + (3_600 * SECOND if ahead else 0)
    bars, slept, said = started(timeframe, step * SECOND, 7, end, back=60)

    last = (ENDED + 7 * SECOND - 30 * SECOND) // (step * SECOND) * step * SECOND - step * SECOND
    assert bars[-1].timestamp_ms == last
    assert {(bar.close, bar.volume) for bar in bars} == {(11.0, 5.0)}
    assert (slept, "Waiting" in said, "just ended" in said) == (0, False, False)


def test_another_bar_that_ends_in_the_meantime_is_not_waited_for(started: Any) -> None:
    """The computer slept, or the exchange took its time: one wait, never a second."""

    bars, slept, said = started("1m", 60 * SECOND, 5, ENDED + 86_400 * SECOND, late=40)

    assert [bar.timestamp_ms for bar in bars] == [ENDED - n * 60 * SECOND for n in range(10, 0, -1)]
    assert {(bar.close, bar.volume) for bar in bars} == {(11.0, 5.0)}
    assert 25 <= slept < 26 and said.count("Waiting") == 1


def test_an_end_further_back_waits_for_nothing(started: Any) -> None:
    bars, slept, said = started("4h", 4 * HOUR, 5, ENDED - 4 * HOUR)

    assert [bar.timestamp_ms for bar in bars] == [ENDED - n * 4 * HOUR for n in range(10, 1, -1)]
    assert (slept, "Waiting" in said) == (0, False)


@pytest.fixture
def heard() -> Iterator[None]:
    """What a shell starts with & ignores Ctrl-C, and so does everything that it starts itself."""

    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    hook = sys.excepthook
    yield
    sys.excepthook = hook
    signal.signal(signal.SIGINT, before)


@pytest.mark.usefixtures("heard")
@pytest.mark.parametrize(
    "moment",
    ["it starts", "it waits for the newest bar", "the strategy runs", "the report is written"],
)
def test_ctrl_c_ends_a_run_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], moment: str
) -> None:
    pine, report = tmp_path / "strategy.pine", tmp_path / "report.json"
    pine.write_text('//@version=6\nstrategy("X")\n', encoding="utf-8")
    waits, sleep = moment == "it waits for the newest bar", asyncio.sleep
    written = moment == "the report is written"
    exchange = Exchange(ENDED + (5 if waits else 31) * SECOND, 60 * SECOND)

    async def pressed_while_it_waits(_wait: float) -> None:
        signal.raise_signal(signal.SIGINT)
        await sleep(60)

    def run(*_: object, **__: object) -> dict[str, Any]:
        if not written:
            signal.raise_signal(signal.SIGINT)
        return {"runtime": {}, "backtest": {}}

    monkeypatch.setattr(asyncio, "sleep", pressed_while_it_waits)
    if moment == "it starts":
        monkeypatch.setattr(backtest, "build_parser", lambda: signal.raise_signal(signal.SIGINT))
    monkeypatch.setattr(
        backtest, "create_provider", lambda *_, **__: CcxtProvider("made", exchange=exchange)
    )
    monkeypatch.setattr(backtest.DockerBacktestRuntime, "run", run)
    monkeypatch.setattr(backtest, "_say_result", lambda *_: signal.raise_signal(signal.SIGINT))
    monkeypatch.delenv("PINEFORGE_SERVER_URL", raising=False)
    words = "--provider ccxt --venue made --symbol BTC/USDT --timeframe 1m"
    times = ["--start", str(ENDED - 600 * SECOND), "--end", str(ENDED + 600 * SECOND)]
    files = ["--pine", str(pine), "--output", str(report)]
    with pytest.raises(KeyboardInterrupt):
        backtest.main([*words.split(), *times, *files])

    printed, said = capsys.readouterr()
    assert said.splitlines()[-1] == ("stopped." if written else "stopped. No report was written.")
    assert said.count("stopped.") == 1
    assert "Traceback" not in said
    assert said.startswith("Waiting 25 seconds") == waits
    assert not printed and report.exists() == written
