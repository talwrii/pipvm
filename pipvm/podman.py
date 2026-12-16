"""The podman backend: an installed app is a container image, and every run is a fresh, locked-down container.

Install builds an image from a base (python:3-slim unless --base says otherwise): pipx installs the package
there, with the network the build has. Every run starts a new container from it with no network (unless allowed),
a read-only root, no capabilities, no new privileges, memory and process limits, and only what you share
mounted: your ~/.config/<app>, and with `mount-cwd` the directory you run it from. Nothing the program writes
outside those survives the run.

Not supported here (they need a VM): windows through Xephyr, terminal emulators, hostrun, D-Bus, transports.
"""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .util import Error, log

DEFAULT_BASE = "docker.io/library/python:3-slim"
# A program that shows windows needs Tk, which python:3-slim does not have. With the default base it is built on
# Debian's own python3 instead, plus Tk and a font. (A base you choose with --base is taken as it is.)
DEBIAN_BASE = "docker.io/library/debian:stable-slim"
GUI_INSTALL = ("apt-get update && apt-get install -y --no-install-recommends python3 python3-venv python3-tk "
               "fonts-dejavu-core && rm -rf /var/lib/apt/lists/*")
GUEST_HOME = "/home/pipvm"
BIN = "/opt/bin"           # pipx links the package's commands here
UNSUPPORTED_SETTINGS = ("xephyr", "vm-emulator", "host-emulator", "hostrun", "transport", "qemu-flags", "xephyr-size")
SOURCE_IGNORE = (".git", ".lake", ".venv", "__pycache__", "*.egg-info", "build", "dist", "node_modules")


def podman():
    path = shutil.which("podman")
    if not path:
        raise Error("podman is not installed (on Debian or Ubuntu: sudo apt install podman)")
    return path


def image_name(app_name):
    return f"localhost/pipvm-{app_name}"


def check_spec(spec):
    """A package requirement or a path, never something pipx could read as an option."""
    if not spec or spec.startswith("-") or "\n" in spec or "\r" in spec:
        raise Error(f"{spec!r} is not a package requirement or a project directory")
    return spec


def check_base(base):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]*", base or ""):
        raise Error(f"{base!r} is not an image name")
    return base


def containerfile(base, spec, from_source, gui_packages=False):
    """The Containerfile that makes the app's image. Every argument goes in as JSON, in exec form, so a spec
    can never end a line or be run by a shell. `gui_packages`: install python3 with Tk and a font first (the base
    is then Debian: see DEBIAN_BASE)."""
    target = "/tmp/pipvm-src" if from_source else spec
    system = ["RUN " + json.dumps(["sh", "-c", GUI_INSTALL])] if gui_packages else []
    lines = [f"FROM {base}",
             f"ENV PIPX_HOME=/opt/pipx PIPX_BIN_DIR={BIN} PATH={BIN}:$PATH "
             "PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1",
             *system,
             "RUN " + json.dumps(["python3", "-m", "venv", "/opt/tool"]),
             "RUN " + json.dumps(["/opt/tool/bin/pip", "install", "pipx"])]
    if from_source:
        lines.append("COPY src /tmp/pipvm-src")
    lines.append("RUN " + json.dumps(["/opt/tool/bin/pipx", "install", target]))
    if from_source:
        lines.append("RUN " + json.dumps(["rm", "-rf", "/tmp/pipvm-src"]))
    lines.append("RUN " + json.dumps(["chmod", "-R", "a+rX", "/opt"]))
    return "\n".join(lines) + "\n"


def setup_image_name(app_name):
    return f"localhost/pipvm-{app_name}-setup"


def setup_containerfile(base, commands):
    """The extra step that runs the user's build commands, in order as root, on top of the base. Each goes in as
    JSON in exec form (`sh -c COMMAND`), so a command can never end a line of the Containerfile."""
    return f"FROM {base}\n" + "".join("RUN " + json.dumps(["sh", "-c", command]) + "\n" for command in commands)


def build_setup(app_name, base, commands, net):
    """Run the build commands on `base` and return the name of the image that results. They have no network
    unless `net`: it is the one place where commands you wrote run as root, so they must ask for the network."""
    with tempfile.TemporaryDirectory(prefix="pipvm-setup-") as work:
        work = Path(work)
        (work / "Containerfile").write_text(setup_containerfile(base, commands))
        command = [podman(), "build", "--tag", setup_image_name(app_name), "--file", str(work / "Containerfile")]
        built = subprocess.run(command + ([] if net else ["--network", "none"]) + [str(work)])
    if built.returncode:
        raise Error(f"the --build commands failed (status {built.returncode})"
                    + ("" if net else "; they ran without the network: add --build-net if they need one"))
    return setup_image_name(app_name)


def build(app_name, base, spec, source=None, gui=False, setup_commands=(), setup_net=False):
    """Build the app's image and return the names of the commands the package installed. A local project
    (`source`) is copied into the build and built there: its build code runs in the container, never on the host.
    `setup_commands` run first, on the base, as root (with the network only if `setup_net`)."""
    check_spec(spec)
    check_base(base)
    tool = podman()
    gui_packages = gui and base == DEFAULT_BASE          # a base you chose is taken as it is
    if gui_packages:
        base = DEBIAN_BASE
    on_setup = None
    if setup_commands:
        on_setup = build_setup(app_name, base, list(setup_commands), setup_net)
        base = on_setup
    with tempfile.TemporaryDirectory(prefix="pipvm-build-") as work:
        work = Path(work)
        if source:
            shutil.copytree(source, work / "src", ignore=shutil.ignore_patterns(*SOURCE_IGNORE))
        (work / "Containerfile").write_text(containerfile(base, spec, bool(source), gui_packages))
        built = subprocess.run([tool, "build", "--tag", image_name(app_name), "--file",
                                str(work / "Containerfile"), str(work)])
    if on_setup:
        subprocess.run([tool, "rmi", "--force", on_setup], capture_output=True)     # the final image keeps its layers
    if built.returncode:
        raise Error(f"podman could not build the image for {app_name} (status {built.returncode})")
    listing = subprocess.run([tool, "run", "--rm", "--network", "none", image_name(app_name), "ls", "-1", BIN],
                             capture_output=True, text=True)
    if listing.returncode:
        raise Error(f"could not list the commands of {app_name}: {listing.stderr.strip()}")
    return listing.stdout.split()


def run_command(app_name, argv, *, net, memory, cpus, mounts=(), workdir=None, tty=False, env=None,
                extra_flags=()):
    """The podman command line for one run. `mounts` are Share-like (host, mountpoint, readonly);
    `env` is extra environment for the program; `extra_flags` are yours, added to `podman run` as they are
    (for example --device), after pip-vm's own, so they can undo the jail's limits."""
    command = [podman(), "run", "--rm", "--interactive"]
    if tty:
        command.append("--tty")
    command += ["--read-only", "--cap-drop", "all", "--security-opt", "no-new-privileges",
                "--userns", "keep-id", "--memory", str(memory), "--cpus", str(cpus), "--pids-limit", "512",
                "--tmpfs", "/tmp:rw,exec,size=512m,mode=1777",
                "--tmpfs", f"{GUEST_HOME}:rw,size=256m,mode=1777", "--env", f"HOME={GUEST_HOME}"]
    if not net:
        command += ["--network", "none"]
    for key, value in (env or {}).items():
        command += ["--env", f"{key}={value}"]
    for mount in mounts:
        for text in (str(mount.host), mount.mountpoint):
            if ":" in text or "," in text:
                raise Error(f"cannot mount {text}: a ':' or ',' in the path would confuse podman")
        command += ["--volume", f"{mount.host}:{mount.mountpoint}:{'ro' if mount.readonly else 'rw'}"]
    if workdir:
        command += ["--workdir", workdir]
    command += [str(flag) for flag in extra_flags]
    return command + [image_name(app_name), *argv]


def remove_image(app_name):
    """Delete the app's image; best effort (it may be gone already)."""
    if shutil.which("podman"):
        subprocess.run(["podman", "rmi", "--force", image_name(app_name)], capture_output=True)
    else:
        log(f"podman is not installed: the image {image_name(app_name)} was left alone")
