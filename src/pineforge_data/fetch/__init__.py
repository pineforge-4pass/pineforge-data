"""Request plans for downloading public market data."""

from importlib import import_module
from pkgutil import iter_modules

from ._house import House
from ._types import FetchError

__all__ = ["FetchError", "house", "houses"]


def houses() -> list[str]:
    """The exchanges of this version, as a chart names them: each has a module in this package."""

    return sorted(
        module.name.upper() for module in iter_modules(__path__) if not module.name.startswith("_")
    )


def house(name: str) -> House:
    """Select a public market by venue without importing the native downloader."""

    if name.upper() not in houses():
        raise FetchError("market", f"Unknown venue: {name}.")
    return House(import_module(f"{__name__}.{name.lower()}"))
