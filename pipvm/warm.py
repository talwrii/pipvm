"""A VM kept running between runs of an app, so that a run is an ssh into it and not a boot.

An app's `keep-warm` setting is `forever`, or an idle time after which the VM stops (`90s`, `30m`, `2h`, `1d`).
With it, the first run starts the VM as a detached process (`python -m pipvm.warm warm-serve NAME`, which owns
QEMU) and every run after that connects to it.

It is the VM a fresh run would start, with the same jail: its disk is a throwaway snapshot, the network is off
unless the app has it, and the shared directories are fixed when it starts. Things that must be decided when
QEMU starts (the network, memory, shared directories, the transport, QEMU flags) are part of its signature: a run
that needs a different one stops the warm VM and starts another. A run that mounts the directory you run from
(mount-cwd) always gets a fresh VM, because that share differs per run.

What a warm VM does not give you is a clean machine each run: processes and files a run leaves in the guest are
still there for the next one. `pip-vm run --fresh` ignores the warm VM for one run, and `pip-vm stop NAME` stops it.

State lives in NAME's directory, in `warm/`: state.json (written once the VM answers ssh), params.json (what the
server was started with), serve.log, logs/ (QEMU's), clients/ (one file per run in progress), used (touched when
a run ends), and lock files.
"""
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .util import Error, debug, log
from .vm import Machine, Share

POLL = 1.0              # seconds between the server's checks
START_TIMEOUT = 240     # seconds the first run waits for the VM to boot
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_keep_warm(text):
    """'forever' -> 'forever'; '90s', '30m', '2h', '1d' (or a bare number of seconds) -> seconds;
    'never', 'off', 'default' or nothing -> None."""
    text = (text or "").strip().lower()
    if text in ("", "never", "off", "default"):
        return None
    if text == "forever":
        return "forever"
    number, unit = (text[:-1], text[-1]) if text[-1] in UNITS else (text, "s")
    if number.isdigit() and int(number) > 0:
        return int(number) * UNITS[unit]
    raise Error(f"keep-warm can be forever, an idle time such as 90s, 30m, 2h or 1d, or never; not {text!r}")


def describe(idle):
    return "forever" if idle == "forever" else f"until it has been idle for {idle} seconds"


def wanted(app, fresh=False):
    """How long this app's VM is to be kept warm: 'forever', seconds of idleness, or None for a fresh VM."""
    text = app.setting("keep-warm")
    return None if fresh or not text else parse_keep_warm(text)


def directory(app):
    return app.directory / "warm"


def signature(options):
    """What the warm VM must have been started with for a run with these Machine options to use it."""
    return json.loads(json.dumps({
        "net": bool(options["net"]), "memory": str(options["memory"]), "cpus": int(options["cpus"]),
        "transport": options["transport"],
        "shares": sorted([str(share.host), share.tag, share.mountpoint, bool(share.readonly)]
                         for share in options["shares"]),
        "boot": [str(part) for part in options["boot"]] if options["boot"] else None,
        "qemu_flags": [str(flag) for flag in options["qemu_flags"]],
    }))


def _is_server(pid):
    try:
        return b"warm-serve" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, TypeError, ValueError):
        return False


def read_state(app):
    """The running warm VM's state, or None if there is none (a state file left by a dead server is removed)."""
    path = directory(app) / "state.json"
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not _is_server(state.get("pid")):
        path.unlink(missing_ok=True)
        return None
    return state


def status(app):
    """One line on the warm VM for `pip-vm info`, or None."""
    state = read_state(app)
    if not state:
        return None
    since = time.strftime("%H:%M:%S", time.localtime(state["started"]))
    return f"running since {since} (pid {state['pid']}), kept {describe(state['idle'])}"


@contextlib.contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def in_use(app, exclusive=False):
    """Mark a run in progress, so that the idle timer does not stop the VM under it. With exclusive, runs take
    turns: they put a socket at the same path in the guest (hostrun, the display), which two cannot share."""
    clients = directory(app) / "clients"
    clients.mkdir(parents=True, exist_ok=True)
    mark = clients / str(os.getpid())
    with contextlib.ExitStack() as stack:
        mark.touch()
        try:
            if exclusive:
                stack.enter_context(_locked(directory(app) / "run.lock"))
            yield
        finally:
            mark.unlink(missing_ok=True)
            (directory(app) / "used").touch()


def _idle_for(app, since):
    """Seconds the VM has had no run in progress (0 while one is)."""
    clients = directory(app) / "clients"
    for mark in clients.glob("*") if clients.is_dir() else ():
        if mark.name.isdigit():
            try:
                os.kill(int(mark.name), 0)
                return 0
            except OSError:
                pass
        mark.unlink(missing_ok=True)       # a run that died without removing its mark
    try:
        last = max(since, (directory(app) / "used").stat().st_mtime)
    except OSError:
        last = since
    return time.time() - last


def start(app, key, options, idle, want):
    """Start the detached server and wait until its VM answers ssh."""
    base = directory(app)
    base.mkdir(parents=True, exist_ok=True)
    (base / "state.json").unlink(missing_ok=True)
    (base / "params.json").write_text(json.dumps({
        "disk": str(app.disk), "key": str(key), "idle": idle, "signature": want,
        "options": {"net": bool(options["net"]), "memory": str(options["memory"]), "cpus": int(options["cpus"]),
                    "transport": options["transport"],
                    "shares": [[str(s.host), s.tag, s.mountpoint, bool(s.readonly)] for s in options["shares"]],
                    "boot": [str(part) for part in options["boot"]] if options["boot"] else None,
                    "qemu_flags": [str(flag) for flag in options["qemu_flags"]]}}))
    log(f"starting {app.name}'s warm VM, kept {describe(idle)}: this run waits for it to boot, later runs will not")
    with open(base / "serve.log", "wb") as out:
        proc = subprocess.Popen([sys.executable, "-m", "pipvm.warm", "warm-serve", app.name], stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=True)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if read_state(app):
            return
        if proc.poll() is not None:
            raise Error(f"the warm VM could not start (status {proc.returncode}):\n{_tail(base / 'serve.log')}")
        time.sleep(0.2)
    proc.terminate()
    raise Error(f"the warm VM did not come up within {START_TIMEOUT}s:\n{_tail(base / 'serve.log')}")


def _tail(path, lines=15):
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


def stop(app):
    """Stop the app's warm VM. Returns whether there was one."""
    state = read_state(app)
    if not state:
        return False
    pid = state["pid"]
    debug(f"stopping {app.name}'s warm VM (pid {pid})")
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and _is_server(pid):
        time.sleep(0.1)
    if _is_server(pid):                     # it did not stop itself: take QEMU down with it
        for target in (pid, state.get("qemu")):
            with contextlib.suppress(OSError, TypeError):
                os.kill(target, signal.SIGKILL)
    (directory(app) / "state.json").unlink(missing_ok=True)
    return True


def ensure(app, key, options, idle, machine_class=Machine):
    """A Machine attached to the app's warm VM, started first if it is not running (or was started differently)."""
    want = signature(options)
    with _locked(directory(app) / "start.lock"):
        state = read_state(app)
        if state and (state["signature"] != want or state.get("idle") != idle):
            log(f"{app.name}'s warm VM was started differently from what this run needs: restarting it")
            stop(app)
            state = None
        if not state:
            start(app, key, options, idle, want)
            state = read_state(app)
        (directory(app) / "used").touch()
    machine = machine_class(app.disk, directory(app) / "logs", key=key, net=options["net"],
                            transport=options["transport"])
    return machine.attach(state["port"])


@contextlib.contextmanager
def session(app, logs, key, options, idle, exclusive=False, machine_class=Machine):
    """The ready Machine for one run. Without idle (not kept warm) it is a fresh VM, stopped when the run ends,
    exactly as before; with it, the app's warm VM, which stays up."""
    if idle is None:
        with machine_class(app.disk, logs, key=key, snapshot=True, **options) as machine:
            machine.wait_ready()
            machine.mount_shares()
            yield machine
        return
    with in_use(app, exclusive):             # marked first, so the idle timer cannot stop it before the run
        yield ensure(app, key, options, idle, machine_class)


def serve(name, apps_module=None):
    """The detached server: it starts the VM, says so in state.json, and stops it when told to or when idle."""
    from . import apps
    app = apps.get(name)
    base = directory(app)
    params = json.loads((base / "params.json").read_text())
    options = params["options"]
    machine = Machine(Path(params["disk"]), base / "logs", key=params["key"], snapshot=True, net=options["net"],
                      memory=options["memory"], cpus=options["cpus"],
                      shares=[Share(Path(host), tag, mount, readonly) for host, tag, mount, readonly in options["shares"]],
                      transport=options["transport"], boot=tuple(options["boot"]) if options["boot"] else None,
                      qemu_flags=options["qemu_flags"])
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    idle = params["idle"]
    started = time.time()
    state_path = base / "state.json"
    with machine:
        machine.wait_ready()
        machine.mount_shares()
        state = {"pid": os.getpid(), "qemu": machine.proc.pid if machine.proc else None, "port": machine.port,
                 "signature": params["signature"], "idle": idle, "started": started}
        temporary = state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state))
        os.replace(temporary, state_path)
        print(f"warm VM for {name} is up (pid {os.getpid()}), kept {describe(idle)}", flush=True)
        try:
            while not stopping.wait(POLL) and machine.alive():
                if idle != "forever" and _idle_for(app, started) > idle:
                    print(f"idle for more than {idle} seconds: stopping", flush=True)
                    break
        finally:
            state_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "warm-serve":
        raise SystemExit(serve(sys.argv[2]))
    raise SystemExit("this is run by pip-vm; see `pip-vm run --help`")
