"""The GitHub link of a file under the served root, from the repository's `origin` remote."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from md_viewer.diff import git

# https://github.com/o/r(.git), git@github.com:o/r.git, ssh://git@github.com/o/r.git
REMOTE = re.compile(r"^(?:(?:https?|ssh|git)://)?(?:[^@/]+@)?github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")


def parse_remote(url: str) -> tuple[str, str] | None:
    """Owner and repo of a github.com remote URL, or None for any other."""
    match = REMOTE.match(url.strip())
    if match is None:
        return None
    owner, repo = match.groups()
    return str(owner), str(repo)


def github_url(root: Path, rel: Path) -> str | None:
    """Where the file `rel` under `root` is on GitHub, on the branch checked out (the commit, on a detached HEAD).
    None when the root isn't in a repository whose `origin` is on github.com."""
    root = root.resolve()
    top = git(root, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    remote = parse_remote(git(root, "remote", "get-url", "origin") or "")
    if remote is None:
        return None
    ref = (git(root, "symbolic-ref", "--short", "-q", "HEAD") or git(root, "rev-parse", "HEAD") or "HEAD").strip()
    try:
        path = (root / rel).relative_to(Path(top.strip()).resolve()).as_posix()
    except ValueError:
        return None
    owner, repo = remote
    return f"https://github.com/{quote(owner)}/{quote(repo)}/blob/{quote(ref)}/{quote(path)}"
