"""Reuse the validated main CI distributions with the existing OIDC publisher."""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from .automation import api, finish, git, inventory, marker, pr_identity, snapshot
from .contract import (
    HEX40,
    LOCK,
    MANIFEST,
    RUNTIME,
    fetch,
    gh_bytes,
    json_bytes,
    newest_ready,
    object_json,
    package_version,
    require,
    runtime_pin,
    sha256,
    verify_artifacts,
    verify_local,
)
from .evidence import (
    ProofPending,
    distribution_hashes,
    gate_for_run,
    latest_main_run,
    matching_main_runs,
)
from .main_proofs import NATIVE_WORKFLOW
from .receipts import (
    OUTCOME_FILE,
    OUTCOME_SCHEMA,
    ProducerReceipt,
    canonical,
    observe_outcome,
    receipt,
    served,
    timestamp,
)
from .receipts import candidate as record_candidate
from .wheels import require_files

# TEMPORARY first-adopter exemption (TX-DATA-BASELINE2, L6 10-19):
# remove the data exemption and the hub form together, only after 0.3.1 is verified AND
# every retained release-receipt-data artifact carrying the bootstrap previous has
# expired (90-day retention). The hub's scheduled collector re-validates retained receipts,
# and recover_applied replays the stored receipt.
# Removal checklist:
# - publishing.py: canonical import, BOOTSTRAP_PACKAGE constant block, adopter_lock
#   parameter, bootstrap branch in verified_package, and adopter_lock argument in prepare.
# - reporting.py: adopter_lock argument in publication.
# - tests/hub_receipt_validator.py: bootstrap docstring note, TEMPORARY constant block,
#   identity branch/slot parameter, and provenance pre-loop/identity call arguments.
# - tests/test_consumer_receipt.py: bootstrap fixtures/tests and adopter-lock wiring stubs.
# - tests/fixtures/release_chain/bootstrap/ and bootstrap lines in its parent README.md.
# - TEMPORARY paragraphs in docs/releasing.md and docs/release-receipt-report.md.
# - pyproject.toml: bootstrap sdist exclusion; the pytest network marker may stay.
BOOTSTRAP_PACKAGE: dict[str, Any] = {
    "repo": "pineforge-4pass/pineforge-data",
    "package": "pineforge-data",
    "version": "0.3.0",
    "adopter_version": "0.3.1",
    "provenance": "pre-manifest-bootstrap",
    "source": "fb5cec39b6c6d70af103df0df182d47bb5812191",
    "image": (
        "ghcr.io/pineforge-4pass/pineforge-release:1.0.0@sha256:"
        "b271873d0e91a9eeeb4595daaded9bdfbdbcd3925d3ec1300a833395e2004c86"
    ),
    "distributions": {
        "pineforge_data-0.3.0-py3-none-any.whl": (
            "609b3e9976ae55fc290c725731cf1dd0266c9b3eb6f3353122c8bcdc05e497bc"
        ),
        "pineforge_data-0.3.0.tar.gz": (
            "f29a2bd50f70ff46ebdf31f987260dec3123600ab5bf493741bbbd4e21aaacdc"
        ),
    },
}


def pypi_files(version: str) -> dict[str, str] | None:
    try:
        value = object_json(fetch(f"https://pypi.org/pypi/pineforge-data/{version}/json"))
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    return {entry["filename"]: entry["digests"]["sha256"] for entry in value["urls"]}


def run_belongs_to_pr(run: dict[str, Any], pr: dict[str, Any]) -> bool:
    """Match exact PR CI, allowing GitHub's empty association list after merge."""
    head = pr.get("head") or {}
    number = pr.get("number")
    if (
        not head.get("sha")
        or run.get("head_sha") != head.get("sha")
        or run.get("event") != "pull_request"
        or number is None
    ):
        return False
    pull_requests = run.get("pull_requests")
    if not isinstance(pull_requests, list):
        return False
    if pull_requests:
        return any(
            isinstance(item, dict) and item.get("number") == number for item in pull_requests
        )
    if not head.get("ref") or run.get("head_branch") != head.get("ref"):
        return False
    head_repo_name = (run.get("head_repository") or {}).get("full_name")
    if (
        not isinstance(head_repo_name, str)
        or not head_repo_name
        or head_repo_name != (head.get("repo") or {}).get("full_name")
    ):
        return False
    created_at, merged_at = run.get("created_at"), pr.get("merged_at")
    if not isinstance(created_at, str) or not isinstance(merged_at, str):
        return False
    try:
        created = datetime.fromisoformat(created_at)
        merged = datetime.fromisoformat(merged_at)
    except ValueError:
        return False
    return created.tzinfo is not None and merged.tzinfo is not None and created < merged


def candidate_gate(repo: str, pr: dict[str, Any]) -> dict[str, Any]:
    """Re-read the successful PR attempt, never substitute post-merge smoke tests."""
    meta = marker(pr)
    head = (pr.get("head") or {}).get("sha")
    require(head, "pre-merge CI evidence missing")
    assert head is not None
    runs = inventory(
        repo,
        "actions/workflows/ci.yml/runs?event=pull_request&head_sha=" + head,
        "workflow_runs",
    )
    runs = [run for run in runs if run_belongs_to_pr(run, pr)]
    require(runs, "pre-merge CI evidence missing")
    run = max(runs, key=lambda row: row["id"])
    require(meta is not None, "pre-merge release marker missing")
    assert meta is not None
    evidence = gate_for_run(
        repo, run["id"], head=pr["head"]["sha"], base=meta["base"], pr=pr["number"]
    )
    jobs = inventory(repo, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    if pr.get("merged_at"):
        require(
            all(job["completed_at"] and job["completed_at"] <= pr["merged_at"] for job in jobs),
            "candidate CI/E2E did not finish before merge",
        )
    return evidence


def tagged_source(tag: str) -> str:
    """The commit that the origin's tag names, also in a checkout that has no tags."""
    git("fetch", "origin", f"refs/tags/{tag}")
    return git("rev-parse", "FETCH_HEAD^{commit}")


def verified_package(
    repo: str,
    version: str,
    saved: dict[str, Any] | None = None,
    *,
    adopter_lock: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Observe immutable PyPI bytes, matching GitHub assets and tagged source/facts."""
    files = pypi_files(version)
    require(files is not None, "previous publication needs a wheel and sdist")
    assert files is not None
    require_files(files)
    metadata = object_json(fetch(f"https://pypi.org/pypi/pineforge-data/{version}/json"))
    require(
        {entry["filename"]: entry["digests"]["sha256"] for entry in metadata["urls"]} == files,
        "PyPI inventory moved during verification",
    )
    downloads = {}
    for entry in metadata["urls"]:
        require(
            entry["url"].startswith("https://files.pythonhosted.org/"), "unexpected PyPI source"
        )
        downloads[entry["filename"]] = fetch(entry["url"])
        require(
            sha256(downloads[entry["filename"]]) == files[entry["filename"]], "PyPI bytes differ"
        )
    release = api(repo, f"releases/tags/v{version}")
    for name, digest in files.items():
        assets = [asset for asset in release["assets"] if asset["name"] == name]
        require(len(assets) == 1, "distribution has no unique immutable release asset")
        require(
            sha256(
                gh_bytes(
                    f"repos/{repo}/releases/assets/{assets[0]['id']}",
                    accept="application/octet-stream",
                )
            )
            == digest,
            "release asset differs from PyPI",
        )
    source = tagged_source(f"v{version}")
    if (
        repo == BOOTSTRAP_PACKAGE["repo"]
        and version == BOOTSTRAP_PACKAGE["version"]
        and saved is None
        and adopter_lock is not None
        and "rollback" not in adopter_lock
        and adopter_lock.get("package_version") == BOOTSTRAP_PACKAGE["adopter_version"]
        and adopter_lock.get("previous")
        == {
            "package_version": version,
            "event_id": None,
            "image": BOOTSTRAP_PACKAGE["image"],
        }
    ):
        require(
            len(metadata["urls"]) == 2 and files == BOOTSTRAP_PACKAGE["distributions"],
            "bootstrap PyPI inventory differs from the recorded distributions",
        )
        require(
            source == BOOTSTRAP_PACKAGE["source"],
            "bootstrap tag differs from the recorded commit",
        )
        distribution_identity = {
            "package": BOOTSTRAP_PACKAGE["package"],
            "version": version,
            "distributions": files,
        }
        # Facts never existed for this release; their sentinel is absent keys.
        return {
            "provenance": BOOTSTRAP_PACKAGE["provenance"],
            **distribution_identity,
            "source": source,
            "image_digest": BOOTSTRAP_PACKAGE["image"].split("@", 1)[1],
            "deployment_id_sha256": sha256(canonical(distribution_identity)),
        }
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        snapshot(source, root)
        lock = verify_local(root)
        require(
            lock is not None and package_version(root) == version,
            "previous distribution lacks manifest/facts provenance; "
            "establish a baseline before enablement",
        )
        assert lock is not None
        wheels = [data for name, data in downloads.items() if name.endswith(".whl")]
        for wheel in wheels:
            with zipfile.ZipFile(io.BytesIO(wheel)) as zipped:
                for name in (LOCK, MANIFEST, RUNTIME):
                    member = name.removeprefix("src/")
                    require(
                        zipped.namelist().count(member) == 1
                        and zipped.read(member) == (root / name).read_bytes(),
                        "served wheel source/manifest/facts differs from the tagged source",
                    )
        verify_artifacts(lock["event"])
        actual = served(lock["event"], source, version, files)
    if saved:
        require(
            saved["state"] == "verified"
            and saved["pr"]["merge"] == source
            and saved["deployed"] == actual,
            "stored publication no longer verifies",
        )
    return actual


def stored_receipt(repo: str, version: str) -> dict[str, Any] | None:
    releases = inventory(repo, "releases")
    matching = [release for release in releases if release["tag_name"] == f"v{version}"]
    if not matching:
        return None
    assets = [asset for asset in matching[0]["assets"] if asset["name"] == "release-receipt.json"]
    require(len(assets) <= 1, "ambiguous stored completion receipt")
    if not assets:
        return None
    return object_json(
        gh_bytes(
            f"repos/{repo}/releases/assets/{assets[0]['id']}", accept="application/octet-stream"
        )
    )


def recover_applied(
    repo: str, source: Path, report: dict[str, Any], *, installed_source: str | None = None
) -> None:
    """Replay completed receipts or repair a dropped publication transition."""
    version = package_version(source)
    saved = stored_receipt(repo, version)
    if saved:
        require(
            saved["state"] == "verified" and saved["event_id"] == report["event_id"],
            "stored publication identity differs",
        )
        image_digest = verified_package(repo, version, saved)["image_digest"]
        lock = verify_local(source)
        require(lock is not None, "stored publication source lock missing")
        assert lock is not None
        require(
            image_digest == lock["event"]["image"]["digest"],
            "stored publication does not match installed defaults",
        )
        require(
            saved["release_version"] == lock["event"]["release_version"]
            and saved["event_id"] == lock["event"]["event_id"],
            "stored publication does not match installed target",
        )
        require(
            isinstance(installed_source, str) and HEX40.fullmatch(installed_source),
            "stored publication installed source missing",
        )
        report.update(saved)
        observe_outcome(
            report, "replay", "stored-verified", version=version,
            installed_source=installed_source, installed_lock_sha256=sha256(canonical(lock)),
        )
        return
    prs = inventory(repo, "pulls?state=closed&base=main&sort=updated&direction=desc")
    candidates = [
        pr
        for pr in prs
        if pr.get("merged_at") and (meta := marker(pr)) and meta["version"] == version
    ]
    require(len(candidates) == 1, "applied release has no unique merged update PR")
    pr = candidates[0]
    meta = marker(pr)
    assert meta is not None
    report["pr"] = pr_identity({**pr, "merged": True})
    report["pr"]["base_sha"] = meta["base"]
    runs = []
    page = 1
    while True:
        suffix = "" if page == 1 else f"&page={page}"
        response = api(
            repo,
            "actions/workflows/ci-post.yml/runs?event=push&per_page=100&head_sha="
            + pr["merge_commit_sha"] + suffix,
        )
        require(isinstance(response, dict), "missing workflow run observations")
        observed = response.get("workflow_runs")
        runs.extend(matching_main_runs(observed, "ci-post.yml", head=pr["merge_commit_sha"]))
        if len(observed) < 100:
            break
        page += 1
    if not runs:
        report["state"] = "testing"
        return
    run = max(runs, key=lambda run: run["id"])
    try:
        gate_for_run(repo, run["id"], head=pr["merge_commit_sha"])
    except ProofPending:
        report["state"] = "testing"
        return
    lock = verify_local(source)
    if lock:
        record_candidate(report, lock["event"], candidate_gate(repo, pr), version)
    publishers = api(repo, "actions/workflows/release.yml/runs?per_page=100")["workflow_runs"]
    matching = [row for row in publishers if row["head_sha"] == pr["merge_commit_sha"]]
    if any(row["status"] != "completed" for row in matching):
        report["state"] = "deploying"
        return
    completed = [
        row
        for row in matching
        if row["conclusion"] == "success"
        and any(
            artifact["name"] == f"release-stage-{row['run_attempt']}-50-verify"
            and not artifact["expired"]
            for artifact in inventory(repo, f"actions/runs/{row['id']}/artifacts", "artifacts")
        )
    ]
    if completed:
        # Repair a lost completion event without repeating OIDC publication.
        api(
            repo,
            "actions/workflows/pineforge-release.yml/dispatches",
            "POST",
            {
                "ref": f"v{version}",
                "inputs": {"publication_run": str(max(completed, key=lambda row: row["id"])["id"])},
            },
        )
        report.update(receipt(None))  # The pinned reporting run owns the next snapshot.
        observe_outcome(
            report, "no-target", "publication-handoff", version=version,
            publication_run=max(completed, key=lambda row: row["id"])["id"],
        )
        return
    # App token needs Actions:write only on this consumer for lost-event repair.
    api(
        repo,
        "actions/workflows/release.yml/dispatches",
        "POST",
        {"ref": "main", "inputs": {"ci_run": str(run["id"]), "bump": "patch"}},
    )
    report["state"] = "deploying"


def current_intent(root: Path, repo: str) -> None:
    """Final desired-state check; never replace a tested pin with latest."""
    git("fetch", "origin", "main")
    with tempfile.TemporaryDirectory() as temporary:
        current = Path(temporary)
        snapshot("origin/main", current)
        require(package_version(current) == package_version(root), "package version superseded")
        require(runtime_pin(current) == runtime_pin(root), "runtime default superseded")
        lock = verify_local(root)
        require(verify_local(current) == lock, "release identity superseded on main")
        if lock:
            if lock.get("rollback"):
                verify_rollback(lock, repo)
            latest = newest_ready()
            require(
                latest is not None
                and (
                    latest[0]["event_id"] == lock["event"]["event_id"]
                    or (
                        lock.get("rollback")
                        and latest[0]["event_id"] in lock.get("rejected_event_ids", [])
                    )
                ),
                "a newer hub release superseded publication",
            )
            verify_artifacts(lock["event"])
    require(api(repo, "")["default_branch"] == "main", "unexpected default branch")


def verify_rollback(lock: dict[str, Any], repo: str) -> None:
    rollback = lock["rollback"]
    saved = stored_receipt(repo, rollback["package_version"])
    require(
        saved is not None and saved["state"] == "verified", "rollback has no known-good receipt"
    )
    assert saved is not None
    actual = verified_package(repo, rollback["package_version"], saved)
    require(
        saved["event_id"] == lock["event"]["event_id"]
        and actual["source"] == rollback["source"]
        and rollback["rejected_event_id"] in lock["rejected_event_ids"],
        "rollback provenance differs from the known-good receipt",
    )


def prepare(
    root: Path, repo: str, run_id: int, output: Path, report: dict[str, Any]
) -> dict[str, str]:
    run = api(repo, f"actions/runs/{run_id}")
    require(run["event"] == "push" and run["head_branch"] == "main", "not landed main CI")
    source = run["head_sha"]
    resolve_pair = (
        os.environ.get("GITHUB_EVENT_NAME") == "workflow_run" or run.get("path") == NATIVE_WORKFLOW
    )
    if resolve_pair:
        require(
            run.get("path") in {".github/workflows/ci-post.yml", NATIVE_WORKFLOW},
            "unexpected main proof callback workflow",
        )
    # Check the associated PR before executing or checking out any candidate code.
    prs = api(repo, f"commits/{source}/pulls?per_page=100")
    matches = [
        pr
        for pr in prs
        if pr.get("merged_at")
        and pr["base"]["ref"] == "main"
        and pr["merge_commit_sha"] == source
        and marker(pr)
    ]
    if not matches:
        observe_outcome(
            report, "no-target", "ordinary-main", ci_run=run_id,
            ci_attempt=run["run_attempt"], source=source,
        )
        return {"eligible": "false"}  # Ordinary main pushes are not release requests.
    require(len(matches) == 1, "ambiguous merged release PR")
    pr = api(repo, f"pulls/{matches[0]['number']}")
    meta = marker(pr)
    require(pr["user"]["login"] == os.environ["RELEASE_BOT_LOGIN"], "unexpected release PR owner")
    require(meta is not None, "release PR marker missing")
    assert meta is not None
    require(pr["head"]["sha"] == meta["generated_head"], "release PR head changed")
    try:
        if resolve_pair:
            # Either completion re-resolves the newest pair, including current attempts.
            selected = latest_main_run(repo, "ci-post.yml", head=source)
            run_id = selected["id"]
            run = api(repo, f"actions/runs/{run_id}")
            require(
                run.get("id") == run_id
                and run.get("event") == "push"
                and run.get("head_branch") == "main"
                and run.get("head_sha") == source
                and run.get("path") == ".github/workflows/ci-post.yml",
                "counterpart is not exact-head main CI",
            )
        evidence = gate_for_run(repo, run_id, head=source)
    except ProofPending as pending:
        observe_outcome(
            report, "no-target", "main-proofs-pending", ci_run=run_id,
            ci_attempt=run["run_attempt"], source=source, pending=str(pending),
        )
        return {"eligible": "false", "waiting": "main-proofs-pending"}
    git("fetch", "origin", source)
    # Keep this process and scripts at the trusted default branch. Read source as data.
    candidate = output / "source"
    candidate.mkdir(parents=True, exist_ok=True)
    snapshot(source, candidate)
    lock = verify_local(candidate)
    event = lock["event"] if lock else None
    report.update(receipt(event, "prepare-publication"))
    report["pr"] = pr_identity(pr)
    report["pr"]["base_sha"] = meta["base"]
    require(
        git("rev-parse", f"{source}^{{tree}}") == evidence["tree"]
        and evidence["tested_sha"] == source,
        "CI source tree disagrees",
    )
    # Retain the independent pre-merge candidate gates, as required by the hub.
    # Main CI still authorizes the exact distributions we publish.
    if event:
        assert lock is not None
        record_candidate(report, event, candidate_gate(repo, pr), meta["version"])
        previous_version = lock["previous"]["package_version"]
        report["previous"] = verified_package(repo, previous_version, adopter_lock=lock)
    require(
        git("rev-parse", f"{source}^1") == meta["base"],
        "landed first parent differs from the tested base",
    )
    current_intent(candidate, repo)
    require(
        package_version(candidate) == meta["version"], "package version differs from release PR"
    )
    if meta["kind"] in {"release", "rollback"}:
        require(
            event is not None and event["event_id"] == meta["event_id"],
            "release event differs from merged PR",
        )
    dist = output / "dist"
    subprocess.run(
        [
            "gh",
            "run",
            "download",
            str(run_id),
            "--repo",
            repo,
            "--name",
            f"python-package-distributions-{run['run_attempt']}",
            "--dir",
            str(dist),
        ],
        check=True,
    )
    require(distribution_hashes(dist) == evidence["distributions"], "CI distribution bytes changed")
    (output / "evidence.json").write_bytes(json_bytes(evidence))
    version = package_version(candidate)
    served_files = pypi_files(version) or {}
    require(
        served_files.items() <= evidence["distributions"].items(),
        "PyPI version exists with different bytes",
    )
    # An upload that broke off is no publication yet. PyPI takes the same bytes a second time.
    published = served_files == evidence["distributions"]
    report["state"] = "merged" if published else "deploying"
    if event is None:
        observe_outcome(
            report, "no-target", "package-publication", ci_run=run_id,
            ci_attempt=run["run_attempt"], source=source, version=version,
        )
    return {
        "eligible": "true",
        "published": str(published).lower(),
        "sha": source,
        "tag": f"v{version}",
        "version": version,
        "ci_run": str(run_id),
        "has_target": str(event is not None).lower(),
    }


def github_release(root: Path, repo: str, directory: Path, report: dict[str, Any]) -> None:
    version = package_version(directory / "source")
    source = object_json((directory / "evidence.json").read_bytes())["head"]
    require(
        report["pr"] is None or report["pr"]["merge"] == source,
        "distribution source differs from recorded merge",
    )
    tag = f"v{version}"
    current_intent(directory / "source", repo)
    # Tags and assets are immutable. A rerun only fills absent assets.
    tags = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if tags:
        require(tagged_source(tag) == source, "existing tag source disagrees")
    releases = inventory(repo, "releases")
    existing = [release for release in releases if release["tag_name"] == tag]
    if not existing:
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--repo",
                repo,
                "--target",
                source,
                "--title",
                f"pineforge-data {tag}",
                "--generate-notes",
                "--latest=false",
            ],
            check=True,
        )
    release = api(repo, f"releases/tags/{tag}")
    assets = {asset["name"]: asset for asset in release["assets"]}
    for path in sorted((directory / "dist").iterdir()):
        if path.name in assets:
            data = gh_bytes(
                f"repos/{repo}/releases/assets/{assets[path.name]['id']}",
                accept="application/octet-stream",
            )
            require(sha256(data) == sha256(path.read_bytes()), "existing release asset differs")
        else:
            subprocess.run(["gh", "release", "upload", tag, str(path), "--repo", repo], check=True)


def verify_publication(repo: str, directory: Path, report: dict[str, Any]) -> None:
    candidate = directory / "source"
    version = package_version(candidate)
    expected = distribution_hashes(directory / "dist")
    gate = object_json((directory / "evidence.json").read_bytes())
    require(expected == gate["distributions"], "distribution drift")
    for _attempt in range(12):
        actual = pypi_files(version) or {}
        # PyPI's list can lag behind the last of the uploads; a wrong file in it never gets better.
        require(
            actual.items() <= expected.items(), "published PyPI distribution digests disagree"
        )
        if actual == expected:
            break
        time.sleep(10)
    else:
        raise ValueError("PyPI publication has no verifiable distribution inventory")
    # Read both immutable downloads, rather than treating a publish action as verification.
    metadata = object_json(fetch(f"https://pypi.org/pypi/pineforge-data/{version}/json"))
    for entry in metadata["urls"]:
        require(
            entry["url"].startswith("https://files.pythonhosted.org/"),
            "unexpected PyPI download source",
        )
        require(
            sha256(fetch(entry["url"])) == expected[entry["filename"]],
            "PyPI download bytes disagree with tested distribution",
        )
    lock = verify_local(candidate)
    if lock:
        report["deployed"] = served(lock["event"], report["pr"]["merge"], version, expected)
        require(report["previous"] is not None, "previous distribution identity missing")
    # Only the later, completed-run coordinator can claim verified and store a receipt.
    report["state"] = "deploying"
    report["timestamp"] = timestamp()
    current_intent(candidate, repo)
    subprocess.run(["gh", "release", "edit", f"v{version}", "--repo", repo, "--latest"], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "github-release", "preflight", "verify"))
    parser.add_argument("--run", type=int)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    report = (
        ProducerReceipt(object_json(args.receipt.read_bytes()))
        if args.receipt.exists()
        else receipt(None, "publish")
    )
    try:
        args.directory.mkdir(parents=True, exist_ok=True)
        if args.command != "prepare" and report["event_id"] is None:
            # Target-less package publication must carry prepare's actual decision.
            # A missing targeted receipt can never select this path by absence.
            observed = object_json((args.receipt.parent / OUTCOME_FILE).read_bytes())
            gate = object_json((args.directory / "evidence.json").read_bytes())
            require(
                set(observed) == {
                    "schema", "run_id", "run_attempt", "head_sha", "outcome",
                    "reason", "inputs", "receipt_sha256",
                }
                and observed.get("schema") == OUTCOME_SCHEMA
                and type(observed.get("run_id")) is int
                and observed["run_id"] == int(os.environ["GITHUB_RUN_ID"])
                and type(observed.get("run_attempt")) is int
                and observed["run_attempt"] == int(os.environ["GITHUB_RUN_ATTEMPT"])
                and observed.get("head_sha") == os.environ["GITHUB_SHA"]
                and observed.get("outcome") == "no-target"
                and observed.get("reason") == "package-publication"
                and observed.get("receipt_sha256") is None
                and observed.get("inputs") == {
                    "ci_run": gate["run_id"], "ci_attempt": gate["attempt"],
                    "source": gate["head"], "version": package_version(args.directory / "source"),
                }
                and verify_local(args.directory / "source") is None,
                "missing or invalid package publication outcome",
            )
            observe_outcome(
                report, "no-target", "package-publication", **observed["inputs"]
            )
        if args.command == "prepare":
            outputs = prepare(Path.cwd(), repo, args.run, args.directory, report)
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as handle:
                for key, value in outputs.items():
                    handle.write(f"{key}={value}\n")
        elif args.command == "github-release":
            github_release(Path.cwd(), repo, args.directory, report)
        elif args.command == "preflight":
            current_intent(args.directory / "source", repo)
            require(
                distribution_hashes(args.directory / "dist")
                == object_json((args.directory / "evidence.json").read_bytes())["distributions"],
                "untested upload bytes",
            )
        else:
            verify_publication(repo, args.directory, report)
    except Exception:
        report["state"] = "failed"
        raise
    finally:
        finish(report, args.receipt)


if __name__ == "__main__":
    main()
