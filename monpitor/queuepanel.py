"""The overnight queue as a side panel: what is pending, running and done.

Everything is read from MonPitor's own clone of overnight-runs (no network).
Formats follow overnight-runs' runs.py:

* ``queue.txt``: ``name | prompt files | flags`` per line, ``#`` comments and
  blank lines skipped, ``host=<host>`` flag picks the machine (default blackbox).
  These runs go before the project folders.
* ``prompts/<project>/*.md`` in filename order (not README.md, not ``_*``). The
  folder needs a ``project.conf`` (``host=`` token, default blackbox). Run name is
  ``<project>/<file without .md>``.
* Done: the name is listed in the host's completed file (``completed.txt`` for
  blackbox, ``completed-<host>.txt`` otherwise).
* Finished time: the newest ``reports/[<host>-]YYYYMMDD-HHMMSS/`` folder holding
  ``<project>__<stem>.md`` (or ``<name>.md`` for queue.txt runs). The folder name is
  the start of that overnight pass, so it is the best time the clone holds; no
  network is used. run.sh pushes that folder only at the end of the pass, so a done
  run with no report yet takes the stamp of the ``Reports:`` line in the host's
  STATUS file if it is listed under ``## This pass``; that list also gives the
  finish order within the stamp. Runs with neither have no time and sort first.
* Running: the first word of ``- **Now:**`` in the host's STATUS file, while its
  ``- **State:**`` is running or deploying.

Every function copes with missing or odd files: it returns what it can and logs
a warning once per problem, so the display never crashes on this panel.
"""

import logging
import os
import re
from dataclasses import dataclass

from monpitor.style import char_width
from monpitor.target import ACTIVE_STATES, NOW_RE, STATE_RE, STATUS_FILES, read_text

log = logging.getLogger("monpitor.queue")

DEFAULT_HOST = "blackbox"
PENDING, RUNNING, DONE = "pending", "running", "done"
HEADER = "header"
INDENT = "  "  # prompt rows under a project header
_warned = set()


def warn_once(msg):
    if msg not in _warned:
        _warned.add(msg)
        log.warning("%s", msg)


@dataclass
class Item:
    """One queued run: ``name`` is the run name used in completed files and STATUS."""

    name: str
    host: str
    state: str = PENDING
    finished: str = ""  # "YYYYMMDD-HHMMSS" of the report folder, "" if unknown
    order: int = 0  # 1-based place in STATUS "This pass", to order runs sharing a stamp


@dataclass
class PanelLine:
    """One display line. kind: header, pending, running, done."""

    text: str
    kind: str
    project: str = ""  # project folder of the line (headers and rows alike)


def completed_file(host):
    return "completed.txt" if host == DEFAULT_HOST else f"completed-{host}.txt"


def read_names(path):
    """Non-blank, non-comment lines of a file; [] if it is missing."""
    text = read_text(path, None)
    if text is None:
        return []
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]


def tokens(text):
    """Whitespace tokens with ``#`` comments removed (project.conf and flag columns)."""
    out = []
    for line in text.splitlines():
        out += line.split("#", 1)[0].split()
    return out


def host_token(toks):
    """Value of the last ``host=`` token, lower-cased, or the default host."""
    host = DEFAULT_HOST
    for t in toks:
        key, eq, value = t.partition("=")
        if eq and key == "host" and value:
            host = value.lower()
    return host


def queue_items(repo):
    """Items in queue.txt, in file order."""
    items = []
    text = read_text(os.path.join(repo, "queue.txt"), None)
    if text is None:
        warn_once("queue.txt not found in overnight-runs clone")
        return items
    for line in text.splitlines():
        cols = [c.strip() for c in line.split("|")]
        if not cols[0] or cols[0].startswith("#"):
            continue
        flags = cols[2].split() if len(cols) > 2 else []
        items.append(Item(cols[0], host_token(flags)))
    return items


def project_items(repo):
    """Items from prompts/<project>/*.md, projects alphabetical, files in name order."""
    items = []
    root = os.path.join(repo, "prompts")
    try:
        projects = sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))
    except OSError as e:
        warn_once(f"Cannot list prompts/: {e}")
        return items
    for project in projects:
        folder = os.path.join(root, project)
        conf = read_text(os.path.join(folder, "project.conf"), None)
        if conf is None:
            continue  # runs.py skips folders without project.conf too
        host = host_token(tokens(conf))
        try:
            names = sorted(os.listdir(folder))
        except OSError as e:
            warn_once(f"Cannot list prompts/{project}: {e}")
            continue
        for n in names:
            if n.endswith(".md") and n != "README.md" and not n.startswith("_") \
                    and os.path.isfile(os.path.join(folder, n)):
                items.append(Item(f"{project}/{n[:-3]}", host))
    return items


def running_name(repo, host):
    """Run named on the Now: line of a host's STATUS file while it is active, else ''."""
    fname = STATUS_FILES.get(host)
    if not fname:
        return ""
    text = read_text(os.path.join(repo, fname))
    state = STATE_RE.search(text)
    if not state or not state.group(1).strip().lower().startswith(ACTIVE_STATES):
        return ""
    now = NOW_RE.search(text)
    words = now.group(1).split() if now else []
    return words[0] if words else ""


REPORT_DIR_RE = re.compile(r"^(?:([a-z0-9]+)-)?(\d{8}-\d{6})$")


REPORTS_RE = re.compile(r"^\s*-\s*\*\*Reports:\*\*\s*(?:reports/)?([^/\s]+)", re.M)


def this_pass(repo, host):
    """(stamp, {run name: 1-based position}) from a host's STATUS file, or ("", {})."""
    fname = STATUS_FILES.get(host)
    if not fname:
        return "", {}
    text = read_text(os.path.join(repo, fname))
    reports = REPORTS_RE.search(text)
    folder = REPORT_DIR_RE.match(reports.group(1)) if reports else None
    if not folder:
        return "", {}
    order, inside = {}, False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## This pass"
        elif inside and line.startswith("- "):
            words = line[2:].split()
            if words:
                order[words[0]] = len(order) + 1
    return folder.group(2), order


def finish_times(repo):
    """{(host, run name): newest report folder stamp}, from reports/ folder names."""
    out = {}
    root = os.path.join(repo, "reports")
    try:
        folders = os.listdir(root)
    except OSError as e:
        warn_once(f"Cannot list reports/: {e}")
        return out
    for folder in folders:
        m = REPORT_DIR_RE.match(folder)
        if not m:
            continue
        host, stamp = (m.group(1) or DEFAULT_HOST), m.group(2)
        try:
            files = os.listdir(os.path.join(root, folder))
        except OSError:
            continue
        for f in files:
            if f.endswith(".md"):
                key = (host, f[:-3])
                if stamp > out.get(key, ""):
                    out[key] = stamp
    return out


def load_queue(repo):
    """All queue items with their states. Never raises."""
    try:
        items = queue_items(repo) + project_items(repo)
    except Exception as e:  # a bad file must not break the display
        warn_once(f"Could not read the queue: {e}")
        return []
    done, running, passes = {}, {}, {}
    for host in {i.host for i in items}:
        if host not in done:
            done[host] = set(read_names(os.path.join(repo, completed_file(host))))
            running[host] = running_name(repo, host)
            passes[host] = this_pass(repo, host)
    times = finish_times(repo)
    for i in items:
        if i.name in done[i.host]:
            i.state = DONE
            i.finished = times.get((i.host, i.name.replace("/", "__")), "") or times.get((i.host, i.name), "")
            stamp, order = passes[i.host]
            if i.name in order:
                i.finished = i.finished or stamp
                if i.finished == stamp:
                    i.order = order[i.name]
        elif i.name == running[i.host]:
            i.state = RUNNING
    return items


def fit(text, width):
    """Cut to ``width`` screen columns (wide characters count two)."""
    out, used = [], 0
    for ch in text:
        w = char_width(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def pad(text, width):
    return text + " " * max(0, width - sum(char_width(c) for c in text))


MARK = {RUNNING: "> ", PENDING: "- ", DONE: "x "}


def panel_lines(items, rows, width=None, history=10):
    """Lay out at most ``rows`` lines, oldest at the top, newest at the bottom.

    Order: the last ``history`` done runs (all hosts) by finish time, oldest
    first (same stamp: STATUS "This pass" order); runs with no known time come
    before the timed ones. Then running
    items, then pending ones in queue order. Older done runs are dropped without
    a count. Each run shows only its prompt name (``x 92-name``), indented under a
    header row with the project folder name; a header is inserted whenever the
    project differs from the row above (so a project returning later gets a new
    header). Headers do not count toward ``history``. Runs without a project
    (queue.txt) have no header and no indent. When several hosts are queued, runs
    on a host other than blackbox get a ``host:`` prefix. Lines are cut to
    ``width`` only. If there are too many lines, the window keeps the running
    item and repeats the project header if the window starts inside a group.
    """
    done = [i for i in items if i.state == DONE]
    # sorted() is stable: ties and untimed runs keep queue order ("" sorts first).
    done = sorted(done, key=lambda i: (i.finished, i.order))
    done = done[max(0, len(done) - history):] if history > 0 else []
    many = len({i.host for i in items}) > 1
    ordered = done + [i for i in items if i.state == RUNNING] + [i for i in items if i.state == PENDING]
    lines, last = [], ""
    for i in ordered:
        project, slash, stem = i.name.partition("/")
        if not slash:
            project, stem = "", i.name
        if project and project != last:
            lines.append(PanelLine(project, HEADER, project))
        last = project
        label = f"{i.host}:{stem}" if many and i.host != DEFAULT_HOST else stem
        text = (INDENT if project else "") + MARK[i.state] + label
        lines.append(PanelLine(text, i.state, project))
    if len(lines) > rows:  # more lines than rows: keep the running item in view
        at = next((n for n, l in enumerate(lines) if l.kind == RUNNING), len(lines) - 1)
        start = min(max(0, at - rows // 3), len(lines) - rows)
        lines = lines[start:start + rows]
        first = lines[0]
        if rows >= 3 and first.project and first.kind != HEADER:
            lines = [PanelLine(first.project, HEADER, first.project)] + lines[:rows - 1]
    if width:
        for l in lines:
            l.text = fit(l.text, width)
    return lines
