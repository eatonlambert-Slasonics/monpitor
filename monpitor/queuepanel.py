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
* Running: the first word of ``- **Now:**`` in the host's STATUS file, while its
  ``- **State:**`` is running or deploying.

Every function copes with missing or odd files: it returns what it can and logs
a warning once per problem, so the display never crashes on this panel.
"""

import logging
import os
from dataclasses import dataclass

from monpitor.style import char_width
from monpitor.target import ACTIVE_STATES, NOW_RE, STATE_RE, STATUS_FILES, read_text

log = logging.getLogger("monpitor.queue")

DEFAULT_HOST = "blackbox"
PENDING, RUNNING, DONE = "pending", "running", "done"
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


@dataclass
class PanelLine:
    """One display line. kind: host, pending, running, done."""

    text: str
    kind: str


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


def load_queue(repo):
    """All queue items with their states. Never raises."""
    try:
        items = queue_items(repo) + project_items(repo)
    except Exception as e:  # a bad file must not break the display
        warn_once(f"Could not read the queue: {e}")
        return []
    done, running = {}, {}
    for host in {i.host for i in items}:
        if host not in done:
            done[host] = set(read_names(os.path.join(repo, completed_file(host))))
            running[host] = running_name(repo, host)
    for i in items:
        if i.name in done[i.host]:
            i.state = DONE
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


def shorten(text, width):
    """Fit "mark project/NN-name" in ``width``: shorten the project part first so
    the run's own name stays readable, then cut whatever still overflows."""
    mark, _, label = text.partition(" ")
    project, slash, stem = label.partition("/")
    room = width - len(mark) - 1 - len(slash) - len(stem)
    if slash and 3 <= room < len(project):
        project = project[:room - 1] + "~"
        text = f"{mark} {project}/{stem}"
    return fit(text, width)


def pad(text, width):
    return text + " " * max(0, width - sum(char_width(c) for c in text))


MARK = {RUNNING: "> ", PENDING: "- ", DONE: "x "}


def panel_lines(items, rows, width=None):
    """Group by host and lay out at most ``rows`` lines.

    Pending and running items always get a line; done items fill what is left,
    keeping those nearest the front of the queue's tail (the oldest done are
    trimmed first) and the count of hidden ones goes in the host header.
    Long labels are cut to ``width`` when given.
    """
    groups = {}
    for i in items:
        groups.setdefault(i.host, []).append(i)
    hosts = sorted(groups, key=lambda h: (h not in STATUS_FILES, list(STATUS_FILES).index(h) if h in STATUS_FILES else 0, h))
    need = sum(1 + sum(i.state != DONE for i in groups[h]) for h in hosts)
    spare = max(0, rows - need)
    # Groups with live work get the spare lines first.
    order = sorted(hosts, key=lambda h: all(i.state == DONE for i in groups[h]))
    keep = {}
    for h in order:
        n_done = sum(i.state == DONE for i in groups[h])
        keep[h] = min(n_done, spare)
        spare -= keep[h]
    lines = []
    for h in hosts:
        its = groups[h]
        n_done = sum(i.state == DONE for i in its)
        hidden = n_done - keep[h]
        head = f"{h} (+{hidden} done)" if hidden else h
        lines.append(PanelLine(head, "host"))
        skip = hidden  # oldest done items are the first ones in the list
        for i in its:
            if i.state == DONE:
                if skip:
                    skip -= 1
                    continue
            lines.append(PanelLine(MARK[i.state] + i.name, i.state))
    if width:
        lines = [PanelLine(shorten(l.text, width) if l.kind != "host" else fit(l.text, width), l.kind) for l in lines]
    if len(lines) > rows:  # more live work than rows: keep the running item in view
        at = next((n for n, l in enumerate(lines) if l.kind == RUNNING), 0)
        start = min(max(0, at - rows // 2), len(lines) - rows)
        lines = lines[start:start + rows]
    return lines
