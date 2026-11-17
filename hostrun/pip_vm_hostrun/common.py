"""Names and paths shared by the client and the server."""
import os
import re
from pathlib import Path

SOCKET_NAME = "hostrun.sock"
ENV_SOCKET = "HOSTRUN_SOCKET"   # the socket to use: set means "we are in a jail"

MAX_REQUEST = 1 << 20           # bytes in one request line
MAX_ARGS = 1000
MAX_ARGV_BYTES = 128 * 1024
CHUNK = 64 * 1024

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")


class HostrunError(Exception):
    """Something went wrong talking to, or running through, the host."""


class Denied(HostrunError):
    """The host refused to run the command."""


def check_name(name):
    if not NAME.fullmatch(name):
        raise HostrunError(f"invalid name: {name!r}")
    return name


def hostrun_dir(name):
    """The host side of one jail's hostrun directory: it holds the socket and nothing else."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "pip-vm-hostrun" / check_name(name)


def policy_path(name):
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(config) / "pip-vm" / "hostrun" / f"{check_name(name)}.policy"


def check_argv(argv):
    """Raise HostrunError unless argv is a sane list of non-empty-first strings."""
    if not isinstance(argv, list) or not argv:
        raise HostrunError("argv must be a non-empty list")
    if len(argv) > MAX_ARGS:
        raise HostrunError("too many arguments")
    total = 0
    for arg in argv:
        if not isinstance(arg, str) or "\0" in arg:
            raise HostrunError("arguments must be strings without NUL")
        total += len(arg.encode("utf-8", "surrogateescape")) + 1
    if not argv[0]:
        raise HostrunError("the command is empty")
    if total > MAX_ARGV_BYTES:
        raise HostrunError("the command line is too long")
    return argv


def display(argv):
    """The exact argv, one shell-quoted word each, with anything unprintable spelled out."""
    import shlex
    return " ".join(shlex.quote(a) if a.isprintable() else ascii(a) for a in argv)
