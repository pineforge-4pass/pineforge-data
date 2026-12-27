"""Run backtests through the published pineforge-release container."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .backtest import BacktestOptions, JsonValue
from .models import Bar, Instrument
from .release_contract import (
    DEFAULT_RELEASE_IMAGE,
    ReleaseContractError,
    normalize_release_version,
    parse_release_report,
    release_environment,
    release_response,
    write_release_inputs,
)

PullPolicy = Literal["always", "missing", "never"]


class DockerPrerequisiteError(RuntimeError):
    """Docker or the configured release image is unavailable."""


class DockerExecutionError(RuntimeError):
    """The isolated release-container backtest failed."""


def failure_text(stdout: str, stderr: str) -> str:
    """The image's own reason for a failed run first, its progress lines behind it.

    The image writes progress to stderr and, on failure, one JSON line with
    ``error`` and ``code`` to stdout.
    """

    lines = stdout.strip().splitlines()
    try:
        failure = json.loads(lines[-1]) if lines else None
    except ValueError:
        failure = None
    if isinstance(failure, dict) and isinstance(failure.get("error"), str):
        code = failure.get("code")
        reason = f"{failure['error']} ({code})" if code else failure["error"]
        return "\n".join(part for part in (reason, stderr.strip()) if part)
    return stderr.strip() or stdout.strip()


def _completed_error(completed: subprocess.CompletedProcess[str]) -> str:
    return failure_text(completed.stdout, completed.stderr) or "command failed without output"


def _container_id(cid_path: Path) -> str:
    """Empty before Docker has written it, and when the run is over."""

    try:
        return cid_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@dataclass(slots=True)
class DockerBacktestRuntime:
    """Pull and execute an immutable pineforge-release image."""

    image: str = DEFAULT_RELEASE_IMAGE
    pull_policy: PullPolicy = "missing"
    timeout_seconds: float = 300.0
    _running: set[Path] = field(default_factory=set, init=False, repr=False, compare=False)
    _stopped: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.image.strip():
            raise ValueError("image must not be empty")
        if self.pull_policy not in ("always", "missing", "never"):
            raise ValueError(f"invalid pull policy: {self.pull_policy}")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

    def resolved_image(self) -> str:
        return self.image

    def _check_docker(self) -> None:
        if shutil.which("docker") is None:
            raise DockerPrerequisiteError(
                "Docker is required but the `docker` command was not found"
            )
        completed = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise DockerPrerequisiteError(
                f"Docker daemon is unavailable: {_completed_error(completed)}"
            )

    def _image_exists(self) -> bool:
        completed = subprocess.run(
            ["docker", "image", "inspect", self.image],
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return completed.returncode == 0

    def _pull_image(self) -> None:
        completed = subprocess.run(
            ["docker", "pull", self.image],
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise DockerPrerequisiteError(
                f"failed to pull pineforge-release image: {_completed_error(completed)}"
            )

    def _image_identity(self) -> dict[str, object]:
        completed = subprocess.run(
            ["docker", "image", "inspect", self.image],
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            return {}
        try:
            values = json.loads(completed.stdout)
            value = values[0]
            labels = value.get("Config", {}).get("Labels", {})
            digests = value.get("RepoDigests", [])
        except (IndexError, AttributeError, json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(labels, dict) or not isinstance(digests, list):
            return {}
        return {
            "resolved_digest": str(digests[0]) if digests else None,
            "release_version": normalize_release_version(
                labels.get("org.opencontainers.image.version")
            ),
            "engine_version": labels.get("io.pineforge.engine.version"),
            "codegen_version": labels.get("io.pineforge.codegen.version"),
            "hub_commit": labels.get("org.opencontainers.image.revision"),
        }

    def ensure_image(self) -> str:
        """Apply the configured pull policy and return the immutable image ref."""

        self._check_docker()
        exists = self._image_exists()
        if self.pull_policy == "always" or (self.pull_policy == "missing" and not exists):
            self._pull_image()
            exists = True
        if not exists:
            raise DockerPrerequisiteError(
                f"pineforge-release image is not available locally: {self.image}"
            )
        return self.image

    @staticmethod
    def _remove_timed_out_container(cid_path: Path) -> None:
        if container_id := _container_id(cid_path):
            subprocess.run(
                # --volumes: a removal by hand leaves the unnamed /var/tmp volume
                # behind unless asked.
                ["docker", "rm", "--force", "--volumes", container_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    def stop(self) -> None:
        """End the runs that go on in other threads with their containers, and start none again."""

        self._stopped = True  # First: whoever enters itself below from now on sees it.
        for cid_path in tuple(self._running):
            until = time.monotonic() + 10  # Docker names a container a moment after it has begun.
            while cid_path in self._running and not _container_id(cid_path):
                if time.monotonic() > until:
                    break
                time.sleep(0.05)
            self._remove_timed_out_container(cid_path)

    def run(
        self,
        pine_source: str,
        bars: Sequence[Bar],
        *,
        instrument: Instrument,
        source: str,
        options: BacktestOptions,
        strategy_params: Mapping[str, JsonValue] | None = None,
        strategy_overrides: Mapping[str, JsonValue] | None = None,
        syminfo: Mapping[str, JsonValue] | None = None,
    ) -> dict[str, object]:
        """Run PineScript and normalized OHLCV in pineforge-release.

        ``syminfo`` holds market facts as the image's market file does; they count over those of
        the ``instrument``.
        """

        image = self.ensure_image()
        with tempfile.TemporaryDirectory(prefix="pineforge-data-") as temporary:
            workspace = Path(temporary)
            write_release_inputs(workspace, pine_source, bars, instrument, syminfo)
            environment = release_environment(
                "/in",
                instrument,
                options,
                strategy_params,
                strategy_overrides,
            )
            environment["PINEFORGE_DATA_SOURCE"] = source
            cid_path = workspace / "container.cid"
            command = [
                "docker",
                "run",
                "--rm",
                "--cidfile",
                str(cid_path),
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,exec,nosuid,nodev,size=512m",
                # The engine puts what outgrows memory on disk and refuses a
                # tmpfs for it: a volume without a name, gone with --rm.
                "--mount",
                "type=volume,dst=/var/tmp",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--mount",
                f"type=bind,src={workspace},dst=/in,readonly",
            ]
            for key, value in sorted(environment.items()):
                command.extend(("--env", f"{key}={value}"))
            command.append(image)
            self._running.add(cid_path)
            try:
                if self._stopped:
                    raise DockerExecutionError("this runtime was stopped")
                completed = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=self.timeout_seconds,
                    env=os.environ.copy(),
                )
            except subprocess.TimeoutExpired as exc:
                self._remove_timed_out_container(cid_path)
                raise DockerExecutionError(
                    f"pineforge-release exceeded {self.timeout_seconds:g} seconds"
                ) from exc
            finally:
                self._running.discard(cid_path)
        if completed.returncode != 0:
            phase = {2: "input", 3: "compile", 4: "backtest", 5: "transpile"}.get(
                completed.returncode, "container"
            )
            raise DockerExecutionError(f"{phase} failed: {_completed_error(completed)}")
        try:
            report = parse_release_report(completed.stdout)
            runtime_metadata = self._image_identity()
        except ReleaseContractError as exc:
            raise DockerExecutionError(str(exc)) from exc
        return release_response(
            report,
            release_image=image,
            mode="local-container",
            request_id=None,
            runtime_metadata=runtime_metadata,
        )
