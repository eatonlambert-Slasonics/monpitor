"""Lock files left in the checkout by a killed or crashed git."""

import asyncio
import os
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from monpitor import target


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


def touch(path, age=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w"):
        pass
    then = time.time() - age
    os.utime(path, (then, then))
    return path


class CheckTest(unittest.TestCase):
    """A real shallow clone of a local origin that has moved on since."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        origin = os.path.join(tmp.name, "origin")
        os.mkdir(origin)
        git(origin, "init", "-q", "-b", "main")
        git(origin, "commit", "-q", "--allow-empty", "-m", "one")
        cfg = SimpleNamespace(checkout_path=os.path.join(tmp.name, "clone"), repo_url="file://" + origin,
                              branch="main", queue_panel_width=0, poll_seconds=1)
        self.watcher = target.TargetWatcher(cfg, lambda view: None)
        asyncio.run(self.watcher.refresh(force=True))
        touch(os.path.join(origin, "new.txt"))
        git(origin, "add", "new.txt")
        git(origin, "commit", "-q", "-m", "two")
        self.new_file = os.path.join(cfg.checkout_path, "new.txt")
        self.lock = os.path.join(cfg.checkout_path, ".git", "shallow.lock")

    def test_stale_lock_is_removed_and_fetch_works(self):
        touch(self.lock, age=target.STALE_LOCK_AGE + 60)
        with self.assertLogs("monpitor.target", "WARNING") as logs:
            asyncio.run(self.watcher.refresh())
        self.assertFalse(os.path.exists(self.lock))
        self.assertTrue(os.path.exists(self.new_file))
        self.assertIn(self.lock, logs.output[0])

    def test_fresh_lock_is_left_alone(self):
        touch(self.lock, age=target.STALE_LOCK_AGE - 60)
        with self.assertRaisesRegex(RuntimeError, "shallow.lock"):
            asyncio.run(self.watcher.refresh())
        self.assertTrue(os.path.exists(self.lock))

    def test_stale_lock_kept_while_our_git_runs_there(self):
        touch(self.lock, age=target.STALE_LOCK_AGE + 60)
        key = os.path.realpath(self.watcher.repo)
        with mock.patch.dict(target._running, {key: 1}):
            target.remove_stale_locks(self.watcher.repo)
        self.assertTrue(os.path.exists(self.lock))


class TimeoutTest(unittest.TestCase):
    """sh standing in for a slow git."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.repo = os.path.join(self.root, "checkout")
        dot_git = os.path.join(self.repo, ".git")
        self.locks = [touch(os.path.join(dot_git, n)) for n in
                      (*target.GIT_LOCKS, "refs/remotes/origin/main.lock")]
        outside = os.path.join(self.root, "elsewhere")
        self.others = [touch(p) for p in (
            os.path.join(self.root, ".git", "shallow.lock"),
            os.path.join(self.repo, "index.lock"),
            os.path.join(dot_git, "config"),
            os.path.join(outside, "x.lock"),
        )]
        os.symlink(outside, os.path.join(dot_git, "refs", "link"))

    def run_slow(self, script):
        with self.assertRaisesRegex(RuntimeError, "no answer"):
            asyncio.run(target.run_git(["-c", script], self.repo, timeout=0.5, program="sh"))

    def check_cleaned(self):
        self.assertEqual([p for p in self.locks if os.path.exists(p)], [])
        self.assertEqual([p for p in self.others if not os.path.exists(p)], [])

    def test_sigterm_first_then_locks_removed(self):
        with self.assertLogs("monpitor.target", "WARNING") as logs:
            self.run_slow("trap 'echo > got-term; kill $!; exit 1' TERM; sleep 30 >/dev/null & wait")
        self.assertTrue(os.path.exists(os.path.join(self.repo, "got-term")))
        self.assertEqual(len(logs.output), len(self.locks))
        self.check_cleaned()

    def test_sigkill_when_sigterm_is_ignored(self):
        start = time.monotonic()
        with mock.patch.object(target, "TERM_GRACE", 0.5), self.assertLogs("monpitor.target", "WARNING"):
            self.run_slow("trap '' TERM; exec sleep 30")
        self.assertLess(time.monotonic() - start, 5)
        self.check_cleaned()

    def test_ordinary_failure_removes_nothing(self):
        with self.assertRaises(RuntimeError):
            asyncio.run(target.run_git(["-c", "exit 1"], self.repo, program="sh"))
        self.assertTrue(all(os.path.exists(p) for p in self.locks))


if __name__ == "__main__":
    unittest.main()
