"""Run a command on the host. Locally that just runs it; in a jail it goes through the socket."""
import base64
import json
import os
import socket
import subprocess
import sys

from .common import ENV_SOCKET, Denied, HostrunError, check_argv


def jailed():
    """True if we are in a jail that points at a hostrun server."""
    return bool(os.environ.get(ENV_SOCKET))


def socket_path():
    return os.environ[ENV_SOCKET]


def run(argv, *, input=None, capture_output=False, text=False, check=False, timeout=None):
    """Like subprocess.run(argv), but on the host if we are jailed. Never uses a shell."""
    argv = [os.fspath(a) for a in check_argv(list(argv))]
    if not jailed():
        return subprocess.run(argv, input=input, capture_output=capture_output,
                              text=text, check=check, timeout=timeout)
    if isinstance(input, str):
        input = input.encode()
    out, err, code = _remote(argv, input, capture_output, timeout)
    if text:
        out = out.decode(errors="replace") if out is not None else None
        err = err.decode(errors="replace") if err is not None else None
    done = subprocess.CompletedProcess(argv, code, out, err)
    if check:
        done.check_returncode()
    return done


def call(argv, **kw):
    """Run it, let it print, and return its exit status."""
    return run(argv, **kw).returncode


def output(argv, **kw):
    """Run it and return what it printed, as text. Raises if it fails."""
    return run(argv, capture_output=True, text=True, check=True, **kw).stdout


def _remote(argv, input, capture, timeout):
    path = socket_path()
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    try:
        conn.connect(path)
    except OSError as e:
        raise HostrunError(f"cannot reach the host at {path} ({e.strerror}): is "
                           f"`pip-vm-hostrun serve NAME` running on the host?") from None
    request = {"v": 1, "argv": argv}
    if input is not None:
        request["input"] = base64.b64encode(input).decode()
    # Which of our stdin/stdout/stderr are terminals (and not being captured): the host gives the
    # command ITS terminal in those places, so a prompt or a full-screen program works.
    request["tty"] = [input is None and os.isatty(0),
                      not capture and os.isatty(1),
                      not capture and os.isatty(2)]
    out = bytearray() if capture else None
    err = bytearray() if capture else None
    code = None
    with conn, conn.makefile("rwb") as f:
        f.write(json.dumps(request).encode() + b"\n")
        f.flush()
        for line in f:
            frame = json.loads(line)
            if "out" in frame or "err" in frame:
                stream = "out" if "out" in frame else "err"
                data = base64.b64decode(frame[stream])
                if capture:
                    (out if stream == "out" else err).extend(data)
                else:
                    target = sys.stdout if stream == "out" else sys.stderr
                    target.flush()
                    os.write(target.fileno(), data)
            elif "exit" in frame:
                code = frame["exit"]
                break
            elif "denied" in frame:
                raise Denied(frame["denied"])
            elif "error" in frame:
                raise HostrunError(frame["error"])
    if code is None:
        raise HostrunError("the host closed the connection before the command finished")
    return (bytes(out) if capture else None, bytes(err) if capture else None, code)
