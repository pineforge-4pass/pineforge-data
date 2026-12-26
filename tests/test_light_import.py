"""Check the public package without inheriting imports from the test runner."""

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, assert_type

import pytest

if TYPE_CHECKING:
    import ctypes

    from pineforge_data import BacktestOptions, IncompleteBarsWarning, PfBar, pack_bars
    from pineforge_data.backtest import BacktestOptions as NativeOptions
    from pineforge_data.coverage import IncompleteBarsWarning as CoverageWarning
    from pineforge_data.engine import PfBar as NativeBar

    assert_type(BacktestOptions(), NativeOptions)
    assert_type(IncompleteBarsWarning(), CoverageWarning)
    assert_type(PfBar(), NativeBar)
    assert_type(pack_bars([]), ctypes.Array[NativeBar])


def _fresh(code: str) -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    script = "import sys\nsys.path.insert(0, sys.argv[1])\n" + code
    result = subprocess.run(
        [sys.executable, "-IS", "-c", script, str(source)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "statement",
    [
        "import pineforge_data",
        "from pineforge_data import IncompleteBarsWarning\n"
        "assert issubclass(IncompleteBarsWarning, UserWarning)",
        "from pineforge_data.price_check import check_file\n"
        "assert check_file(b\"\")[\"verdict\"] == \"stop\"",
    ],
    ids=["root", "warning", "price_check"],
)
def test_light_import(statement: str) -> None:
    _fresh(
        statement
        + """
import pineforge_data
assert set(pineforge_data.__all__) <= set(dir(pineforge_data))
heavy = {"ctypes", "pineforge_data.engine", "pineforge_data.backtest",
         "socket", "ssl", "subprocess"}
loaded = heavy.intersection(sys.modules)
assert not loaded, loaded
"""
    )


def test_native_import_errors_are_deferred_not_hidden() -> None:
    _fresh("""
sys.modules["ctypes"] = None
import pineforge_data
assert not hasattr(pineforge_data, "missing_export")
try:
    from pineforge_data import PfBar
except ModuleNotFoundError as error:
    assert error.name == "ctypes"
else:
    raise AssertionError("Expected the native import to require ctypes")
""")


def test_native_exports_match_their_defining_modules() -> None:
    _fresh("""
from importlib import import_module
import pineforge_data as data

sources = {
    "backtest": "BacktestOptions BacktestReport EngineBacktestError MagnifierDistribution "
                "PineForgeBacktestRunner",
    "compile_cache": "CompileCache",
    "coverage": "IncompleteBarsWarning",
    "docker_runtime": "DockerBacktestRuntime DockerExecutionError DockerPrerequisiteError",
    "engine": "EngineStreamSink PfBar PfTradeTick pack_bars pack_trade_ticks",
    "errors": "EngineStreamError",
    "models": "AssetClass Bar ContractSpec Instrument MacroObservation MarketListing MarketType "
              "OptionType TradeTick",
    "providers": "BarColumnMapping CcxtCapabilityError CcxtDataError CcxtDependencyError "
                 "CcxtError CcxtProvider CsvBarProvider FxMacroDataAccessWarning "
                 "FxMacroDataDataError FxMacroDataError FxMacroDataHTTPError FxMacroDataProvider "
                 "FxMacroDataResponse FxMacroDataTransport HistoricalBarProvider LiveTradeProvider "
                 "MacroDataProvider MarketCatalogProvider MarketDataProvider MarketNotFoundError "
                 "ProviderFactory ProviderNotFoundError ProviderRegistry ProviderRegistryError "
                 "SchemaMappingError SourceColumn SqlAlchemyBarProvider SqlAlchemyDependencyError "
                 "SqliteBarProvider TabularBarProvider TabularDataError TabularSchema "
                 "TimestampUnit create_provider default_registry",
    "release_contract": "DEFAULT_RELEASE_IMAGE ReleaseContractError",
    "requests": "BarRequest MacroRequest MarketQuery TradeSubscription",
    "server_client": "BacktestServerError FastApiBacktestClient",
}
expected = {name for names in sources.values() for name in names.split()}
assert set(data.__all__) == expected
assert len(data.__all__) == len(expected)
assert expected <= set(dir(data))
from pineforge_data import *
for module, names in sources.items():
    original = import_module(f"pineforge_data.{module}")
    for name in names.split():
        assert globals()[name] is getattr(data, name) is getattr(original, name), name
""")
