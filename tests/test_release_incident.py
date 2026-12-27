"""The standing alarm of failed runs that no release event names: when it speaks, and what closes it."""

import copy

import pytest

from release_chain import automation, reporting

REPO = "pineforge-4pass/pineforge-data"
RUNS = f"https://github.com/{REPO}/actions/runs"
STANDING = "Data release failed: runs without a release event"


class Issues:
    """GitHub's issues of one repository, with their states and comments."""

    def __init__(self):
        self.rows, self.comments = [], []

    def api(self, repo, endpoint, method="GET", data=None):
        assert repo == REPO
        route = endpoint.split("?")[0].split("/")
        if method == "GET":
            assert route == ["issues"]
            return copy.deepcopy(self.rows)
        if route == ["issues"]:
            assert method == "POST"
            self.rows.append({"number": 41 + len(self.rows), "state": "open", **data})
            return copy.deepcopy(self.rows[-1])
        issue, = [row for row in self.rows if row["number"] == int(route[1])]
        if route[2:] == ["comments"]:
            assert method == "POST"
            self.comments.append((issue["title"], data["body"]))
        else:
            assert method == "PATCH" and len(route) == 2
            issue.update(data)
        return copy.deepcopy(issue)

    def standing(self):
        issue, = [row for row in self.rows if row["title"] == STANDING]
        return issue


@pytest.fixture
def issues(monkeypatch):
    seen = Issues()
    monkeypatch.setattr(reporting, "api", seen.api)
    monkeypatch.setattr(automation, "api", seen.api)
    return seen


@pytest.fixture
def report(monkeypatch):
    def send(run, state, stage="publication", event=None):
        monkeypatch.setenv("GITHUB_RUN_ID", str(run))
        reporting.incident(REPO, {"state": state, "event_id": event, "ci": {"run_id": 7},
                                  "pr": None}, "release-owner", stage)
    return send


def test_a_release_closes_the_alarm_that_an_older_run_left_open(issues, report):
    report(3100, "failed", "reconcile")
    assert issues.standing()["state"] == "open" and not issues.comments
    report(3200, "verified", event="sha256:one")
    assert issues.standing()["state"] == "closed"
    assert issues.comments == [(STANDING, f"Released since: {RUNS}/3200")]
    assert [row["state"] for row in issues.rows] == ["closed", "closed"]
    report(3300, "verified", event="sha256:two")
    assert len(issues.comments) == 1


def test_the_alarm_speaks_when_it_opens_and_not_at_every_stage_behind_that(issues, report):
    report(3100, "failed", "reconcile")
    report(3200, "verified", event="sha256:one")
    issues.comments.clear()
    # The same stage as last time, too: what counts is that it was closed.
    for run, stage in ((3300, "reconcile"), (3301, "prepare-publication"), (3302, "reconcile")):
        report(run, "failed", stage)
        assert issues.standing()["state"] == "open"
        assert f"{RUNS}/{run})" in issues.standing()["body"]
        assert f"Stage: `{stage}`" in issues.standing()["body"]
    assert len(issues.comments) == 1
    title, words = issues.comments[0]
    assert title == STANDING and f"{RUNS}/3300)" in words


def test_a_release_that_began_before_the_failed_run_doesn_t_close_the_alarm(issues, report):
    report(3400, "failed", "reconcile")
    report(3399, "verified", event="sha256:one")
    assert issues.standing()["state"] == "open" and not issues.comments
    # Run numbers of another length are numbers, too.
    report(990, "verified", event="sha256:one")
    assert issues.standing()["state"] == "open"
    report(10000, "verified", event="sha256:one")
    assert issues.standing()["state"] == "closed"


def test_the_incident_of_a_release_itself_still_tells_every_new_stage(issues, report):
    for run, stage in ((3100, "adapter"), (3101, "publication"), (3102, "publication")):
        report(run, "failed", stage, "sha256:one")
    assert [title for title, _ in issues.comments] == ["Data release failed: sha256:one"]
    assert [row["title"] for row in issues.rows] == ["Data release failed: sha256:one"]
