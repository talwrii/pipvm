"""The host side: listen on one jail's socket, decide each request, run what is allowed.

The socket is the jail's identity: one server per jail, and its policy file is named for
the jail. Nothing but the argv comes from the jail (no environment, no working directory):
the command runs with the server's own environment, as you.
"""
import base64
import difflib
import json
import os
import shlex
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import policy
from .common import (CHUNK, MAX_REQUEST, SOCKET_NAME, HostrunError, check_argv, display,
                     hostrun_dir, policy_path)

MAX_OUTPUT = 64 << 20  # bytes of output per command, then it is killed
MAX_POLICY = 200_000   # bytes of a proposed policy


def _isatty(fd):
    return os.isatty(fd)


def tty_approver(shown, argv, heading=None):
    """Ask on your terminal. Returns "once", "always" or "no". ARGV None means a policy is being proposed:
    SHOWN is then its whole text, and the only answers are yes and no."""
    text = "\n".join("    " + line for line in shown.splitlines())
    options = ("[y]es / [N]o: " if argv is None else "[y]es once / [a]lways this exact command / [N]o: ")
    with open("/dev/tty", "r+") as tty:
        tty.write(f"\nhostrun: {heading or 'the jail asks to run on the host:'}\n{text}\n{options}")
        tty.flush()
        answer = tty.readline().strip().lower()
    answers = {"y": "once", "yes": "once"} if argv is None else \
        {"y": "once", "yes": "once", "a": "always", "always": "always"}
    return answers.get(answer, "no")


def command_approver(command):
    """Approve by running your own command with the shown argv as its one argument (exit 0 = yes)."""
    base = shlex.split(command)

    def approve(shown, argv, heading=None):
        message = f"{heading}\n{shown}" if heading else shown
        return "once" if subprocess.run(base + [message]).returncode == 0 else "no"
    return approve


def gui_approver(shown, argv, heading=None):
    """Show the entire command or proposed policy in a scrollable Tk dialog; closing denies."""
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError as error:
        raise OSError(f"Tkinter is unavailable: {error}") from error
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise OSError(f"could not open approval dialog: {error}") from error
    answer = "no"
    try:
        root.title("Hostrun approval")
        width = min(1000, root.winfo_screenwidth() - 40)
        height = min(700, root.winfo_screenheight() - 80)
        root.geometry(f"{width}x{height}+{(root.winfo_screenwidth() - width) // 2}"
                      f"+{(root.winfo_screenheight() - height) // 2}")
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=heading or "The jail asks to run this command on the host:", wraplength=width - 40).pack(anchor="w", pady=(0, 8))
        content = ttk.Frame(frame)
        content.pack(fill="both", expand=True)
        text = tk.Text(content, wrap="none", font="TkFixedFont")
        vertical = ttk.Scrollbar(content, orient="vertical", command=text.yview)
        horizontal = ttk.Scrollbar(content, orient="horizontal", command=text.xview)
        text.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        text.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)
        text.insert("1.0", shown)
        text.configure(state="disabled")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(10, 0))

        def choose(value):
            nonlocal answer
            answer = value
            root.destroy()

        ttk.Button(buttons, text="Deny", command=lambda: choose("no")).pack(side="right")
        ttk.Button(buttons, text="Approve once" if argv is not None else "Replace policy",
                   command=lambda: choose("once")).pack(side="right", padx=(0, 8))
        root.bind("<Escape>", lambda event: choose("no"))
        root.mainloop()
    finally:
        try:
            root.destroy()
        except tk.TclError:  # the button already destroyed the window
            pass
    return answer


class Server:
    def __init__(self, name, *, approver=tty_approver, policy_file=None, timeout=300, directory=None,
                 ask_unknown=False, log=None):
        """ask_unknown: a command that matches no rule is asked about, and the jail may propose a policy. By
        default it is refused. log: called with a line about each refusal."""
        self.name = name
        self.ask_unknown = ask_unknown
        self._log = log or (lambda message: None)
        self.directory = Path(directory) if directory else hostrun_dir(name)
        self.policy_file = Path(policy_file) if policy_file else policy_path(name)
        self.approver = approver
        self.timeout = timeout
        self.sock = None
        self._ask_lock = threading.Lock()

    @property
    def socket_path(self):
        return self.directory / SOCKET_NAME

    def _rules(self):
        try:
            return policy.parse(self.policy_file.read_text())
        except FileNotFoundError:
            return []

    def _remember(self, argv):
        self.policy_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.policy_file, "a") as f:
            f.write(policy.exact_rule(argv) + "\n")

    def bind(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.directory.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise HostrunError(f"{self.directory} must be yours and private (mode 0700)")
        if self.socket_path.exists() or self.socket_path.is_symlink():
            probe = socket.socket(socket.AF_UNIX)
            try:
                probe.connect(str(self.socket_path))
            except OSError:           # nobody is listening: a stale file from a crash
                self.socket_path.unlink()
            else:
                raise HostrunError(f"a server is already running for {self.name}")
            finally:
                probe.close()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.socket_path))
        self.socket_path.chmod(0o600)
        self.sock.listen(8)

    def serve_forever(self):
        if self.sock is None:
            self.bind()
        listener = self.sock
        try:
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:      # closed from another thread, or a Ctrl-C shutdown
                    return
                threading.Thread(target=self.handle, args=(conn,), daemon=True).start()
        finally:
            self.close()

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        try:
            self.socket_path.unlink()
        except OSError:
            pass

    def handle(self, conn):
        send_lock = threading.Lock()
        try:
            with conn, conn.makefile("rwb") as f:
                def send(frame):
                    with send_lock:
                        f.write(json.dumps(frame).encode() + b"\n")
                        f.flush()
                try:
                    self._handle(f, send)
                except OSError:      # the jail went away mid-request
                    pass
                except HostrunError as e:
                    self._try(send, {"error": str(e)})
                except Exception as e:  # never take the server down for one request
                    self._try(send, {"error": f"server error: {type(e).__name__}"})
        except OSError:              # ...and closing the connection failed too: nothing to do
            pass

    @staticmethod
    def _try(send, frame):
        try:
            send(frame)
        except OSError:
            pass

    def _handle(self, f, send):
        line = f.readline(MAX_REQUEST + 1)
        if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
            raise HostrunError("request too large or incomplete")
        proposed = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError
            if request.get("op") == "propose-policy":
                proposed = request["text"]
                if not isinstance(proposed, str):
                    raise ValueError
            elif "op" in request:
                raise ValueError
            else:
                argv = check_argv(request["argv"])
                data = base64.b64decode(request["input"]) if request.get("input") is not None else None
                tty = request.get("tty", [False, False, False])
                if not (isinstance(tty, list) and len(tty) == 3 and all(isinstance(t, bool) for t in tty)):
                    raise ValueError
        except (ValueError, KeyError, TypeError):
            raise HostrunError("malformed request") from None
        if proposed is not None:
            self._propose_policy(proposed, send)
            return

        shown = display(argv)
        rule = policy.find(self._rules(), argv)
        action = rule.action if rule else ("ask" if self.ask_unknown else "deny")
        if action == "ask":
            with self._ask_lock:
                try:
                    answer = self.approver(shown, argv)
                except OSError as e:
                    raise HostrunError(f"could not ask for approval: {e}") from None
            if answer == "always":
                self._remember(argv)
            action = "allow" if answer in ("once", "always") else "deny"
        if action != "allow":
            if rule is None:
                self._log(f"hostrun: refused, no policy rule matches: {shown}")
                send({"denied": f"no policy rule matches: {shown} "
                                f"(only a host started with --ask-unknown asks about commands like this)"})
            else:
                self._log(f"hostrun: refused: {shown}")
                send({"denied": f"not allowed on the host: {shown}"})
            return
        self._execute(argv, data, send, tty)

    def _propose_policy(self, text, send):
        """The jail offers a policy. Only a host that asks about unknown commands listens. It shows you the
        whole text (and, if there is a policy already, what would change) and replaces the policy only if you
        say yes; the previous one is kept beside it as NAME.policy.old."""
        if not self.ask_unknown:
            self._log("hostrun: refused a proposed policy: this host was not started with --ask-unknown")
            send({"denied": "the host only accepts a proposed policy when it was started with --ask-unknown"})
            return
        if len(text) > MAX_POLICY or "\0" in text:
            raise HostrunError("the proposed policy is too large or has a NUL in it")
        rules = policy.parse(text)
        if not rules:
            raise HostrunError("the proposed policy has no rules")
        try:
            existing = self.policy_file.read_text()
        except FileNotFoundError:
            existing = None
        if existing == text:
            send({"policy": "unchanged", "path": str(self.policy_file)})
            return
        backup = self.policy_file.with_name(self.policy_file.name + ".old")
        heading = f"the jail proposes this policy for {self.name} ({len(rules)} rules):"
        shown = text.rstrip("\n")
        if existing is not None:
            changes = "\n".join(difflib.unified_diff(existing.splitlines(), text.splitlines(), "existing policy",
                                                     "proposed policy", lineterm="", n=2))
            heading = (f"the jail proposes this policy for {self.name} ({len(rules)} rules). It REPLACES "
                       f"{self.policy_file}; the old one is kept as {backup}:")
            shown += f"\n\n--- what changes ---\n{changes}"
        with self._ask_lock:
            try:
                answer = self.approver(shown, None, heading=heading)
            except OSError as e:
                raise HostrunError(f"could not ask for approval: {e}") from None
        if answer not in ("once", "always"):
            self._log("hostrun: the proposed policy was not accepted")
            send({"denied": "the policy was not accepted"})
            return
        self.policy_file.parent.mkdir(parents=True, exist_ok=True)
        if existing is not None:
            backup.write_text(existing)
            backup.chmod(0o600)
        temporary = self.policy_file.with_name(self.policy_file.name + ".tmp")
        temporary.write_text(text)
        temporary.chmod(0o600)
        os.replace(temporary, self.policy_file)
        send({"policy": "installed" if existing is None else "replaced", "path": str(self.policy_file)})

    def _stdio(self, tty, data):
        """(stdin, stdout, stderr) for the command.

        A stream the jailed caller has on a terminal is given OUR terminal, if we have one (the
        server runs in the terminal you started the tool from): so `sudo` can prompt you, and a
        full-screen program can draw. Anything else is piped back through the socket.
        """
        want = [bool(t) and _isatty(fd) for t, fd in zip(tty, (0, 1, 2))]
        if data is not None:
            want[0] = False
        stdin = None if want[0] else (subprocess.PIPE if data is not None else subprocess.DEVNULL)
        stdout = None if want[1] else subprocess.PIPE
        stderr = None if want[2] else subprocess.PIPE
        return stdin, stdout, stderr

    def _execute(self, argv, data, send, tty=(False, False, False)):
        # The policy has already judged `argv`, and it is run directly: no shell.
        stdin, stdout, stderr = self._stdio(tty, data)
        shared = None in (stdin, stdout, stderr)
        try:
            # With our terminal shared, the command stays in our session and process group, so it is
            # in the foreground of that terminal (otherwise reading it would stop it).
            proc = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr,
                                    start_new_session=not shared)
        except OSError as e:
            send({"error": f"cannot run {argv[0]!r}: {e.strerror}"})
            return
        total = [0]
        killed = threading.Event()

        def kill():
            killed.set()
            try:
                if shared:
                    proc.kill()
                else:
                    os.killpg(proc.pid, 9)
            except OSError:
                pass

        timer = threading.Timer(self.timeout, kill)
        timer.start()

        def pump(stream, key):
            while chunk := stream.read1(CHUNK):
                total[0] += len(chunk)
                if total[0] > MAX_OUTPUT:
                    kill()
                    return
                try:
                    send({key: base64.b64encode(chunk).decode()})
                except OSError:
                    kill()
                    return

        pumps = [threading.Thread(target=pump, args=(s, k))
                 for s, k in ((proc.stdout, "out"), (proc.stderr, "err")) if s is not None]
        for t in pumps:
            t.start()
        if data is not None:
            try:
                proc.stdin.write(data)
                proc.stdin.close()
            except OSError:
                pass
        for t in pumps:
            t.join()
        code = proc.wait()
        timer.cancel()
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                s.close()
        if killed.is_set():
            send({"error": "the command was stopped (timeout, output limit or disconnect)"})
        else:
            send({"exit": code})
