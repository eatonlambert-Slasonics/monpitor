"""Works out what to show from the overnight-runs repo.

The overnight-runs skill writes one line to ``monitor/target`` in that repo:

    auto                  follow whichever host is running; else the newest report
    <project>             live log of the host that runs <project>
    host:<host>           live log of one host
    <project>@latest      newest finished report for <project>
    <project>@<folder>    one report folder, e.g. gigbuddy@tbot-20261126-020000

The Pi keeps a clone of the repo and checks it with ``git ls-remote`` every few
seconds, so a new target shows within about one poll interval.
"""

import asyncio
import collections
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field

log = logging.getLogger("monpitor.target")

TARGET_FILE = os.path.join("monitor", "target")
STATUS_FILES = {"blackbox": "STATUS.md", "tbot": "STATUS-tbot.md", "whitebox": "STATUS-whitebox.md"}
REPORT_PREFIX = {"blackbox": "", "tbot": "tbot-", "whitebox": "whitebox-"}
# One ssh connection to GitHub, reused by every poll. Without this each poll
# (every few seconds) is a fresh ssh handshake, and GitHub starts refusing them
# with "Connection closed by remote host" after a day or so.
CONTROL_PATH = "~/.ssh/monpitor-github.sock"
GIT_SSH = (
    "ssh -o BatchMode=yes -o ConnectTimeout=10"
    " -o ControlMaster=auto -o ControlPersist=10m"
    f" -o ControlPath={CONTROL_PATH}"
    # Notice a dead connection (e.g. Wi-Fi dropped it) within ~20 s, well
    # inside GIT_TIMEOUT, so the next check starts a fresh one.
    " -o ServerAliveInterval=10 -o ServerAliveCountMax=2"
)
MAX_BACKOFF = 30  # seconds between checks after repeated failures
DROP_CONNECTION_AFTER = 3  # failures in a row before the shared ssh connection is closed
GIT_TIMEOUT = 60  # a git call that takes longer is killed and counts as a failure
TERM_GRACE = 5  # seconds a timed-out git gets after SIGTERM before SIGKILL
STALE_LOCK_AGE = 600  # a git lock file older than this was left by a dead process
GIT_LOCKS = ("shallow.lock", "index.lock", "HEAD.lock", "packed-refs.lock")  # plus refs/**/*.lock
TS_RE = re.compile(r"(\d{8}-\d{6})$")
# run.sh writes "- **State:** Running" (or Deploying) while a pass is going, and
# Finished / Stopped (blocked) / ... when it ends. "- **Now:** ..." says what it is doing.
STATE_RE = re.compile(r"^\s*-\s*\*\*State:\*\*\s*(.+)$", re.M)
NOW_RE = re.compile(r"^\s*-\s*\*\*Now:\*\*\s*(.+)$", re.M)
ACTIVE_STATES = ("running", "deploying")


@dataclass
class View:
    """What the screen should show right now.

    Attributes:
        kind: "live", "report" or "empty".
        title: Header line.
        host: Host to tail when kind is "live".
        project: Project name, if any.
        report_dir: Absolute report folder when kind is "report".
        files: Report files to show, in order.
        note: Extra line under the title (status, reason for fallback).
    """

    kind: str
    title: str
    host: str = ""
    project: str = ""
    report_dir: str = ""
    files: list = field(default_factory=list)
    note: str = ""

    def key(self):
        """Identity used to tell whether the view changed."""
        return (self.kind, self.host, self.project, self.report_dir, tuple(self.files))


def read_text(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def parse_target(text):
    """Turn the target file's text into (mode, name, report).

    Returns:
        ("auto", "", ""), ("host", host, ""), ("project", project, "") or
        ("report", project, "latest" | folder).
    """
    line = ""
    for raw in text.splitlines():
        raw = raw.strip()
        if raw and not raw.startswith("#"):
            line = raw
            break
    if not line or line.lower() == "auto":
        return ("auto", "", "")
    if line.lower().startswith("host:"):
        return ("host", line.split(":", 1)[1].strip().lower(), "")
    if "@" in line:
        project, report = line.split("@", 1)
        return ("report", project.strip(), report.strip() or "latest")
    return ("project", line, "")


def project_host(repo, project):
    """Host that runs a project, from prompts/<project>/project.conf (default blackbox)."""
    conf = read_text(os.path.join(repo, "prompts", project, "project.conf"), None)
    if conf is None:
        return None
    m = re.search(r"^\s*host\s*=\s*(\S+)", conf, re.M)
    return m.group(1).lower() if m else "blackbox"


def host_status(repo, host):
    """Return (is_running, summary) from one host's STATUS file."""
    text = read_text(os.path.join(repo, STATUS_FILES.get(host, "")))
    m = STATE_RE.search(text)
    if not m:
        return False, ""
    state = m.group(1).strip()
    now = NOW_RE.search(text)
    summary = f"{state}: {now.group(1).strip()}" if now else state
    return state.lower().startswith(ACTIVE_STATES), summary


def report_folders(repo, host=None):
    """Report folders, newest first: list of (timestamp, host, abs path)."""
    root = os.path.join(repo, "reports")
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        path = os.path.join(root, name)
        m = TS_RE.search(name)
        if not m or not os.path.isdir(path):
            continue
        prefix = name[: m.start()]
        h = next((k for k, v in REPORT_PREFIX.items() if v == prefix), None)
        if h is None or (host and h != host):
            continue
        out.append((m.group(1), h, path))
    out.sort(reverse=True)
    return out


def report_files(folder, project=None):
    """Readable files of a report folder, BLOCKED first. Filters to one project if given."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    files = [n for n in names if n == "BLOCKED"]
    for n in names:
        if not n.endswith(".md"):
            continue
        if project and not n.startswith(project + "__"):
            continue
        files.append(n)
    return files


def latest_report(repo, project=None, host=None):
    """Newest report folder that has something for the project (or anything)."""
    for _, h, path in report_folders(repo, host):
        files = report_files(path, project)
        if any(f != "BLOCKED" for f in files) or (not project and files):
            return h, path, files
    return None


def report_view(repo, project, folder_name, note=""):
    if folder_name == "latest":
        host = project_host(repo, project) if project else None
        found = latest_report(repo, project or None, host)
        if not found:
            return View("empty", f"{project}: no finished reports yet", project=project, note=note)
        host, path, files = found
    else:
        path = os.path.join(repo, "reports", folder_name)
        files = report_files(path, project or None) or report_files(path)
        host = next((k for k, v in REPORT_PREFIX.items() if v and folder_name.startswith(v)), "blackbox")
        if not files:
            return View("empty", f"Report {folder_name} not found", project=project, note=note)
    name = os.path.basename(path)
    title = f"{project or host} - finished run {name}"
    return View("report", title, host=host, project=project, report_dir=path, files=files, note=note)


def resolve(repo, text):
    """Decide the View for the current repo state and target text."""
    mode, name, report = parse_target(text)

    if mode == "report":
        return report_view(repo, name, report)

    if mode == "auto":
        for host in STATUS_FILES:
            running, first = host_status(repo, host)
            if running:
                return View("live", f"{host} - live", host=host, note=first)
        found = latest_report(repo)
        if found:
            return report_view(repo, "", os.path.basename(found[1]), note="Nothing running. Last report:")
        return View("empty", "Nothing running and no reports yet")

    if mode == "host":
        host = name
        project = ""
    else:
        project = name
        host = project_host(repo, project)
        if host is None:
            return View("empty", f"Unknown project '{project}'", note="No prompts/<project>/project.conf in overnight-runs")

    running, first = host_status(repo, host)
    if running or mode == "host":
        title = f"{project} on {host} - live" if project else f"{host} - live"
        return View("live", title, host=host, project=project, note=first)
    # The host is not running: show the finished run instead, as agreed.
    v = report_view(repo, project, "latest", note=f"{host} is not running ({first or 'no status'}). Last report:")
    if v.kind == "empty":
        return View("live", f"{project} on {host} - live", host=host, project=project, note=first)
    return v


def git_env():
    """git's environment: no prompts, and a shared ssh connection to GitHub."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    env.setdefault("GIT_SSH_COMMAND", GIT_SSH)
    return env


def next_delay(poll, failures):
    """Seconds to wait before the next check: the poll interval, doubling after
    each failure in a row up to MAX_BACKOFF, so a refusal is not hammered.
    The first failure retries at the normal interval (one blip should not cost
    a longer wait)."""
    if failures <= 1:
        return poll
    return min(poll * 2 ** (failures - 1), max(poll, MAX_BACKOFF))


_running = collections.Counter()  # git processes of this service, by real cwd


def lock_files(checkout):
    """Lock files git may have left in this checkout's own .git folder.

    Symlinked folders are not followed, so nothing outside it is listed.
    """
    git_dir = os.path.join(checkout, ".git")
    if os.path.islink(git_dir):
        return []
    paths = [os.path.join(git_dir, name) for name in GIT_LOCKS]
    refs = os.path.join(git_dir, "refs")
    if not os.path.islink(refs):
        for root, _, names in os.walk(refs):
            paths += [os.path.join(root, n) for n in names if n.endswith(".lock")]
    return [p for p in paths if os.path.lexists(p)]


def remove_locks(checkout, reason, min_age=0):
    """Delete the checkout's lock files that are at least min_age seconds old."""
    for path in lock_files(checkout):
        try:
            if min_age and time.time() - os.lstat(path).st_mtime < min_age:
                continue
            os.remove(path)
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning("Could not remove git lock %s: %s", path, e)
            continue
        log.warning("Removed git lock %s (%s)", path, reason)


def remove_stale_locks(checkout):
    """Clear locks left by a crash or reboot, unless one of our git calls is running there."""
    if not _running[os.path.realpath(checkout)]:
        remove_locks(checkout, "stale", STALE_LOCK_AGE)


async def stop_process(proc):
    """SIGTERM first, so git can remove its own locks; SIGKILL if it stays."""
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), TERM_GRACE)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        proc.kill()
    await proc.wait()


async def run_git(args, cwd, timeout=GIT_TIMEOUT, program="git"):
    """Run git and return its stdout.

    stderr goes to a temp file, not a pipe: the shared ssh connection
    (ControlPersist) is a background process that can inherit git's stderr,
    and reading a pipe it holds open would wait until it exits, minutes later.
    The timeout stops any other hang from freezing the display. A timed-out
    command also has the lock files in cwd's .git removed.
    """
    key = os.path.realpath(cwd) if cwd else None
    with tempfile.TemporaryFile() as errf:
        proc = await asyncio.create_subprocess_exec(
            program, *args, cwd=cwd, env=git_env(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=errf,
        )
        _running[key] += 1
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            await stop_process(proc)
            if cwd:
                remove_locks(cwd, f"git {args[0]} timed out")
            raise RuntimeError(f"git {' '.join(args)}: no answer after {timeout:g}s")
        finally:
            _running[key] -= 1
        errf.seek(0)
        err = errf.read().decode(errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {err}")
    return out.decode().strip()


async def drop_shared_connection():
    """Close the shared ssh connection so the next check opens a fresh one."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", f"ControlPath={CONTROL_PATH}", "-O", "exit", "github.com",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), 5)
    except Exception:
        pass
    try:
        os.remove(os.path.expanduser(CONTROL_PATH))
    except OSError:
        pass


class TargetWatcher:
    """Keeps the overnight-runs clone fresh and reports View changes."""

    def __init__(self, cfg, on_view, on_queue=None):
        self.cfg = cfg
        self.on_view = on_view
        self.on_queue = on_queue
        self.repo = cfg.checkout_path
        self.remote_head = None
        self.view = None
        self.error = ""
        self.url_synced = False
        self.offline_since = ""

    async def git(self, *args):
        return await run_git(args, self.repo if os.path.isdir(self.repo) else None)

    def have_clone(self):
        return os.path.isdir(os.path.join(self.repo, ".git"))

    async def ensure_clone(self):
        if self.have_clone():
            if not self.url_synced:
                # So a changed repo_url (e.g. ssh.github.com port 443) takes effect.
                await self.git("remote", "set-url", "origin", self.cfg.repo_url)
                self.url_synced = True
            return
        log.info("Cloning %s into %s", self.cfg.repo_url, self.repo)
        await self.git("clone", "--depth", "1", "-b", self.cfg.branch, self.cfg.repo_url, self.repo)

    async def refresh(self, force=False):
        """Pull if the remote moved, then recompute the view."""
        remove_stale_locks(self.repo)
        await self.ensure_clone()
        out = await self.git("ls-remote", "origin", f"refs/heads/{self.cfg.branch}")
        head = out.split()[0] if out else None
        if force or head != self.remote_head:
            await self.git("fetch", "--depth", "1", "origin", self.cfg.branch)
            await self.git("reset", "--hard", f"origin/{self.cfg.branch}")
            self.remote_head = head
        self.recompute()

    def recompute(self, offline_since=""):
        self.recompute_queue()
        text = read_text(os.path.join(self.repo, TARGET_FILE), "auto")
        view = resolve(self.repo, text)
        if offline_since:
            view.note = (f"Can't reach GitHub since {offline_since}, showing the last copy. "
                         + (view.note or "")).strip()
        if self.view is None or view.key() != self.view.key() or view.note != self.view.note:
            self.view = view
            log.info("View: %s (%s)", view.title, view.kind)
            self.on_view(view)

    def recompute_queue(self):
        """Re-read the queue panel data on the same poll; it must never break the view."""
        if not self.on_queue or not self.cfg.queue_panel_width:
            return
        try:
            from monpitor.queuepanel import load_queue
            self.on_queue(load_queue(self.repo))
        except Exception as e:
            log.warning("Queue panel: %s", e)

    async def run(self):
        first = True
        failures = 0
        if self.view is None:
            # Something on screen while the first check runs (a clone can take a while).
            self.on_view(View("empty", "Checking the overnight-runs repo..."))
        while True:
            try:
                await self.refresh(force=first)
                first = False
                failures = 0
                self.error = ""
            except Exception as e:  # network blips must not kill the display
                failures += 1
                if str(e) != self.error:
                    log.warning("Repo check failed: %s", e)
                if failures == 1:
                    self.offline_since = time.strftime("%H:%M")
                self.error = str(e)
                if failures >= DROP_CONNECTION_AFTER:
                    await drop_shared_connection()
                if self.have_clone():
                    # Keep showing what the last good copy says rather than a blank screen.
                    try:
                        self.recompute(offline_since=self.offline_since)
                    except Exception as e2:
                        log.warning("Could not read the local copy: %s", e2)
                elif self.view is None or self.view.kind == "empty":
                    self.view = View("empty", "Waiting for the overnight-runs repo", note=str(e)[:200])
                    self.on_view(self.view)
            await asyncio.sleep(next_delay(self.cfg.poll_seconds, failures))
