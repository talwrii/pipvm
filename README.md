# pipvm
Like [pipx](https://pipx.pypa.io/), but each installed program runs in its own virtual machine (or other type of jail).

AI-generated and unreviewed.

## Motivation
`pip install` runs arbitrary code, and the programs it installs run with everything your user can
touch. pipx keeps their *dependencies* apart, but not the programs themselves. pipvm installs a
package with pipx **inside a small QEMU virtual machine**, then starts a fresh machine every time you
run it. The program sees a minimal Linux with no access to your files, your X server, your ssh agent
or your network (unless you ask for the network).

Only the virtual machine "backend" exists so far; the code is arranged so that others (podman, for
example) can be added later.


## Alternatives and prior work
This is mostly a convenience wrapper around various tools (qemu, pipx, Xephyr) you could use these directly.

Sharing data can be a pain. For tigher interaction I made a tool called [ptrace-approve] which allows you to 
approve individual system calls - this might be more convenient in these use cases with the price of more
configuration. If your use cases are simplare you can use this.

## Caveats
The most annoying thing about these tools is sharing data and resources which often make VMs unusable.
I am partly making this tool as a game to practice using VMs where I can "secure" things which have easy data requirements.

There is quiter a lot of overhead of running VMs.

## Usage
```bash
pip-vm install cowsay                    # builds a base image the first time, then installs with pipx in a VM
cowsay -t "hello"                       # a command like pipx's: each run starts a fresh VM; stdin, stdout, stderr and exit status are forwarded
pip-vm run cowsay -- -t "hello"          # the same without the command on your PATH
echo hi | pip-vm run --exe cat cowsay    # --exe: the program to run, when it is not named like the package
pip-vm run --net httpie -- example.com   # let this run use the internet (it has none by default)
pip-vm install --allow-net httpie        # or let the app use the internet on every run (a saved setting)
pip-vm install --qemu-flags='-device qemu-xhci -device usb-host,vendorid=0x0a12,productid=0x0001' tool
                                         # or give the VM a USB device on every run (a saved setting; your own
                                         # QEMU flags run with your privileges and can undo the jail's limits)
pip-vm set httpie net off                # change that later: on, off, or default
pip-vm install --sidecar 'udev-cli --subsystem usb --run /path/to/helper' app
                                         # run a host helper alongside each app run; repeat --sidecar for more
pip-vm run --dbus org.freedesktop.Notifications app   # let this run call that host D-Bus service, and no other
pip-vm run --hostrun app                 # let the app ask the host to run commands your policy allows
pip-vm run --shell cowsay                # a shell in the VM, to look around
pip-vm list
pip-vm uninstall cowsay
```
Options for `run` go before the app's name; everything after `--` is passed to the program.

`install` writes a small script for each command the package provides into `~/.local/bin` (or
`$PIPVM_BIN_DIR`), like pipx does. The script just runs `pip-vm run --exe COMMAND NAME -- "$@"`, so the
command always runs in a VM. A file that is already there and is not pipvm's own script is never overwritten
(pipvm says so, and you can still use `pip-vm run --exe`). `uninstall` removes only the scripts pipvm wrote.
Commands started this way have no network unless the app has the saved `net` setting
(`pip-vm install --allow-net`, or `pip-vm set NAME net on`); `pip-vm run --net` or `--no-net` overrides it for one run.

`install --sidecar 'COMMAND ARGS'` (repeatable) saves host commands to run alongside each app run, for
both VM and Podman apps. The commands are split into arguments, not run through a shell, and start as your
user before the app. Their standard output is discarded; standard error reaches your terminal. When the
app exits (or startup fails), pip-vm sends SIGTERM to each sidecar's process group, waits up to three
seconds, then sends SIGKILL and waits. Sidecars have **your host privileges** and are not constrained by
the guest's policy; only configure commands you trust. `pip-vm set NAME sidecar 'COMMAND ARGS'` replaces
them with one command, and `pip-vm set NAME sidecar default` removes them. Reinstalling keeps the setting.

### Reaching the host, narrowly
Everything below is off unless you ask for it, and each uses a unix socket forwarded into the VM over ssh,
so no directory is shared and no network is needed.

* **`--dbus SERVICE`** (this run only, repeatable): runs `xdg-dbus-proxy` on the host so the program can call
  just those well-known session-bus services. It never sees the real bus. Needs `xdg-dbus-proxy`.
* **`--hostrun`** (or `pip-vm set NAME hostrun on`, `install --hostrun`): starts `pip-vm-hostrun serve NAME`
  for the run and forwards its socket; inside the VM, `hostrun COMMAND` asks the host to run COMMAND, which a
  policy file (`~/.config/pip-vm/hostrun/NAME.policy`) allows, denies or asks you about; a command no rule
  matches is refused. `pip-vm run --hostrun-ask-unknown NAME ...` asks about those instead, and lets the
  program propose a policy (shown to you whole). Add `--ask-gui` to show approvals in a scrollable Tkinter popup
  rather than on the terminal; `--ask-gui` also implies `--hostrun-ask-unknown`. For example,
  `pip-vm run --ask-gui gopro-wifi -- --create-policy --iface IFACE`. `pip-vm info NAME --hostrun-policy`
  prints the policy. The package is in
  [`hostrun/`](hostrun/README.md). pip-vm depends on it and runs its server from its own environment
  (`python -m pip_vm_hostrun serve NAME`), so there is nothing else to install on the host, and the server is
  always the version your pip-vm needs (policies can use `regexp:` rules, which need hostrun 0.4 or later).
* **A policy shipped with the project.** A local project can keep a `hostrun.policy` in its directory. `install`
  (and `reinstall`) stores a copy of it, as it was then, beside the app, and **does not activate it**. Then:
  `pip-vm install-policy --show NAME` prints what would be installed and how it differs from the policy in
  effect; `pip-vm install-policy NAME` shows the same, asks, and installs it (mode 600; the old one is kept as
  `NAME.policy.old`; `--yes` skips the question when there is no terminal); `pip-vm policy NAME` prints the policy
  in effect now, with any edits you made. The stored copy is what is installed, never the project file as it is
  later, so what you looked at is what you get.

* The program runs in the guest as an unprivileged user. QEMU itself runs as you, not root.
* A **new machine is started for every run**, and everything the program writes to its disk is thrown
  away when it stops. Programs that need to keep state between runs cannot yet. (An app can be
  [kept warm](#keeping-a-vm-warm), which is the exception.)
* The guest has **no network** unless you pass `--net`: it cannot reach the internet, your LAN or your host.
* Your files are not visible to it. Pass data through standard input and output.
* `install` does have network access, to fetch the package.

### Fast startup using warm vms
Booting takes seconds, which is too slow for some uses, such as a keybinding. `install --keep-warm forever|TIME`
(or `pip-vm set NAME keep-warm forever|TIME|never`) keeps the app's VM running between runs, so a run is an ssh
into it. `TIME` is an idle time after which the VM stops: `90s`, `30m`, `2h`, `1d`.

* **It starts at the first run**, which waits for the boot as before; later runs do not. The VM is a detached
  process (`python -m pipvm.warm warm-serve NAME`), and its state is in the app's directory under `warm/`.
* **Same jail.** The disk is still a throwaway snapshot, the network is off unless the app has it, and hostrun
  and the display are forwarded per run as usual. What a run needs at QEMU level (network, memory, CPUs, shared
  directories, transport, QEMU flags) is the VM's *signature*: a run that needs a different one restarts it.
  A run with `--mount-cwd` gets a fresh VM, since that directory differs each time.
* **Not clean each run.** Processes and files a run leaves in the guest are there for the next one, and the
  snapshot overlay grows while it is up. `pip-vm run --fresh NAME` ignores the warm VM for one run, and
  `pip-vm stop NAME` stops it. `reinstall` and `uninstall` stop it first. It holds the app's memory (1 GB by
  default) while it is up.
* Runs that forward a socket (hostrun, the display) take turns, because they put it at the same path in the guest.
* `pip-vm info NAME` shows the setting and whether the VM is running.

## How it works
* The first install downloads Alpine's cloud image (checked against Alpine's published sha512) and runs a
  one-off VM that installs Python, pipx and ssh into it. The result is cached in `~/.cache/pipvm`, and
  every app is a small copy-on-write overlay on top of it, so adding an app does not copy the base.
* `install` boots the overlay with network access, runs `pipx install` as the unprivileged user, then
  powers the VM off cleanly so the package is on the disk.
* `run` boots the overlay with QEMU's `-snapshot` (writes are discarded), waits for ssh on a port
  forwarded on localhost, and runs the program over ssh. The ssh streams are yours, so output arrives as
  the program writes it, with standard output and error kept apart.
* Only a key pipvm generates (in `~/.cache/pipvm`) can log into the guest.

In one test run on this machine, preparing the base image took 26 seconds (plus the download), and
starting a VM and running `cowsay` took about 6 seconds.

## Requirements
Linux with KVM available to your user, `qemu-system-x86_64`, `qemu-img`, `xorriso`, and `ssh`. x86_64 only.
The first install needs the internet. `debugfs` (e2fsprogs), if present, is used to show the provisioning
log if preparing the image fails.

If you are using podman jails you need podman.

## Limits
* A VM protects your machine from the program. It does not protect the internet from the program when
  `--net` is on.
* Programs see only what you pass on standard input and output, their own `~/.config/<app>`, and any
  `--share` directories; windows go through a nested Xephyr, not your X server.
* QEMU and the Linux guest are themselves code that could have bugs; a VM is a stronger boundary than a
  container, not an absolute one.

## Development
```bash
pipx install --editable .
python3 -m unittest discover -s tests
```
