"""Find a host path from inside a pip-vm jail, or use it as it is outside one.

    from pip_vm_hostpath import hostpath
    usb = hostpath("/sys/bus/usb/devices")

Outside a jail (PIPVM_INFO unset) the path is returned unchanged, so a program works the same on the host.
Inside one, PIPVM_INFO names a directory written by root that the program cannot change; its shares.json maps each
shared host directory to where it is mounted, and the path is translated through it. A path that was not shared
raises NotShared rather than quietly naming the guest's own file of that name (the guest has its own /sys).
"""

import json
import os
import posixpath
from pathlib import Path

__all__ = ["hostpath", "shares", "jailed", "NotShared", "INFO_ENV"]

INFO_ENV = "PIPVM_INFO"


class NotShared(LookupError):
    """The host path is not in any directory shared with this jail."""


def jailed():
    """True when running under pip-vm."""
    return bool(os.environ.get(INFO_ENV))


def shares():
    """{host directory: where it is mounted here}. Empty outside a jail, or in one with nothing shared."""
    info = os.environ.get(INFO_ENV)
    if not info:
        return {}
    try:
        with open(os.path.join(info, "shares.json"), encoding="utf-8") as f:
            return dict(json.load(f).get("shares", {}))
    except FileNotFoundError:
        return {}


def hostpath(path):
    """A Path for where the host's `path` (absolute) can be read here: use its .open(), .read_text(), .iterdir().
    The longest shared directory containing it wins."""
    path = os.fspath(path)
    if not posixpath.isabs(path):
        raise ValueError(f"hostpath needs an absolute path, got {path!r}")
    if not jailed():
        return Path(path)
    path = posixpath.normpath(path)
    best = None
    for host, here in shares().items():
        host = posixpath.normpath(host)
        if path == host or path.startswith(host.rstrip("/") + "/"):
            if best is None or len(host) > len(best[0]):
                best = (host, here)
    if best is None:
        raise NotShared(f"{path} is not shared with this pip-vm jail "
                        f"(install the app with --share for a directory containing it)")
    host, here = best
    return Path(here + path[len(host):] if path != host else here)
