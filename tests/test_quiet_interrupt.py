"""A program embedding a command can catch Ctrl-C and keep its own exception hook."""

import sys
import traceback
from types import ModuleType, TracebackType

import pytest

from pineforge_data.cli import backtest, fetch


@pytest.mark.parametrize("command", [fetch, backtest])
def test_only_the_reported_interrupt_is_quiet(
    command: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupt() -> None:
        raise KeyboardInterrupt("inside the command")

    def host_hook(
        kind: type[BaseException], value: BaseException, tb: TracebackType | None,
    ) -> None:
        print("host hook:", file=sys.stderr)
        traceback.print_exception(kind, value, tb)

    monkeypatch.setattr(sys, "excepthook", host_hook)
    monkeypatch.setattr(command, "build_parser", interrupt)
    with pytest.raises(KeyboardInterrupt) as caught:
        command.main([])
    first = caught.value
    assert capsys.readouterr().err.count("stopped.") == 1
    sys.excepthook(type(first), first, first.__traceback__)
    assert capsys.readouterr().err == ""

    for error in (KeyboardInterrupt("in the host"), ValueError("ordinary error")):
        try:
            raise error
        except BaseException as other:
            sys.excepthook(type(other), other, other.__traceback__)
        message = capsys.readouterr().err
        assert message.startswith("host hook:\nTraceback (most recent call last):")
        assert f"{type(error).__name__}: {error}" in message
