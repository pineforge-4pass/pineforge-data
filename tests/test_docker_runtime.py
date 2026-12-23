from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from pineforge_data import (
    DEFAULT_RELEASE_IMAGE,
    BacktestOptions,
    Bar,
    DockerBacktestRuntime,
    DockerExecutionError,
    DockerPrerequisiteError,
    Instrument,
)


def test_default_runtime_is_a_digest_pinned_release_image() -> None:
    runtime = DockerBacktestRuntime()

    assert runtime.resolved_image() == DEFAULT_RELEASE_IMAGE
    assert re.fullmatch(
        r"ghcr.io/pineforge-4pass/pineforge-release:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
        runtime.resolved_image(),
    )


def test_latest_is_an_explicit_rolling_channel() -> None:
    runtime = DockerBacktestRuntime(
        image="ghcr.io/pineforge-4pass/pineforge-release:latest",
        pull_policy="always",
    )

    assert runtime.resolved_image().endswith(":latest")
    assert runtime.pull_policy == "always"


def test_missing_image_with_never_policy_is_actionable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = DockerBacktestRuntime(pull_policy="never")
    monkeypatch.setattr(DockerBacktestRuntime, "_check_docker", lambda _self: None)
    monkeypatch.setattr(DockerBacktestRuntime, "_image_exists", lambda _self: False)

    with pytest.raises(DockerPrerequisiteError, match="not available locally"):
        runtime.ensure_image()


def test_missing_policy_pulls_once(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = DockerBacktestRuntime(pull_policy="missing")
    pulled: list[bool] = []
    monkeypatch.setattr(DockerBacktestRuntime, "_check_docker", lambda _self: None)
    monkeypatch.setattr(DockerBacktestRuntime, "_image_exists", lambda _self: False)
    monkeypatch.setattr(DockerBacktestRuntime, "_pull_image", lambda _self: pulled.append(True))

    assert runtime.ensure_image() == DEFAULT_RELEASE_IMAGE
    assert pulled == [True]


def test_completed_error_prefers_stderr() -> None:
    from pineforge_data.docker_runtime import _completed_error

    completed = subprocess.CompletedProcess(["docker"], 1, "stdout", "stderr")

    assert _completed_error(completed) == "stderr"


def test_completed_error_gives_the_images_reason_first() -> None:
    from pineforge_data.docker_runtime import _completed_error

    line = '{"engine":"pineforge","error":"no disk folder","code":"run_request_invalid"}'
    completed = subprocess.CompletedProcess(
        ["docker"], 4, line + "\n", "[pineforge] backtest failed\n"
    )

    assert _completed_error(completed) == (
        "no disk folder (run_request_invalid)\n[pineforge] backtest failed"
    )


def test_locked_down_run_has_a_disk_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def docker(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", "stopped by the test")

    monkeypatch.setattr(DockerBacktestRuntime, "ensure_image", lambda _self: "image")
    monkeypatch.setattr(subprocess, "run", docker)
    instrument = Instrument("TEST/USD", venue="fixture")
    bars = [Bar(instrument, 1_700_000_000_000, 10.0, 11.0, 9.0, 10.0, 100.0, "fixture")]

    with pytest.raises(DockerExecutionError, match="stopped by the test"):
        DockerBacktestRuntime().run(
            "//@version=6\nstrategy('test')",
            bars,
            instrument=instrument,
            source="fixture",
            options=BacktestOptions(input_timeframe="1", script_timeframe="1"),
        )

    assert "--read-only" in commands[0]
    assert "type=volume,dst=/var/tmp" in commands[0]


def test_a_timed_out_run_takes_its_volume_along(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []

    def docker(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", docker)
    cid_path = tmp_path / "container.cid"
    cid_path.write_text("abc123\n", encoding="utf-8")

    DockerBacktestRuntime._remove_timed_out_container(cid_path)

    assert commands == [["docker", "rm", "--force", "--volumes", "abc123"]]
