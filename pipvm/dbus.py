"""Service-filtered access to the host's session D-Bus, for the length of one run."""
import contextlib
import os
import re
import select
import shutil
import subprocess
import tempfile
from pathlib import Path

from .util import Error
from .vm import GUEST_FORWARD_DIRECTORY

GUEST_SOCKET = f"{GUEST_FORWARD_DIRECTORY}/session-bus.sock"   # where the program finds the bus
# Require a well-known service name, not a unique name or a wildcard policy.
BUS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)+")


def validate_names(names):
    """The service names, without duplicates; raises for anything that is not a well-known name."""
    for name in names:
        if len(name) > 255 or not BUS_NAME.fullmatch(name):
            raise Error(f"invalid D-Bus service name: {name!r} (use a well-known name, no wildcards)")
    return list(dict.fromkeys(names))


def bus_address():
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if not address:
        socket = Path(f"/run/user/{os.getuid()}/bus")
        if socket.exists():
            address = f"unix:path={socket}"
    if not address:
        raise Error("no session D-Bus address; cannot grant D-Bus access")
    return address


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if proc.stderr:
        proc.stderr.close()


@contextlib.contextmanager
def dbus_proxy(names):
    """Run an xdg-dbus-proxy that lets only the named services through, and yield the host
    socket it listens on (forward that into the guest). The program never sees the real bus.
    The proxy ends with this run."""
    names = validate_names(names)
    binary = shutil.which("xdg-dbus-proxy")
    if not binary:
        raise Error("D-Bus access needs xdg-dbus-proxy installed on the host")
    address = bus_address()
    with tempfile.TemporaryDirectory(prefix="pip-vm-dbus-", dir=os.environ.get("XDG_RUNTIME_DIR")) as directory:
        socket = str(Path(directory) / "bus")
        read_fd, write_fd = os.pipe()
        try:
            proxy = subprocess.Popen(
                [binary, f"--fd={write_fd}", address, socket, "--filter", *(f"--talk={name}" for name in names)],
                pass_fds=(write_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        finally:
            os.close(write_fd)
        try:
            ready, _, _ = select.select([read_fd], [], [], 5)
            if not ready or not os.read(read_fd, 1):
                raise Error("the D-Bus proxy did not start (check the session bus address)")
            yield socket
        finally:
            os.close(read_fd)   # xdg-dbus-proxy exits when this end closes
            _stop(proxy)
