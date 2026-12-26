"""Check the current checkout against GitHub immediately before release writes."""

from __future__ import annotations

import json
import os
import subprocess

from scripts.set_release_version import SEMVER, current_version


def _output(*args: str) -> str:
    # A transport, permissions or API error must stop the release.
    return subprocess.check_output(args, text=True).strip()


def _latest_version(repo: str, tag: str) -> str:
    pages = json.loads(
        _output("gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    )
    if (
        not isinstance(pages, list)
        or not pages
        or not all(isinstance(page, list) for page in pages)
    ):
        raise SystemExit("Could not verify the published release list")
    stable = set()
    for page in pages:
        for release in page:
            if release["tag_name"] == tag:
                raise SystemExit(f"Release {tag} already exists")
            if not release["draft"] and not release["prerelease"]:
                stable.add(release["tag_name"])
    if not stable:
        return "0.0.0"

    latest = _output("gh", "api", f"repos/{repo}/releases/latest", "--jq", ".tag_name")
    if latest not in stable:
        raise SystemExit("Latest release disagrees with the published release list")
    return latest.removeprefix("v")


def check_release_target(repo: str, target: str) -> None:
    """Allow a new release or a retry with its metadata already staged."""
    if not SEMVER.fullmatch(target) or any(
        part.startswith("0") and len(part) > 1 for part in target.split(".")
    ):
        raise SystemExit("Release version must use X.Y.Z format without leading zeros")
    current = current_version()
    tag = f"v{target}"
    latest = _latest_version(repo, tag)
    if not SEMVER.fullmatch(latest):
        raise SystemExit(f"Invalid latest release version {latest!r}")
    if tuple(map(int, target.split("."))) <= tuple(map(int, latest.split("."))):
        raise SystemExit(f"Release {target} must be newer than {latest}")
    if current not in {latest, target}:
        raise SystemExit(f"Tracked version must be {latest} or {target}, found {current}")

    head = _output("git", "rev-parse", "HEAD")
    tag_ref = f"refs/tags/{tag}"
    refs = _output("git", "ls-remote", "origin", "refs/heads/main", tag_ref)
    remote = {}
    for line in refs.splitlines():
        sha, ref = line.split("\t")
        remote[ref] = sha
    if tag_ref in remote:
        raise SystemExit(f"Tag {tag} already exists")
    if remote.get("refs/heads/main") != head:
        raise SystemExit(f"main no longer points at {head}. Re-run Release from current main.")


if __name__ == "__main__":
    check_release_target(os.environ["GITHUB_REPOSITORY"], os.environ["TARGET_VERSION"])
