"""Exercise the CSV command and report writer with a synthetic release response."""

import json
from pathlib import Path

import pytest

from pineforge_data.cli import backtest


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
@pytest.mark.parametrize(("name", "count", "net", "pct", "line"), [
    ("report.json", 61, -1123.4, -11.234,
     "report.json: 61 trades, net profit -1,123.40 (-11.2 %)."),
    ("gain.json", 3, 9.876, 0.573, "gain.json: 3 trades, net profit 9.88 (0.6 %)."),
    ("flat.json", 0, 0, 0, "flat.json: 0 trades, net profit 0.00 (0.0 %)."),
    ("once.json", 1, 15, 1.4, "once.json: 1 trade, net profit 15.00 (1.4 %)."),
])
def test_saved_report_and_bare_json(result, capsys, pretty, name, count, net, pct, line):
    result["summary"] = {"total_trades": count, "net_pnl": net}
    result["metrics"]["all"]["net_profit_pct"] = pct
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
        assert said.out == f"{prefix}{line}\n"


@pytest.mark.parametrize("fields", [
    {"summary": {"total_trades": 61, "net_profit": 123}},
    {"metrics": {"all": {"net_profit_pct": None}}},
    {"metrics": {"all": {"net_profit_pct": False}}},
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
