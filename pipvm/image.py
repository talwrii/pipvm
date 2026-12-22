"""The VM image: download Alpine's cloud image once, verify it, and add Python, pipx and ssh to it."""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from .util import Error, cache_dir, log
from .vm import Machine

ALPINE = "3.24.1"
IMAGE = f"generic_alpine-{ALPINE}-x86_64-bios-tiny-r0.qcow2"
BASE_URL = f"https://dl-cdn.alpinelinux.org/alpine/v{ALPINE.rpartition('.')[0]}/releases/cloud"
DISK_SIZE = "8G"  # the cloud image is only 128 MiB: far too small to install programs in. Its
                  # first-boot agent (tiny-cloud) grows the filesystem to fill the disk.
# Raise this whenever PROVISION changes, so images prepared the old way are rebuilt.
REVISION = 9
DISPLAY_REVISION = 3   # the first image whose sshd lets the host forward its display socket in
SHARE_REVISION = 4     # the first image whose guest user has the host's uid, so shared host files are accessible
INIT_REVISION = 8      # the first image with pipvm-init, a minimal init that boots much faster than OpenRC
SERIAL_REVISION = 7    # the first image that serves ssh on a virtio-serial port, for the serial transport
USB_REVISION = 9      # the first image with libusb, and USB device nodes owned by the program's user
VM_EMULATOR_REVISION = 5   # the first image with a terminal emulator (xterm), to run text programs in a window


def base_revision(path):
    """The revision in a prepared image's file name (alpine-...-pipvm-r4.qcow2), or 0 if it has none."""
    match = re.search(r"-r(\d+)\.qcow2$", str(path))
    return int(match[1]) if match else 0

# Run once, as root, inside the VM by tiny-cloud, from the config disk. tiny-cloud keeps
# its output in /var/log/user-data.log, which pipvm reads back if this fails.
PROVISION = r"""#!/bin/sh
set -eu
say() { echo "pipvm: $*"; echo "pipvm: $*" > /dev/ttyS0 2>/dev/null || true; }

ok=0
finish() {
	if [ "$ok" = 1 ]; then say PIPVM-PROVISIONED; else say PIPVM-FAILED; fi
	sync
	poweroff
}
trap finish EXIT

say "provisioning started"

apk add --no-cache python3 py3-pip pipx openssh ca-certificates
# What a graphical Python program needs to draw on a display forwarded from the host: Tk and a font.
apk add --no-cache python3-tkinter font-dejavu
# A terminal emulator, so a text program can run in a window of its own (pip-vm install --vm-emulator).
apk add --no-cache xterm
# The library a program needs to talk to a USB device that was passed through (pip-vm run --qemu-flags ...).
apk add --no-cache libusb

# Installed programs run as an ordinary user, with the host user's uid so that the host's files shared into
# the VM are readable by it. Only the key pipvm made may log in, as that user (to run programs) or as root
# (to mount directories and power off cleanly): nothing else has a way in.
# Newer Alpine cloud images ship a default user (alpine, uid 1000) that can hold the host's uid: remove it first.
taken=$(awk -F: -v u=@UID@ '$3 == u {print $1}' /etc/passwd)
if [ -n "$taken" ] && [ "$taken" != pipvm ]; then deluser --remove-home "$taken"; fi
taken=$(awk -F: -v g=@UID@ '$3 == g {print $1}' /etc/group)
if [ -n "$taken" ] && [ "$taken" != pipvm ]; then delgroup "$taken"; fi
adduser -D -s /bin/sh -u @UID@ pipvm
# USB devices passed through to the VM belong to that user too, so a program can open them. mdev takes the first
# rule that matches, so this goes before the defaults.
echo "bus/usb/.* pipvm:pipvm 0660" | cat - /etc/mdev.conf > /etc/mdev.conf.pipvm
mv /etc/mdev.conf.pipvm /etc/mdev.conf
echo "pipvm:$(head -c 24 /dev/urandom | base64)" | chpasswd
echo "root:$(head -c 24 /dev/urandom | base64)" | chpasswd
for home in /root /home/pipvm; do
	mkdir -p "$home/.ssh"
	printf '%s\n' '@PUBKEY@' > "$home/.ssh/authorized_keys"
	chmod 700 "$home/.ssh"
	chmod 600 "$home/.ssh/authorized_keys"
done
chown -R pipvm:pipvm /home/pipvm/.ssh
# sshd uses the first value it finds, so the defaults are deleted rather than overridden. Remote forwards
# let the host put its X display socket into the guest; only the host's ssh client can ask for one.
sed -i -e '/^#\?PermitRootLogin/d' -e '/^#\?PasswordAuthentication/d' \
	-e '/^#\?AllowTcpForwarding/d' -e '/^#\?StreamLocalBindUnlink/d' /etc/ssh/sshd_config
printf 'PermitRootLogin prohibit-password\nPasswordAuthentication no\nAllowTcpForwarding remote\nStreamLocalBindUnlink yes\n' >> /etc/ssh/sshd_config
rc-update add sshd default || true
# Host keys are made now, not on every boot: each run starts from this disk, and making keys takes a while.
ssh-keygen -A

# The serial transport: when QEMU gives the guest a virtio-serial port, serve one ssh connection at a time
# on it (sshd -i), forever. With no such port (the network transport) the service does nothing.
mkdir -p /usr/local/sbin
cat > /usr/local/sbin/pipvm-serial <<'EOF'
#!/usr/bin/env python3
# A virtio-serial port reads as end-of-file while the host is not connected, so sshd -i cannot just be run on it
# in a loop. Wait until the host has connected (poll stops reporting a hang-up), then serve that connection.
import glob, os, select, subprocess, sys, time

def find_port():
	for name in glob.glob("/sys/class/virtio-ports/*/name"):
		with open(name) as f:
			if f.read().strip() == "pipvm.control":
				return "/dev/" + os.path.basename(os.path.dirname(name))

port = find_port()
if not port:          # the network transport has no such port: nothing to serve
	sys.exit(0)
for _ in range(100):
	if os.path.exists(port):
		break
	time.sleep(0.05)
while True:
	fd = os.open(port, os.O_RDWR)
	poll = select.poll()
	poll.register(fd, select.POLLIN)
	while True:
		events = poll.poll(1000)
		if events and not events[0][1] & select.POLLHUP:
			break
	subprocess.run(["/usr/sbin/sshd", "-i", "-e"], stdin=fd, stdout=fd, stderr=subprocess.DEVNULL)
	os.close(fd)
EOF
chmod 755 /usr/local/sbin/pipvm-serial
cat > /usr/local/sbin/pipvm-init <<'EOF'
#!/bin/sh
# A minimal init for a throwaway VM, instead of OpenRC. The kernel runs it as PID 1 (init=...).
export PATH=/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
# /dev first: everything after it redirects to /dev/null, which exists only once devtmpfs is mounted. The
# kernel makes the device nodes root-only; OpenRC's devfs and mdev make the standard ones world-usable.
mount -t devtmpfs devtmpfs /dev
chmod 666 /dev/null /dev/zero /dev/full /dev/random /dev/urandom /dev/tty /dev/ptmx
chgrp tty /dev/tty /dev/ptmx
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /dev/pts /dev/shm
mount -t devpts -o gid=5,mode=620,ptmxmode=666 devpts /dev/pts
mount -t tmpfs tmpfs /dev/shm
ln -sf /proc/self/fd /dev/fd
ln -sf /proc/self/fd/0 /dev/stdin
ln -sf /proc/self/fd/1 /dev/stdout
ln -sf /proc/self/fd/2 /dev/stderr
mount -t tmpfs tmpfs /run
mount -t tmpfs tmpfs /tmp
chmod 1777 /tmp
mount -o remount,rw /
mkdir -p /run/sshd /var/empty
hostname localhost
ip link set lo up

# the network, only when the machine has it (the host passes pipvm.net=1): QEMU's user-mode network is always
# 10.0.2.0/24 with the gateway at .2 and the name server at .3
case " $(cat /proc/cmdline) " in
*" pipvm.net=1 "*)
	modprobe virtio_net 2>/dev/null
	ip addr add 10.0.2.15/24 dev eth0 && ip link set eth0 up && ip route add default via 10.0.2.2
	echo "nameserver 10.0.2.3" > /etc/resolv.conf
	;;
esac

# ssh over the serial port, if the machine has one
/usr/local/sbin/pipvm-serial &

# PID 1 must not exit. Reap children, and power off when asked (busybox poweroff signals PID 1).
trap 'sync; poweroff -f' USR2 TERM
while :; do sleep 3600 & wait $!; done
EOF
chmod 755 /usr/local/sbin/pipvm-init
cat > /etc/init.d/pipvm-serial <<'EOF'
#!/sbin/openrc-run
description="ssh over the virtio-serial port"
command=/usr/local/sbin/pipvm-serial
command_background=yes
pidfile=/run/pipvm-serial.pid
depend() {
	need localmount
	after modules hwdrivers
}
EOF
chmod 755 /etc/init.d/pipvm-serial
rc-update add pipvm-serial boot

# A throwaway VM needs none of these: the clock is the host's, nothing logs anywhere that is read, the
# disk is not swapped to, and it is powered off with a command, not a button. Start the rest in parallel.
for service in chronyd; do rc-update del "$service" default || true; done
for service in hwclock swap syslog acpid; do rc-update del "$service" boot || true; done
sed -i -e '/^#\?rc_parallel=/d' /etc/rc.conf
echo 'rc_parallel="YES"' >> /etc/rc.conf

# The first-boot agent has done its job: later boots need not wait for it to look for a config disk.
for service in tiny-cloud-early tiny-cloud-main tiny-cloud-final; do
	rc-update del "$service" default || true
done
rc-update del tiny-cloud-boot boot || true

# Boot quickly. The bootloader waits 10 seconds for a menu nobody sees, and DHCP waits another
# five. QEMU's user-mode network always gives the guest the same address, so set it directly.
sed -i 's/^TIMEOUT .*/TIMEOUT 1/' /boot/extlinux.conf
sed -i 's/^timeout=.*/timeout=1/' /etc/update-extlinux.conf || true
cat > /etc/network/interfaces <<'EOF'
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet static
	address 10.0.2.15/24
	gateway 10.0.2.2
EOF
echo "nameserver 10.0.2.3" > /etc/resolv.conf

ok=1
"""


def _fetch(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def ensure_base():
    """The Alpine cloud image, downloaded and checked against the sha512 Alpine publishes."""
    path = cache_dir() / IMAGE
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    log(f"downloading Alpine {ALPINE} cloud image (about 118 MB). This happens once.")
    listed = _fetch(f"{BASE_URL}/{IMAGE}.sha512").decode()
    match = re.search(r"\b[0-9a-f]{128}\b", listed)
    if not match:
        raise Error(f"could not read the published checksum for {IMAGE}")
    part = path.with_name(path.name + ".part")
    digest = hashlib.sha512()
    with urllib.request.urlopen(f"{BASE_URL}/{IMAGE}", timeout=60) as response, open(part, "wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != match.group(0):
        part.unlink()
        raise Error(f"the downloaded {IMAGE} does not match its published sha512: not using it")
    part.replace(path)
    return path


def ensure_key():
    """The ssh key pipvm logs in with. Only this one is allowed into the VMs."""
    key = cache_dir() / "id_ed25519"
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pipvm", "-f", str(key)],
                       check=True)
    return key


def _make_seed(directory, pubkey):
    """A small disk labelled `cidata`, from which the image's first-boot agent reads PROVISION."""
    directory = Path(directory)
    (directory / "meta-data").write_text("instance-id: pipvm-prepare\nlocal-hostname: pipvm\n")
    (directory / "user-data").write_text(PROVISION.replace("@PUBKEY@", pubkey).replace("@UID@", str(os.getuid())))
    seed = directory / "seed.iso"
    result = subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-o", str(seed), "-V", "cidata",
                             "-J", "-r", str(directory / "meta-data"), str(directory / "user-data")],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise Error(f"could not make the first-boot disk: {result.stderr.strip()}")
    return seed


def _guest_log(image, scratch):
    """The provisioning script's own output, read out of a (powered off) image without booting it.

    The image is one ext4 filesystem with no partition table, so debugfs can read it as a file.
    Needs debugfs (from e2fsprogs); returns "" if it is not installed or the log cannot be read.
    """
    if not shutil.which("debugfs"):
        return ""
    raw = Path(scratch) / "failed.raw"
    try:
        subprocess.run(["qemu-img", "convert", "-O", "raw", str(image), str(raw)],
                       check=True, capture_output=True)
        read = subprocess.run(["debugfs", "-R", "cat /var/log/user-data.log", str(raw)],
                              capture_output=True, text=True)
        return read.stdout
    except (OSError, subprocess.CalledProcessError):
        return ""
    finally:
        raw.unlink(missing_ok=True)


# What the kernel is given when pip-vm boots it directly, skipping the bootloader: quiet, because printing the boot
# messages to the serial console costs a third of a second.
INIT_PATH = "/usr/local/sbin/pipvm-init"
KERNEL_APPEND = ("root=LABEL=/ modules=sd-mod,usb-storage,ext4,ena,gve,mana console=ttyS0,115200n8 "
                 "quiet no_timer_check tsc=reliable i8042.noaux")


def ensure_kernel(revision):
    """(kernel, initramfs) of the prepared image of this revision, copied out of it once so that QEMU can boot
    them directly."""
    folder = cache_dir() / f"kernel-alpine-{ALPINE}-r{revision}"
    wanted = [folder / "vmlinuz-virt", folder / "initramfs-virt"]
    if all(path.exists() for path in wanted):
        return wanted
    prepared = cache_dir() / f"alpine-{ALPINE}-pipvm-r{revision}.qcow2"
    if not prepared.exists():
        raise Error(f"the prepared image {prepared.name} is gone, so its kernel cannot be copied out")
    log(f"copying the kernel out of the r{revision} image, once")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pipvm-kernel-") as logs, \
            Machine(prepared, logs, key=ensure_key(), snapshot=True) as machine:
        machine.wait_ready()
        for path in wanted:
            data = subprocess.run(machine.run_command(["cat", f"/boot/{path.name}"], user="root"),
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=120).stdout
            if not data:
                raise Error(f"could not read /boot/{path.name} from the image")
            part = path.with_name(path.name + ".part")
            part.write_bytes(data)
            part.replace(path)
    return wanted


def prepared_path():
    return cache_dir() / f"alpine-{ALPINE}-pipvm-r{REVISION}.qcow2"


APK_NAME = re.compile(r"[a-z0-9][a-z0-9._+-]*")


def check_packages(names):
    """The Alpine package names, sorted and without repeats, or an Error for anything that is not a plain name
    (an option, a path, a name with a repository tag: nothing but a name reaches apk)."""
    for name in names:
        if not APK_NAME.fullmatch(name):
            raise Error(f"{name!r} is not an Alpine package name: write just the name (for example xdotool)")
    return sorted(set(names))


def extended_path(packages):
    digest = hashlib.sha256("\n".join(packages).encode()).hexdigest()[:12]
    return cache_dir() / f"alpine-{ALPINE}-pipvm-r{REVISION}-apk-{digest}.qcow2"


def ensure_extended(packages):
    """The prepared image with these Alpine packages added on top (apk), so they are there on every run without
    being fetched again. Built on first use with the internet, then cached for that set of packages, as an
    overlay on the prepared image. With no packages, that is the prepared image itself."""
    base = ensure_prepared()
    if not packages:
        return base
    path = extended_path(packages)
    if path.exists():
        return path
    key = ensure_key()
    log(f"adding {', '.join(packages)} to the VM image. This needs the internet and happens once for this "
        "set of packages.")
    part = path.with_name(path.name + ".part")
    part.unlink(missing_ok=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(base), str(part)], check=True)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pipvm-apk-") as logs:
        with Machine(part, logs, key=key, net=True) as machine:
            machine.wait_ready()
            status = machine.run(["apk", "add", "--no-cache", *packages], user="root")
    if status != 0:
        part.unlink(missing_ok=True)
        raise Error(f"could not add {', '.join(packages)} to the image (apk exited with status {status}); "
                    "is every name an Alpine package?")
    part.replace(path)
    log(f"image ready ({time.monotonic() - started:.0f}s): {path}")
    return path


def ensure_prepared():
    """The Alpine image with Python, pipx and ssh installed. Built on first use, and then cached."""
    prepared = prepared_path()
    if prepared.exists():
        return prepared

    base = ensure_base()
    key = ensure_key()
    log("preparing the VM image: installing Python and pipx. This needs the internet and happens once.")
    work = prepared.with_name(prepared.name + ".part")
    work.unlink(missing_ok=True)
    subprocess.run(["qemu-img", "convert", "-O", "qcow2", str(base), str(work)], check=True)
    subprocess.run(["qemu-img", "resize", "-q", str(work), DISK_SIZE], check=True)

    logs = cache_dir() / "prepare"
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pipvm-") as tmp:
        seed = _make_seed(tmp, key.with_suffix(".pub").read_text().strip())
        machine = Machine(work, logs, key=key, net=True, seed=seed)
        machine.start()
        try:
            status = machine.wait_exit(1200)
        finally:
            if machine.alive():
                machine.proc.kill()
                machine.proc.wait()
        console = machine.console_log.read_text(errors="replace")
        if status is None or "PIPVM-PROVISIONED" not in console:
            reason = "took too long" if status is None else f"failed (the VM exited with status {status})"
            guest = _guest_log(work, tmp)
            detail = guest.strip() or console.strip() or "(nothing was logged)"
            raise Error(f"preparing the image {reason}.\n--- what the VM logged:\n"
                        + "\n".join(detail.splitlines()[-40:]) + f"\n(console: {machine.console_log})")
    work.replace(prepared)
    log(f"image ready ({time.monotonic() - started:.0f}s): {prepared}")
    return prepared
