from __future__ import annotations

import asyncio
import csv
import os
from dataclasses import dataclass
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import pytest

from pineforge_data import BarRequest, TabularBarProvider, create_provider

START_MS = 1_577_836_800_000  # 1 January 2020, 00:00 UTC
TABLE_NAME = "corpus bars"
SYMBOL = "ETH/USDT:USDT"
TIMEFRAME = "1m"
MAPPING = {
    "timestamp": "bucket ms",
    "open": "first px",
    "high": "top px",
    "low": "bottom px",
    "close": "last px",
    "volume": "traded qty",
    "symbol": "security code",
    "timeframe": "bar interval",
}
SOURCE_COLUMNS = (*MAPPING.values(), "ignored note")


@dataclass(frozen=True, slots=True)
class CorpusBar:
    timestamp_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def normalized(self) -> tuple[int, float, float, float, float, float]:
        return (
            self.timestamp_ms,
            float(self.open),
            float(self.high),
            float(self.low),
            float(self.close),
            float(self.volume),
        )


def _made_up_rows(limit: int) -> list[CorpusBar]:
    """One-minute bars that no market has traded, the same in every run."""
    rows: list[CorpusBar] = []
    close = 10_000
    for minute in range(limit):
        open_ = close
        close = open_ + minute * 37 % 101 - 50
        rows.append(
            CorpusBar(
                timestamp_ms=START_MS + minute * 60_000,
                open=Decimal(open_) / 100,
                high=Decimal(max(open_, close) + minute * 13 % 29) / 100,
                low=Decimal(min(open_, close) - minute * 17 % 23) / 100,
                close=Decimal(close) / 100,
                volume=Decimal(minute * 104_729 % 999_983 + 1) / 1000,
            )
        )
    return rows


def _load_corpus_rows(path: Path, limit: int) -> list[CorpusBar]:
    rows: list[CorpusBar] = []
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == ["timestamp", "open", "high", "low", "close", "volume"]
        for raw in reader:
            rows.append(
                CorpusBar(
                    timestamp_ms=int(raw["timestamp"]),
                    open=Decimal(raw["open"]),
                    high=Decimal(raw["high"]),
                    low=Decimal(raw["low"]),
                    close=Decimal(raw["close"]),
                    volume=Decimal(raw["volume"]),
                )
            )
            if len(rows) == limit:
                break
    assert len(rows) == limit, f"{path} contains fewer than {limit} corpus bars"
    return rows


def _seed_database(url: str, rows: list[CorpusBar]) -> None:
    sqlalchemy = cast(Any, import_module("sqlalchemy"))
    metadata = sqlalchemy.MetaData()
    table = sqlalchemy.Table(
        TABLE_NAME,
        metadata,
        sqlalchemy.Column(MAPPING["timestamp"], sqlalchemy.BigInteger, nullable=False),
        sqlalchemy.Column(MAPPING["open"], sqlalchemy.Numeric(24, 8), nullable=False),
        sqlalchemy.Column(MAPPING["high"], sqlalchemy.Numeric(24, 8), nullable=False),
        sqlalchemy.Column(MAPPING["low"], sqlalchemy.Numeric(24, 8), nullable=False),
        sqlalchemy.Column(MAPPING["close"], sqlalchemy.Numeric(24, 8), nullable=False),
        sqlalchemy.Column(MAPPING["volume"], sqlalchemy.Numeric(30, 8), nullable=False),
        sqlalchemy.Column(MAPPING["symbol"], sqlalchemy.String(64), nullable=False),
        sqlalchemy.Column(MAPPING["timeframe"], sqlalchemy.String(16), nullable=False),
        sqlalchemy.Column("ignored note", sqlalchemy.String(64), nullable=True),
        sqlalchemy.PrimaryKeyConstraint(
            MAPPING["timestamp"], MAPPING["symbol"], MAPPING["timeframe"]
        ),
    )
    engine = sqlalchemy.create_engine(url, hide_parameters=True)
    try:
        metadata.drop_all(engine, tables=[table], checkfirst=True)
        metadata.create_all(engine, tables=[table])
        payload: list[dict[str, object]] = [
            {
                MAPPING["timestamp"]: row.timestamp_ms,
                MAPPING["open"]: row.open,
                MAPPING["high"]: row.high,
                MAPPING["low"]: row.low,
                MAPPING["close"]: row.close,
                MAPPING["volume"]: row.volume,
                MAPPING["symbol"]: SYMBOL,
                MAPPING["timeframe"]: TIMEFRAME,
                "ignored note": "source bar",
            }
            for row in rows
        ]
        first = payload[0]
        payload.extend(
            [
                {
                    **first,
                    MAPPING["symbol"]: "BTC/USDT:USDT",
                    "ignored note": "symbol filter sentinel",
                },
                {
                    **first,
                    MAPPING["timeframe"]: "5m",
                    "ignored note": "timeframe filter sentinel",
                },
            ]
        )
        with engine.begin() as connection:
            for offset in range(0, len(payload), 100):
                connection.execute(table.insert(), payload[offset : offset + 100])
    finally:
        engine.dispose()


def _provider_config(backend: str, sqlite_path: Path | None = None) -> tuple[str, dict[str, Any]]:
    common: dict[str, Any] = {
        "table": TABLE_NAME,
        "timestamp_unit": "milliseconds",
        "columns": MAPPING,
    }
    if backend == "sqlite":
        assert sqlite_path is not None
        return "sqlite", {**common, "path": str(sqlite_path)}
    environment_name = {
        "mysql": "PINEFORGE_MYSQL_URL",
        "postgres": "PINEFORGE_POSTGRES_URL",
    }[backend]
    return "sqlalchemy", {**common, "url_env": environment_name}


async def _exercise_public_api(
    backend: str, rows: list[CorpusBar], sqlite_path: Path | None = None
) -> list[tuple[int, float, float, float, float, float]]:
    provider_name, config = _provider_config(backend, sqlite_path)
    provider = cast(
        TabularBarProvider,
        create_provider(provider_name, f"corpus-{backend}", config=config),
    )
    try:
        schema = await provider.inspect_schema()
        assert schema.column_names == SOURCE_COLUMNS
        assert "://" not in schema.source

        listings = await provider.list_markets()
        assert [listing.instrument.symbol for listing in listings] == [
            "BTC/USDT:USDT",
            SYMBOL,
        ]
        listing = await provider.resolve_market(SYMBOL)

        start_index = 17
        requested = rows[start_index : start_index + 100]
        bars = await provider.fetch_bars(
            BarRequest(
                instrument=listing.instrument,
                timeframe=TIMEFRAME,
                start_ms=requested[0].timestamp_ms,
                end_ms=rows[start_index + 150].timestamp_ms,
                limit=100,
            )
        )
        normalized = [
            (bar.timestamp_ms, bar.open, bar.high, bar.low, bar.close, bar.volume) for bar in bars
        ]
        assert normalized == [row.normalized() for row in requested]
        assert all(bar.instrument == listing.instrument for bar in bars)
        assert all(bar.source == provider.name for bar in bars)

        timeframe_sentinel = await provider.fetch_bars(
            BarRequest(
                instrument=listing.instrument,
                timeframe="5m",
                start_ms=rows[0].timestamp_ms,
                end_ms=rows[1].timestamp_ms,
            )
        )
        assert len(timeframe_sentinel) == 1
        return normalized
    finally:
        await provider.close()


def test_made_up_rows_are_well_formed_minutes() -> None:
    rows = _made_up_rows(256)
    assert [row.timestamp_ms for row in rows] == [START_MS + i * 60_000 for i in range(256)]
    assert all(0 < row.low <= min(row.open, row.close) for row in rows)
    assert all(row.high >= max(row.open, row.close) and row.volume > 0 for row in rows)
    assert len({row.normalized()[1:] for row in rows}) == 256


@pytest.mark.skipif(
    os.environ.get("PINEFORGE_DATABASE_E2E") != "1",
    reason="set PINEFORGE_DATABASE_E2E=1 and database URLs to run corpus database E2E",
)
def test_public_database_provider_api_normalizes_corpus_across_backends(
    tmp_path: Path,
) -> None:
    corpus_path = os.environ.get("PINEFORGE_CORPUS_OHLCV")
    limit = int(os.environ.get("PINEFORGE_DATABASE_E2E_ROWS", "256"))
    assert limit >= 168, "database E2E requires at least 168 source bars"
    rows = _load_corpus_rows(Path(corpus_path), limit) if corpus_path else _made_up_rows(limit)

    mysql_url = os.environ["PINEFORGE_MYSQL_URL"]
    postgres_url = os.environ["PINEFORGE_POSTGRES_URL"]
    sqlite_path = tmp_path / "corpus.sqlite3"
    backends = {
        "sqlite": f"sqlite:///{sqlite_path}",
        "mysql": mysql_url,
        "postgres": postgres_url,
    }
    for url in backends.values():
        _seed_database(url, rows)

    normalized: dict[str, list[tuple[int, float, float, float, float, float]]] = {}
    for backend in backends:
        normalized[backend] = asyncio.run(
            _exercise_public_api(
                backend,
                rows,
                sqlite_path=sqlite_path if backend == "sqlite" else None,
            )
        )

    assert normalized["sqlite"] == normalized["mysql"] == normalized["postgres"]
