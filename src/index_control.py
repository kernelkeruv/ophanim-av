"""Local work policy shared by OphanimAV players, CLI tasks and inference helpers."""
from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

import psutil


def directory():
    return Path(os.environ.get("OPHANIM_AV_STATE_DIR", Path.home() / ".local/state/ophanim-av"))


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
        json.dump(data, temp)
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


@dataclass(frozen=True)
class Policy:
    manual: bool
    percent: int = 25
    until: float = 0  # -1 means explicit resume, positive values are UTC epoch seconds.

    @property
    def paused(self):
        return self.until < 0 or self.until > time.time()

    def blocked(self, player):
        return self.paused or (player and self.percent == 0)


def policy():
    try:
        data = json.loads((directory() / "control.json").read_text())
        current = Policy(**data)
        if (not isinstance(current.manual, bool) or current.percent not in (0, 12, 25, 50)
                or not math.isfinite(current.until)):
            raise ValueError("Invalid index policy")
        return current
    except FileNotFoundError:
        return Policy(manual=os.getenv("OPHANIM_AV_ENABLE_ANALYSIS", "0") != "1")
    except (TypeError, ValueError, OverflowError):
        # A damaged preference file must not silently start processing.
        return Policy(manual=True, until=-1)


def change(action, value=None):
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "control.lock").open("a") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        current = policy()
        if action == "pause":
            current = replace(current, until=-1)
        elif action == "timeout":
            if not value or value <= 0:
                raise ValueError("Use a positive duration.")
            current = replace(current, until=time.time() + value)
        elif action == "resume":
            percent = 25 if current.percent == 0 and player_open() else current.percent
            current = replace(current, until=0, percent=percent)
        elif action in ("manual", "automatic"):
            current = replace(current, manual=action == "manual")
        elif action == "limit" and value in (0, 12, 25, 50):
            current = replace(current, percent=value)
        else:
            raise ValueError("Unknown indexing control.")
        _write(root / "control.json", asdict(current))
        return current


class Activity:
    """Presence only. No media paths, and no process is signalled from these files."""

    def __init__(self, kind, process=None):
        self.process = process or psutil.Process()
        self.path = directory() / f"{kind}-{self.process.pid}-{uuid.uuid4().hex}.json"
        self.update("active")

    def update(self, state):
        _write(self.path, [self.process.pid, self.process.create_time(), state])

    def close(self):
        self.path.unlink(missing_ok=True)


def activities(kind):
    for path in directory().glob(f"{kind}-*.json"):
        try:
            pid, birth, state = json.loads(path.read_text())
            proc = psutil.Process(pid)
            if proc.create_time() == birth and proc.status() != psutil.STATUS_ZOMBIE:
                yield state
                continue
        except (ValueError, TypeError, OSError, psutil.Error, OverflowError):
            pass
        with suppress(OSError):
            path.unlink(missing_ok=True)


def player_open():
    return any(activities("player"))


def paused():
    return policy().blocked(player_open())


def status():
    current = policy()
    opened = player_open()
    jobs = list(activities("worker"))
    if current.blocked(opened):
        if any(s != "paused" for s in jobs):
            text = "Pausing…"
        elif current.until > time.time():
            text = "Paused to " + time.strftime("%H:%M", time.localtime(current.until))
        elif current.paused:
            text = "Paused"
        else:
            text = "Player standby"
        return "paused", text, len(jobs)
    if jobs:
        return "active", "Indexing" + (f" · {current.percent}%" if opened else ""), len(jobs)
    return ("manual", "Manual", 0) if current.manual else ("idle", "Ready", 0)


def worker_threads(maximum=8):
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    return max(1, min(maximum, available, int(os.getenv("OPHANIM_AV_WORKER_THREADS", maximum))))


def cpu_order(allowed):
    """Use separate physical cores before sibling threads. All workers share the same pool."""
    seen, first, siblings = set(), [], []
    for cpu in sorted(allowed):
        try:
            path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
            group = path.read_text().strip()
        except OSError:
            group = str(cpu)
        (siblings if group in seen else first).append(cpu)
        seen.add(group)
    return first + siblings


def pool(cpus, percent):
    return cpus[:max(1, min(8, round(len(cpus) * percent / 100)))]


def _apply_limit(process, cpus):
    if hasattr(os, "sched_setaffinity"):
        for thread in process.threads():
            with suppress(ProcessLookupError, PermissionError):
                os.sched_setaffinity(thread.id, cpus)
    elif hasattr(process, "cpu_affinity"):
        process.cpu_affinity(cpus)


def _saving(pid):
    """SQLite write locks are POSIX locks. Ignore the launcher's lifetime flock."""
    if not sys.platform.startswith("linux"):
        return False
    for fd in Path(f"/proc/{pid}/fdinfo").glob("*"):
        with suppress(OSError):
            for line in fd.read_text().splitlines():
                if line.startswith("lock:") and "POSIX" in line and "WRITE" in line:
                    return True
    return False


def _resume(stopped):
    while stopped:
        with suppress(psutil.Error):
            stopped.pop().resume()


def _suspend(process, stopped):
    """Stop only our worker tree. Leave unrelated jobs and externally stopped tasks alone."""
    if _saving(process.pid):
        return False
    def hold(proc):
        if proc.status() not in (psutil.STATUS_STOPPED, getattr(psutil, "STATUS_TRACING_STOP", None)):
            proc.suspend()
            stopped.append(proc)

    hold(process)
    # Close the small race between the initial check and suspension.
    time.sleep(.025)
    if _saving(process.pid) or (os.name == "posix" and process.status() != psutil.STATUS_STOPPED):
        _resume(stopped)
        return False
    # Enumerate children after the root stops so it cannot start another decoder in between.
    for child in _children(process):
        with suppress(psutil.NoSuchProcess):
            hold(child)
    return True


def _children(process):
    return [p for p in process.children(recursive=True) if p.pid != os.getpid()]


def watch(process, cpus):
    """A small companion can wake a stopped native model even after the GUI closes."""
    activity = Activity("worker", process)
    stopped, last = [], None
    try:
        while process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
            current = policy()
            opened = player_open()
            if current.blocked(opened):
                if not stopped and _suspend(process, stopped):
                    activity.update("paused")
            else:
                target = pool(cpus, current.percent if opened else 50)
                if target != last:
                    for item in [process, *_children(process)]:
                        with suppress(psutil.NoSuchProcess, OSError):
                            _apply_limit(item, target)
                    last = target
                if stopped:
                    _resume(stopped)
                    activity.update("active")
            time.sleep(.35)
    except psutil.NoSuchProcess:
        pass
    finally:
        _resume(stopped)
        activity.close()


def start_worker(*, scheduled=False):
    """Called before loading inference libraries, opening a catalog or walking sources."""
    current = policy()
    opened = player_open()
    if current.blocked(opened) or (scheduled and current.manual):
        reason = "paused" if current.blocked(opened) else "manual only"
        print(f"OphanimAV indexing is {reason}. Check ophanim-index --status.", file=sys.stderr)
        raise SystemExit(0 if scheduled else 75)

    process = psutil.Process()
    cpus = cpu_order(os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else range(os.cpu_count() or 1))
    target = pool(cpus, current.percent if opened else 50)
    if os.name == "posix":
        with suppress(OSError, psutil.Error):
            process.nice(max(process.nice(), 10))
        if sys.platform.startswith("linux"):
            with suppress(OSError, psutil.Error):
                process.ionice(psutil.IOPRIO_CLASS_BE, value=7)
    # Start before narrowing affinity, so a later player exit can expand the worker pool.
    if not getattr(sys, "frozen", False):
        subprocess.Popen([sys.executable, str(Path(__file__).absolute()), "_watch",
                          str(process.pid), str(process.create_time())],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, start_new_session=True)
    _apply_limit(process, target)
    for key in ("OPHANIM_AV_WORKER_THREADS", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "OPENCV_FOR_THREADS_NUM", "RAYON_NUM_THREADS"):
        os.environ[key] = str(len(target))
    os.environ.update(OMP_WAIT_POLICY="PASSIVE", TOKENIZERS_PARALLELISM="false")


def duration(text):
    match = re.fullmatch(r"([1-9][0-9]{0,6})([smh]?)", text.lower())
    if not match:
        raise argparse.ArgumentTypeError("Use a duration such as 30s, 15m or 1h.")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600, "": 60}[match[2]]


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "_watch":
        # Only the spawning parent is a valid target, even if another PID is supplied.
        try:
            parent = psutil.Process(os.getppid())
            if parent.pid != int(sys.argv[2]) or parent.create_time() != float(sys.argv[3]):
                return
            cpus = os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else range(os.cpu_count() or 1)
            watch(parent, cpu_order(cpus))
        except psutil.NoSuchProcess:
            pass
        return
    parser = argparse.ArgumentParser(description="Control OphanimAV indexing and speaker analysis.")
    parser.add_argument("action", choices=("status", "pause", "resume", "timeout", "limit", "manual", "automatic"))
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.action == "timeout":
        try:
            change("timeout", duration(args.value or "15m"))
        except argparse.ArgumentTypeError as error:
            parser.error(str(error))
    elif args.action == "limit":
        if args.value not in ("0", "12", "25", "50"):
            parser.error("Choose a player CPU limit of 0, 12, 25 or 50.")
        change("limit", int(args.value))
    elif args.value is not None:
        parser.error("This command takes no additional arguments.")
    elif args.action != "status":
        change(args.action)
    if args.action != "status":
        # Give running companions time to acknowledge a change without blocking on a long save.
        deadline = time.monotonic() + 1.25
        while time.monotonic() < deadline:
            expected = "paused" if paused() else "active"
            if not any(state != expected for state in activities("worker")):
                break
            time.sleep(.05)
    state, text, count = status()
    current = policy()
    print(f"{text} · {count} task{'s' if count != 1 else ''} · player limit {current.percent}% · "
          f"{'manual only' if current.manual else 'scheduled runs allowed'}")
    if state == "paused":
        print("Use ophanim-resume to continue. Resuming from player standby sets the limit to 25%.")


if __name__ == "__main__":
    main()
