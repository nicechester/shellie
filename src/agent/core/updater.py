"""Self-update from the latest release tag (issue #64).

Pure git logic with no Telegram code. The /update handler asks for
confirmation, calls apply(), and restarts the process. This module only
inspects the checkout and fast-forwards it to the newest X.Y.Z tag.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from src.agent.config import BASE_DIR
from src.agent.version import __version__

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_VERSION_LINE_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)
_GIT_TIMEOUT = 120
_MAX_LISTED_COMMITS = 20
_MAX_LISTED_FILES = 15
_SECRET_MARKERS = ("TOKEN", "KEY", "SECRET", "PASSWORD")

UP_TO_DATE = "up_to_date"
UPDATE = "update"
DIRTY = "dirty"
DIVERGED = "diverged"
NOT_GIT = "not_git"
ERROR = "error"


@dataclass
class Plan:
    state: str
    message: str
    current: str
    latest: Optional[str] = None
    commits: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    file_count: int = 0


def semver(text: str) -> Optional[Tuple[int, int, int]]:
    """Parse a plain X.Y.Z version into a comparable tuple, or None."""
    m = _SEMVER_RE.match((text or "").strip())
    if m is None:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _tail(text: str, limit: int = 300) -> str:
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def _git(root: str, args: List[str]) -> Tuple[int, str]:
    """Run git in root without a shell. Secret-looking env vars are not passed on."""
    env = {
        k: v for k, v in os.environ.items()
        if not any(marker in k.upper() for marker in _SECRET_MARKERS)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git"] + args,
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_GIT_TIMEOUT,
            universal_newlines=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout or "")


def _is_checkout(root: str) -> bool:
    code, out = _git(root, ["rev-parse", "--show-toplevel"])
    if code != 0:
        return False
    return os.path.realpath(out.strip()) == os.path.realpath(root)


def _latest_release(root: str) -> Optional[str]:
    """Highest X.Y.Z tag in the checkout, or None."""
    code, out = _git(root, ["tag", "--list"])
    if code != 0:
        return None
    best: Optional[str] = None
    best_key: Optional[Tuple[int, int, int]] = None
    for line in out.splitlines():
        name = line.strip()
        key = semver(name)
        if key is not None and (best_key is None or key > best_key):
            best, best_key = name, key
    return best


def _on_disk_version(root: str) -> Optional[str]:
    """__version__ as written in the checkout (not the running process)."""
    try:
        with open(os.path.join(root, "src", "agent", "version.py"), "r", encoding="utf-8") as f:
            m = _VERSION_LINE_RE.search(f.read())
    except OSError:
        return None
    return m.group(1) if m else None


def check(root: Optional[str] = None, current: Optional[str] = None) -> Plan:
    """Inspect the checkout and fetch tags. Changes nothing except git's fetch."""
    root = root or BASE_DIR
    current = current or __version__
    if not _is_checkout(root):
        return Plan(NOT_GIT, "This install is not a git checkout, so /update cannot run here.", current)

    code, out = _git(root, ["status", "--porcelain", "--untracked-files=no"])
    if code != 0:
        return Plan(ERROR, "git status failed: " + _tail(out), current)
    if out.strip():
        return Plan(
            DIRTY,
            "Tracked files have local changes. Commit or stash them, then run /update again.",
            current,
        )

    code, out = _git(root, ["fetch", "--tags", "--quiet", "origin"])
    if code != 0:
        return Plan(ERROR, "Could not reach origin: " + _tail(out), current)

    latest = _latest_release(root)
    if latest is None:
        return Plan(ERROR, "No X.Y.Z release tags found on origin.", current)

    ref = "refs/tags/" + latest
    latest_key = semver(latest)
    current_key = semver(current)
    if current_key is not None and latest_key is not None and latest_key <= current_key:
        return Plan(UP_TO_DATE, "Already on the latest release ({}).".format(current), current, latest)

    # Fast-forward is possible only if HEAD is an ancestor of the release tag.
    if _git(root, ["merge-base", "--is-ancestor", "HEAD", ref])[0] != 0:
        if _git(root, ["merge-base", "--is-ancestor", ref, "HEAD"])[0] == 0:
            return Plan(
                UP_TO_DATE,
                "Checkout already contains release {}, but this process runs {}. Restart to load it.".format(
                    latest, current
                ),
                current,
                latest,
            )
        return Plan(
            DIVERGED,
            "Local commits are not in release {}, so a fast-forward is impossible. Update by hand.".format(latest),
            current,
            latest,
        )

    code, out = _git(root, ["log", "--format=%s", "HEAD.." + ref])
    commits = [line for line in out.splitlines() if line.strip()] if code == 0 else []
    code, out = _git(root, ["diff", "--name-only", "HEAD", ref])
    files = [line for line in out.splitlines() if line.strip()] if code == 0 else []
    return Plan(
        UPDATE,
        "Update {} → {}".format(current, latest),
        current,
        latest,
        commits=commits[:_MAX_LISTED_COMMITS],
        files=files[:_MAX_LISTED_FILES],
        file_count=len(files),
    )


def apply(tag: str, root: Optional[str] = None, current: Optional[str] = None) -> Tuple[bool, str]:
    """Fast-forward to tag if it is still the latest release. Returns (ok, message).

    Re-runs check() first, so a dirty tree or a newer release since the
    confirmation prompt stops the update.
    """
    root = root or BASE_DIR
    plan = check(root, current)
    if plan.state != UPDATE:
        return False, plan.message
    if plan.latest != tag:
        return False, "A newer release ({}) is now latest. Run /update again.".format(plan.latest)

    code, out = _git(root, ["merge", "--ff-only", "--quiet", "refs/tags/" + tag])
    if code != 0:
        return False, "Fast-forward failed: " + _tail(out)

    on_disk = _on_disk_version(root)
    if on_disk != tag:
        return False, "Checkout reports version {} after the update, expected {}.".format(on_disk, tag)
    return True, "Updated {} → {}.".format(plan.current, tag)
