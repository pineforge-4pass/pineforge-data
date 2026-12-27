"""Exercise the CSV command and report writer with a synthetic release response."""

import json
from pathlib import Path

import pytest

from pineforge_data.cli import backtest

ONE_BAR = " 1 bar, to 1970-01-01 00:00 (UTC, the last bar's beginning).\n"


@pytest.fixture
def result(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PINEFORGE_SERVER_URL", raising=False)
    Path("prices.csv").write_bytes(b"timestamp,open,high,low,close,volume\n0,1,3,1,2,10\n")
    Path("bars.json").write_text('{"path":"prices.csv"}')
    Path("market.json").write_text('{"currency":"EUR","pointvalue":1,"mintick":0.01}')
    Path("s.pine").write_text('//@version=6\nstrategy("Sample")\n')
    report = {
        "applied_inputs": {}, "trades": [], "diagnostics": {},
        "summary": {"total_trades": 61, "net_pnl": -1123.4},
        "metrics": {"all": {"net_profit_pct": -11.234}},
        "fingerprint": {"provenance": {"strategy": {"initial_capital": 10000.0}}},
        "future": {"untouched": True},
    }

    def run(self, pine, bars, **kwargs):
        return {"runtime": {}, "backtest": report}

    monkeypatch.setattr(backtest.DockerBacktestRuntime, "run", run)
    return report


def invoke(*extra: str) -> int:
    return backtest.main([
        "--provider", "csv", "--venue", "file", "--provider-config", "bars.json",
        "--syminfo", "market.json", "--symbol", "X", "--timeframe", "1m",
        "--pine", "s.pine", "--start", "0", "--end", "60000", *extra,
    ])


@pytest.mark.parametrize("pretty", [[], ["--pretty"]])
@pytest.mark.parametrize(("name", "count", "net", "capital", "line"), [
    ("report.json", 61, -1123.4, 10000.0,
     "report.json: 61 trades, net profit -1,123.40 (-11.2 %)."),
    ("gain.json", 3, 9.876, 1700, "gain.json: 3 trades, net profit 9.88 (0.6 %)."),
    ("flat.json", 0, 0, 250, "flat.json: 0 trades, net profit 0.00 (0.0 %)."),
    ("once.json", 1, 15, 1100, "once.json: 1 trade, net profit 15.00 (1.4 %)."),
])
def test_saved_report_and_bare_json(result, capsys, pretty, name, count, net, capital, line):
    result["summary"] = {"total_trades": count, "net_pnl": net}
    result["fingerprint"]["provenance"]["strategy"]["initial_capital"] = capital
    assert invoke(*pretty) == 0
    original = capsys.readouterr().out
    report = json.loads(original)
    assert report["backtest"] == result
    bare = json.dumps(report, indent=2 if pretty else None, sort_keys=bool(pretty))
    assert original == bare + "\n"
    for prefix in ("", "Your older report of this name was replaced.\n"):
        assert invoke("--output", name, *pretty) == 0
        said = capsys.readouterr()
        assert not said.err
        assert Path(name).read_text() == original
        assert said.out == prefix + line + ONE_BAR


@pytest.mark.parametrize(("size", "step", "warmup", "span"), [
    ("1m", 60_000, 2, "1,093 bars, to 2024-02-29 18:14"),
    ("1s", 1_000, 241, "1,093 bars, to 2024-02-29 00:18:14"),
])
def test_saved_line_counts_only_requested_bars_through_the_actual_last_opening(
    result, capsys, size, step, warmup, span,
):
    # Only two warmup bars exist. The requested end is later than the last bar.
    start = 1_709_164_800_000
    rows = "".join(f"{start + n * step},1,3,1,2,10\n" for n in range(1095))
    Path("prices.csv").write_text("timestamp,open,high,low,close,volume\n" + rows)
    result["summary"] = {"total_trades": 8, "net_pnl": 123.45}
    assert invoke(
        "--timeframe", size, "--warmup-bars", str(warmup), "--start", str(start + 2 * step),
        "--end", str(start + 1100 * step), "--output", "report.json",
    ) == 0
    data = json.loads(Path("report.json").read_text())["data"]
    assert (data["bars"], data["warmup_bars_loaded"], data["requested_bars"]) == (1095, 2, 1093)
    assert data["last_bar_ms"] == start + 1094 * step
    assert capsys.readouterr().out == (
        "report.json: 8 trades, net profit 123.45 (1.2 %). "
        f"{span} (UTC, the last bar's beginning).\n"
    )


def test_open_position_entry_fee_is_in_both_profit_figures(result, capsys):
    # No closed trades yet: metrics exclude the fee already charged in net_pnl.
    result["summary"] = {"total_trades": 0, "net_pnl": -20.0}
    result["metrics"]["all"] = {"net_profit": 0.0, "net_profit_pct": 0.0}
    assert invoke("--output", "report.json") == 0
    assert capsys.readouterr().out == "report.json: 0 trades, net profit -20.00 (-0.2 %)." + ONE_BAR


@pytest.mark.parametrize("capital", [None, 0, -1000, True, "10000", 1e-320, 10**400])
def test_amount_only_without_usable_capital(result, capsys, capital):
    if capital is None:
        del result["fingerprint"]
    else:
        result["fingerprint"]["provenance"]["strategy"]["initial_capital"] = capital
    assert invoke("--output", "report.json") == 0
    assert capsys.readouterr().out == "report.json: 61 trades, net profit -1,123.40." + ONE_BAR
    assert json.loads(Path("report.json").read_text())["backtest"] == result


@pytest.mark.parametrize("metrics", [{}, {"all": {"net_profit_pct": False}}])
def test_metrics_are_not_required_for_the_percentage(result, capsys, metrics):
    result["metrics"] = metrics
    assert invoke("--output", "report.json") == 0
    assert capsys.readouterr().out == (
        "report.json: 61 trades, net profit -1,123.40 (-11.2 %)." + ONE_BAR
    )


@pytest.mark.parametrize("fields", [
    {"summary": {"total_trades": 61, "net_profit": 123}},
    {"summary": {"total_trades": True, "net_pnl": 123}},
    {"summary": {"total_trades": 61, "net_pnl": False}},
    {"summary": {"total_trades": 61, "net_pnl": 10**400}},
])
def test_no_guess_for_an_unfamiliar_report(result, capsys, fields):
    result.update(fields)
    assert invoke("--output", "report.json") == 0
    assert not capsys.readouterr().out
    assert json.loads(Path("report.json").read_text())["backtest"] == result


def test_failed_replacement_makes_no_claim(result, capsys, monkeypatch):
    path = Path("report.json")
    assert invoke("--output", str(path)) == 0
    original = path.read_bytes()
    capsys.readouterr()

    def reject(*args, **kwargs):
        raise OSError("full disk")

    monkeypatch.setattr(Path, "write_text", reject)
    assert invoke("--output", str(path)) == 1
    said = capsys.readouterr()
    assert json.loads(said.out) == json.loads(original)
    assert said.err == "error: full disk\n"
    assert path.read_bytes() == original
