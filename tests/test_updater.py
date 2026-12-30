from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

from src.agent.core import updater


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    out = subprocess.run(["git"] + list(args), cwd=cwd, env=env, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    return out.stdout.strip()


def _write_version(root, version):
    path = os.path.join(root, "src", "agent", "version.py")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write('__version__ = "%s"\n' % version)


class UpdaterTests(unittest.TestCase):
    """Each test builds an origin with two release tags and a checkout at 1.0.0."""

    def setUp(self):
        base = tempfile.mkdtemp(prefix="shellie-upd-")
        self.addCleanup(shutil.rmtree, base, True)
        self.origin = os.path.join(base, "origin")
        self.install = os.path.join(base, "install")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q")
        _write_version(self.origin, "1.0.0")
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-q", "-m", "Release 1.0.0")
        _git(self.origin, "tag", "1.0.0")
        _write_version(self.origin, "1.1.0")
        _git(self.origin, "commit", "-qam", "Add feature X")
        _git(self.origin, "tag", "1.1.0")
        _git(base, "clone", "-q", self.origin, self.install)
        _git(self.install, "reset", "-q", "--hard", "1.0.0")

    def test_newer_release_is_offered(self):
        plan = updater.check(self.install, current="1.0.0")
        self.assertEqual(plan.state, updater.UPDATE)
        self.assertEqual(plan.latest, "1.1.0")
        self.assertEqual(plan.commits, ["Add feature X"])
        self.assertIn("src/agent/version.py", plan.files)

    def test_same_release_is_up_to_date(self):
        plan = updater.check(self.install, current="1.1.0")
        self.assertEqual(plan.state, updater.UP_TO_DATE)

    def test_dirty_tracked_file_blocks_update(self):
        with open(os.path.join(self.install, "src", "agent", "version.py"), "a", encoding="utf-8") as f:
            f.write("# local edit\n")
        plan = updater.check(self.install, current="1.0.0")
        self.assertEqual(plan.state, updater.DIRTY)

    def test_local_commit_not_in_release_is_diverged(self):
        with open(os.path.join(self.install, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local\n")
        _git(self.install, "add", "local.txt")
        _git(self.install, "commit", "-q", "-m", "Local change")
        plan = updater.check(self.install, current="1.0.0")
        self.assertEqual(plan.state, updater.DIVERGED)

    def test_plain_directory_is_not_a_checkout(self):
        plain = tempfile.mkdtemp(prefix="shellie-plain-")
        self.addCleanup(shutil.rmtree, plain, True)
        plan = updater.check(plain, current="1.0.0")
        self.assertEqual(plan.state, updater.NOT_GIT)

    def test_apply_fast_forwards_to_latest_release(self):
        ok, msg = updater.apply("1.1.0", self.install, current="1.0.0")
        self.assertTrue(ok, msg)
        self.assertEqual(updater._on_disk_version(self.install), "1.1.0")

    def test_apply_refuses_stale_target(self):
        ok, msg = updater.apply("0.9.0", self.install, current="1.0.0")
        self.assertFalse(ok)
        self.assertEqual(updater._on_disk_version(self.install), "1.0.0")

    def test_apply_refuses_dirty_tree(self):
        with open(os.path.join(self.install, "src", "agent", "version.py"), "a", encoding="utf-8") as f:
            f.write("# local edit\n")
        ok, _msg = updater.apply("1.1.0", self.install, current="1.0.0")
        self.assertFalse(ok)

    def test_semver_parsing(self):
        self.assertEqual(updater.semver("1.4.2"), (1, 4, 2))
        self.assertIsNone(updater.semver("1.4"))
        self.assertIsNone(updater.semver("1.4.2-rc1"))
        self.assertIsNone(updater.semver(None))


if __name__ == "__main__":
    unittest.main()
