"""Synthetic first-opening replies for tests of later Coinbase pages."""

import pytest


@pytest.fixture
def coinbase_opening():
    from pineforge_data.fetch import coinbase

    first = 1_420_070_400_000
    day = 86_400_000

    def path(step):
        url = coinbase._url("MIST-USD", step, first, first + 299 * step)
        return "/products" + url.removeprefix(coinbase._PRODUCTS)

    # One partial launch day, first daily candle on the following day.
    return {
        path(day): (200, [[(first + day) // 1000, 1, 5, 2, 4, 7]]),
        path(60_000): (200, [[first // 1000, 1, 5, 2, 4, 3]]),
    }
