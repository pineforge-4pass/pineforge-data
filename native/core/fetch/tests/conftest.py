"""Synthetic first-opening replies for tests of later Coinbase pages."""

import pytest


@pytest.fixture
def coinbase_opening():
    from pineforge_data.fetch import coinbase

    day = 86_400_000

    def earlier(start):
        stop = start // day * day
        url = coinbase._url("MIST-USD", day, stop - 299 * day, stop)
        path = "/products" + url.removeprefix(coinbase._PRODUCTS)
        return {path: (200, [[(stop - day) // 1000, 1, 5, 2, 4, 7]])}

    return earlier
