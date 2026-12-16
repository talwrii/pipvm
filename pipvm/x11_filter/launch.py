"""Run the X11 filter for the length of one app run, and hand back the socket it listens on."""
import contextlib
import itertools
import os
import subprocess
import sys
import time
from pathlib import Path

from ..util import Error
from ..xephyr_run import lazy

SOCKET_DIR = Path("/tmp/.X11-unix")
FIRST_DISPLAY = 60              # the filter's displays start here, apart from Xephyr's (which start at 90)
START_TIMEOUT = 10.0
# What a program may be given beyond its own windows, and the filter flag for each:
#   geometry: the position and size of other windows; clipboard: reading what you copied;
#   primary: reading what you highlighted. A mode is "own-only" or a combination joined by "+", in this order.
FEATURE_FLAGS = {"geometry": "--allow-geometry", "clipboard": "--allow-clipboard-read",
                 "primary": "--allow-primary-read"}
MODES = ["own-only"] + ["+".join(combination) for size in range(1, len(FEATURE_FLAGS) + 1)
                        for combination in itertools.combinations(FEATURE_FLAGS, size)]


def window_classes(text):
    """The WM_CLASS names in a saved x11-window setting ("a,b"), as a list; [] for none."""
    return [name.strip() for name in (text or "").split(",") if name.strip()]


def command(display, number, mode, classes=()):
    """The command line of the filter: the host's `display` in, display :`number` out. `classes`: windows of those
    WM_CLASS names the program may draw inside (and no others, and it then makes no windows of its own)."""
    if mode not in MODES:
        raise Error(f"{mode!r} is not an X11 mode (choose from: {', '.join(MODES)})")
    if classes and "geometry" not in mode.split("+"):
        raise Error("drawing in another program's window needs the geometry feature, to find the window: "
                    "use an x11 mode with geometry, such as geometry")
    line = [sys.executable, "-m", "pipvm.x11_filter", "--display", display, "--listen", f":{number}", "--own-only"]
    line += [FEATURE_FLAGS[feature] for feature in mode.split("+") if feature in FEATURE_FLAGS]
    for name in classes:
        line += ["--allow-window-class", name]
    return line


@contextlib.contextmanager
def filter_running(mode, log_path, display=None, timeout=START_TIMEOUT, classes=()):
    """Start the filter on its own display and yield the path of its socket; stop it afterwards.

    Its decisions and refusals are written to `log_path`. The socket is only for you (mode 0600)."""
    display = display or os.environ.get("DISPLAY")
    if not display:
        raise Error("there is no DISPLAY, so there is no display to show the program's windows on")
    number = lazy.free_display(SOCKET_DIR, FIRST_DISPLAY)
    socket_path = SOCKET_DIR / f"X{number}"
    argv = command(display, number, mode, classes)
    with open(log_path, "w") as log:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + timeout
            while not socket_path.exists():
                if process.poll() is not None:
                    raise Error(f"the X11 filter stopped at once (status {process.returncode}); see {log_path}")
                if time.monotonic() > deadline:
                    raise Error(f"the X11 filter did not start listening on {socket_path}; see {log_path}")
                time.sleep(0.05)
            yield socket_path
        finally:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            with contextlib.suppress(OSError):
                socket_path.unlink()
