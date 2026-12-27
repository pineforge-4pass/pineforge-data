"""The optional price core owns each stream from the first read, or leaves it to Python."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import _native, check_file, files, reader

CORE = "pineforge_data._core"
HEADER = b"time,open,high,low,close,volume\n"
FIRST = b"1750010400,24,26,23,25,5\n"
SECOND = b"1750010460,25,27,24,26,7\n"
DATA = HEADER + FIRST + SECOND


def test_plain_wheel_placeholder_only(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = files._check_file(DATA)
    placeholder = Path(_native.__file__).parents[1] / "_core.py"
    for name, path in (
        (CORE, placeholder),
        (CORE, placeholder.with_suffix(".so")),
        (CORE, placeholder.with_suffix(".pyd")),
        (CORE, placeholder.parent.parent / "_core.py"),
        ("missing_dependency", placeholder),
    ):
        failure = ImportError("extension unavailable", name=name, path=str(path))
        monkeypatch.setattr(_native, "import_module", Mock(side_effect=failure))
        source = iter([HEADER, FIRST, SECOND])
        if name == CORE and path == placeholder:
            assert check_file(source) == expected
        else:
            with pytest.raises(ImportError) as caught:
                check_file(source)
            assert caught.value is failure
            assert next(source) == HEADER


def test_check_can_delegate_to_python_without_reentering_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, CORE, None)
    expected = check_file(DATA, bar="1")
    native = SimpleNamespace(check_file=Mock(), read_into=Mock())
    native.check_file.side_effect = lambda *a, **kw: files._check_file(*a, **kw)
    monkeypatch.setitem(sys.modules, CORE, native)
    source = iter([HEADER, FIRST, SECOND])
    result = check_file(source, bar="1")
    native.check_file.assert_called_once_with(
        source, facts=None, told=None, bar="1", gaps=None, prices=None, asked=None,
    )
    native.read_into.assert_not_called()
    assert result == expected


def test_reader_keeps_observer_and_listener_on_a_single_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = SimpleNamespace(read_into=Mock())
    native.read_into.side_effect = lambda *a, **kw: reader._read_into(*a, **kw)
    monkeypatch.setitem(sys.modules, CORE, native)
    observer, listener = Mock(), Mock()
    source = iter([HEADER, FIRST.decode(), SECOND])
    result = reader.read_into(observer, source, above=8, hear=listener)
    native.read_into.assert_called_once_with(
        observer, source, facts=None, told=None, bar=None, above=8, hear=listener,
    )
    assert result.lines == 3
    assert [c.args[0]["line"] for c in observer.row.call_args_list] == [10, 11]
    assert [c.args for c in listener.call_args_list] == [
        (c.args[0], False) for c in observer.row.call_args_list
    ]


def test_failure_after_first_read_does_not_restart_python(monkeypatch: pytest.MonkeyPatch) -> None:
    source = iter([HEADER, FIRST, SECOND])
    error = ModuleNotFoundError("failure inside the extension", name=CORE)

    def fail(*args: object, **kwargs: object) -> None:
        assert next(source) == HEADER
        raise error

    monkeypatch.setitem(sys.modules, CORE, SimpleNamespace(check_file=fail))
    with pytest.raises(ModuleNotFoundError) as caught:
        check_file(source)
    assert caught.value is error
    assert next(source) == FIRST


@pytest.mark.parametrize("args", [[], ["--json"]])
def test_cli_preserves_bytes_and_exit_status(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    def run() -> tuple[int, bytes, bytes]:
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(DATA)))
        status = main(["-", "--asked-from", "1750010460000", *args])
        out, err = capsysbinary.readouterr()
        return status, out, err

    # A core built only with other features must still work like the plain wheel.
    monkeypatch.setitem(sys.modules, CORE, None)
    expected = run()
    monkeypatch.setitem(sys.modules, CORE, SimpleNamespace())
    assert run() == expected
    native = SimpleNamespace(check_file=Mock())
    native.check_file.side_effect = lambda *a, **kw: files._check_file(*a, **kw)
    monkeypatch.setitem(sys.modules, CORE, native)
    assert run() == expected
    native.check_file.assert_called_once()
