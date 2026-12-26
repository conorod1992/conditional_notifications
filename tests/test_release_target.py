"""Preflight checks for the manual release workflow."""

import json
import subprocess
from unittest.mock import Mock

import pytest
from scripts import check_release_target as release

REPO = "example/integration"
SOURCE = "1" * 40
MAIN = f"{SOURCE}\trefs/heads/main"
STABLE = {"tag_name": "v1.5.1", "draft": False, "prerelease": False}


@pytest.fixture
def lookup(monkeypatch):
    """Supply only local test responses for the GitHub and Git lookups."""
    monkeypatch.setattr(release, "current_version", lambda: "1.5.1")
    mock = Mock()
    monkeypatch.setattr(release, "_output", mock)
    return mock


@pytest.mark.parametrize("current", ["1.5.1", "1.6.0"])
def test_accept_next_version_or_retry(monkeypatch, lookup, current):
    monkeypatch.setattr(release, "current_version", lambda: current)
    lookup.side_effect = [json.dumps([[STABLE]]), "v1.5.1", SOURCE, MAIN]
    release.check_release_target(REPO, "1.6.0")
    lookup.assert_called_with("git", "ls-remote", "origin", "refs/heads/main", "refs/tags/v1.6.0")


@pytest.mark.parametrize("target", ["1.6", "v1.6.0", "1.06.0", "1.6.0\nother=value"])
def test_reject_invalid_version_before_lookups(lookup, target):
    with pytest.raises(SystemExit, match="format"):
        release.check_release_target(REPO, target)
    lookup.assert_not_called()


def test_refuse_release_on_later_page_including_drafts(lookup):
    draft = {**STABLE, "tag_name": "v1.6.0", "draft": True}
    lookup.return_value = json.dumps([[STABLE], [draft]])
    with pytest.raises(SystemExit, match="already exists"):
        release.check_release_target(REPO, "1.6.0")


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (["[]"], "verify the published"),
        ([json.dumps([[STABLE]]), "v1.5.0"], "disagrees"),
        ([json.dumps([[STABLE]]), "v1.5.1", SOURCE, ""], "main no longer"),
        ([json.dumps([[STABLE]]), "v1.5.1", SOURCE, MAIN.replace("1", "2")], "main no longer"),
        (
            [json.dumps([[STABLE]]), "v1.5.1", SOURCE, MAIN + f"\n{SOURCE}\trefs/tags/v1.6.0"],
            "Tag v1.6.0",
        ),
    ],
)
def test_refuse_unverified_or_conflicting_target(lookup, response, error):
    lookup.side_effect = response
    with pytest.raises(SystemExit, match=error):
        release.check_release_target(REPO, "1.6.0")


@pytest.mark.parametrize("failure_index", [0, 1, 3])
def test_transport_errors_stop_publication(lookup, failure_index):
    calls = [json.dumps([[STABLE]]), "v1.5.1", SOURCE, MAIN]
    calls[failure_index] = subprocess.CalledProcessError(1, ["lookup"])
    lookup.side_effect = calls
    with pytest.raises(subprocess.CalledProcessError):
        release.check_release_target(REPO, "1.6.0")
