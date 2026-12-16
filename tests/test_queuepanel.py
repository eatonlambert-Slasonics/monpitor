import os
import tempfile
import unittest

from monpitor import queuepanel as qp
from monpitor.config import load
from monpitor.console import ConsoleRenderer
from monpitor.logsource import LineBuffer


def write(root, rel, text=""):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def status(state, now=""):
    out = f"# Overnight run status\n\n- **State:** {state}\n- **Updated:** x\n"
    return out + (f"- **Now:** {now}\n" if now else "")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        write(self.root, "queue.txt", "# comment\n\n00-first | a.md | allow-push\n"
                                      "01-tb | b.md | host=tbot dir=~/x\n")
        write(self.root, "prompts/proj/project.conf", "# c\nhost=tbot\ndir=~/p # trailing\n")
        for n in ("02-b.md", "01-a.md", "README.md", "_draft.md", "notes.txt"):
            write(self.root, f"prompts/proj/{n}")
        write(self.root, "prompts/bd/project.conf", "dir=~/bd\n")  # no host= -> blackbox
        write(self.root, "prompts/bd/05-x.md")
        write(self.root, "prompts/noconf/01-y.md")  # no project.conf: never runs
        write(self.root, "completed.txt", "00-first\nbd/05-x\n")
        write(self.root, "completed-tbot.txt", "proj/01-a\n")
        write(self.root, "STATUS.md", status("Finished"))
        write(self.root, "STATUS-tbot.md", status("Running", "proj/02-b on sonnet/medium (started 01:00)"))

    def by_name(self):
        return {i.name: i for i in qp.load_queue(self.root)}


class ParsingTests(Fixture):
    def test_queue_txt_skips_comments_and_blanks_and_reads_host(self):
        items = qp.queue_items(self.root)
        self.assertEqual([(i.name, i.host) for i in items], [("00-first", "blackbox"), ("01-tb", "tbot")])

    def test_prompt_folders_filter_and_order(self):
        names = [i.name for i in qp.project_items(self.root)]
        self.assertEqual(names, ["bd/05-x", "proj/01-a", "proj/02-b"])

    def test_project_conf_host(self):
        items = {i.name: i.host for i in qp.project_items(self.root)}
        self.assertEqual(items["proj/01-a"], "tbot")
        self.assertEqual(items["bd/05-x"], "blackbox")

    def test_completed_and_running_states(self):
        s = {n: i.state for n, i in self.by_name().items()}
        self.assertEqual(s["00-first"], qp.DONE)
        self.assertEqual(s["bd/05-x"], qp.DONE)
        self.assertEqual(s["proj/01-a"], qp.DONE)
        self.assertEqual(s["proj/02-b"], qp.RUNNING)
        self.assertEqual(s["01-tb"], qp.PENDING)

    def test_not_running_when_state_finished(self):
        write(self.root, "STATUS-tbot.md", status("Finished", "proj/02-b on sonnet/medium"))
        self.assertEqual(self.by_name()["proj/02-b"].state, qp.PENDING)

    def test_deploying_counts_as_running(self):
        write(self.root, "STATUS-tbot.md", status("Deploying", "01-tb on sonnet/low"))
        self.assertEqual(self.by_name()["01-tb"].state, qp.RUNNING)

    def test_running_only_matches_its_own_host(self):
        write(self.root, "STATUS.md", status("Running", "proj/02-b on sonnet/medium"))
        write(self.root, "STATUS-tbot.md", status("Finished"))
        self.assertEqual(self.by_name()["proj/02-b"].state, qp.PENDING)

    def test_missing_files_do_not_crash(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(qp.load_queue(empty), [])
        os.remove(os.path.join(self.root, "completed.txt"))
        os.remove(os.path.join(self.root, "STATUS-tbot.md"))
        s = self.by_name()
        self.assertEqual(s["00-first"].state, qp.PENDING)
        self.assertEqual(s["proj/02-b"].state, qp.PENDING)

    def test_unparsable_bytes_are_tolerated(self):
        with open(os.path.join(self.root, "queue.txt"), "wb") as f:
            f.write(b"\xff\xfe | x | host=\n01-ok | a.md\n")
        self.assertIn("01-ok", self.by_name())


class PanelTests(unittest.TestCase):
    def items(self, n_done, n_pending=2, running=True):
        out = [qp.Item(f"d{i}", "blackbox", qp.DONE) for i in range(n_done)]
        if running:
            out.append(qp.Item("run", "blackbox", qp.RUNNING))
        out += [qp.Item(f"p{i}", "blackbox") for i in range(n_pending)]
        return out

    def test_everything_fits(self):
        lines = qp.panel_lines(self.items(2), 20)
        self.assertEqual([l.kind for l in lines], ["host", "done", "done", "running", "pending", "pending"])

    def test_trims_oldest_done_and_counts_hidden(self):
        lines = qp.panel_lines(self.items(10), 6)
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0].text, "blackbox (+8 done)")
        self.assertEqual([l.text for l in lines[1:3]], ["x d8", "x d9"])
        self.assertTrue(any(l.kind == "running" for l in lines))
        self.assertEqual(sum(l.kind == "pending" for l in lines), 2)

    def test_running_and_pending_survive_zero_spare(self):
        lines = qp.panel_lines(self.items(50), 4)
        self.assertEqual([l.kind for l in lines], ["host", "running", "pending", "pending"])
        self.assertIn("+50 done", lines[0].text)

    def test_running_stays_visible_when_rows_too_few(self):
        items = [qp.Item(f"p{i}", "blackbox") for i in range(10)] + [qp.Item("r", "blackbox", qp.RUNNING)]
        self.assertTrue(any(l.kind == "running" for l in qp.panel_lines(items, 3)))

    def test_width_truncation(self):
        items = [qp.Item("project/01-" + "x" * 50, "blackbox"), qp.Item("日本語" * 10, "blackbox")]
        for l in qp.panel_lines(items, 10, 20):
            self.assertLessEqual(sum(qp.char_width(c) for c in l.text), 20)

    def test_long_project_is_shortened_not_the_run_name(self):
        lines = qp.panel_lines([qp.Item("dont-forget-blackbox/07-venue-lookup", "blackbox")], 5, 28)
        self.assertTrue(lines[1].text.endswith("/07-venue-lookup"))
        self.assertLessEqual(len(lines[1].text), 28)

    def test_groups_by_host_in_known_order(self):
        items = [qp.Item("a", "tbot"), qp.Item("b", "blackbox"), qp.Item("c", "odd")]
        heads = [l.text for l in qp.panel_lines(items, 20) if l.kind == "host"]
        self.assertEqual(heads, ["blackbox", "tbot", "odd"])


class ConsoleTests(unittest.TestCase):
    def test_config_default_and_off(self):
        self.assertEqual(load(None).queue_panel_width, 30)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.toml")
            with open(p, "w") as f:
                f.write("[display]\nqueue_panel_width = 0\n")
            self.assertEqual(load(p).queue_panel_width, 0)

    def render(self, cols, panel_width, n_lines=3):
        buf = LineBuffer(100)
        for i in range(n_lines):
            buf.add(f"log line {i} " + "y" * 300)
        r = ConsoleRenderer("/dev/null", buf, panel_width)
        r.size = lambda: (cols, 12)
        r.fd = os.open(os.devnull, os.O_WRONLY)
        r.set_queue([qp.Item("a/01-done", "blackbox", qp.DONE), qp.Item("a/02-now", "blackbox", qp.RUNNING)])
        captured = []
        real = os.write
        os.write = lambda fd, data: captured.append(data.decode()) or len(data)
        try:
            r.draw()
        finally:
            os.write = real
            os.close(r.fd)
        return captured[0]

    def test_panel_drawn_and_nothing_overflows(self):
        import re
        out = self.render(160, 30)
        self.assertIn("a/02-now", out)
        self.assertIn("\x1b[1;7m", out)  # highlight
        for line in out.split("\n"):
            plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line)
            self.assertLessEqual(len(plain), 159)

    def test_panel_off_or_too_narrow(self):
        self.assertNotIn("a/02-now", self.render(160, 0))
        self.assertNotIn("a/02-now", self.render(60, 30))


if __name__ == "__main__":
    unittest.main()
