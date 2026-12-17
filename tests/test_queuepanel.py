import os
import tempfile
import unittest

from monpitor import queuepanel as qp
from monpitor.config import load
from monpitor import console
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
    def done(self, n, host="blackbox"):
        return [qp.Item(f"d{i:02d}", host, qp.DONE, f"20261201-{i:06d}") for i in range(n)]

    def test_order_done_then_running_then_pending(self):
        items = [qp.Item("p0", "blackbox"), qp.Item("run", "blackbox", qp.RUNNING)] + self.done(2)
        lines = qp.panel_lines(items, 20)
        self.assertEqual([l.kind for l in lines], ["done", "done", "running", "pending"])
        self.assertEqual(len([l for l in lines if l.text.startswith("x")]), 2)
        self.assertNotIn("header", [l.kind for l in lines])  # no project, no header

    def test_history_limit_keeps_the_newest_ten(self):
        lines = qp.panel_lines(self.done(25), 40)
        self.assertEqual([l.text for l in lines], [f"x d{i:02d}" for i in range(15, 25)])
        self.assertEqual(len(qp.panel_lines(self.done(25), 40, history=3)), 3)
        self.assertEqual(qp.panel_lines(self.done(25), 40, history=0), [])

    def test_no_row_spent_on_hidden_count(self):
        lines = qp.panel_lines(self.done(30) + [qp.Item("r", "blackbox", qp.RUNNING)], 40)
        self.assertEqual(len(lines), 11)
        self.assertFalse(any("done)" in l.text or "+" in l.text for l in lines))

    def test_sorted_by_time_newest_last_across_hosts(self):
        items = [qp.Item("a", "blackbox", qp.DONE, "20261203-010000"),
                 qp.Item("b", "tbot", qp.DONE, "20261201-010000"),
                 qp.Item("c", "blackbox", qp.DONE, "20261202-010000")]
        self.assertEqual([l.text for l in qp.panel_lines(items, 10)], ["x tbot:b", "x c", "x a"])

    def test_missing_times_go_first_in_queue_order(self):
        items = [qp.Item("t", "blackbox", qp.DONE, "20261201-010000"),
                 qp.Item("n1", "blackbox", qp.DONE), qp.Item("n2", "blackbox", qp.DONE)]
        self.assertEqual([l.text for l in qp.panel_lines(items, 10)], ["x n1", "x n2", "x t"])

    def test_running_and_pending_survive_few_rows(self):
        lines = qp.panel_lines(self.done(50) + [qp.Item("r", "blackbox", qp.RUNNING), qp.Item("p", "blackbox")], 2)
        self.assertEqual([l.kind for l in lines], ["running", "pending"])

    def test_running_stays_visible_when_rows_too_few(self):
        items = [qp.Item(f"p{i}", "blackbox") for i in range(10)] + [qp.Item("r", "blackbox", qp.RUNNING)]
        self.assertTrue(any(l.kind == "running" for l in qp.panel_lines(items, 3)))

    def test_width_truncation(self):
        items = [qp.Item("project/01-" + "x" * 50, "blackbox"), qp.Item("日本語" * 10, "blackbox")]
        for l in qp.panel_lines(items, 10, 20):
            self.assertLessEqual(sum(qp.char_width(c) for c in l.text), 20)

    def test_header_on_project_change_and_again_when_project_returns(self):
        def d(n, name, t):
            return qp.Item(name, "blackbox", qp.DONE, f"20261201-0{t}0000")
        items = [d(0, "a/01-x", 1), d(0, "a/02-y", 2), d(0, "b/01-z", 3), d(0, "a/03-w", 4),
                 qp.Item("a/04-run", "blackbox", qp.RUNNING), qp.Item("b/02-p", "blackbox")]
        lines = qp.panel_lines(items, 30)
        self.assertEqual([(l.kind, l.text) for l in lines], [
            ("header", "a"), ("done", "  x 01-x"), ("done", "  x 02-y"),
            ("header", "b"), ("done", "  x 01-z"),
            ("header", "a"), ("done", "  x 03-w"), ("running", "  > 04-run"),
            ("header", "b"), ("pending", "  - 02-p")])

    def test_headers_do_not_count_toward_history(self):
        items = [qp.Item(f"p{i % 3}/{i:02d}-n", "blackbox", qp.DONE, f"20261201-{i:06d}") for i in range(30)]
        lines = qp.panel_lines(items, 100)
        self.assertEqual(len([l for l in lines if l.kind == "done"]), 10)
        self.assertEqual(len([l for l in lines if l.kind == "header"]), 10)  # alternating projects
        self.assertEqual(len(qp.panel_lines(items, 100, history=0)), 0)

    def test_no_project_prefix_or_tilde_and_cut_at_width_only(self):
        lines = qp.panel_lines([qp.Item("dont-forget-blackbox/07-venue-lookup-and-more", "blackbox")], 5, 24)
        self.assertEqual(lines[0].text, "dont-forget-blackbox")
        self.assertEqual(lines[1].text, "  - 07-venue-lookup-and-")
        self.assertNotIn("~", "".join(l.text for l in lines))
        full = qp.panel_lines([qp.Item("a/92-inventory-vbox-staging-prod", "blackbox")], 5, 40)
        self.assertEqual(full[1].text, "  - 92-inventory-vbox-staging-prod")

    def test_other_host_prefix_on_prompt_name(self):
        lines = qp.panel_lines([qp.Item("a/01-x", "blackbox"), qp.Item("b/02-y", "tbot")], 10)
        self.assertEqual([l.text for l in lines], ["a", "  - 01-x", "b", "  - tbot:02-y"])

    def test_window_repeats_header_when_cut_inside_group(self):
        items = [qp.Item(f"p/{i:02d}-n", "blackbox") for i in range(10)] + [qp.Item("p/99-r", "blackbox", qp.RUNNING)]
        lines = qp.panel_lines(items, 5)
        self.assertEqual(lines[0].kind, "header")
        self.assertTrue(any(l.kind == "running" for l in lines))
        self.assertEqual(len(lines), 5)


class FinishTimeTests(Fixture):
    def test_times_come_from_report_folder_names(self):
        write(self.root, "reports/20261101-010000/bd__05-x.md")
        write(self.root, "reports/20261105-020000/bd__05-x.md")  # re-run: newest wins
        write(self.root, "reports/20261102-030000/00-first.md")  # queue.txt run: no project part
        write(self.root, "reports/tbot-20261103-040000/proj__01-a.md")
        write(self.root, "reports/20261103-040000/proj__01-a.md")  # other host's name clash: ignored
        write(self.root, "reports/notes/bd__05-x.md")
        items = self.by_name()
        self.assertEqual(items["bd/05-x"].finished, "20261105-020000")
        self.assertEqual(items["00-first"].finished, "20261102-030000")
        self.assertEqual(items["proj/01-a"].finished, "20261103-040000")

    def test_missing_reports_give_no_time_and_sort_first(self):
        write(self.root, "reports/20261105-020000/bd__05-x.md")
        items = self.by_name()
        self.assertEqual(items["00-first"].finished, "")
        lines = qp.panel_lines([items["bd/05-x"], items["00-first"]], 10)
        self.assertEqual([l.text for l in lines], ["x 00-first", "bd", "  x 05-x"])


def pass_status(state, reports, ran, now=""):
    out = status(state) + f"- **Reports:** reports/{reports}/\n"
    out += f"- **Now:** {now}\n" if now else ""
    return out + "\n## This pass\n\n" + "".join(f"- {n} (sonnet/medium): done (18:20-18:23)\n" for n in ran)


class ThisPassTests(Fixture):
    def older_runs(self):
        names = [f"bd/{i:02d}-old" for i in range(10, 20)]
        for i, n in enumerate(names):
            write(self.root, f"prompts/{n}.md")
            write(self.root, f"reports/20261201-{i:06d}/{n.replace('/', '__')}.md")
        return names

    def test_just_finished_run_is_the_last_done_row_above_the_running_one(self):
        names = self.older_runs()
        write(self.root, "prompts/bd/01-a.md")  # first in queue order
        write(self.root, "prompts/bd/02-b.md")
        write(self.root, "completed.txt", "\n".join(names + ["bd/01-a"]))
        write(self.root, "STATUS.md", pass_status("Running", "20261216-182003", ["bd/01-a"],
                                                  "bd/02-b on sonnet/medium (started 18:23)"))
        write(self.root, "STATUS-tbot.md", status("Finished"))
        items = [i for i in qp.load_queue(self.root) if i.name.startswith("bd/")]
        rows = [l.text.strip() for l in qp.panel_lines(items, 40) if l.kind in ("done", "running")]
        self.assertEqual(rows[-2:], ["x 01-a", "> 02-b"])
        self.assertEqual(len(rows), 11)

    def test_finish_order_within_a_stamp_even_after_one_report_arrives(self):
        write(self.root, "STATUS.md", pass_status("Running", "20261216-182003", ["bd/05-x", "00-first"]))
        write(self.root, "reports/20261216-182003/00-first.md")
        items = self.by_name()
        lines = qp.panel_lines([items["00-first"], items["bd/05-x"]], 10)
        self.assertEqual([l.text.strip() for l in lines if l.kind == "done"], ["x 05-x", "x 00-first"])

    def test_finished_status_without_report_folder_and_host_prefix(self):
        write(self.root, "STATUS-tbot.md", pass_status("Finished", "tbot-20261216-003002", ["proj/01-a"]))
        self.assertEqual(self.by_name()["proj/01-a"].finished, "20261216-003002")

    def test_report_folder_time_wins_and_unlisted_runs_stay_untimed(self):
        write(self.root, "STATUS.md", pass_status("Finished", "20261216-182003", ["bd/05-x"]))
        write(self.root, "reports/20261101-010000/bd__05-x.md")
        items = self.by_name()
        self.assertEqual(items["bd/05-x"].finished, "20261101-010000")
        self.assertEqual(items["00-first"].finished, "")


class ConsoleTests(unittest.TestCase):
    def test_config_default_and_off(self):
        self.assertEqual(load(None).queue_panel_width, 30)
        self.assertEqual(load(None).queue_panel_history, 10)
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
        r.set_queue([qp.Item("proj/01-done", "blackbox", qp.DONE), qp.Item("proj/02-now", "blackbox", qp.RUNNING)])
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
        self.assertIn("  > 02-now", out)
        self.assertIn(console.PANEL_HEADER + " proj", out)
        self.assertIn(console.HIGHLIGHT, out)
        for line in out.split("\n"):
            plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line)
            self.assertLessEqual(len(plain), 159)

    def test_panel_style_is_inverted_light_background(self):
        # Every panel style (and the empty rows) has the light background 47 and dark or blue text,
        # never the normal light-on-dark of the log area; done differs from pending.
        for style in console.PANEL_STYLE.values():
            self.assertIn(";47m", style)
        self.assertEqual(len(set(console.PANEL_STYLE.values())), 3)  # running shares pending's black
        self.assertIn("4;", console.PANEL_STYLE[qp.HEADER])
        out = self.render(160, 30)
        self.assertGreaterEqual(out.count(console.PANEL_BASE), 8)  # blank rows are light too
        self.assertNotIn("\x1b[1;7m", out)

    def test_running_row_is_pure_black_and_done_is_grey(self):
        # On the Linux console bold (1) turns black into dark grey, so black means no 1 and no 2.
        def codes(kind):
            return console.PANEL_STYLE[kind][2:-1].split(";")

        self.assertEqual(codes(qp.RUNNING), ["0", "30", "47"])
        self.assertEqual(codes(qp.DONE), ["1", "30", "47"])
        out = self.render(160, 30)
        self.assertIn(console.HIGHLIGHT + "   > 02-now", out)

    def test_web_running_row_is_bold_black(self):
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "index.html")
        with open(path) as f:
            css = f.read()
        self.assertIn("#queue .q-running { color:#000; font-weight:bold; }", css)
        self.assertIn("#queue .q-done { color:#666; }", css)

    def test_panel_off_or_too_narrow(self):
        self.assertNotIn("02-now", self.render(160, 0))
        self.assertNotIn("02-now", self.render(60, 30))


if __name__ == "__main__":
    unittest.main()
