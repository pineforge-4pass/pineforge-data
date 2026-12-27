"""No test reaches another computer, such as an exchange: the try fails, and so does the test.

PyPI alone may be asked, for this project's own packages. Python calls the hook below before a
name is looked up and before a connection is opened, so nothing leaves this computer. It covers
the tests' own process; a program that a test starts isn't covered.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
from collections.abc import Iterator
from typing import Any

import pytest

PYPI = {"pypi.org", "files.pythonhosted.org"}
LOOKUPS = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex"}
CONNECTIONS = {"socket.connect", "socket.sendto", "socket.sendmsg"}
_tried: list[str] = []
_pypis: set[str] = set()  # the addresses that its names have given
_look_up = socket.getaddrinfo


def _remember(host: Any, *more: Any, **named: Any) -> Any:
    found = _look_up(host, *more, **named)
    if host in PYPI:
        _pypis.update(str(row[4][0]) for row in found)
    return found


def _here(host: str) -> bool:
    if host in ("", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _wall(event: str, arguments: tuple[object, ...]) -> None:
    if event in LOOKUPS:
        host = arguments[0]
    elif event in CONNECTIONS and isinstance(arguments[1], tuple):
        host = arguments[1][0]  # a socket of this computer's own has a path in its place
    else:
        return
    name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "")
    if _here(name):
        return
    if name not in PYPI and name not in _pypis:
        _tried.append(name)
        raise OSError(f"no test reaches another computer: {name}")


socket.getaddrinfo = _remember
sys.addaudithook(_wall)


@pytest.fixture(autouse=True)
def tried() -> Iterator[list[str]]:
    """The computers that this test has tried to reach: none, or it fails, whatever it caught."""
    _tried.clear()
    yield _tried
    if _tried:
        pytest.fail(f"this test tried to reach {', '.join(_tried)}")
