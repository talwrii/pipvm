"""Starting a QEMU virtual machine, and running commands in it over ssh."""
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

from .util import Error, debug, debugging, log, tail

TRANSPORTS = ("net", "serial")   # how the host reaches the guest: ssh over a forwarded port, or over a serial port
GUEST_USER = "pipvm"   # the unprivileged user the installed programs run as
ADMIN_USER = "root"    # only used to prepare the image and to power off cleanly; the guest is the jail
GUEST_X_DIRECTORY = "/tmp/.X11-unix"
GUEST_X_SOCKET = f"{GUEST_X_DIRECTORY}/X0"   # display :0 in the guest
GUEST_FORWARD_DIRECTORY = "/tmp/.pip-vm"      # where other host sockets (hostrun, ...) are forwarded to
GUEST_HOME = f"/home/{GUEST_USER}"
# What the program may know about its jail, written by root so it cannot change it: shares.json maps each shared host
# directory to where it is mounted. INFO_ENV tells the program it runs under pip-vm and where this is (pip_vm_hostpath).
GUEST_INFO_DIR = "/run/pipvm-info"
INFO_ENV = {"PIPVM_INFO": GUEST_INFO_DIR}
GUEST_SHARES_DIR = "/run/pipvm-shares"   # where a share goes when its own path would hide part of the guest's system
# The guest's own trees, where a mount would hide something it needs. Not /tmp, /mnt, /media, /opt, /srv: a shared
# directory there covers nothing, so it keeps its own path and the program can be given host paths as they are.
GUEST_SYSTEM_DIRS = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "root", "run", "sbin", "sys", "usr", "var"}


def guest_mountpoint(path):
    """Where a shared host directory is mounted in the VM: at its own path, unless that is in one of the guest's
    system directories (/sys, /etc, ...), which the mount would hide; then under GUEST_SHARES_DIR, so the host's
    /sys is /run/pipvm-shares/sys. The program finds it through GUEST_INFO_DIR."""
    parts = Path(path).parts
    if len(parts) > 1 and parts[1] in GUEST_SYSTEM_DIRS:
        return GUEST_SHARES_DIR + str(path)
    return str(path)


class Share(NamedTuple):
    """A directory on the host, mounted in the guest over 9p. Files the guest makes belong to you."""
    host: Path
    tag: str
    mountpoint: str
    readonly: bool = False


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Machine:
    """One QEMU virtual machine, started without root privileges on the host.

    `net` says whether the guest may reach the internet. With it off the guest can reach
    nothing at all: not the internet, your LAN, or your host.
    `snapshot` throws away everything the guest writes to its disk when it stops.
    """

    def __init__(self, disk, logs, *, key, net=False, snapshot=False, seed=None, memory="1G", cpus=2, shares=(),
                 transport="net", boot=None, qemu_flags=()):
        # boot: (kernel, initramfs, command line) to start the kernel directly, skipping the bootloader
        # qemu_flags: extra QEMU arguments, added last and as they are. They are yours, so they can undo the jail.
        self.boot = boot
        self.qemu_flags = [str(flag) for flag in qemu_flags]
        if transport not in TRANSPORTS:
            raise Error(f"unknown transport {transport!r}: use one of {', '.join(TRANSPORTS)}")
        self.transport = transport
        self.shares = list(shares)
        self.disk = Path(disk)
        self.logs = Path(logs)  # a directory for the console and qemu logs
        self.key = Path(key)
        self.net = net
        self.snapshot = snapshot
        self.seed = seed
        self.memory = memory
        self.cpus = cpus
        # net: ssh reaches the guest through a port on 127.0.0.1 that QEMU forwards to the guest's port 22.
        # serial: ssh runs over a virtio-serial port that QEMU attaches to a unix socket file in the logs
        # directory (private to you), so there is no port and the guest needs no network to be reached.
        self.serial = transport == "serial"
        self.port = None if self.serial else _free_port()
        self.control = self.logs / "control.sock"
        self.proc = None

    @property
    def console_log(self):
        return self.logs / "console.log"

    @property
    def qemu_log(self):
        return self.logs / "qemu.log"

    def command(self):
        # The guest's network goes to QEMU's own user-mode networking, which needs no root.
        # restrict=on cuts it off from everything except the ssh forward below.
        netdev = "user,id=n0" + ("" if self.serial else f",hostfwd=tcp:127.0.0.1:{self.port}-:22")
        if not self.net:
            netdev += ",restrict=on"
        cmd = [
            "qemu-system-x86_64",
            "-machine", "q35,accel=kvm", "-cpu", "host",
            "-m", self.memory, "-smp", str(self.cpus),
            "-nodefaults", "-no-user-config", "-display", "none", "-monitor", "none",
            "-serial", f"file:{self.console_log}",
            "-device", "virtio-rng-pci",
            "-drive", f"file={self.disk},if=none,id=hd0,format=qcow2",
            "-device", "virtio-blk-pci,drive=hd0,bootindex=0",
        ]
        if self.serial:
            cmd += ["-chardev", f"socket,id=ctl,path={self.control},server=on,wait=off",
                    "-device", "virtio-serial-pci",
                    "-device", "virtserialport,chardev=ctl,name=pipvm.control"]
        if not (self.serial and not self.net):   # a serial machine without the network has no network card
            cmd += ["-netdev", netdev, "-device", "virtio-net-pci,netdev=n0"]
        if self.boot:
            kernel, initrd, append = self.boot
            # a disk with a boot index is for the firmware to boot from; the kernel is booted directly instead
            cmd = [arg.replace(",bootindex=0", "") for arg in cmd]
            cmd += ["-kernel", str(kernel), "-initrd", str(initrd),
                    "-append", append + (" pipvm.net=1" if self.net else "")]
        if self.snapshot:
            cmd.append("-snapshot")
        if self.seed:
            cmd += ["-drive", f"file={self.seed},if=none,id=seed,format=raw,readonly=on",
                    "-device", "virtio-blk-pci,drive=seed"]
        for share in self.shares:
            # security_model=none: files the guest makes belong to you, and the guest user has your uid.
            cmd += ["-virtfs", f"local,path={share.host},mount_tag={share.tag},security_model=none,id={share.tag}"
                               + (",readonly=on" if share.readonly else "")]
        return cmd + self.qemu_flags

    def mount_shares(self):
        """Mount the shared host directories in the guest and record where in GUEST_INFO_DIR (read-only to the
        program: root owns it). Done as root, once ssh is up."""
        debug(f"mounting {len(self.shares)} share(s) in the guest")
        steps = ["{ modprobe 9p 9pnet_virtio 2>/dev/null || true; }"] if self.shares else []
        for share in self.shares:
            options = "trans=virtio,version=9p2000.L,msize=262144" + (",ro" if share.readonly else "")
            where = shlex.quote(share.mountpoint)
            # Made as root, so the user's own directory above the mount point is handed back to the user.
            parent = shlex.quote(os.path.dirname(share.mountpoint))
            steps.append(f"mkdir -p {where} && chown {GUEST_USER}:{GUEST_USER} {parent} "
                         f"&& mount -t 9p -o {options} {share.tag} {where}")
        info = json.dumps({"shares": {str(share.host): share.mountpoint for share in self.shares}}, sort_keys=True)
        steps.append(f"mkdir -p {GUEST_INFO_DIR} && printf '%s\\n' {shlex.quote(info)} > {GUEST_INFO_DIR}/shares.json "
                     f"&& chmod 755 {GUEST_INFO_DIR} && chmod 644 {GUEST_INFO_DIR}/shares.json")
        # Stop at the first failure, so it is the one reported (and no info is written about missing mounts).
        result = subprocess.run(self._ssh() + [f"{ADMIN_USER}@{self.host}", " && ".join(steps)],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise Error("could not mount the shared directories in the VM: " + result.stderr.strip())
        debug("shares mounted")

    def start(self):
        if not os.access("/dev/kvm", os.W_OK):
            raise Error("cannot open /dev/kvm: without it the VM would be very slow. "
                        "Check that your user may use KVM (the kvm group, or an ACL).")
        self.logs.mkdir(parents=True, exist_ok=True)
        self.console_log.write_text("")
        debug(f"qemu: starting ({self.memory}, {self.cpus} cpus, net {'on' if self.net else 'off'}, {self.transport} transport, {'direct' if self.boot else 'disk'} boot, "
              f"{'snapshot' if self.snapshot else 'writes to the disk'}, {len(self.shares)} share(s))")
        with open(self.qemu_log, "wb") as err:
            self.proc = subprocess.Popen(self.command(), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=err)
        debug(f"qemu: process started (pid {self.proc.pid}), ssh will be "
              + (f"over the serial socket {self.control}" if self.serial else f"on port {self.port}"))
        if debugging():
            threading.Thread(target=self._tail_console, daemon=True).start()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def attach(self, port=None):
        """Use a machine another process already started (a warm VM): only ssh is needed, to this port, or over
        the control socket in self.logs with the serial transport. This object does not own it and never stops it."""
        if port is not None:
            self.port = port
        return self

    @property
    def host(self):
        """What follows user@ on the ssh command line. With the serial transport it is only a name: the
        ProxyCommand ignores it."""
        return "guest" if self.serial else "127.0.0.1"

    def _ssh(self):
        if self.serial:
            proxy = shlex.join([sys.executable, str(Path(__file__).with_name("serialproxy.py")), str(self.control)])
            where = ["-o", f"ProxyCommand={proxy}"]
        else:
            where = ["-p", str(self.port)]
        return ["ssh", "-i", str(self.key), *where,
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                # Keep the VM key out of the user's agent: with `AddKeysToAgent` in ~/.ssh/config, ssh would
                # otherwise add it there (and a confirming agent would then ask before every run).
                "-o", "IdentityAgent=none", "-o", "AddKeysToAgent=no",
                "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=3"]

    def _tail_console(self):
        """Debug only: report each line the guest writes to its console, as it appears."""
        seen, partial = 0, b""
        while True:
            alive = self.alive()
            try:
                with open(self.console_log, "rb") as f:
                    f.seek(seen)
                    data = f.read()
            except OSError:
                data = b""
            seen += len(data)
            *lines, partial = (partial + data).split(b"\n")
            for line in lines:
                if line.strip():
                    debug(f"guest console: {line.decode(errors='replace').strip()[:110]}")
            if not alive and not data:
                return
            time.sleep(0.02)

    def _ready_command(self):
        """What the readiness probe runs in the guest. It also makes the directories the forwarded sockets are
        put in. Over serial, ssh is up before the guest's network is, so when the program may use the network
        the probe waits (up to 10 seconds) for eth0 to have an address."""
        command = f"mkdir -p {GUEST_X_DIRECTORY} {GUEST_FORWARD_DIRECTORY}"
        if self.serial and self.net:
            command += ("; i=0; while [ $i -lt 100 ] && ! /sbin/ip -4 addr show eth0 2>/dev/null | grep -q inet; "
                        "do sleep 0.1; i=$((i+1)); done")
        return command

    def wait_ready(self, user=GUEST_USER, timeout=180):
        """Block until ssh answers. Raises, with the guest's console, if it never does."""
        start = time.monotonic()
        attempts = 0
        while time.monotonic() - start < timeout:
            if not self.alive():
                raise Error(f"the VM exited during boot (status {self.proc.returncode}).\n"
                            f"--- qemu:\n{tail(self.qemu_log)}\n--- console:\n{tail(self.console_log)}")
            # stdin closed: ssh would otherwise read (and swallow) the input meant for the program.
            # The probe also makes the directory the forwarded X display socket will be put in.
            attempts += 1
            probe_start = time.monotonic()
            try:
                # A probe can find nothing listening yet. Over the network that fails at once; over the
                # serial port it can wait for the guest to open it, so it is given a few seconds, no more.
                probe = subprocess.run(self._ssh() + [f"{user}@{self.host}", self._ready_command()],
                                       capture_output=True, stdin=subprocess.DEVNULL, timeout=15)
            except subprocess.TimeoutExpired:
                debug(f"ssh attempt {attempts} timed out after 5s")
                continue
            if probe.returncode == 0:
                waited = time.monotonic() - start
                debug(f"ssh answered on attempt {attempts} (that attempt took "
                      f"{time.monotonic() - probe_start:.2f}s); {waited:.2f}s since qemu started")
                return waited
            if debugging() and attempts % 10 == 1:
                debug(f"ssh attempt {attempts} failed after {time.monotonic() - probe_start:.2f}s "
                      f"(exit {probe.returncode}): {probe.stderr.decode(errors='replace').strip()[-80:]}")
            time.sleep(0.2)
        raise Error(f"the VM did not accept ssh within {timeout}s.\n--- console:\n{tail(self.console_log)}")

    def run_command(self, argv, user=GUEST_USER, tty=False, x_socket=None, env=None, forwards=()):
        """The ssh command line that runs argv in the guest. No argv: a login shell.

        With x_socket, the host's unix socket of that path is forwarded into the guest as display :0,
        so an X program in the guest reaches the X server on the other end of it. forwards is a list
        of (guest path, host path): each host unix socket appears in the guest at that path (the
        directory must exist: GUEST_FORWARD_DIRECTORY does). env adds environment variables for the program."""
        variables = {}
        sockets = []
        if x_socket:
            variables["DISPLAY"] = ":0"
            sockets.append((GUEST_X_SOCKET, str(x_socket)))
        sockets += [(guest, str(host)) for guest, host in forwards]
        forward = []
        if sockets:
            forward = ["-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindUnlink=yes"]
            for guest, host in sockets:
                forward += ["-R", f"{guest}:{host}"]
        variables.update(env or {})
        assignments = "".join(f"{name}={shlex.quote(value)} " for name, value in variables.items())
        if argv:
            remote = assignments + 'PATH="$HOME/.local/bin:$PATH" exec ' + shlex.join(argv)
        else:
            remote = assignments + "exec sh -l"
        return self._ssh() + forward + (["-tt"] if tty else ["-T"]) + [f"{user}@{self.host}", remote]

    def popen(self, argv, user=GUEST_USER, tty=False, x_socket=None, env=None, forwards=()):
        """Start the command in the guest without waiting for it."""
        debug(f"running in the guest: {shlex.join(argv) if argv else '(a shell)'}")
        return subprocess.Popen(self.run_command(argv, user, tty, x_socket, env, forwards))

    def run(self, argv, user=GUEST_USER, tty=False, env=None, forwards=()):
        """Run a command in the guest and return its exit status. Standard input, output and error
        are the caller's own, so output arrives as the program writes it, stdout and stderr apart."""
        debug(f"running in the guest: {shlex.join(argv)}")
        status = subprocess.call(self.run_command(argv, user, tty, env=env, forwards=forwards))
        debug(f"the program exited with status {status}")
        return status

    def output(self, argv, user=GUEST_USER):
        """Run a command in the guest and return what it printed."""
        result = subprocess.run(self.run_command(argv, user), capture_output=True, text=True,
                                stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise Error(f"{argv[0]} failed in the VM: {result.stderr.strip()}")
        return result.stdout

    def wait_exit(self, timeout):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, clean=True):
        """Power the guest off cleanly (so its disk is consistent), or just kill it when its
        disk is going to be thrown away anyway. Kills it if a clean power off stalls."""
        if not self.alive():
            return
        debug(f"stopping the VM ({'clean power off' if clean else 'killing it, the disk is thrown away'})")
        if clean:
            subprocess.run(self._ssh() + [f"{ADMIN_USER}@{self.host}", "sync; poweroff"], capture_output=True,
                           stdin=subprocess.DEVNULL)
            if self.wait_exit(30) is None:
                log("the VM did not power off, stopping it")
        if self.alive():
            self.proc.terminate()
            if self.wait_exit(10) is None:
                self.proc.kill()
                self.proc.wait()
        debug("the VM has stopped")

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop(clean=not self.snapshot)
