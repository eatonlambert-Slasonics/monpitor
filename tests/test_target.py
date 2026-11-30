import os
import tempfile
import unittest

from monpitor.logsource import format_line
from monpitor.target import parse_target, resolve


def write(root, rel, text=""):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def status(host, state, now=""):
    """Same layout as status() in overnight-runs run.sh."""
    lines = [f"# Overnight run status ({host})", "", f"- **State:** {state}",
             "- **Updated:** 2026-11-26 14:05:46 PST", "- **Reports:** reports/x/"]
    if now:
        lines.append(f"- **Now:** {now}")
    lines += ["", "## This pass", "", "- gigbuddy/02-x (sonnet/low): running"]
    return "\n".join(lines) + "\n"


class FakeRepo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        write(self.root, "prompts/gigbuddy/project.conf", "host=tbot\ndir=~/gigbuddy\n")
        write(self.root, "prompts/bundledessentials/project.conf", "dir=~/workspace/BundledEssentials\n")
        write(self.root, "STATUS.md", status("blackbox", "Finished"))
        write(self.root, "STATUS-tbot.md", status("tbot", "Running", "gigbuddy/03-x on sonnet/medium"))
        write(self.root, "reports/tbot-20261125-020000/gigbuddy__02-old.md", "old")
        write(self.root, "reports/tbot-20261126-020000/gigbuddy__03-new.md", "new")
        write(self.root, "reports/tbot-20261126-020000/BLOCKED", "why")
        write(self.root, "reports/20261126-010000/bundledessentials__01-a.md", "a")


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepo()
        self.root = self.repo.root

    def tearDown(self):
        self.repo.tmp.cleanup()

    def test_parse(self):
        self.assertEqual(parse_target(""), ("auto", "", ""))
        self.assertEqual(parse_target("# c\ngigbuddy\n"), ("project", "gigbuddy", ""))
        self.assertEqual(parse_target("host:TBOT"), ("host", "tbot", ""))
        self.assertEqual(parse_target("gigbuddy@latest"), ("report", "gigbuddy", "latest"))
        self.assertEqual(parse_target("gigbuddy@"), ("report", "gigbuddy", "latest"))

    def test_project_live_when_host_running(self):
        v = resolve(self.root, "gigbuddy")
        self.assertEqual((v.kind, v.host), ("live", "tbot"))
        self.assertEqual(v.note, "Running: gigbuddy/03-x on sonnet/medium")

    def test_project_falls_back_to_report_when_idle(self):
        v = resolve(self.root, "bundledessentials")
        self.assertEqual(v.kind, "report")
        self.assertEqual(v.files, ["bundledessentials__01-a.md"])

    def test_latest_report(self):
        v = resolve(self.root, "gigbuddy@latest")
        self.assertEqual(os.path.basename(v.report_dir), "tbot-20261126-020000")
        self.assertEqual(v.files, ["BLOCKED", "gigbuddy__03-new.md"])

    def test_named_report(self):
        v = resolve(self.root, "gigbuddy@tbot-20261125-020000")
        self.assertEqual(v.files, ["gigbuddy__02-old.md"])
        self.assertEqual(v.host, "tbot")

    def test_auto_follows_running_host(self):
        self.assertEqual(resolve(self.root, "auto").host, "tbot")
        write(self.root, "STATUS-tbot.md", status("tbot", "Stopped (blocked)", "running out of time"))
        v = resolve(self.root, "auto")
        self.assertEqual(v.kind, "report")
        self.assertEqual(os.path.basename(v.report_dir), "tbot-20261126-020000")

    def test_unknown_project(self):
        self.assertEqual(resolve(self.root, "nope").kind, "empty")


class FormatTests(unittest.TestCase):
    def test_plain_and_ansi(self):
        self.assertEqual(format_line("\x1b[32mok\x1b[0m\n"), ["ok"])

    def test_stream_json(self):
        line = '{"type":"assistant","message":{"content":[{"type":"text","text":"hi\\nthere"},' \
               '{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
        self.assertEqual(format_line(line), ["hi", "there", "  > Bash ls"])
        self.assertEqual(format_line('{"type":"rate_limit"}'), [])


class CastTests(unittest.TestCase):
    def test_scaling_and_bytes(self):
        try:
            import av
        except ImportError:
            self.skipTest("av not installed")
        from monpitor.cast import frame_bytes, scaled_size
        self.assertEqual(scaled_size(1920, 1080, 1280), (1280, 720))
        self.assertEqual(scaled_size(1001, 601, 1280), (1000, 600))
        frame = av.VideoFrame(1920, 1080, "yuv420p").reformat(width=1278, height=718)
        self.assertEqual(len(frame_bytes(frame)), 1278 * 718 * 3 // 2)



class StyleTests(unittest.TestCase):
    def kinds(self, line):
        from monpitor.style import spans
        return [k for _, k in spans(line) if k]

    def test_progress_lines(self):
        self.assertEqual(self.kinds("[14:05:25]   dont-forget/24-x | Bash: git push"),
                         ["time", "name", "sep", "tool", "sep"])
        self.assertIn("says", self.kinds("[14:05:39]   p/r | says: done it"))
        self.assertIn("error", self.kinds("[14:05:30]   p/r | tool error: Exit code 128"))
        self.assertIn("ok", self.kinds("[14:05:39]   p/r | done: success, 5 turns, ~$0.28"))

    def test_runner_lines(self):
        self.assertEqual(self.kinds("[Thu Nov 26 02:05:40 PM PST 2026] p/r finished, exit 0"), ["time", "ok"])
        self.assertEqual(self.kinds("[Thu Nov 26 02:05:40 PM PST 2026] p/r finished, exit 1"), ["time", "error"])
        self.assertEqual(self.kinds("[Thu Nov 26 02:05:40 PM PST 2026] starting p/r (model x)"), ["time", "start"])

    def test_ansi_cuts_to_width(self):
        from monpitor.style import ansi, spans
        out = ansi(spans("[14:05:25]   proj/run | Bash: " + "x" * 200), 40)
        plain = __import__("re").sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertEqual(len(plain), 40)


class GitConnectionTest(unittest.TestCase):
    def test_backoff_doubles_and_caps(self):
        from monpitor.target import MAX_BACKOFF, next_delay
        self.assertEqual(next_delay(5, 0), 5)
        self.assertEqual(next_delay(5, 1), 5)
        self.assertEqual(next_delay(5, 2), 10)
        self.assertEqual(next_delay(5, 3), 20)
        self.assertEqual(next_delay(5, 20), MAX_BACKOFF)

    def test_git_reuses_one_ssh_connection(self):
        from monpitor import target
        old = os.environ.pop("GIT_SSH_COMMAND", None)
        try:
            ssh = target.git_env()["GIT_SSH_COMMAND"]
            self.assertIn("ControlMaster=auto", ssh)
            self.assertIn("ControlPersist", ssh)
            self.assertIn("BatchMode=yes", ssh)
        finally:
            if old is not None:
                os.environ["GIT_SSH_COMMAND"] = old


class RunGitTest(unittest.TestCase):
    """run_git with sh standing in for git."""

    def run_sh(self, script, timeout=10):
        import asyncio
        import time
        from monpitor.target import run_git
        t = time.monotonic()
        out = asyncio.run(run_git(["-c", script], None, timeout=timeout, program="sh"))
        return out, time.monotonic() - t

    def test_background_child_holding_stderr_does_not_block(self):
        # Like a ControlPersist ssh master left running with git's stderr.
        out, took = self.run_sh("sleep 5 </dev/null >/dev/null & echo abc123")
        self.assertEqual(out, "abc123")
        self.assertLess(took, 3)

    def test_error_text_is_kept(self):
        import asyncio
        from monpitor.target import run_git
        with self.assertRaises(RuntimeError) as cm:
            asyncio.run(run_git(["-c", "echo closed by remote host >&2; exit 128"], None, program="sh"))
        self.assertIn("closed by remote host", str(cm.exception))

    def test_hang_times_out(self):
        import asyncio
        from monpitor.target import run_git
        with self.assertRaises(RuntimeError) as cm:
            asyncio.run(run_git(["-c", "sleep 30"], None, timeout=0.5, program="sh"))
        self.assertIn("no answer", str(cm.exception))


class OfflineTest(unittest.TestCase):
    """GitHub unreachable but a clone exists: keep showing the last copy."""

    def test_shows_last_copy_when_github_fails(self):
        import asyncio
        from types import SimpleNamespace
        from unittest import mock
        from monpitor import target

        repo = FakeRepo()
        self.addCleanup(repo.tmp.cleanup)
        os.makedirs(os.path.join(repo.root, ".git"))
        write(repo.root, "monitor/target", "gigbuddy\n")
        cfg = SimpleNamespace(checkout_path=repo.root, poll_seconds=5, branch="main", repo_url="x")
        views = []
        w = target.TargetWatcher(cfg, views.append)
        w.url_synced = True

        async def fail(*args):
            raise RuntimeError("git ls-remote: Connection closed by remote host")

        class Stop(Exception):
            pass

        async def stop(_):
            raise Stop

        async def go():
            with mock.patch.object(w, "git", fail), \
                 mock.patch.object(target, "drop_shared_connection", mock.AsyncMock()), \
                 mock.patch.object(target.asyncio, "sleep", stop):
                with self.assertRaises(Stop):
                    await w.run()

        asyncio.run(go())
        self.assertEqual((views[-1].kind, views[-1].host), ("live", "tbot"))
        self.assertIn("Can't reach GitHub since", views[-1].note)
        self.assertIn("closed by remote host", w.error)


if __name__ == "__main__":
    unittest.main()
