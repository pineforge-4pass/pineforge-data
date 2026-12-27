"""Files saved by Windows editors and shells, up to the backtest runtime boundary."""

import codecs
from pathlib import Path
from typing import Any

import pytest

from pineforge_data.cli import backtest

FILES = {
    "--provider-config": ("bars.json", '{"path":"prices.csv"}\n'),
    "--strategy-params": ("params.json", '{"Length":17}\n'),
    "--syminfo": ("market.json", '{"mintick":0.125}\n'),
    "--pine": ("strategy.pine", '//@version=6\nstrategy("台北")\n'),
}


@pytest.fixture
def received(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def capture(self: object, pine: str, bars: list[Any], **kwargs: Any) -> dict[str, Any]:
        calls.append({"pine": pine, "bars": bars, **kwargs})
        return {"runtime": {}, "backtest": {}}

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PINEFORGE_SERVER_URL", raising=False)
    monkeypatch.setattr(backtest.DockerBacktestRuntime, "run", capture)
    Path("prices.csv").write_bytes(b"timestamp,open,high,low,close,volume\n0,1,3,1,2,10\n")
    for name, text in FILES.values():
        Path(name).write_bytes(text.encode())
    return calls


def run(*more: str) -> int:
    args = "--provider csv --venue file --symbol X --timeframe 1m --start 0 --end 60000"
    return backtest.main([
        *args.split(), *more, "--output", "report.json",
        *(word for option, (name, _) in FILES.items() for word in (option, name)),
    ])


@pytest.mark.parametrize(("encoding", "mark"), [
    ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
    ("utf-8", codecs.BOM_UTF8), ("utf-8", b""),
])
def test_one_read_per_input(
    received: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, encoding: str, mark: bytes,
) -> None:
    opened: list[str] = []
    original = Path.open

    def track(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(path.name)
        return original(path, *args, **kwargs)

    for name, text in FILES.values():
        Path(name).write_bytes(mark + text.replace("\n", "\r\n").encode(encoding))
    monkeypatch.setattr(Path, "open", track)
    assert run() == 0
    call, = received
    assert call["pine"] == FILES["--pine"][1]
    assert call["bars"][0].close == 2
    assert call["strategy_params"] == {"Length": 17}
    assert call["syminfo"].get("syminfo", call["syminfo"])["mintick"] == 0.125
    for name, _ in FILES.values():
        assert opened.count(name) == 1


@pytest.mark.parametrize("option", ["--script-timeframe", "--engine-timeframe"])
@pytest.mark.parametrize(("typed", "pine"), [
    ("8h", "480"), ("7m", "7"), ("4h", "240"), ("4H", "240"), ("1d", "1D"), ("1w", "1W"),
    ("10s", "10S"), ("480", "480"), ("3D", "3D"), ("D", "D"), ("1W", "1W"), ("1M", "1M"),
    ("30S", "30S"), ("", "1"),
])
def test_a_timeframe_is_read_as_people_type_it(
    received: list[dict[str, Any]], option: str, typed: str, pine: str
) -> None:
    assert run(option, typed) == 0
    options = received[0]["options"]
    assert options.script_timeframe == pine
    assert options.input_timeframe == (pine if option == "--engine-timeframe" else "1")


@pytest.mark.parametrize("typed", ["8x", "4 h", "h", "0h", "1.5h", "8hours", "H", " "])
def test_a_timeframe_that_nobody_knows_is_refused_before_the_run(
    received: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    with pytest.raises(SystemExit) as caught:
        run("--script-timeframe", typed)
    assert (caught.value.code, received) == (2, [])
    assert "expected a timeframe such as 4h, 240 or 3D" in capsys.readouterr().err


@pytest.mark.parametrize("option", FILES)
@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_unmarked_utf16_stops_before_runtime(
    received: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], option: str, encoding: str,
) -> None:
    name, text = FILES[option]
    Path(name).write_bytes(text.encode(encoding))
    assert run() == 1
    error = capsys.readouterr().err
    assert option in error and name in error and "Traceback" not in error
    assert not received and not Path("report.json").exists()


def test_unmarked_ascii_script_is_not_run_with_embedded_nuls(
    received: list[dict[str, Any]], capsys: pytest.CaptureFixture[str],
) -> None:
    Path("strategy.pine").write_bytes("strategy('x')\r\n".encode("utf-16-le"))
    assert run() == 1
    assert "--pine strategy.pine" in capsys.readouterr().err
    assert not received
