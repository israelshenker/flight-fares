"""Runs the price checks on this PC (Nov 2026: GitHub blocked the old repo; searches no longer run
on GitHub's machines). Windows Task Scheduler starts this every 15 minutes; each start decides
whether anything is due, and most starts do nothing.

What a start does, in order:
  1. Quits if another start is still running (lock file), so two checks never overlap.
  2. Brings this folder up to date with GitHub (the page saves route changes and "Check now"
     requests there).
  3. Picks at most one job:
       - "Check now" pressed on the page: a full check, or with "Check these now" only the
         routes picked there.
       - the last full check is 55+ minutes old: the normal hourly check (tracker --backup
         decides; it also retries after 15 minutes when Google blocked the last check).
       - routes were added on the page: a quick check of just the new routes.
  4. Saves the results to GitHub, then sends friends' emails after a full check.
  5. Stays until just before the next start, looking every POLL_EVERY seconds for a "Check now"
     request, so one starts within about 2 minutes.

Hard limits, so a bug can't multiply anything: one check at a time, at most MAX_FULL_PER_DAY
full checks in 24 hours, and a check is stopped after CHECK_TIMEOUT. Nothing here starts
another check by itself; that takes Task Scheduler or a new request from the page.

This folder is a run copy: each start resets it to what's on GitHub (like a fresh GitHub machine
did), so code changes are made elsewhere and pushed, never edited here.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE / "pc-check.lock"
LOG = HERE / "pc-check.log"            # one line per start (not saved to GitHub)
MEMO = HERE / "pc-check-state.json"    # what this PC has already handled (not saved to GitHub)
REQUEST = HERE / "check-now.json"      # written by the page's "Check now" button
LEFTOVERS = ["run_results.json", "friends_results.json", "skipped.flag", "blocked.flag"]

LOCK_STALE = timedelta(minutes=70)     # a lock this old is from a crashed start
CHECK_TIMEOUT = 45 * 60                # seconds
MAX_FULL_PER_DAY = 40                  # hourly is 24; blocked retries and "Check now" get some room


MAX_PICKED_PER_DAY = 60                # "Check these now" requests
POLL_EVERY = 120                       # seconds between looks for a request
START_EVERY = 15 * 60                  # how often Task Scheduler starts this
LAST_POLL = 29 * 60                    # no new work after this long: Task Scheduler stops a start at 60 min


def now():
    return datetime.now(timezone.utc)


def log(msg):
    line = f"{now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    # keep the log short
    lines = LOG.read_text(encoding="utf-8").splitlines()
    if len(lines) > 3000:
        LOG.write_text("\n".join(lines[-2000:]) + "\n", encoding="utf-8")
    copy_log_to_dropbox()


def copy_log_to_dropbox():
    """Put a copy of the log in this PC's Dropbox ("Flight tracker log" folder), if it has one,
    so it can be read from anywhere. Never stops a check."""
    try:
        info = Path(os.environ.get("LOCALAPPDATA", "")) / "Dropbox" / "info.json"
        box = json.loads(info.read_text(encoding="utf-8"))
        root = next(v["path"] for v in box.values() if isinstance(v, dict) and v.get("path"))
        folder = Path(root) / "Flight tracker log"
        folder.mkdir(exist_ok=True)
        name = os.environ.get("COMPUTERNAME", "pc")
        shutil.copyfile(LOG, folder / f"pc-check ({name}).log")
    except Exception:
        pass


def run(*args, check=True, timeout=300):
    r = subprocess.run(args, cwd=HERE, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[-500:]}")
    return r


def git(*args, **kw):
    return run("git", *args, **kw)


def py(*args, timeout=CHECK_TIMEOUT):
    """Run one of the tracker's scripts, printing its output into the log as it goes."""
    with LOG.open("a", encoding="utf-8") as f:
        r = subprocess.run([sys.executable, *args], cwd=HERE, stdout=f, stderr=subprocess.STDOUT,
                           timeout=timeout)
    copy_log_to_dropbox()
    return r.returncode


def read_memo():
    try:
        return json.loads(MEMO.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_memo(memo):
    MEMO.write_text(json.dumps(memo, indent=2), encoding="utf-8")


def sync():
    """This folder = GitHub's copy. Ignored files (secrets, log, memo) are kept."""
    git("fetch", "-q", "origin", "main", timeout=120)
    git("reset", "-q", "--hard", "origin/main")


def save(paths, message):
    """Commit and push the given paths, starting each try from GitHub's newest copy (the page
    may have saved a route change meanwhile). merge_cmd re-applies this run's results on top."""
    for attempt in range(1, 6):
        yield attempt
        # Only paths that exist (or are tracked, so deletions count): one missing path makes git
        # add nothing at all.
        tracked = git("ls-files", "--", *paths, check=False).stdout.split()
        present = [p for p in paths if (HERE / p).exists() or any(t == p or t.startswith(p + "/") for t in tracked)]
        if present:
            git("add", "-A", "--", *present)
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return
        git("-c", "user.name=flight-tracker-pc", "-c", "user.email=flight-tracker-pc@users.noreply.github.com",
            "commit", "-q", "-m", f"{message} {now().strftime('%Y-%m-%dT%H:%MZ')}")
        if git("push", "-q", "origin", "HEAD:main", check=False, timeout=120).returncode == 0:
            return
        time.sleep(attempt * 3)
        sync()
    raise RuntimeError(f"Could not save ({message}) after 5 tries")


def save_with(merge_args, paths, message):
    for _ in save(paths, message):
        sync()
        if py(*merge_args, timeout=600) != 0:
            raise RuntimeError(f"{' '.join(merge_args)} failed")


def config_fingerprint():
    try:
        return hashlib.sha256((HERE / "config.json").read_bytes()).hexdigest()
    except OSError:
        return ""


def main():
    # 1. one start at a time
    if LOCK.exists():
        age = now() - datetime.fromtimestamp(LOCK.stat().st_mtime, timezone.utc)
        if age < LOCK_STALE:
            return 0  # another start is running; quietly let it finish
        log(f"removing a stale lock ({age.total_seconds() / 60:.0f} minutes old)")
        LOCK.unlink()
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return 0
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    began = time.monotonic()
    try:
        rc = work()
        # Finish before the next start is due: a start that finds this one running is lost.
        elapsed = time.monotonic() - began
        end = min((elapsed // START_EVERY + 1) * START_EVERY - 60, LAST_POLL)
        while time.monotonic() - began + POLL_EVERY < end:
            time.sleep(POLL_EVERY)
            if new_request():
                rc = work()
                if new_request():
                    break  # held by a daily limit (or another came in): the next start takes it
        return rc
    except Exception as e:
        log(f"ERROR {e}")
        return 1
    finally:
        LOCK.unlink(missing_ok=True)


SCHEDULE_PS = r"""
$out = foreach ($t in Get-ScheduledTask) {
  $acts = ($t.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join ' '
  if ($acts -notmatch 'run-check') { continue }
  $trig = foreach ($g in $t.Triggers) {
    $kind = $g.CimClass.CimClassName -replace '^MSFT_Task', '' -replace 'Trigger$', ''
    $rep = if ($g.Repetition.Interval) { "repeat every $($g.Repetition.Interval)" } else { 'no repeat' }
    "$kind from $($g.StartBoundary), $rep, enabled=$($g.Enabled)"
  }
  "task '$($t.TaskPath)$($t.TaskName)' ($($t.State)): " + ($(if ($trig) { $trig -join ' | ' } else { 'no triggers' }))
}
if ($out) { $out -join "`n" } else { 'no scheduled task runs run-check' }
"""


def note_schedule(memo):
    """Write the Task Scheduler settings for the tracker into the log when they change (and once a
    day), so they can be seen from the Dropbox copy of the log."""
    try:
        r = run("powershell", "-NoProfile", "-NonInteractive", "-Command", SCHEDULE_PS, check=False, timeout=60)
        text = (r.stdout or r.stderr).strip() or "nothing returned"
    except Exception as e:
        text = f"couldn't read: {e}"
    last = memo.get("schedule_logged_at")
    stale = not last or now() - datetime.fromisoformat(last) > timedelta(days=1)
    if text != memo.get("schedule") or stale:
        for line in text.splitlines():
            log(f"Task Scheduler: {line.strip()}")
        memo["schedule"] = text
        memo["schedule_logged_at"] = now().isoformat(timespec="seconds")
        write_memo(memo)


def new_request():
    """Did the page ask for a check since the last one handled? Only looks; changes nothing."""
    try:
        git("fetch", "-q", "origin", "main", timeout=60)
        asked = json.loads(git("show", "origin/main:check-now.json").stdout).get("at")
        return bool(asked and asked != read_memo().get("handled_request"))
    except Exception:
        return False  # offline for a moment, or no request file


def work():
    # 2. up to date with GitHub
    sync()
    for name in LEFTOVERS:
        (HERE / name).unlink(missing_ok=True)
    memo = read_memo()
    t = now()
    note_schedule(memo)

    # 3. pick at most one job
    recent = [x for x in memo.get("full_checks", []) if t - datetime.fromisoformat(x) < timedelta(days=1)]
    recent_picked = [x for x in memo.get("picked_checks", []) if t - datetime.fromisoformat(x) < timedelta(days=1)]
    requested, picked = None, False
    try:
        request = json.loads(REQUEST.read_text(encoding="utf-8"))
        requested, picked = request.get("at"), bool(request.get("routes"))
    except Exception:
        pass
    wants_now = bool(requested and requested != memo.get("handled_request"))
    config_changed = config_fingerprint() != memo.get("config")

    if wants_now and picked and len(recent_picked) < MAX_PICKED_PER_DAY:
        mode = "--picked"
    elif len(recent) >= MAX_FULL_PER_DAY:
        log(f"daily limit: {len(recent)} full checks in the last 24 hours; not starting another")
        mode = "--new" if config_changed else None
    elif wants_now and not picked:
        mode = "--all"
    else:
        mode = "--backup"  # the tracker skips this (skipped.flag) if a full check started <55 minutes ago
    if mode is None:
        return 0

    log(f"starting tracker search {mode}")
    try:
        rc = py("tracker.py", "search", mode)
    except subprocess.TimeoutExpired:
        log(f"check stopped after {CHECK_TIMEOUT // 60} minutes")
        rc = 1
    skipped = (HERE / "skipped.flag").exists()

    if mode == "--backup" and skipped:
        # Nothing was due. New routes from the page still get their quick check.
        if config_changed:
            log("routes changed on the page: checking the new ones")
            rc = py("tracker.py", "search", "--new")
            mode = "--new"
        else:
            return 0

    full = mode in ("--all", "--backup")
    if full:
        memo["full_checks"] = recent + [t.isoformat(timespec="seconds")]
    if mode == "--picked":
        memo["picked_checks"] = recent_picked + [t.isoformat(timespec="seconds")]
    if wants_now:
        memo["handled_request"] = requested
    write_memo(memo)

    if (HERE / "run_results.json").exists():
        save_with(["tracker.py", "merge"], ["data", "config.json", "docs/t"], "Price check")
        log(f"saved ({mode})" + (", Google blocked most searches" if (HERE / "blocked.flag").exists() else ""))
    memo["config"] = config_fingerprint()  # after merge: the tracker drops past dates from config.json
    write_memo(memo)

    if rc != 0 and full:
        log(f"tracker exited with {rc}: reporting a failed check")
        for _ in save(["data/state.json", "data/alerts.json"], "Record failed check"):
            sync()
            py("tracker.py", "failed", timeout=300)
        return 1

    if full and rc == 0:
        # Friends' email updates; a problem here doesn't count as a failed check.
        try:
            sync()
            if py("friends.py", "send", timeout=600) == 0:
                save_with(["friends.py", "merge"], ["data/subscribers.json"], "Friend emails")
        except Exception as e:
            log(f"friend emails: {e}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
