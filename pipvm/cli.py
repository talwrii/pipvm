"""pip-vm: install Python programs with pipx inside a virtual machine, and run them there."""
import argparse
import contextlib
import difflib
import importlib.util
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from . import apps, dbus, hostterm, image, podman, projects, warm
from .util import Error, debug, log, set_debug
from .x11_filter import launch as x11_launch
from .vm import (GUEST_FORWARD_DIRECTORY, GUEST_HOME, GUEST_USER, GUEST_X_SOCKET, INFO_ENV, TRANSPORTS, Machine,
                 Share, guest_mountpoint)
from .xephyr_run import cli as xephyr
from .xephyr_run import lazy

# Per-app settings that `pip-vm set` knows about, and what they mean.
SETTINGS = {
    "xephyr": "show the program's windows in a Xephyr window that starts when it first uses X (default: on)",
    "xephyr-size": "the size of that Xephyr screen, as WIDTHxHEIGHT; a small overlay wants a small one. `default` "
                   "removes it (default: 640x400)",
    "config": "let the program read and write your ~/.config/<app>, if it exists (default: on)",
    "vm-emulator": "run the program in a terminal window (an xterm, shown in the Xephyr window) (default: off)",
    "host-emulator": "run the program in a window of a shared LXTerminal on your side, the VM running only the program (default: off)",
    "net": "let the program use the network on every run, without --net (default: off)",
    "hostrun": "let the program ask the host to run commands you allow, through pip-vm-hostrun (default: off)",
    "keep-warm": "keep the app's VM running between runs, so a run is an ssh and not a boot: forever, or an idle time "
                 "after which it stops (90s, 30m, 2h, 1d). It starts at the first run, and `pip-vm stop` stops it. A "
                 "warm VM is not clean each run; `run --fresh` ignores it. never removes it (default: never)",
    "mount-cwd": "mount the directory you run the program from into the VM, at the same path, and start the "
                 "program there: ro (read-only), rw (read-write) or off. Never your home directory or a directory "
                 "above it (default: off)",
    "x11": "show the program's windows on your display through the X11 filter, instead of in Xephyr. own-only: it may "
           "use only its own windows (no screenshots, no keys, no clipboard). Add what it may also do, joined by +: "
           "geometry (read the position and size of other windows), clipboard (read what you copied), primary (read "
           "what you highlighted), for example geometry+clipboard. off (default: a VM app uses xephyr)",
    "x11-window": "with x11: draw inside windows of these WM_CLASS names (comma separated) and make no windows of "
                  "its own on the screen: it may only add child windows to them and watch their resizes, and cannot "
                  "read, move or close them. Needs an x11 mode with geometry. off or default removes it",
    "qemu-flags": "extra command-line arguments for QEMU on every run, written as one quoted string, for example "
                  "'-device qemu-xhci -device usb-host,vendorid=0x0a12,productid=0x0001'. They are yours and run with "
                  "your privileges, so they can undo the jail's limits. `default` removes them (default: none)",
    "podman-flags": "extra command-line arguments for `podman run` on every run of a podman app, written as one "
                    "quoted string, for example '--device /dev/bus/usb/001/010'. They are yours and run with your "
                    "privileges, so they can undo the jail's limits. `default` removes them (default: none)",
    "sidecar": "a host command started alongside each run, stopped with SIGTERM and waited for when the app exits. "
               "Runs with your privileges, not the guest's. `default` removes all sidecars",
    "transport": "how pip-vm reaches the VM: net (ssh through a port on 127.0.0.1 forwarded to the guest) or "
                 "serial (ssh over a serial port that is a socket file; no port, and the guest needs no network "
                 "to be reached) (default: net)",
}
VALUES = {"on": True, "off": False, "default": None}
TRANSPORT_VALUES = {**{name: name for name in TRANSPORTS}, "default": None}
MOUNT_VALUES = {"ro": "ro", "rw": "rw", "off": None, "default": None}   # off and default both forget the setting
X11_VALUES = {**{mode: mode for mode in x11_launch.MODES}, "off": None, "default": None}
CONTAINER_X_SOCKET = "/tmp/.X11-unix/X0"    # where the filter's socket appears in a container, as DISPLAY=:0


SOURCE_MOUNT = "/mnt/pipvm-src"   # where a local project directory is shared into the VM, read-only


def local_source(spec):
    """The directory of a local Python project when the spec looks like a path (./x, ~/x, /x/y), else None.
    A bare name such as `cowsay` is always a package to fetch, even if a directory of that name exists."""
    if not (os.sep in spec or spec.startswith((".", "~"))):
        return None
    path = Path(spec).expanduser()
    if not path.is_dir() or not ((path / "pyproject.toml").exists() or (path / "setup.py").exists()):
        raise Error(f"{spec} is not a Python project directory (no pyproject.toml or setup.py in it)")
    return path.resolve()


def _read_pipvm_caps(machine, pkg_name):
    """Return the [tool.pip-vm] table from the installed package, or {} if absent."""
    script = (
        "import importlib.metadata, pathlib, sys\n"
        "try:\n"
        "    dist = importlib.metadata.Distribution.from_name(sys.argv[1])\n"
        "    # Walk from the dist-info dir up to find pyproject.toml\n"
        "    p = pathlib.Path(str(dist._path)).parent\n"
        "    for _ in range(4):\n"
        "        t = p / 'pyproject.toml'\n"
        "        if t.exists():\n"
        "            print(t.read_text())\n"
        "            break\n"
        "        p = p.parent\n"
        "except Exception:\n"
        "    pass\n"
    )
    try:
        out = machine.output(["python3", "-c", script, pkg_name])
        if not out.strip():
            return {}
        data = tomllib.loads(out)
        return data.get("tool", {}).get("pip-vm", {})
    except Exception:
        return {}


def _caps_install_hint(pkg_spec, name, caps, args):
    """Return the pip-vm install command the user needs to run, with all required caps."""
    parts = ["pip-vm", "install"]
    for apk in caps.get("apk", []):
        parts += ["--apk", apk]
    for share in caps.get("share", []):
        parts += ["--share", share]
    if caps.get("net"):
        parts.append("--allow-net")
    if caps.get("mount_cwd"):
        parts.append(f"--mount-cwd-rw" if caps["mount_cwd"] == "rw" else "--mount-cwd")
    if name != apps.default_name(pkg_spec):
        parts += ["--name", name]
    parts.append(pkg_spec)
    return " ".join(shlex.quote(p) for p in parts)


def _check_caps(machine, pkg_name, pkg_spec, app_name, args):
    """Read [tool.pip-vm] from the installed package and fail if undeclared caps are present."""
    caps = _read_pipvm_caps(machine, pkg_name)
    if not caps:
        return
    missing = []
    if caps.get("apk") and not set(caps["apk"]).issubset(set(getattr(args, "apk", []))):
        missing.append(f"  --apk: {caps['apk']}")
    if caps.get("share"):
        provided = set(getattr(args, "share", []) or [])
        required = set(caps["share"])
        if not required.issubset(provided):
            missing.append(f"  --share: {caps['share']}")
    if caps.get("net") and not getattr(args, "allow_net", False):
        missing.append("  --allow-net")
    if caps.get("mount_cwd") and not getattr(args, "mount_cwd", None):
        missing.append(f"  --mount-cwd{'rw' if caps['mount_cwd'] == 'rw' else ''}")
    if missing:
        hint = _caps_install_hint(pkg_spec, app_name, caps, args)
        raise Error(
            f"{pkg_name} declares pip-vm capabilities that weren't passed:\n"
            + "\n".join(missing)
            + f"\n\nInstall with:\n  {hint}\n\nOr rerun with --ignore-caps to skip this check."
        )


def install(args):
    if getattr(args, "podman", False):
        return install_podman(args)
    if getattr(args, "build", None) or getattr(args, "build_net", False):
        raise Error("--build and --build-net are for podman apps (use --podman)")
    if getattr(args, "podman_flags", None):
        raise Error("--podman-flags is for podman apps (use --podman); a VM app takes --qemu-flags")
    if args.host_emulator and args.vm_emulator:
        raise Error("--host-emulator and --vm-emulator are two ways of showing a terminal: pick one")
    qemu_flags_wanted(getattr(args, "qemu_flags", None), None)   # refuse text that does not split, before a disk is built
    sidecar_commands(getattr(args, "sidecar", None))  # host commands must be valid before building anything
    source = local_source(args.package)
    spec = str(source) if source else args.package
    name = apps.check_name(args.name or (re.sub(r"[-_.]+", "-", source.name).lower() if source
                                         else apps.default_name(args.package)))
    base = image.ensure_prepared()
    key = image.ensure_key()
    app = apps.create(name, base, spec)
    app.update(memory=args.memory, cpus=args.cpus)   # remembered for `reinstall`
    try:
        store_shipped_policy(app, source)
        log(f"installing {spec} into a new VM disk for {name}")
        # A local project is shared into the VM read-only, copied to a scratch directory there, and built and
        # installed by pipx in the VM: its build code never runs on your machine.
        shares = [Share(source, "src", SOURCE_MOUNT, readonly=True)] if source else []
        with Machine(app.disk, app.logs, key=key, net=True, memory=args.memory, cpus=args.cpus,
                     shares=shares) as machine:
            machine.wait_ready()
            machine.mount_shares()
            command = (["sh", "-c", f"rm -rf /tmp/pipvm-src && cp -r {SOURCE_MOUNT} /tmp/pipvm-src "
                                    f"&& pipx install /tmp/pipvm-src"] if source else ["pipx", "install", args.package])
            status = machine.run(command)
            if status != 0:
                raise Error(f"pipx could not install {spec} (status {status})")
            # The programs pipx linked into the user's bin directory are the package's commands.
            exes = machine.output(["sh", "-c", "ls -1 ~/.local/bin"]).split()
            if not getattr(args, "ignore_caps", False):
                _check_caps(machine, name, spec, name, args)
        written, skipped = apps.write_shims(app, exes)
    except BaseException:
        app.remove()
        raise
    if args.allow_net:
        app.set_setting("net", True)
        log(f"{name} may use the network (change it with: pip-vm set {name} net off)")
    if args.hostrun:
        app.set_setting("hostrun", True)
        log(f"{name} may ask the host to run commands your policy allows "
            f"(change it with: pip-vm set {name} hostrun off)")
        log(hostrun_policy_hint(name))
    if app.stored_policy.exists():
        log(f"{name}'s project ships a hostrun policy ({SHIPPED_POLICY}), stored but not installed: see it with "
            f"`pip-vm install-policy --show {name}`, install it with `pip-vm install-policy {name}`")
    if getattr(args, "keep_warm", None):
        idle = warm.parse_keep_warm(args.keep_warm)
        if idle is not None:
            app.set_setting("keep-warm", args.keep_warm.strip().lower())
            log(f"{name}'s VM will be kept running {warm.describe(idle)}, starting at its first run "
                f"(change it with: pip-vm set {name} keep-warm VALUE; stop it with: pip-vm stop {name})")
    if getattr(args, "sidecar", None):
        app.set_setting("sidecar", args.sidecar)
        log(f"{name} will run these host sidecars: {', '.join(args.sidecar)} "
            f"(change with: pip-vm set {name} sidecar COMMAND, or default to remove)")
    if args.mount_cwd:
        app.set_setting("mount-cwd", args.mount_cwd)
        log(f"{name} will get the directory you run it from, mounted "
            f"{'read-write' if args.mount_cwd == 'rw' else 'read-only'} "
            f"(change it with: pip-vm set {name} mount-cwd ro|rw|off)")
    if getattr(args, "share", None):
        # Validate before saving
        for s in args.share:
            parse_share(s)
        app.set_setting("shares", args.share)
        for s in args.share:
            path, readonly = parse_share(s)
            log(f"{name} will get {path} mounted {'read-only' if readonly else 'read-write'} "
                f"(change it with: pip-vm set {name} shares default)")
    if getattr(args, "qemu_flags", None):
        app.set_setting("qemu-flags", args.qemu_flags)
        log(f"{name} will run with these extra QEMU flags: {args.qemu_flags} "
            f"(change it with: pip-vm set {name} qemu-flags -- '-flag ...', or default to remove them)")
    if args.host_emulator:
        app.set_setting("host-emulator", True)
        log(f"{name} will run in a window of a shared LXTerminal on your side "
            f"(change it with: pip-vm set {name} host-emulator off)")
    if args.vm_emulator:
        app.set_setting("vm-emulator", True)
        log(f"{name} will run in a terminal window (change it with: pip-vm set {name} vm-emulator off)")
    if getattr(args, "x11", None):
        app.set_setting("x11", args.x11)
        log(f"{name} will show its windows on your display through the X11 filter, {args.x11}, instead of in "
            f"Xephyr (change it with: pip-vm set {name} x11 own-only|geometry|off)")
    log(f"installed {name}: " + (", ".join(written) if written else "no commands"))
    for exe in skipped:
        log(f"not creating {apps.bin_dir() / exe}: something else is already there. "
            f"Run it with: pip-vm run --exe {exe} {name}")
    if written and str(apps.bin_dir()) not in os.environ.get("PATH", "").split(os.pathsep):
        log(f"{apps.bin_dir()} is not on your PATH")
    return 0


def install_podman(args):
    """Install into a container image instead of a VM disk (see pipvm.podman)."""
    for flag, text in ((args.hostrun, "--hostrun"), (args.host_emulator, "--host-emulator"),
                       (args.vm_emulator, "--vm-emulator"), (getattr(args, "qemu_flags", None), "--qemu-flags"),
                       (getattr(args, "keep_warm", None), "--keep-warm")):
        if flag:
            raise Error(f"{text} needs a VM; it cannot be used with --podman")
    podman_flags_wanted(getattr(args, "podman_flags", None), None)   # refuse text that does not split, before building
    sidecar_commands(getattr(args, "sidecar", None))
    source = local_source(args.package)
    spec = str(source) if source else args.package
    name = apps.check_name(args.name or (re.sub(r"[-_.]+", "-", source.name).lower() if source
                                         else apps.default_name(args.package)))
    base = getattr(args, "base", None) or podman.DEFAULT_BASE
    commands = list(getattr(args, "build", None) or [])
    if any(not command.strip() for command in commands):
        raise Error("--build needs a shell command")
    gui = bool(getattr(args, "x11", None))         # a program that shows windows gets Tk (see podman.DEBIAN_BASE)
    app = apps.create_podman(name, spec, base)
    app.update(memory=args.memory, cpus=args.cpus, gui=gui)   # remembered for `reinstall`
    if commands:
        app.update(build=commands, build_net=bool(args.build_net))
    try:
        log(f"building a container image for {spec} on {base} (the build has the network; runs do not)")
        exes = podman.build(name, base, spec, source, gui=gui, setup_commands=commands,
                            setup_net=bool(getattr(args, "build_net", False)))
        written, skipped = apps.write_shims(app, exes)
    except BaseException:
        app.remove()
        raise
    if args.allow_net:
        app.set_setting("net", True)
        log(f"{name} may use the network (change it with: pip-vm set {name} net off)")
    if args.mount_cwd:
        app.set_setting("mount-cwd", args.mount_cwd)
        log(f"{name} will get the directory you run it from, mounted "
            f"{'read-write' if args.mount_cwd == 'rw' else 'read-only'} "
            f"(change it with: pip-vm set {name} mount-cwd ro|rw|off)")
    if getattr(args, "podman_flags", None):
        app.set_setting("podman-flags", args.podman_flags)
        log(f"{name} will run with these extra podman flags: {args.podman_flags} "
            f"(change it with: pip-vm set {name} podman-flags -- '--flag ...', or default to remove them)")
    if getattr(args, "sidecar", None):
        app.set_setting("sidecar", args.sidecar)
        log(f"{name} will run these host sidecars: {', '.join(args.sidecar)} "
            f"(change with: pip-vm set {name} sidecar COMMAND, or default to remove)")
    if getattr(args, "x11", None):
        app.set_setting("x11", args.x11)
        log(f"{name} will show its windows through the X11 filter, {args.x11} "
            f"(change it with: pip-vm set {name} x11 own-only|geometry|off)")
    log(f"installed {name} (podman): " + (", ".join(written) if written else "no commands"))
    for exe in skipped:
        log(f"not creating {apps.bin_dir() / exe}: something else is already there. "
            f"Run it with: pip-vm run --exe {exe} {name}")
    if written and str(apps.bin_dir()) not in os.environ.get("PATH", "").split(os.pathsep):
        log(f"{apps.bin_dir()} is not on your PATH")
    return 0


def supports(app, minimum):
    """Whether the image the app was made on is new enough (image.DISPLAY_REVISION, image.SHARE_REVISION)."""
    if app.backend == "podman":
        return True      # a container image has no VM image revision
    return image.base_revision(app.info().get("base", "")) >= minimum


def reinstall_hint(app):
    return f"pip-vm reinstall {app.name}"


def feature_wanted(setting, flag, app, minimum, what):
    """Whether to use an optional feature: this run's flag wins, then the app's saved setting, then the
    default, which is on. An app made on an image too old for the feature runs without it, unless it was
    asked for outright."""
    wanted = flag if flag is not None else app.setting(setting, True)
    if wanted and not supports(app, minimum):
        if flag:
            raise Error(f"{app.name} was installed on an older image that cannot {what}; "
                        f"reinstall it: {reinstall_hint(app)}")
        return False
    return wanted


HOSTRUN_GUEST_SOCKET = f"{GUEST_FORWARD_DIRECTORY}/hostrun.sock"   # where the program finds it


def hostrun_wanted(flag, app):
    """Whether this run gets a pip-vm-hostrun socket: --hostrun / --no-hostrun, then the app's saved
    setting, then the default: no."""
    return flag if flag is not None else bool(app.setting("hostrun", False))


def hostrun_socket(name):
    """Where `pip-vm-hostrun serve NAME` listens on the host."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "pip-vm-hostrun" / name / "hostrun.sock"


def hostrun_command():
    """The command that runs the hostrun server: the pip_vm_hostrun package pip-vm itself depends on, run from
    pip-vm's own environment. So the server is the version this pip-vm was released with (policies use its
    features), and it does not need to be on your PATH."""
    if importlib.util.find_spec("pip_vm_hostrun") is None:
        raise Error("this app uses hostrun, which needs the `pip-vm-hostrun` package in pip-vm's own environment. "
                    "pip-vm depends on it, so reinstalling pip-vm puts it there (pipx install --force pip-vm)")
    return [sys.executable, "-m", "pip_vm_hostrun"]


@contextlib.contextmanager
def hostrun_server(name, ask_unknown=False, ask_gui=False):
    """Run `pip-vm-hostrun serve NAME` for the length of one run and yield its socket.

    It shares your terminal on purpose unless ask_gui is set: approvals then appear in a popup. The socket is
    forwarded into the VM over ssh, so the program asks through it, and the policy (kept on the host, in
    ~/.config/pip-vm/hostrun/NAME.policy) decides what runs. A command no rule matches is refused, unless
    ask_unknown: then it is asked about, and the program may propose a policy.
    """
    command = hostrun_command()
    socket_path = hostrun_socket(name)
    options = (["--ask-unknown"] if ask_unknown else []) + (["--ask-gui"] if ask_gui else [])
    proc = subprocess.Popen([*command, "serve", "--quiet", *options, name])
    try:
        for _ in range(100):
            if socket_path.exists():
                break
            if proc.poll() is not None:
                raise Error(f"pip-vm-hostrun serve {name} exited (status {proc.returncode})")
            time.sleep(0.05)
        else:
            raise Error(f"pip-vm-hostrun serve {name} did not start listening on {socket_path}")
        yield socket_path
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def sidecar_commands(values):
    """Split user-configured host commands without invoking a shell. Refuse malformed or empty commands."""
    commands = []
    for text in values or []:
        try:
            argv = shlex.split(text)
        except ValueError as error:
            raise Error(f"sidecar command cannot be split: {error}") from error
        if not argv:
            raise Error("sidecar command cannot be empty")
        commands.append(argv)
    return commands


@contextlib.contextmanager
def sidecars(commands):
    """Supervise host processes for one app run, including on startup failure or interruption."""
    processes = []
    try:
        for argv in commands:
            try:
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        start_new_session=True)
            except OSError as error:
                raise Error(f"cannot start sidecar {shlex.join(argv)}: {error}") from error
            processes.append((argv, proc))
        yield
    finally:
        for argv, proc in reversed(processes):
            if proc.poll() is not None:
                log(f"sidecar {shlex.join(argv)} exited early (status {proc.returncode})")
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


def net_wanted(flag, app):
    """Whether this run may use the network: --net / --no-net, then the app's saved setting
    (`pip-vm set NAME net on`, or `install --allow-net`), then the default: no."""
    return flag if flag is not None else bool(app.setting("net", False))


def transport_wanted(flag, app):
    """'net' or 'serial': this run's --transport, then the app's saved setting, then net. An app made on an image
    too old for the serial transport uses net, unless serial was asked for outright."""
    wanted = flag or app.setting("transport", "net")
    if wanted == "serial" and not supports(app, image.SERIAL_REVISION):
        if flag:
            raise Error(f"{app.name} was installed on an older image that cannot be reached over serial; "
                        f"reinstall it: {reinstall_hint(app)}")
        log(f"{app.name} is set to the serial transport but was installed on an older image, so it uses the "
            f"network one. To update it: {reinstall_hint(app)}")
        return "net"
    return wanted


def direct_boot(flag, app, transport):
    """(kernel, initramfs, command line) to boot the kernel directly, skipping the bootloader (and, on a new enough
    image, OpenRC): this run's --direct-boot / --no-direct-boot, then the default, which is on for the serial
    transport. None means the normal boot from the disk."""
    if flag is False or (flag is None and transport != "serial"):
        return None
    revision = image.base_revision(app.info().get("base", ""))
    if revision < image.SERIAL_REVISION:
        if flag:
            raise Error(f"{app.name} was installed on an older image that cannot be booted directly; "
                        f"reinstall it: {reinstall_hint(app)}")
        return None
    try:
        kernel, initrd = image.ensure_kernel(revision)
    except Error as error:
        log(f"booting from the disk instead of directly: {error}")
        return None
    append = image.KERNEL_APPEND + (f" init={image.INIT_PATH}" if revision >= image.INIT_REVISION else "")
    return kernel, initrd, append


def xephyr_wanted(flag, app):
    return feature_wanted("xephyr", flag, app, image.DISPLAY_REVISION, "show windows")


def vm_emulator_setting(app):
    """The saved vm-emulator setting; an older app's `terminal-window` key means the same."""
    return app.setting("vm-emulator", app.setting("terminal-window", False))


def emulator_choice(args, app):
    """'host', 'vm' or None: where this run's terminal emulator runs. A flag of this run wins over the saved
    settings; two saved settings that disagree are an error."""
    if args.host_emulator and args.vm_emulator:
        raise Error("--host-emulator and --vm-emulator cannot be combined: the emulator runs in one place")
    if args.host_emulator:
        return "host"
    if args.vm_emulator:
        return "vm"
    host = args.host_emulator is None and app.setting("host-emulator", False)
    vm = args.vm_emulator is None and vm_emulator_setting(app)
    if host and vm:
        raise Error(f"{app.name} is set to use an emulator on the host (host-emulator) and also in the VM "
                    f"(vm-emulator): turn one off with `pip-vm set {app.name} vm-emulator off`")
    return "host" if host else ("vm" if vm else None)


def vm_emulator_wanted(app, flag=None):
    """Whether this app runs in an xterm in the VM: this run's flag, else the saved setting. Off by default. An
    app made on an image without xterm runs without one, unless one was asked for outright."""
    wanted = flag if flag is not None else vm_emulator_setting(app)
    if wanted and not supports(app, image.VM_EMULATOR_REVISION):
        if flag:
            raise Error(f"{app.name} was installed on an older image that has no terminal emulator; "
                        f"reinstall it: {reinstall_hint(app)}")
        log(f"{app.name} was installed on an older image that has no terminal emulator, so it runs without one. "
            f"To update it: {reinstall_hint(app)}")
        return False
    return bool(wanted)


def vm_emulator_command(argv, title):
    """The command that shows argv in an xterm in the VM; no argv: the xterm runs a login shell.
    The xterm gives the program a real terminal, and the display's mouse and keyboard reach it."""
    xterm = ["xterm", "-title", title, "-tn", "xterm-256color", "-fa", "DejaVu Sans Mono", "-fs", "11"]
    return xterm + (["-e", *argv] if argv else ["-ls"])


def config_share(flag, app):
    """Your ~/.config/<app> from the host, read-write, as ~/.config/<app> in the VM, so the program can keep
    its settings; None if the feature is off, the app's image is too old for it, or you have no such directory."""
    if not feature_wanted("config", flag, app, image.SHARE_REVISION, "be given your configuration"):
        return None
    host = apps.host_config_directory() / app.name
    if not host.is_dir():
        return None
    return Share(host, "config", f"{GUEST_HOME}/.config/{app.name}")


def cwd_share(flag, app, cwd=None):
    """The directory you run the program from, shared with it at the same path: read-only for "ro", read-write
    for "rw". This run's --mount-cwd wins, then the app's saved setting; None for "off" or nothing saved.
    Your home directory, and any directory above it (/ included), are refused: they would hand over your keys."""
    mode = flag if flag is not None else app.setting("mount-cwd")
    if mode in (None, "off"):
        return None
    if not supports(app, image.SHARE_REVISION):
        if flag:
            raise Error(f"{app.name} was installed on an older image that cannot be given your files; "
                        f"reinstall it: {reinstall_hint(app)}")
        return None
    directory = (cwd or Path.cwd()).resolve()
    home = Path.home().resolve()
    if directory == home or directory in home.parents:
        raise Error(f"refusing to mount {directory}: it is your home directory or contains it, so the program "
                    f"could read everything in it. Run it from a project directory, or use --mount-cwd off")
    return Share(directory, "cwd", str(directory), readonly=mode != "rw")


def fixed_shares(app):
    """Host directories permanently shared with this app, as declared at install time with --share."""
    raw = app.setting("shares")
    if not raw:
        return []
    result = []
    for i, text in enumerate(raw):
        try:
            path, readonly = parse_share(text)
        except Error:
            continue
        result.append(Share(path, f"share{i}", guest_mountpoint(path), readonly=readonly))
    return result


def start_in(directory, argv):
    """argv, run from `directory` in the VM (the directory is passed as an argument, never put in the script)."""
    return ["sh", "-c", 'cd "$1" 2>/dev/null || cd; shift; exec "$@"', "sh", directory, *argv]


DEFAULT_XEPHYR_SIZE = "640x400"


def check_xephyr_size(text):
    """WIDTHxHEIGHT as written, or an Error."""
    match = re.fullmatch(r"(\d{1,5})x(\d{1,5})", text or "")
    if not match or not all(16 <= int(number) <= 16384 for number in match.groups()):
        raise Error(f"{text!r} is not a screen size: write WIDTHxHEIGHT, each from 16 to 16384 (for example 480x64)")
    return text


def xephyr_size_wanted(flag, app):
    """This run's --xephyr-size, else the app's saved setting, else 640x400."""
    return check_xephyr_size(flag if flag is not None else app.setting("xephyr-size", DEFAULT_XEPHYR_SIZE))


def run_with_display(machine, argv, title, tty=False, forwards=(), env=None, size=DEFAULT_XEPHYR_SIZE):
    """Run the command with an X display forwarded into the VM from a Xephyr that is started only when
    the program first connects to X. A program that never uses X never causes a window."""
    display = lazy.LazyXephyr(lazy.free_display(), size, f"pipvm-{title}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # so a kill still cleans up
    display.open()
    debug("xephyr: display socket open (Xephyr itself starts when the program first connects)")
    process = None
    try:
        process = machine.popen(argv, tty=tty, x_socket=str(display.path), env=env, forwards=forwards)
        status = xephyr.follow(process, display)
        debug(f"the program exited with status {status}")
        return status
    finally:
        if process and process.poll() is None:
            process.terminate()
        display.close()


def run(args):
    debug(f"run {args.name}: starting")
    app = apps.get(args.name)
    dbus_names = dbus.validate_names(args.dbus)   # before anything is started
    command = args.args[1:] if args.args[:1] == ["--"] else args.args
    argv = [args.exe or app.name, *command] if not args.shell else []
    if app.backend == "podman":
        return run_podman(args, app, argv)
    if getattr(args, "podman_flags", None):
        raise Error(f"--podman-flags needs a podman app, and {app.name} is a VM")
    choice = emulator_choice(args, app)
    here = cwd_share(args.mount_cwd, app)    # before anything starts: it may refuse
    if choice == "host" and not args.in_terminal:
        if not sys.stdin.isatty():
            log("this app runs in a terminal window, so standard input is not passed to it")
        hostterm.open_window(hostterm.inner_command(sys.argv[1:]), f"pip-vm: {app.name}", cwd=os.getcwd())
        return 0
    if here:
        log(f"mounting {here.host} {'read-only' if here.readonly else 'read-write'} in the VM")
        if argv:
            argv = start_in(here.mountpoint, argv)
    key = image.ensure_key()
    if image.base_revision(app.info().get("base", "")) < image.REVISION:
        log(f"{app.name} was installed on an older image, so it may lack windows or your ~/.config/{app.name}. "
            f"To update it: {reinstall_hint(app)}")
    # Everything the program writes to its disk is thrown away when it stops, and unless --net is
    # given it has no network. Your ~/.config/<app> is shared with it, read-write. A new machine is
    # started for every run.
    config = config_share(args.config, app)
    vm_emulator = choice == "vm" and vm_emulator_wanted(app, True if args.vm_emulator else None)
    if vm_emulator and args.xephyr is False:
        raise Error(f"{app.name} runs in a terminal window, which is shown through Xephyr, "
                    f"so it cannot be run with --no-xephyr")
    x11_mode = args.x11 if args.x11 is not None else app.setting("x11")
    x11_mode = x11_mode if x11_mode in x11_launch.MODES else None   # "off" or unset: Xephyr as before
    if x11_mode:
        if args.xephyr or vm_emulator:
            raise Error(f"{app.name} shows its windows through the X11 filter ({x11_mode}), and a run can use "
                        f"that or Xephyr, not both (use --x11 off for Xephyr)")
        if not supports(app, image.DISPLAY_REVISION):
            raise Error(f"{app.name} was installed on an older image that cannot show windows; "
                        f"reinstall it: {reinstall_hint(app)}")
    use_xephyr = not x11_mode and xephyr_wanted(args.xephyr, app)
    debug(f"run {args.name}: ready to start the VM")
    transport = transport_wanted(args.transport, app)
    display_size = xephyr_size_wanted(args.xephyr_size, app)    # before anything starts: it may refuse
    qemu_flags = qemu_flags_wanted(args.qemu_flags, app)
    if qemu_flags:
        log(f"extra QEMU flags: {shlex.join(qemu_flags)}")
    with tempfile.TemporaryDirectory(prefix="pipvm-run-") as logs, contextlib.ExitStack() as stack:
        stack.enter_context(sidecars(sidecar_commands(app.setting("sidecar"))))
        forwards, env = [], dict(INFO_ENV)    # tells the program it runs under pip-vm, and where its info is
        ask_unknown = args.hostrun_ask_unknown or args.ask_gui
        if ask_unknown and args.hostrun is False:
            raise Error("--ask-gui/--hostrun-ask-unknown and --no-hostrun contradict each other")
        # Asking implies hostrun: the host's hostrun socket, forwarded into the VM.
        if hostrun_wanted(True if ask_unknown else args.hostrun, app):
            server = hostrun_server(app.name, ask_unknown=ask_unknown, ask_gui=args.ask_gui)
            forwards.append((HOSTRUN_GUEST_SOCKET, str(stack.enter_context(server))))
            env["HOSTRUN_SOCKET"] = HOSTRUN_GUEST_SOCKET
        if dbus_names:   # a filtered proxy of the host's session bus: only these services
            forwards.append((dbus.GUEST_SOCKET, str(stack.enter_context(dbus.dbus_proxy(dbus_names)))))
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={dbus.GUEST_SOCKET}"
        if x11_mode:     # the filter's socket is the guest's display :0, in place of Xephyr's
            log_path = app.directory / "x11.log"
            forwards.append((GUEST_X_SOCKET, str(stack.enter_context(
                x11_launch.filter_running(x11_mode, log_path, **x11_window_options(app))))))
            env["DISPLAY"] = ":0"
            log(f"windows go through the X11 filter ({x11_mode}); what it refuses is logged in {log_path}")
        idle = warm.wanted(app, getattr(args, "fresh", False))
        if idle is not None and here:
            log(f"{app.name} keeps a warm VM, but this run mounts {here.host}, which only a fresh VM can: "
                f"starting one")
            idle = None
        options = dict(net=net_wanted(args.net, app), memory=args.memory, cpus=args.cpus,
                       shares=[s for s in (config, here, *fixed_shares(app)) if s], transport=transport,
                       boot=direct_boot(args.direct_boot, app, transport), qemu_flags=qemu_flags)
        # A fresh machine is started and stopped for this run, unless the app is kept warm: then the first run
        # starts its VM and the runs after that use it (see pipvm.warm).
        with warm.session(app, logs, key, options, idle, exclusive=bool(forwards),
                          machine_class=Machine) as machine:
            if args.in_terminal:      # already in a window on the host: the program gets its terminal
                if use_xephyr:
                    return run_with_display(machine, argv, app.name, tty=True, forwards=forwards, env=env,
                                            size=display_size)
                return machine.run(argv, user=GUEST_USER, tty=True, env=env, forwards=forwards)
            if vm_emulator:
                if not sys.stdin.isatty():
                    log("this app runs in a terminal window, so standard input is not passed to it")
                return run_with_display(machine, vm_emulator_command(argv, app.name), app.name,
                                        forwards=forwards, env=env)
            if use_xephyr:
                return run_with_display(machine, argv, app.name, tty=args.shell, forwards=forwards, env=env,
                                        size=display_size)
            return machine.run(argv, user=GUEST_USER, tty=args.shell, env=env, forwards=forwards)


def run_podman(args, app, argv):
    """Run in a fresh container (the podman backend), under the same jail rules as a VM run: no network unless
    allowed, a read-only root, and only your ~/.config/<app> and (with mount-cwd) the current directory shared."""
    unsupported = [flag for flag in ("--dbus", "--hostrun", "--hostrun-ask-unknown", "--xephyr", "--vm-emulator",
                                     "--host-emulator", "--transport", "--qemu-flags")
                   if getattr(args, flag[2:].replace("-", "_"), None)]
    if unsupported:
        raise Error(f"{', '.join(unsupported)} needs a VM, and {app.name} is a podman app")
    mounts = [share for share in (config_share(args.config, app), cwd_share(args.mount_cwd, app)) if share]
    here = [share for share in mounts if share.tag == "cwd"]
    if here:
        log(f"mounting {here[0].host} {'read-only' if here[0].readonly else 'read-write'} in the container")
    extra_flags = podman_flags_wanted(getattr(args, "podman_flags", None), app)
    if extra_flags:
        log(f"extra podman flags: {shlex.join(extra_flags)}")
    mode = args.x11 if args.x11 is not None else app.setting("x11")
    with contextlib.ExitStack() as stack:
        stack.enter_context(sidecars(sidecar_commands(app.setting("sidecar"))))
        env = {}
        if mode in x11_launch.MODES:
            log_path = app.directory / "x11.log"
            socket_path = stack.enter_context(x11_launch.filter_running(mode, log_path, **x11_window_options(app)))
            mounts.append(Share(socket_path, "x11", CONTAINER_X_SOCKET))     # the only way to the display
            env["DISPLAY"] = ":0"
            log(f"windows go through the X11 filter ({mode}); what it refuses is logged in {log_path}")
        command = podman.run_command(app.name, argv or ["sh"], net=net_wanted(args.net, app), memory=args.memory,
                                     cpus=args.cpus, mounts=mounts, workdir=here[0].mountpoint if here else None,
                                     tty=sys.stdin.isatty() and sys.stdout.isatty(), env=env,
                                     extra_flags=extra_flags)
        debug(f"run {app.name}: {shlex.join(command)}")
        return subprocess.run(command).returncode


def parse_share(text):
    """'DIR', 'DIR:ro' or 'DIR:rw' -> (absolute path, read-only?). Read-only unless :rw is given."""
    head, sep, tail = text.rpartition(":")
    path_text, mode = (head, tail) if sep and tail in ("ro", "rw") else (text, "ro")
    path = Path(path_text).expanduser()
    if not path.is_dir():
        raise Error(f"--share {text}: {path_text} is not a directory")
    path = path.resolve()
    if path == Path("/"):
        raise Error("--share: refusing to share the whole filesystem")
    return path, mode == "ro"


def install_script(allow_build):
    """Run in the VM, with the network up and nothing of yours mounted: a venv, then the requirements into it.
    Only binary wheels, which are unpacked and not run, unless building from source was asked for."""
    only = "" if allow_build else "--only-binary :all: "
    return ('set -e\nV="$HOME/venv"\npython3 -m venv --without-pip "$V"\n'
            f'pip --python "$V/bin/python" install --no-input --disable-pip-version-check {only}"$@"\n')


XVFB_PACKAGES = ["xvfb", "xdotool", "imagemagick"]   # what --xvfb adds: the server, keys and clicks, screenshots
XVFB_DISPLAY = ":1"
DEFAULT_XVFB_SIZE = "1280x800"


def exec_script(python_path, cwd, venv, xvfb=None):
    """Run in the VM for the command itself: the venv's programs first, the project's source importable.
    With `xvfb` (WIDTHxHEIGHT), an Xvfb of that size is started first and DISPLAY points at it, and it is stopped
    when the command ends."""
    lines = []
    if venv:
        lines.append('export PATH="$HOME/venv/bin:$PATH"')
    if python_path:
        lines.append(f"export PYTHONPATH={shlex.quote(':'.join(python_path))}")
    lines.append(f"cd {shlex.quote(cwd)} 2>/dev/null || cd")
    if not xvfb:
        return "\n".join(lines + ['exec "$@"'])
    socket = f"/tmp/.X11-unix/X{XVFB_DISPLAY[1:]}"
    lines += [
        f'Xvfb {XVFB_DISPLAY} -screen 0 {xvfb}x24 -nolisten tcp >"$HOME/xvfb.log" 2>&1 &',
        "xvfb=$!",
        f"export DISPLAY={XVFB_DISPLAY}",
        f"n=0; while [ ! -S {socket} ] && [ $n -lt 100 ]; do sleep 0.1; n=$((n+1)); done",
        f'[ -S {socket} ] || {{ echo "pip-vm: Xvfb did not start:" >&2; cat "$HOME/xvfb.log" >&2; exit 1; }}',
        '"$@"',
        "status=$?",
        'kill "$xvfb" 2>/dev/null',
        'exit "$status"']
    return "\n".join(lines)


def exec_run(args):
    """One-off, anonymous: nothing is installed as an app and the disk is thrown away afterwards.

    Phase 1 (only if there is something to install): a VM WITH network and NOTHING of yours mounted installs the
    requirements from the package index as wheels. Phase 2: a fresh VM from that disk, WITHOUT network (unless
    --net), with the project's source and any --share directories mounted, runs the command."""
    command = args.args[1:] if args.args[:1] == ["--"] else args.args
    if not command:
        raise Error("give a command to run, after --   (for example: pip-vm exec --with matplotlib -- python3 plot.py)")
    project = None
    if not args.no_project:
        directory = Path(args.project).expanduser() if args.project else Path.cwd()
        if (directory / "pyproject.toml").exists():
            project = projects.read(directory)
        elif args.project:
            raise Error(f"{directory} has no pyproject.toml")
    requirements = projects.check_requirements((project.requirements(args.extra) if project else []) + list(args.with_))
    xvfb = check_xephyr_size(args.xvfb) if args.xvfb else None
    packages = image.check_packages(list(args.apk) + (XVFB_PACKAGES if xvfb else []))
    shares = [Share(project.directory, "src", str(project.directory), True)] if project else []
    chosen = []
    for number, text in enumerate(args.share):
        path, readonly = parse_share(text)
        chosen.append(Share(path, f"share{number}", guest_mountpoint(path), readonly))
    shares += chosen
    cwd = chosen[0].mountpoint if chosen else (str(project.directory) if project else GUEST_HOME)
    base, key = image.ensure_extended(packages), image.ensure_key()
    with tempfile.TemporaryDirectory(prefix="pipvm-exec-") as work:
        work = Path(work)
        disk = work / "disk.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(base), str(disk)],
                       check=True, capture_output=True)
        if requirements:
            how = "from source or wheels" if args.allow_build else "as wheels only"
            log(f"installing {', '.join(requirements)} ({how}; this VM has the network and none of your files)")
            with Machine(disk, work / "install-logs", key=key, net=True, memory=args.memory, cpus=args.cpus) as machine:
                machine.wait_ready()
                status = machine.run(["sh", "-c", install_script(args.allow_build), "sh", *requirements])
            if status != 0:
                raise Error("could not install the requirements" + ("" if args.allow_build else
                            "; a package with no wheel for this VM cannot be installed this way. --allow-build lets "
                            "it build from source, which runs its build code with the network up"))
        flags = qemu_flags_wanted(args.qemu_flags, None)
        with Machine(disk, work / "run-logs", key=key, net=args.net, snapshot=True, memory=args.memory, qemu_flags=flags,
                     cpus=args.cpus, shares=shares) as machine:
            machine.wait_ready()
            machine.mount_shares()
            script = exec_script(project.python_path() if project else [], cwd, bool(requirements), xvfb)
            return machine.run(["sh", "-c", script, "sh", *command], tty=args.tty, env=INFO_ENV)


def qemu_flags_wanted(flag, app):
    """The extra QEMU arguments of this run: --qemu-flags, else the app's saved setting, else none. The text is
    split the way a shell would, and the words are given to QEMU as they are."""
    text = flag if flag is not None or app is None else app.setting("qemu-flags")
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError as error:
        raise Error(f"the QEMU flags {text!r} cannot be split into words: {error}")


def podman_flags_wanted(flag, app):
    """The extra `podman run` arguments of this run: --podman-flags, else the app's saved setting, else none. The
    text is split the way a shell would, and the words are given to podman as they are."""
    text = flag if flag is not None or app is None else app.setting("podman-flags")
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError as error:
        raise Error(f"the podman flags {text!r} cannot be split into words: {error}")


def set_setting(args):
    app = apps.get(args.name)
    if args.setting not in SETTINGS:
        raise Error(f"unknown setting {args.setting!r}; the settings are: " + ", ".join(SETTINGS))
    if args.setting == "xephyr-size":
        if app.backend == "podman":
            raise Error(f"xephyr-size needs a VM, and {app.name} is a podman app")
        size = None if args.value == "default" else check_xephyr_size(args.value)
        app.set_setting("xephyr-size", size)
        log(f"{app.name}: the Xephyr screen is now {size or DEFAULT_XEPHYR_SIZE}")
        return 0
    if args.setting == "qemu-flags":
        if app.backend == "podman":
            raise Error(f"qemu-flags needs a VM, and {app.name} is a podman app")
        text = None if args.value == "default" else args.value
        qemu_flags_wanted(text, app)    # refuse text that does not split, before it is saved
        app.set_setting("qemu-flags", text)
        log(f"{app.name}: QEMU flags are now {text if text else 'none'}")
        return 0
    if args.setting == "keep-warm":
        if app.backend == "podman":
            raise Error(f"keep-warm needs a VM, and {app.name} is a podman app")
        idle = warm.parse_keep_warm(args.value)     # refuses text it cannot read, before it is saved
        app.set_setting("keep-warm", None if idle is None else args.value.strip().lower())
        if idle is None and warm.stop(app):
            log(f"{app.name}: stopped its warm VM")
        log(f"{app.name}: its VM is now " + ("started fresh for every run" if idle is None
                                             else f"kept running {warm.describe(idle)} (it starts at the next run)"))
        return 0
    if args.setting == "podman-flags":
        if app.backend != "podman":
            raise Error(f"podman-flags needs a podman app, and {app.name} is a VM")
        text = None if args.value == "default" else args.value
        podman_flags_wanted(text, app)    # refuse text that does not split, before it is saved
        app.set_setting("podman-flags", text)
        log(f"{app.name}: podman flags are now {text if text else 'none'}")
        return 0
    if args.setting == "sidecar":
        commands = None if args.value == "default" else [args.value]
        sidecar_commands(commands)
        app.set_setting("sidecar", commands)
        log(f"{app.name}: sidecars are now {commands or 'none'}")
        return 0
    if app.backend == "podman" and args.setting in podman.UNSUPPORTED_SETTINGS:
        raise Error(f"{args.setting} needs a VM, and {app.name} is a podman app")
    if args.setting == "x11-window":
        classes = x11_launch.window_classes(args.value) if args.value not in ("off", "default") else []
        app.set_setting("x11-window", ",".join(classes) or None)
        log(f"{app.name}: x11-window is now {','.join(classes) or 'off'}")
        return 0
    values = {"transport": TRANSPORT_VALUES, "mount-cwd": MOUNT_VALUES, "x11": X11_VALUES}.get(args.setting, VALUES)
    if args.value not in values:
        raise Error(f"{args.setting} can be: " + ", ".join(values))
    app.set_setting(args.setting, values[args.value])
    log(f"{app.name}: {args.setting} is now {args.value}")
    if args.setting == "x11" and values[args.value] and app.backend == "podman" and not app.info().get("gui"):
        log(f"{app.name} was installed without Tk, which a program with windows needs: "
            f"{reinstall_hint(app)} puts it in")
    return 0


def x11_window_options(app):
    """Extra arguments for filter_running: the classes the app may draw inside (its x11-window setting), if any."""
    classes = x11_launch.window_classes(app.setting("x11-window"))
    return {"classes": classes} if classes else {}


def hostrun_policy_hint(name):
    """What to tell someone whose app uses hostrun: where the policy is, and how one gets made."""
    path = hostrun_policy_file(name)
    if path.exists():
        return f"its policy is {path} (read it: pip-vm info {name} --hostrun-policy)"
    return (f"it has no policy yet ({path}), so every command it asks for is refused. If the app can create "
            f"one, run that command with: pip-vm run --hostrun-ask-unknown {name} ...")


def hostrun_policy_file(name):
    """Where the policy of an app's hostrun server lives on the host (the same path pip-vm-hostrun uses)."""
    return apps.host_config_directory() / "pip-vm" / "hostrun" / f"{name}.policy"


def policy_rule_count(text):
    return sum(1 for line in text.splitlines() if line.split()[:1] and line.split()[0] in ("allow", "ask", "deny"))


def read_policy(path):
    """The policy file's text, or None if there is none."""
    try:
        return path.read_text()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise Error(f"cannot read {path}: {error.strerror}")


SHIPPED_POLICY = "hostrun.policy"   # the file a project keeps in its directory to say what its jail may run on the host


def store_shipped_policy(app, source):
    """Keep a copy of the policy the project ships (hostrun.policy in its directory) as it is right now, beside
    the app, so that `install-policy` later installs exactly what was there at install time and never fetches
    it again. Nothing is activated. A project without one, or a package that is not a local directory, has none."""
    shipped = source / SHIPPED_POLICY if source else None
    if shipped is None or not shipped.is_file():
        return
    try:
        app.stored_policy.write_text(shipped.read_text())
    except (OSError, UnicodeDecodeError) as error:
        raise Error(f"cannot read {shipped}: {error}")


def policy(args):
    """Print the app's current hostrun policy: the installed file, with any edits made to it."""
    return info(argparse.Namespace(name=args.name, hostrun_policy=True))


def install_policy(args):
    """Show, and with your approval install, the hostrun policy stored at install time. With --show, only show it
    (and, if a policy is already installed, how it differs). The old policy is kept as NAME.policy.old."""
    app = apps.get(args.name)
    new = read_policy(app.stored_policy)
    if new is None:
        raise Error(f"{app.name} has no stored policy: its project had no {SHIPPED_POLICY} when it was installed "
                    f"(add one to the project, then `pip-vm reinstall {app.name}`)")
    path = hostrun_policy_file(app.name)
    current = read_policy(path)
    print(new, end="" if new.endswith("\n") else "\n")
    if current == new:
        log(f"that is the policy already installed at {path}")
        return 0
    if current is None:
        log(f"this would be a new policy at {path} ({policy_rule_count(new)} rules)")
    else:
        changes = "".join(difflib.unified_diff(current.splitlines(True), new.splitlines(True),
                                               f"installed ({path})", f"stored ({app.stored_policy})"))
        log(f"this would replace the policy at {path} (the old one is kept as {path.name}.old); changes:\n{changes}")
    if args.show:
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise Error("not a terminal, so I cannot ask: pass --yes to install it without being asked")
        if input("Install this policy? [y/N] ").strip().lower() not in ("y", "yes"):
            log("not installed")
            return 1
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if current is not None:
        shutil.copy2(path, path.with_name(path.name + ".old"))
    temporary = path.with_name(path.name + ".new")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(new)
    os.replace(temporary, path)
    log(f"installed the policy for {app.name}: {path}")
    if not hostrun_wanted(None, app):
        log(f"hostrun is off for {app.name}, so it will not be used yet (pip-vm set {app.name} hostrun on)")
    return 0


def stop_warm(args):
    """Stop the app's warm VM, if it has one running."""
    app = apps.get(args.name)
    if warm.stop(app):
        log(f"stopped {app.name}'s warm VM")
    else:
        log(f"{app.name} has no warm VM running")
    return 0


def info(args):
    """Describe an installed app. With --hostrun-policy, print the policy that decides what its jail
    may run on the host: the file itself, on standard output, so it can be read or saved as it is."""
    app = apps.get(args.name)
    path = hostrun_policy_file(app.name)
    text = read_policy(path)
    if args.hostrun_policy:
        if not hostrun_wanted(None, app):
            log(f"hostrun is off for {app.name}, so its program cannot ask the host to run anything "
                f"(pip-vm set {app.name} hostrun on)")
        if text is None:
            log(f"no policy file at {path}: every command the program asks for is refused "
                f"(pip-vm run --hostrun-ask-unknown {app.name} ... asks about them instead)")
            return 1
        log(f"policy for {app.name}: {path}")
        print(text, end="" if text.endswith("\n") else "\n")
        return 0
    print(f"name\t{app.name}")
    print(f"from\t{app.spec()}")
    print(f"commands\t{' '.join(app.exes())}")
    print(f"backend\t{app.backend}")
    print(f"net\t{'on' if net_wanted(None, app) else 'off'}")
    print(f"hostrun\t{'on' if hostrun_wanted(None, app) else 'off'}")
    if app.setting("qemu-flags"):
        print(f"qemu-flags\t{app.setting('qemu-flags')}")
    if app.setting("podman-flags"):
        print(f"podman-flags\t{app.setting('podman-flags')}")
    for command in app.setting("sidecar") or []:
        print(f"sidecar\t{command}")
    if app.setting("xephyr-size"):
        print(f"xephyr-size\t{app.setting('xephyr-size')}")
    print(f"mount-cwd\t{app.setting('mount-cwd') or 'off'}")
    print(f"x11\t{app.setting('x11') or 'off'}")
    if app.setting("x11-window"):
        print(f"x11-window\t{app.setting('x11-window')}")
    print(f"policy\t{path} ({'no file' if text is None else str(policy_rule_count(text)) + ' rules'})")
    stored = read_policy(app.stored_policy)
    if stored is not None:
        print(f"shipped-policy\t{policy_rule_count(stored)} rules, "
              f"{'installed' if stored == text else 'not installed (pip-vm install-policy --show ' + app.name + ')'}")
    if app.setting("keep-warm"):
        print(f"keep-warm\t{app.setting('keep-warm')}\t({warm.status(app) or 'not running; it starts at the next run'})")
    return 0


def list_apps(args):
    for app in apps.installed():
        saved = app.setting("xephyr")
        xephyr_state = "default" if saved is None else ("on" if saved else "off")
        print(f"{app.name}\t{app.spec()}\t{' '.join(app.exes())}\txephyr {xephyr_state}"
              f"\tnet {'on' if net_wanted(None, app) else 'off'}")
    return 0


def uninstall(args):
    app = apps.get(args.name)
    backend = app.backend
    warm.stop(app)          # it holds the disk
    app.remove()
    if backend == "podman":
        podman.remove_image(app.name)
    return 0


def reinstall(args):
    """Install an app again from the same package, under the same name, with its saved settings (network,
    hostrun, emulators, ...) and the memory and CPUs it was installed with. The old copy is kept until the new
    one is built, and put back if building fails."""
    old = apps.get(args.name)
    warm.stop(old)          # it holds the disk that is about to be moved
    info = old.info()
    saved_settings = dict(info.get("settings", {}))
    old_exes, old_bin = list(old.exes()), info.get("bin_dir")
    spent = apps.apps_dir().parent / "replaced"
    backup = spent / args.name
    spent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(backup, ignore_errors=True)
    shutil.move(old.directory, backup)
    try:
        install(argparse.Namespace(
            package=info.get("spec", args.name), name=args.name, allow_net=False, hostrun=False,
            host_emulator=False, vm_emulator=False, mount_cwd=None, podman=info.get("backend") == "podman",
            base=info.get("base_image"), x11=saved_settings.get("x11"), build=info.get("build"),
            build_net=info.get("build_net", False), memory=args.memory or info.get("memory", "1G"),
            cpus=args.cpus or info.get("cpus", 2)))
    except BaseException:
        shutil.rmtree(old.directory, ignore_errors=True)
        shutil.move(backup, old.directory)
        apps.write_shims(old, old_exes, Path(old_bin) if old_bin else None)   # in case a failed install took them
        log(f"{args.name} was not reinstalled; the old copy is back")
        raise
    new = apps.get(args.name)
    new.update(settings=saved_settings)
    for exe in set(old_exes) - set(new.exes()):          # commands the package no longer has
        path = Path(old_bin or apps.bin_dir()) / exe
        if apps.EXE.fullmatch(exe) and apps._ours(path, args.name):
            path.unlink()
    shutil.rmtree(backup, ignore_errors=True)
    log(f"reinstalled {args.name}, keeping its settings: "
        + (", ".join(f"{k}={v}" for k, v in sorted(saved_settings.items())) or "none"))
    return 0


def parser():
    p = argparse.ArgumentParser(description="Install Python programs in a virtual machine, and run them there.")
    p.add_argument("--debug", action="store_true",
                   help="Print what pip-vm is doing, with the seconds since it started (and the guest's "
                        "console as it boots), to see what is slow. PIPVM_DEBUG=1 does the same, which "
                        "also works for the commands pip-vm installs")
    sub = p.add_subparsers(dest="action", required=True)

    def sizes(command):
        command.add_argument("--memory", default="1G", help="Guest memory (default: %(default)s)")
        command.add_argument("--cpus", type=int, default=2, help="Guest CPUs (default: %(default)s)")

    installer = sub.add_parser("install", help="Install a package with pipx in a new VM disk")
    installer.add_argument("package", help="A pip requirement, e.g. cowsay or 'httpie==3.2.2'; or the directory of "
                                           "a local project (./dir, ~/dir or /path/dir), which is built inside the VM")
    installer.add_argument("--name", help="Name for the app (default: the package name)")
    installer.add_argument("--allow-net", action="store_true",
                           help="Let the app use the network every time it runs (the install itself always has it). "
                                "Remembered. Change it later with `pip-vm set NAME net on|off`")
    installer.add_argument("--hostrun", action="store_true",
                           help="Let the app ask the host to run commands your policy allows (needs pip-vm-hostrun "
                                "on the host). Remembered. Change it later with `pip-vm set NAME hostrun on|off`")
    installer.add_argument("--keep-warm", metavar="forever|TIME", default=None,
                           help="Keep this app's VM running between runs, so a run is an ssh and not a boot: forever, "
                                "or until it has been idle for TIME (90s, 30m, 2h, 1d). It starts at the first run. "
                                "A warm VM is not clean each run (`run --fresh` ignores it); `pip-vm stop NAME` stops "
                                "it. Remembered. Change it later with `pip-vm set NAME keep-warm VALUE|never`")
    installer.add_argument("--sidecar", metavar="COMMAND", action="append", default=[],
                           help="Start this host command alongside each run, as you (not in the jail). Repeatable. "
                                "It is sent SIGTERM and waited for when the app exits. Saved with the app; "
                                "change it with `pip-vm set NAME sidecar COMMAND`, or default to remove it")
    installer.add_argument("--qemu-flags", metavar="FLAGS",
                           help="Extra QEMU command-line arguments for every run of this app, as one quoted string, "
                                "added as they are (write --qemu-flags='-flag ...' with an equals sign), for example "
                                "a USB device to pass through. They run with your privileges, so they can undo the "
                                "jail's limits. Remembered. Change it later with "
                                "`pip-vm set NAME qemu-flags -- '-flag ...'`")
    installer.add_argument("--podman-flags", metavar="FLAGS",
                           help="With --podman: extra `podman run` arguments for every run of this app, as one "
                                "quoted string, added as they are (write --podman-flags='--flag ...' with an equals "
                                "sign), for example '--device /dev/bus/usb/001/010' to pass a USB device through. "
                                "They run with your privileges, so they can undo the jail's limits. Remembered. "
                                "Change it later with `pip-vm set NAME podman-flags -- '--flag ...'`")
    installer.add_argument("--podman", action="store_true",
                           help="Install into a podman container image instead of a VM disk, and run the app in a "
                                "fresh locked-down container each time (no network unless allowed, a read-only root, "
                                "no capabilities). Much faster to start than a VM; no windows, terminal emulators, "
                                "hostrun or D-Bus. Remembered")
    installer.add_argument("--base", metavar="IMAGE", default=None,
                           help="With --podman: the image to build on, which needs python3 with venv "
                                f"(default: {podman.DEFAULT_BASE}). Use it to bring other tools into the jail")
    installer.add_argument("--mount-cwd", dest="mount_cwd", action="store_const", const="ro", default=None,
                           help="Each time the app runs, mount the directory you run it from into the VM, read-only, "
                                "at the same path, and start the program there. Your home directory and above are "
                                "refused. Remembered. Change it later with `pip-vm set NAME mount-cwd ro|rw|off`")
    installer.add_argument("--mount-cwd-rw", dest="mount_cwd", action="store_const", const="rw",
                           help="Like --mount-cwd, but read-write: the program can change your files there")
    installer.add_argument("--x11", choices=x11_launch.MODES, default=None, metavar="MODE",
                           help="Show the app's windows on your display through the X11 filter (for a VM app, "
                                "instead of in Xephyr). "
                                "own-only: it may use only its own windows, and cannot read keys or the clipboard. "
                                "Add what it may also do, joined by +: geometry (read other windows' positions and "
                                "sizes), clipboard (read what you copied), primary (read what you highlighted); one "
                                f"of: {', '.join(x11_launch.MODES)}. Remembered. Change it later with "
                                "`pip-vm set NAME x11 MODE|off`")
    installer.add_argument("--build", metavar="COMMAND", action="append", default=[],
                           help="With --podman: a shell command to run as root in the image while it is built, "
                                "before the package is installed, for example "
                                "'apt-get update && apt-get install -y nodejs npm && npm install -g SOMETHING'. "
                                "Repeat it for several, run in order. It gets no network unless you also give "
                                "--build-net. Remembered, so `reinstall` runs it again")
    installer.add_argument("--build-net", action="store_true",
                           help="With --build: give the commands the network while they run. (Installing the "
                                "package itself always has the network.)")
    installer.add_argument("--host-emulator", action="store_true",
                           help="Run this app in a window of a shared LXTerminal on your side (the VM runs only the "
                                "program, over ssh). Remembered. Change it later with `pip-vm set NAME host-emulator on|off`")
    installer.add_argument("--vm-emulator", action="store_true",
                           help="Run this app in a terminal window: an xterm in the VM, shown in the Xephyr window, so a "
                                "text program gets a real mouse and keyboard. Remembered; standard input is not passed "
                                "on. Change it later with `pip-vm set NAME vm-emulator on|off`")
    installer.add_argument("--ignore-caps", action="store_true", dest="ignore_caps",
                           help="Skip the [tool.pip-vm] capabilities check. Normally, if the package declares "
                                "required APK packages or shared directories in its pyproject.toml and you did not "
                                "pass the matching flags, the install fails and shows you the right command. "
                                "This flag bypasses that check.")
    installer.add_argument("--share", action="append", default=[], metavar="DIR[:ro|:rw]",
                           help="Mount this host directory into the VM each time the app runs, at the same path. "
                                "Read-only unless :rw is given. Repeatable. Remembered; "
                                "change it with `pip-vm set NAME shares -- 'DIR[:ro|:rw] ...'`, or default to remove")
    sizes(installer)

    runner = sub.add_parser("run", help="Start a fresh VM and run the program in it; options go before NAME")
    runner.add_argument("--net", action=argparse.BooleanOptionalAction, default=None,
                        help="Give the program internet access, or not. Without this, the app's saved setting is "
                             "used (see `pip-vm set`, `install --allow-net`), and then the default: none")
    runner.add_argument("--transport", choices=TRANSPORTS, default=None,
                        help="How to reach the VM: net (ssh through a port on 127.0.0.1) or serial (ssh over a "
                             "serial port that is a socket file in a private directory: no port, and with no "
                             "network the guest has no network card). Without this, the app's saved setting is used "
                             "(see `pip-vm set`), and then the default: net")
    runner.add_argument("--direct-boot", action=argparse.BooleanOptionalAction, default=None,
                        help="Start the kernel directly, skipping the bootloader (and OpenRC, on a new enough image), "
                             "which is much faster. The default is on for --transport serial, off otherwise")
    runner.add_argument("--mount-cwd", choices=["ro", "rw", "off"], default=None,
                        help="Mount the directory you run this from into the VM at the same path (read-only, "
                             "read-write, or not at all) and start the program there. Without this, the app's saved "
                             "setting is used (see `pip-vm set`, `install --mount-cwd`), and then the default: off")
    runner.add_argument("--x11", choices=["off", *x11_launch.MODES], default=None, metavar="MODE",
                        help="Show the program's windows through the X11 filter (a VM app: instead of in Xephyr), "
                             "or not (off). One of: "
                             f"off, {', '.join(x11_launch.MODES)} (see `pip-vm install --x11`). Without this, the "
                             "app's saved setting is used (see `pip-vm set`), and then the default: off")
    runner.add_argument("--hostrun", action=argparse.BooleanOptionalAction, default=None,
                        help="Let the program ask the host to run commands your policy allows (pip-vm-hostrun, "
                             "~/.config/pip-vm/hostrun/<app>.policy), or not. Without this, the app's saved "
                             "setting is used (see `pip-vm set`), and then the default: off")
    runner.add_argument("--fresh", action="store_true",
                        help="This run only: start a fresh VM even if the app is kept warm (see `install "
                             "--keep-warm`). The warm VM, if there is one, is left as it is")
    runner.add_argument("--qemu-flags", metavar="FLAGS",
                        help="This run only: extra QEMU command-line arguments, as one quoted string, added as they "
                             "are (for example a USB device to pass through). Write --qemu-flags='-flag ...' with an "
                             "equals sign, so that a value starting with a dash is not taken for an option. They run "
                             "with your privileges and can undo the jail's limits. Without this, the app's saved "
                             "setting is used (`pip-vm set NAME qemu-flags -- '-flag ...'`)")
    runner.add_argument("--podman-flags", metavar="FLAGS",
                        help="This run only, for a podman app: extra `podman run` arguments, as one quoted string, "
                             "added as they are (for example a USB device to pass through). Write "
                             "--podman-flags='--flag ...' with an equals sign. They run with your privileges and can "
                             "undo the jail's limits. Without this, the app's saved setting is used "
                             "(`pip-vm set NAME podman-flags -- '--flag ...'`)")
    runner.add_argument("--hostrun-ask-unknown", action="store_true",
                        help="This run only: ask you about a command no policy rule matches (they are refused "
                             "otherwise), and let the program propose a policy, which is shown to you whole. "
                             "Implies --hostrun")
    runner.add_argument("--ask-gui", action="store_true",
                        help="This run only: ask about unknown hostrun commands and proposed policies in a "
                             "scrollable Tkinter popup instead of the terminal. Implies --hostrun-ask-unknown")
    runner.add_argument("--dbus", metavar="SERVICE", action="append", default=[],
                        help="This run only: let the program call this host session D-Bus service, through a "
                             "filtering proxy (repeat for more services; needs xdg-dbus-proxy)")
    runner.add_argument("--exe", help="The program to run (default: the app's name)")
    runner.add_argument("--shell", action="store_true", help="Open a shell in the VM instead")
    runner.add_argument("--host-emulator", action=argparse.BooleanOptionalAction, default=None,
                        help="Run the program in a window of a shared LXTerminal on your side, or not. Without this, "
                             "the app's saved setting is used (see `pip-vm set`), and then the default: off. Returns once "
                             "the window is open")
    runner.add_argument("--vm-emulator", action=argparse.BooleanOptionalAction, default=None,
                        help="Run the program in an xterm in the VM, shown in the Xephyr window, or not. Without this, "
                             "the app's saved setting is used (see `pip-vm set`), and then the default: off")
    runner.add_argument("--in-terminal", action="store_true", help=argparse.SUPPRESS)    # internal: already in the window
    runner.add_argument("--config", action=argparse.BooleanOptionalAction, default=None,
                        help="Let the program read and write your ~/.config/<app>, or not. Without this, the app's "
                             "saved setting is used (see `pip-vm set`), and then the default: on")
    runner.add_argument("--xephyr-size", metavar="WxH",
                        help="This run only: the size of the Xephyr screen, for example 480x64 for a small overlay. "
                             "Without this, the app's saved setting is used (`pip-vm set NAME xephyr-size 480x64`), "
                             "and then 640x400")
    runner.add_argument("--xephyr", action=argparse.BooleanOptionalAction, default=None,
                        help="Show the program's windows in a lazily started Xephyr window, or not. "
                             "Without this, the app's saved setting is used (see `pip-vm set`), and then the default: on")
    sizes(runner)
    runner.add_argument("name")
    runner.add_argument("args", nargs=argparse.REMAINDER, help="-- ARGS for the program")

    executor = sub.add_parser(
        "exec", help="One-off: install requirements as wheels, then run a command, keeping nothing",
        description="Anonymous mode: nothing is installed as an app and the disk is thrown away. Requirements come "
                    "from the pyproject.toml in the current directory (read as data: its build tool is never run) and "
                    "from --with. They are installed from the package index as wheels in a VM that has the network and "
                    "none of your files. The command then runs in a fresh VM with no network, with the project's source "
                    "and any --share directories mounted.",
        epilog="example: pip-vm exec --with matplotlib --share .:rw -- python3 plot.py")
    executor.add_argument("--with", dest="with_", action="append", default=[], metavar="REQ",
                          help="also install this requirement (repeatable)")
    executor.add_argument("--extra", action="append", default=[], help="also install this optional-dependencies group")
    executor.add_argument("--project", metavar="DIR", help="the project to read (default: the current directory, if it has a pyproject.toml)")
    executor.add_argument("--no-project", action="store_true", help="ignore any pyproject.toml; install only --with")
    executor.add_argument("--share", action="append", default=[], metavar="DIR[:rw]",
                          help="make a host directory visible to the command at the same path (read-only unless :rw); "
                               "the command starts in the first one. Repeatable")
    executor.add_argument("--net", action="store_true", help="give the command (not the install) internet access")
    executor.add_argument("--allow-build", action="store_true",
                          help="let packages without a wheel be built from source: runs their build code, with the network up")
    executor.add_argument("--qemu-flags", metavar="FLAGS",
                          help="Extra QEMU command-line arguments for the machine that runs the command, as one quoted "
                               "string, added as they are (write --qemu-flags='-flag ...' with an equals sign). They "
                               "run with your privileges and can undo the jail's limits")
    executor.add_argument("--apk", action="append", default=[], metavar="PKG",
                          help="also have this Alpine package in the VM (repeatable). The first time, a new image is "
                               "made from the usual one with the packages added, using the internet; it is kept, "
                               "one for each set of packages")
    executor.add_argument("--xvfb", nargs="?", const=DEFAULT_XVFB_SIZE, metavar="WIDTHxHEIGHT",
                          help="give the command a display of its own: an Xvfb in the VM (default "
                               f"{DEFAULT_XVFB_SIZE}), with DISPLAY set, and xdotool (keys and clicks) and "
                               "imagemagick (`import -window root shot.png`) to drive and photograph it. Adds "
                               f"{', '.join(XVFB_PACKAGES)} to the image like --apk. It never touches your own display")
    executor.add_argument("-t", "--tty", action="store_true", help="give the command a terminal")
    sizes(executor)
    executor.add_argument("args", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")

    stopper = sub.add_parser("stop", help="Stop an app's warm VM (see `install --keep-warm`)")
    stopper.add_argument("name")
    sub.add_parser("list", help="List installed apps")
    describer = sub.add_parser("info", help="Describe an installed app")
    describer.add_argument("name")
    describer.add_argument("--hostrun-policy", action="store_true",
                           help="print the policy that decides which commands its program may run on the host")
    policy_viewer = sub.add_parser(
        "policy", help="Print an app's current hostrun policy (the installed file, with any edits)")
    policy_viewer.add_argument("name")
    policy_installer = sub.add_parser(
        "install-policy", help="Show, or install, the hostrun policy the app's project shipped",
        description=f"`pip-vm install` stores a copy of the {SHIPPED_POLICY} in the project's directory, as it was "
                    "then, without activating it. This shows that stored copy (with --show, and how it differs from "
                    "the installed policy) or, with your approval, installs it as the app's policy. The policy now "
                    "in effect, with any edits, is `pip-vm policy NAME`.")
    policy_installer.add_argument("name")
    policy_installer.add_argument("--show", action="store_true",
                                  help="only show the policy that would be installed, and how it differs")
    policy_installer.add_argument("--yes", "-y", action="store_true",
                                  help="install it without asking (needed when this is not a terminal)")
    setter = sub.add_parser("set", help="Change an app's saved setting, which runs without a flag use",
                            description="Settings: " + "; ".join(f"{key}: {text}" for key, text in SETTINGS.items()))
    setter.add_argument("name")
    setter.add_argument("setting", choices=sorted(SETTINGS))
    setter.add_argument("value",
                        help="on, off or default (forget the saved value); for transport: net, serial or default; "
                             "for qemu-flags and podman-flags: the flags as one quoted string, or default; "
                             "for mount-cwd: ro, rw or off; for x11: off or a mode such as own-only or "
                             "geometry+clipboard (see `install --x11`)")
    reinstaller = sub.add_parser(
        "reinstall", help="Install an app again from its original package, keeping its settings",
        description="Build the app's disk again from the package it was installed from, with the same name and "
                    "saved settings (network, hostrun, emulators, ...) and the memory and CPUs it was installed "
                    "with. The old copy is kept until the new one works.")
    reinstaller.add_argument("name")
    reinstaller.add_argument("--memory", help="Guest memory (default: what it was installed with)")
    reinstaller.add_argument("--cpus", type=int, help="Guest CPUs (default: what it was installed with)")
    remover = sub.add_parser("uninstall", help="Delete an app and its disk")
    remover.add_argument("name")
    return p


def main():
    args = parser().parse_args()
    if args.debug:
        set_debug(True)
    try:
        return {"install": install, "run": run, "exec": exec_run, "list": list_apps, "info": info, "set": set_setting,
                "uninstall": uninstall, "reinstall": reinstall, "policy": policy, "stop": stop_warm,
                "install-policy": install_policy}[args.action](args)
    except Error as error:
        print(f"pip-vm: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"pip-vm: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
