"""Installed commands: let Ctrl-C end the process silently during import."""

import signal
from collections.abc import Callable
from importlib import import_module


def _run(command: str) -> int:
    before = signal.getsignal(signal.SIGINT)
    if before is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        main: Callable[[], int] = import_module(f".{command}", __package__).main
    finally:
        if before is signal.default_int_handler:
            signal.signal(signal.SIGINT, before)
    try:
        return main()
    except KeyboardInterrupt as error:
        # It can come while the command says its last word: then there is nothing to add.
        from ._output import quiet_interrupt

        quiet_interrupt(error)
        raise


def check() -> int:
    return _run("check")


def fetch() -> int:
    return _run("fetch")


def backtest() -> int:
    return _run("backtest")
