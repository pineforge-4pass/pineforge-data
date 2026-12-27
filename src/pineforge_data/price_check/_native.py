"""Select an optional price operation before handing it a one-pass source."""

from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from sys import modules
from typing import ParamSpec, TypeVar, cast

_CORE = "pineforge_data._core"
_P = ParamSpec("_P")
_R = TypeVar("_R")


def implementation(name: str, fallback: Callable[_P, _R]) -> Callable[_P, _R]:
    """Allow a plain wheel or a core with only some operations, not a broken import."""
    # The standalone checker can be embedded under a synthetic parent package.
    # Such a host only supplies the price_check modules, not an installed extension.
    if getattr(modules.get("pineforge_data"), "__spec__", None) is None:
        return fallback
    try:
        core = import_module(_CORE)
    except ImportError as exc:
        # The plain wheel ships a Python placeholder with its own ImportError.
        # An extension loader failure, even for this module, must propagate.
        if exc.name != _CORE or not (
            isinstance(exc, ModuleNotFoundError)
            or exc.path == str(Path(__file__).parents[1] / "_core.py")
        ):
            raise
        return fallback
    return cast(Callable[_P, _R], getattr(core, name, fallback))
