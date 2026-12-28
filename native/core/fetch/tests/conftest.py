"""Synthetic first-opening replies for tests of later Coinbase pages."""

import pytest


@pytest.fixture
def coinbase_opening():
    from datetime import UTC, datetime

    def earlier(start):
        stamp = datetime.fromtimestamp(start // 1000 - 86400, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = "/products/MIST-USD/trades?limit=1&after=2"
        return {path: (200, [{"trade_id": 1, "time": stamp}])}

    return earlier
