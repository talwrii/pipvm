# pip-vm-hostrun
Run commands **on the host** from inside a jail (a VM or a container), from Python or the command line. Outside a jail it just runs the command. Sudo-like rules, kept on the host, define which commands are allowed.

Designed for use with pip-vm, but any jail runner can use it.

Communication is done through one unix socket, with a policy file and your approval. Standard library only.

Outside a jail, `hostrun ls` just runs `ls`. Inside one, the same call goes to a server on
the host, which decides whether to run it. So a tool can be written once and work both ways.

    # in the jail (a tool, or the shell)
    hostrun podman ps
    python -c "from pip_vm_hostrun import output; print(output(['id', '-u']))"

    # on the host
    pip-vm-hostrun serve TOOL

## How it works

- **The socket is the identity.** `pip-vm-hostrun serve TOOL` listens on
  `$XDG_RUNTIME_DIR/pip-vm-hostrun/TOOL/hostrun.sock`, a directory of its own that is the only thing
  shared with that jail (pip-vm mounts it at `/run/hostrun`). One server per jail; its policy is
  `~/.config/pip-vm/hostrun/TOOL.policy`. The jail knows it is jailed because `HOSTRUN_SOCKET` is set
  to the socket's path. If it is set and there is no server, you get an error, never a silent local run.
- **Only an argv crosses.** A list of strings: no shell, no environment, no working directory.
  The command runs as you, with the server's environment. Output and the exit status stream back.
- **A policy decides**, first match wins, and a command that matches nothing is *asked about*:

        allow podman ps ...
        ask   sudo iw phy * set netns *
        deny  sudo ...

  Each word is an fnmatch glob for the argv word in that position (`*` never spans words), and a
  final `...` means "and anything after". `allow` needs at least one word, so it cannot be written
  as allow-everything by accident.
- **Terminals.** If the jailed caller's stdin, stdout or stderr is a terminal (and not captured), the
  command gets the server's terminal in that place, so `sudo` can prompt you and a full-screen program
  can draw. Run the server in the terminal you are working in (pip-vm does this for you). Otherwise
  output is piped back through the socket.
- **Asking** shows the exact argv, shell-quoted (unprintable characters spelled out), on the
  server's terminal: `[y]es once / [a]lways this exact command / [N]o`. `always` appends an exact
  rule to the policy file. `--approve-cmd COMMAND` asks by running your own command with the
  argv as its one argument (exit 0 = yes), for a popup or notification.
- **Limits:** request size, argument count, output (64 MiB) and a run time (`--timeout`, 300 s).
  The socket is mode 0600 in a 0700 directory; the server refuses a directory that is not yours
  and private. File descriptors sent over the socket are ignored.

## Python

    from pip_vm_hostrun import run, call, output, Denied, HostrunError

    run(["podman", "ps"], capture_output=True, text=True, check=True)   # like subprocess.run
    call(["sudo", "iw", "phy", "phy1", "set", "netns", "1234"])         # exit status; output passes through
    output(["id", "-u"])                                                # stdout as text; raises if it fails

`Denied` means the host said no. `HostrunError` covers everything else (no server, too long, timed out).

## What this is not

It is a narrow, audited doorway, not a sandbox. Whatever you allow runs with your full
privileges, so allow exact commands, not interpreters or `sh -c`.

pip-vm is the QEMU/podman jail runner this was written for. hostrun does not depend on it: any
jail that shares a directory and sets `HOSTRUN_SOCKET` to the socket inside it will work.

pip-vm: `pip-vm install --hostrun PKG` marks a tool as supporting hostrun. Every run of it (including
through its `~/.local/bin` shim) then starts `pip-vm-hostrun serve` in your terminal and stops it
afterwards. This needs pip-vm's podman backend.
