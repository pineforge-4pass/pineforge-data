"""The tests of this library name exchanges, and none of them ever asks one. See conftest.py."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from urllib.request import urlopen

import pytest

NOWHERE = "api.exchange.invalid"  # this ending is reserved: no such computer can exist


def test_no_test_reaches_another_computer(tried: list[str]) -> None:
    with contextlib.suppress(OSError):
        socket.getaddrinfo("pypi.org", 443)  # allowed, and it opens the way to nobody else
    for reach in (
        lambda: socket.create_connection((NOWHERE, 443), timeout=1),
        lambda: urlopen(f"https://{NOWHERE}/bars", timeout=1),
        lambda: asyncio.run(asyncio.open_connection(NOWHERE, 443)),
        lambda: socket.create_connection(("192.0.2.1", 443), timeout=1),  # reserved as well
        lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"?", ("192.0.2.1", 53)),
    ):
        with pytest.raises(OSError, match="no test reaches another computer"):
            reach()
    assert tried == [NOWHERE, NOWHERE, NOWHERE, "192.0.2.1", "192.0.2.1"]
    tried.clear()


def test_this_computer_can_be_reached() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        socket.create_connection(server.getsockname(), timeout=5).close()
