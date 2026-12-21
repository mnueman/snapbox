#!/usr/bin/env python3
"""Updates the photobooth from GitHub, rolling back automatically if the new version won't run.

Runs as root from photobooth-update.service, which the app's UPDATES screen starts.
Usage: photobooth-update.py [--branch NAME]   update (default branch: stable)
       photobooth-update.py --recover         at boot: undo an update a power cut interrupted

install.sh keeps a copy of this file at /usr/local/sbin/snapbox-update, outside the app's folder,
and that copy is the one the services run: an update rewrites the app's folder, and a power cut
in the middle must not leave the booth with half an updater.

An update must never cost the booth its way of updating. So besides "the app starts and stays
up", a new version is only kept if
  - before anything changes: its Python and shell scripts are free of syntax errors, and its
    update service and the rule that lets the app start it still say what they must
    (target_problem);
  - after the switch: its installer says every file it installs is in place and whole
    (install.sh --check), systemd has loaded the update, recovery and app services, the script
    they run is there and compiles, and the rule is installed (installed_problem).
Otherwise the booth goes back to the version it had. system/test_updater.py tries all of this,
power cuts included, in a scratch folder.
"""
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/home/admin/photobooth")
USER = "admin"
BRANCH = "stable"
REMOTE = "updates"  # the public repo over HTTPS; see system/setup-updates.sh
SERVICE = "photobooth.service"
RESULT_FILE = REPO / "update-result.json"  # read (and removed) by the app to show the outcome
PENDING_FILE = REPO / "update-pending.json"  # exists only while switching versions
SETTLE_SECONDS = 20  # after the app reports ready, it must stay up this long
ROOT = Path("/")  # where the installed system files are (the tests point it at a scratch folder)
UPDATE_UNIT = "photobooth-update.service"  # the app starts this one by name; the polkit rule allows it
RECOVER_UNIT = "photobooth-update-recover.service"


def log(msg):
    print(msg, flush=True)


def git(*args, check=True, timeout=180):
    # As admin, so files keep their owner and git uses admin's credentials.
    result = subprocess.run(
        ["runuser", "-u", USER, "--", "env", f"HOME=/home/{USER}", "GIT_TERMINAL_PROMPT=0",
         "git", "-C", str(REPO), *args],
        capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def write_json(path, data):
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.chown(tmp, *_admin_ids())
    os.replace(tmp, path)
    os.sync()


def _admin_ids():
    st = REPO.stat()
    return st.st_uid, st.st_gid


def version(sha):
    return git("log", "-1", "--format=%h %cs", sha)


def result(ok, message, **extra):
    log(message)
    write_json(RESULT_FILE, {"ok": ok, "message": message, "time": time.time(), **extra})


def clear_stale_lock(max_age=600):
    """A power cut (or a killed git) can leave .git/index.lock behind; git then refuses every
    checkout for ever. Nothing else writes the index, so an old lock is a dead one."""
    lock = REPO / ".git" / "index.lock"
    try:
        if time.time() - lock.stat().st_mtime >= max_age:
            lock.unlink()
            log("Removed a stale git lock.")
    except OSError:
        pass


def target_problem(target):
    """Why this version must not be installed, or None. Read from git, before anything on the
    booth changes. Only things that are certainly wrong: a mistake here would refuse every
    update from now on."""
    files = git("ls-tree", "-r", "--name-only", target).splitlines()
    for path in ("system/install.sh", "system/photobooth-update.py"):
        if path not in files:
            return f"{path} is missing"
    for path in files:
        if path.endswith(".py") and ("/" not in path or path.startswith("system/")):
            try:
                compile(git("show", f"{target}:{path}"), path, "exec")
            except SyntaxError as e:
                return f"{path} doesn't compile: {e}"
        elif path.startswith("system/") and path.endswith((".sh", ".dispatcher")):
            run = subprocess.run(["sh", "-n"], input=git("show", f"{target}:{path}"),
                                 capture_output=True, text=True, timeout=30)
            if run.returncode != 0:
                return f"{path} isn't a valid shell script: {run.stderr.strip()}"
    # The update path itself: the app starts UPDATE_UNIT by name, and only this rule allows it.
    for unit in (UPDATE_UNIT, RECOVER_UNIT, SERVICE):
        if f"system/{unit}" in files and "ExecStart=" not in git("show", f"{target}:system/{unit}"):
            return f"system/{unit} has no ExecStart"
    if ("system/photobooth-update.rules" in files
            and UPDATE_UNIT not in git("show", f"{target}:system/photobooth-update.rules")):
        return f"system/photobooth-update.rules no longer lets the app start {UPDATE_UNIT}"
    return None


def _unit_script(unit):
    """(the installed unit file, the script its ExecStart runs or None)."""
    path = ROOT / "etc/systemd/system" / unit
    for line in path.read_text().splitlines():
        if line.startswith("ExecStart="):
            words = shlex.split(line.split("=", 1)[1])
            return path, next((w for w in words[1:] if w.startswith("/")), None)
    return path, None


def installed_problem():
    """Why the version just installed can't be trusted to update or recover the booth, or None.
    Run after install.sh: what is really on the system, not what the files in git say."""
    installer = REPO / "system" / "install.sh"
    if "--check" in installer.read_text():   # versions before this one have no check of their own
        run = subprocess.run(["sh", str(installer), "--check"], capture_output=True, text=True,
                             timeout=120)
        if run.returncode != 0:
            return f"install.sh --check: {(run.stderr.strip() or run.stdout.strip())[-300:]}"
    for unit in (UPDATE_UNIT, RECOVER_UNIT):
        try:
            path, script = _unit_script(unit)
        except OSError as e:
            return f"{unit} isn't installed ({e})"
        if script is None:
            return f"{path} runs no script"
        try:
            compile((ROOT / script.lstrip("/")).read_text(), script, "exec")
        except (OSError, SyntaxError, ValueError) as e:
            return f"{unit} runs {script}, which is missing or broken ({e})"
    for unit in (UPDATE_UNIT, RECOVER_UNIT, SERVICE):
        state = subprocess.run(["systemctl", "show", unit, "-p", "LoadState", "--value"],
                               capture_output=True, text=True, timeout=30).stdout.strip()
        if state != "loaded":
            return f"systemd can't use {unit} (it says: {state or 'nothing'})"
    try:
        rules = list((ROOT / "etc/polkit-1/rules.d").glob("*.rules"))
        if not any(UPDATE_UNIT in rule.read_text() for rule in rules):
            return f"no installed rule lets the app start {UPDATE_UNIT}"
    except OSError as e:
        return f"the rules that let the app start an update can't be read ({e})"
    return None


def switch_to(sha):
    # Sparse checkout (system/gifts.py): only this booth's person's gifts are checked out.
    git("checkout", "--quiet", "--force", "--detach", sha, timeout=900)  # downloads its designs too
    os.sync()
    # The service, sudoers and polkit files of that version.
    run = subprocess.run(["sh", str(REPO / "system" / "install.sh")],
                         capture_output=True, text=True, timeout=180)
    if run.returncode != 0:
        raise RuntimeError(f"install.sh failed: {run.stderr.strip() or run.stdout.strip()}")


def _service_prop(prop):
    return subprocess.run(["systemctl", "show", SERVICE, "-p", prop, "--value"],
                          capture_output=True, text=True).stdout.strip()


def app_healthy():
    # photobooth.service is Type=notify: restart returns once the app says it's ready,
    # or fails if it crashes or never gets there.
    log("Restarting the app...")
    run = subprocess.run(["systemctl", "restart", SERVICE], capture_output=True, text=True,
                         timeout=300)
    if run.returncode != 0:
        log(f"App did not start: {run.stderr.strip()}")
        return False
    restarts = _service_prop("NRestarts")
    time.sleep(SETTLE_SECONDS)
    ok = _service_prop("ActiveState") == "active" and _service_prop("NRestarts") == restarts
    log("App is running." if ok else "App stopped or restarted after starting.")
    return ok


def update(branch):
    clear_stale_lock()
    previous = git("rev-parse", "HEAD")
    if git("status", "--porcelain", "--untracked-files=no"):
        result(False, "LOCAL CHANGES ON THE BOOTH; UPDATE SKIPPED")
        return 1

    log(f"Fetching {branch}...")
    try:
        # Only the files this booth shows are downloaded, not every person's gifts.
        git("config", f"remote.{REMOTE}.promisor", "true")
        git("config", f"remote.{REMOTE}.partialclonefilter", "blob:none")
        git("fetch", "--quiet", REMOTE, branch, timeout=600)
    except (RuntimeError, subprocess.TimeoutExpired) as e:  # no internet, or too slow to finish
        log(str(e))
        result(False, "COULDN'T REACH GITHUB; CHECK WIFI")
        return 1
    target = git("rev-parse", f"{REMOTE}/{branch}")
    if target == previous:
        result(True, "ALREADY UP TO DATE", version=version(target))
        return 0

    # Before touching anything: the new version's scripts must be whole, the updater included.
    why = target_problem(target)
    if why:
        log(f"New version can't be used: {why}")
        result(False, "UPDATE IS BROKEN; NOT INSTALLED", version=version(previous))
        return 1

    log(f"Updating {version(previous)} -> {version(target)}")
    write_json(PENDING_FILE, {"previous": previous, "target": target})
    try:
        switch_to(target)
        # The booth must still be able to update and recover with what is now installed.
        why = installed_problem()
        if why:
            log(f"New version didn't install right: {why}")
            ok = False
        else:
            ok = app_healthy()
    except Exception as e:
        log(f"Update failed: {e}")
        ok = False

    if ok:
        PENDING_FILE.unlink()
        os.sync()
        result(True, "UPDATED", version=version(target))
        return 0

    log(f"Rolling back to {version(previous)}")
    try:
        switch_to(previous)
        PENDING_FILE.unlink()
        os.sync()
        app_healthy()
    except Exception as e:
        log(f"Rollback problem: {e}")
    result(False, "UPDATE FAILED; KEPT THE OLD VERSION", version=version(previous))
    return 1


def recover():
    # Runs before the app at boot. A leftover marker means a power cut hit mid-update.
    if not PENDING_FILE.exists():
        return 0
    try:
        previous = json.loads(PENDING_FILE.read_text())["previous"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        # Unreadable: there's nothing to go back to. Don't trip over it at every boot.
        log(f"The interrupted update left a marker that can't be read ({e}); removing it.")
        PENDING_FILE.unlink(missing_ok=True)
        return 0
    log(f"Update was interrupted; restoring {previous[:7]}")
    clear_stale_lock(max_age=0)  # nothing else is running yet: any lock is the power cut's
    try:
        switch_to(previous)
    except Exception as e:
        log(f"Restoring had a problem: {e}")
        # The files of the old version matter most; its system files are put back when they can be.
        if git("rev-parse", "HEAD", check=False) != previous:
            log("The old version is not back; trying again at the next start.")
            return 1
    PENDING_FILE.unlink(missing_ok=True)
    os.sync()
    result(False, "UPDATE WAS INTERRUPTED; KEPT THE OLD VERSION", version=version(previous))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--recover"]:
        sys.exit(recover())
    branch = args[1] if len(args) == 2 and args[0] == "--branch" else BRANCH
    try:
        code = update(branch)
    except Exception as e:
        # Whatever went wrong (storage full, git in a state it shouldn't be in), the app is told,
        # so its UPDATES screen doesn't wait a quarter of an hour for an answer that never comes.
        # Once the switch has started, update() deals with failures itself and rolls back.
        log(f"Update stopped: {e}")
        try:
            result(False, "UPDATE DIDN'T FINISH; TRY AGAIN")
        except Exception as e2:
            log(f"Could not report it: {e2}")
        code = 1
    sys.exit(code)
