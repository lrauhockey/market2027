"""Start, stop and check the app and the worker of the active season (SEASON in .env).

Run from the repo root:
  venv/bin/python scripts/ops.py start|stop|status [app|worker] [--port N]
No target means both: start does the app then the worker, stop the worker then
the app. Output goes to logs/app.log and logs/worker.log. The worker counts as
running while it holds its database's worker lock (one worker per database);
the app's pid is in data/run/app.pid. stop sends SIGTERM only, never SIGKILL.
"""
import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config
from engine.season import load_season, season_paths, worker_lock_holder
from worker import SETUP_ERRORS, one_line

START_WAIT_SECONDS = 3
STOP_WAIT_SECONDS = 60
POLL_SECONDS = 0.5


class System:
    """Process spawning, signalling, ps, sleeping and the clock. Tests pass a fake."""

    def spawn(self, argv, cwd, log_path):
        """Start argv in a new session with output appended to log_path; returns a Popen."""
        with open(log_path, "ab") as log:
            return subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True)

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def command(self, pid):
        result = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], check=False,
                                capture_output=True, text=True)
        return result.stdout.strip()

    def terminate(self, pid):
        os.kill(pid, signal.SIGTERM)

    def sleep(self, seconds):
        time.sleep(seconds)

    def monotonic(self):
        return time.monotonic()


class Ops:
    def __init__(self, root, system, out):
        self.root = Path(root)
        self.system = system
        self.out = out
        self.season_file, self.db_path = season_paths(config.SEASON)
        self.pid_file = self.root / "data" / "run" / "app.pid"
        self.logs = self.root / "logs"
        self.python = str(self.root / "venv" / "bin" / "python")

    # ---- what is running ----

    def app_pid(self):
        """The app's pid when it is running; removes a stale pid file."""
        try:
            text = self.pid_file.read_text().strip()
        except FileNotFoundError:
            return None
        pid = int(text) if text.isdigit() else None
        if pid is not None and self.system.alive(pid) and "app.py" in self.system.command(pid):
            return pid
        self.pid_file.unlink(missing_ok=True)
        return None

    def worker(self):
        """(running, pid) from the active database's worker lock."""
        return worker_lock_holder(self.db_path)

    # ---- commands ----

    def start_app(self, port):
        pid = self.app_pid()
        if pid is not None:
            self.out(one_line(f"error: the app is already running (pid {pid})"))
            return 1
        proc = self._spawn("app", [self.python, "app.py", "--port", str(port)])
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        self.pid_file.write_text(f"{proc.pid}\n")
        if not self._started("app", proc):
            self.pid_file.unlink(missing_ok=True)
            return 1
        self.out(one_line(f"started app (pid {proc.pid}) on http://127.0.0.1:{port}, log {self._log('app')}"))
        return 0

    def start_worker(self):
        if not Path(self.db_path).is_file():
            self.out(one_line(f"error: season {config.SEASON} is not initialised:"
                              " run venv/bin/python scripts/season.py init"))
            return 1
        running, pid = self.worker()
        if running:
            self.out(one_line(f"error: a worker is already running (pid {_pid(pid)})"))
            return 1
        proc = self._spawn("worker", [self.python, "worker.py"])
        if not self._started("worker", proc):
            return 1
        self.out(one_line(f"started worker (pid {proc.pid}), log {self._log('worker')}"))
        return 0

    def stop_app(self):
        pid = self.app_pid()
        if pid is None:
            self.out("app is not running")
            return 0
        code = self._stop("app", pid, lambda: not self.system.alive(pid))
        if code == 0:
            self.pid_file.unlink(missing_ok=True)
        return code

    def stop_worker(self):
        running, pid = self.worker()
        if not running:
            self.out("worker is not running")
            return 0
        if pid is None:
            self.out(one_line(f"error: the worker lock on {self.db_path} holds no pid: try again"))
            return 1
        return self._stop("worker", pid, lambda: not self.worker()[0])

    def status(self):
        if Path(self.db_path).is_file() and Path(self.season_file).is_file():
            season = load_season(self.season_file)
            self.out(one_line(f"active season {season.name}, database {self.db_path},"
                              f" start {season.start:%Y-%m-%d %H:%M} ET"))
        else:
            self.out(one_line(f"active season {config.SEASON} is not initialised"))
        pid = self.app_pid()
        self.out(f"app running (pid {pid})" if pid is not None else "app stopped")
        running, pid = self.worker()
        self.out(one_line(f"worker running (pid {_pid(pid)})") if running else "worker stopped")
        return 0

    # ---- helpers ----

    def _log(self, name):
        return self.logs / f"{name}.log"

    def _spawn(self, name, argv):
        self.logs.mkdir(parents=True, exist_ok=True)
        return self.system.spawn(argv, self.root, self._log(name))

    def _started(self, name, proc):
        """Waits a moment; False (with an error line) when the process has already exited."""
        self.system.sleep(START_WAIT_SECONDS)
        code = proc.poll()
        if code is not None:
            self.out(one_line(f"error: {name} exited with code {code}, see {self._log(name)}"))
            return False
        return True

    def _stop(self, name, pid, stopped):
        self.system.terminate(pid)
        deadline = self.system.monotonic() + STOP_WAIT_SECONDS
        while True:
            if stopped():
                self.out(f"stopped {name} (pid {pid})")
                return 0
            if self.system.monotonic() >= deadline:
                self.out(f"{name} (pid {pid}) is still stopping")
                return 1
            self.system.sleep(POLL_SECONDS)


def _pid(pid):
    return pid if pid is not None else "unknown"


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Start, stop and check the app and the worker.")
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("target", nargs="?", choices=("app", "worker"), help="default: both")
    parser.add_argument("--port", type=int, default=5080, help="the app's port (default: 5080)")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


def main(argv=None, out=print, system=None, root=ROOT):
    """Exit 0 ok, 1 refused or failed, 2 bad arguments."""
    args = parse_args(argv)
    ops = Ops(root, system or System(), out)
    if args.action == "start":
        steps = {"app": lambda: ops.start_app(args.port), "worker": ops.start_worker}
        order = ("app", "worker")
    elif args.action == "stop":
        steps = {"app": ops.stop_app, "worker": ops.stop_worker}
        order = ("worker", "app")
    else:
        try:
            return ops.status()
        except SETUP_ERRORS as exc:
            out(one_line(f"error: {exc}"))
            return 1
    codes = [steps[name]() for name in order if args.target in (None, name)]
    return max(codes)


if __name__ == "__main__":
    sys.exit(main())
