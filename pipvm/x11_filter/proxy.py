"""The proxy: relay X11 between clients and the real server, blocking each request until approved."""
import asyncio
import os
import socket
import struct
import sys

from . import guard
from . import protocol as P
from . import windowclass
from .describe import Session, Shared, detail, note_property, request_name, summarise
from .xauth import COOKIE, find_cookie

SOCKET_DIR = "/tmp/.X11-unix"


def pad4(n):
    return (4 - n % 4) % 4


def parse_display(display):
    """':0' / ':0.1' / 'host:0' -> (host, number)."""
    host, _, rest = display.rpartition(":")
    return host, int(rest.split(".")[0])


async def connect_display(display):
    host, number = parse_display(display)
    if host in ("", "unix"):
        return await asyncio.open_unix_connection(f"{SOCKET_DIR}/X{number}")
    return await asyncio.open_connection(host, 6000 + number)


def peer_process(writer):
    """Name and pid of the process on the other end of a unix socket, or ''."""
    sock = writer.get_extra_info("socket")
    try:
        pid, _, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                         struct.calcsize("3i")))
        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        return f"{os.path.basename(argv[0].decode(errors='replace'))}", pid
    except (OSError, AttributeError, struct.error):
        return "", None


class Prompter:
    """Asks on the terminal, one question at a time, without blocking the event loop.

    The terminal is opened when the first question is asked, so a proxy whose rules cover
    everything works without one. With no terminal every question is answered "" (deny).
    """

    def __init__(self, tty="/dev/tty"):
        self.path, self.reader, self.writer, self.failed = tty, None, None, False
        self.lock = asyncio.Lock()

    def open(self):
        # One read/write text handle fails on a terminal ("not seekable"): use one of each.
        fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY)
        self.reader = os.fdopen(fd, "r", closefd=False)
        self.writer = os.fdopen(fd, "w", buffering=1, closefd=False)

    async def ask(self, text):
        def blocking():
            if self.reader is None:
                self.open()
            self.writer.write(text)
            self.writer.flush()
            return self.reader.readline()
        try:
            return await asyncio.get_running_loop().run_in_executor(None, blocking)
        except OSError as e:
            if not self.failed:
                self.failed = True
                print(f"x11-approve-proxy: no terminal to ask on ({e.strerror}): denying "
                      f"everything the rules do not cover", file=sys.stderr, flush=True)
            return ""


class Proxy:
    def __init__(self, display, rules, prompter=None, fail_new=False, verbose=False, own_only=False,
                 window_classes=()):
        """own_only: the guard decides (see guard.py). A request that names only the client's own resources is
        passed on; anything else is refused unless an allow rule for its tagged subject says otherwise.
        window_classes: with own_only, classes (WM_CLASS names, any case) of other programs' windows that the client
        may put its own windows in, and watch the resizes of: nothing else about them."""
        self.window_classes = {name.lower() for name in window_classes}
        self.display, self.rules, self.prompter = display, rules, prompter
        self.fail_new, self.verbose, self.own_only = fail_new, verbose, own_only
        self.refused = set()                   # (app, subject) already reported, so a loop does not flood the log
        self.shared = Shared()
        self.connections = 0
        _, number = parse_display(display)
        self.cookie = find_cookie(number)

    def log(self, message):
        print(f"x11-approve-proxy: {message}", file=sys.stderr, flush=True)

    # --- the decision -------------------------------------------------------------------

    async def trusted_windows(self, sess, op, req):
        """The foreign windows this request names, in a place where one is allowed, whose class is on the list. Asked
        of the server each time the request comes, so the answer is never older than the request."""
        found = set()
        try:
            candidates = guard.trust_candidates(sess.wire, op, req)
        except struct.error:
            return found
        for ident in candidates:
            if sess.ids.kind(ident) != "foreign":
                continue
            names = await windowclass.window_class(connect_display, self.display, self.cookie, ident)
            if names and any(name.lower() in self.window_classes for name in names):
                found.add(ident)
        return found

    def guarded(self, sess, op, req, subject):
        """own_only: the guard's verdict, then an `allow` rule for the tagged subject as the one way round it."""
        verdict = guard.check(sess.ids, sess.wire, self.shared.atoms, self.shared.extensions, op, req,
                              sess.pixmaps)
        if verdict.allowed:
            return True
        tagged = f"{subject}@{verdict.tag}"
        if self.rules.decide(tagged) == "allow":
            if self.verbose:
                self.log(f"allowed by rule: {tagged}")
            return True
        if (sess.app, tagged) not in self.refused or self.verbose:
            self.refused.add((sess.app, tagged))
            self.log(f"refused {tagged}: {verdict.reason} (allow it with a rule for {tagged})")
        return False

    async def approve(self, sess, subject, summary, number):
        verdict = self.rules.decide(subject)
        if verdict is None and self.fail_new:
            self.log(f"denied (no rule, --fail-new): {subject}")
            return False
        if verdict is None:
            async with self.prompter.lock:
                verdict = self.rules.decide(subject)     # another connection may have answered
                if verdict is None:
                    verdict = await self.prompt(sess, subject, summary, number)
        if self.verbose:
            self.log(f"{verdict}: {subject}")
        return verdict == "allow"

    def suggestions(self, subject):
        app, _, rest = subject.partition("/")
        request, colon, _ = rest.partition(":")
        # "any detail" only differs from the exact kind when the kind has a detail
        return [subject, f"{app}/{request}:*" if colon else subject, f"{app}/*"]

    async def prompt(self, sess, subject, summary, number):
        suggest = self.suggestions(subject)
        who = f"{sess.app} (pid {sess.pid})" if getattr(sess, "pid", None) else sess.app
        header = (f"\n── {who} · connection {sess.number} · request {number} ─────────────\n"
                  f"  {summary}\n  kind: {subject}\n")
        menu = ("  y / n        allow / deny this one request\n"
                "  a / d [N|PATTERN]  always allow / deny:  "
                + "   ".join(f"{i + 1}={s}" for i, s in enumerate(suggest))
                + "\n  l list rules   u undo newest rule\n> ")
        text = header + menu
        while True:
            line = await self.prompter.ask(text)
            if line == "":                                   # end of input: fail closed
                self.log("no input: denying")
                return "deny"
            command, _, argument = line.strip().partition(" ")
            command, argument = command.lower(), argument.strip()
            if command in ("y", "n"):
                return "allow" if command == "y" else "deny"
            if command in ("a", "d"):
                pattern = suggest[int(argument) - 1] if argument.isdigit() and 1 <= int(argument) <= 3 \
                    else (argument or suggest[0])
                self.rules.add("allow" if command == "a" else "deny", pattern)
                verdict = self.rules.decide(subject)
                if verdict:
                    return verdict
                self.rules.undo()
                text = f"  that pattern does not match {subject!r}; try again\n> "
            elif command == "l":
                text = "\n".join(self.rules.lines() or ["  (no rules)"]) + "\n> "
            elif command == "u":
                undone = self.rules.undo()
                text = f"  removed {undone}\n> " if undone else "  no rules\n> "
            else:
                text = menu

    # --- one connection -----------------------------------------------------------------

    async def handle(self, creader, cwriter):
        self.connections += 1
        number = self.connections
        try:
            await self._handle(creader, cwriter, number)
        except (asyncio.IncompleteReadError, ConnectionError, ValueError) as e:
            if self.verbose:
                self.log(f"connection {number} ended: {e!r}")
        finally:
            cwriter.close()

    async def _handle(self, cr, cw, number):
        first = await cr.readexactly(12)
        wire = P.Wire(first[0])
        name_len, data_len = wire.u16(first, 6), wire.u16(first, 8)
        rest = await cr.readexactly(name_len + pad4(name_len) + data_len + pad4(data_len))
        sr, sw = await connect_display(self.display)
        # Authenticate to the real server ourselves: the client never needs the real cookie.
        auth = self.cookie
        name = COOKIE if auth else b""
        setup = (first[:6] + wire.pack16(len(name)) + wire.pack16(len(auth or b"")) + first[10:12]
                 + name + bytes(pad4(len(name))) + (auth or b"") + bytes(pad4(len(auth or b""))))
        sw.write(setup)
        head = await sr.readexactly(8)
        body = await sr.readexactly(4 * wire.u16(head, 6))
        cw.write(head + body)
        if head[0] != 1:                                      # refused or wants more auth
            sw.close()
            return
        proc, pid = peer_process(cw)
        sess = Session(number, wire, self.shared, proc)
        sess.pid = pid
        if self.own_only:
            sess.ids = guard.parse_setup(wire, body)          # a ValueError ends the connection: fail closed
            sess.pixmaps = set()
            sess.ids.confined = bool(self.window_classes)     # given windows to draw in: it makes none of its own
        seq = P.SequenceMap()
        pending = {}                                          # client seq -> (kind, value)
        state = {"bigreq": False, "barriers": {}}
        tasks = [asyncio.ensure_future(self.client_to_server(cr, cw, sw, sess, wire, seq, pending, state)),
                 asyncio.ensure_future(self.server_to_client(sr, cw, sess, wire, seq, pending, state))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)   # either side hung up
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            sw.close()

    async def client_to_server(self, cr, cw, sw, sess, wire, seq, pending, state):
        try:
            while True:
                header = await cr.readexactly(4)
                size = P.request_size(header, wire, state["bigreq"])
                if size is None:                              # BIG-REQUESTS: real length follows
                    extra = await cr.readexactly(4)
                    size = wire.u32(extra, 0) * 4
                    body = await cr.readexactly(size - 8)
                    raw, req = header + extra + body, header + body
                else:
                    body = await cr.readexactly(size - 4)
                    raw = req = header + body
                op = req[0]
                cseq = seq.next_client()
                rname = request_name(sess, op, req)
                extra_detail = detail(sess, op, req)
                subject = f"{sess.app}/{rname}" + (f":{extra_detail}" if extra_detail else "")
                if self.own_only and self.window_classes:
                    sess.ids.trusted = await self.trusted_windows(sess, op, req)
                allowed = (self.guarded(sess, op, req, subject) if self.own_only
                           else await self.approve(sess, subject, summarise(sess, op, req), cseq))
                if allowed:
                    sw.write(raw)
                    seq.forwarded()
                    self.after_forward(sess, op, req, cseq, pending, state)
                elif self.own_only and op in guard.QUIET_REFUSALS:
                    pass                                      # no reply is owed, so send nothing (see guard.py)
                else:
                    if op == 98:                              # QueryExtension: "not present"
                        answer = P.make_no_extension_reply(wire, cseq & 0xFFFF)
                    else:
                        answer = P.make_error(wire, P.BAD_ACCESS, cseq & 0xFFFF,
                                              minor=req[1] if op >= 128 else 0, major=op)
                    # The client must see this after everything the server owes it for earlier
                    # requests. Ask the server something (GetInputFocus) and send the answer when
                    # that reply arrives: replies come back in order.
                    state["barriers"][seq.internal(cseq)] = answer
                    sw.write(struct.pack(wire.e + "BxH", 43, 1))
                await sw.drain()
        finally:
            sw.close()

    def after_forward(self, sess, op, req, cseq, pending, state):
        w = sess.wire
        if self.own_only:
            guard.note_forwarded(w, sess.pixmaps, op, req)
        if op == 16:
            pending[cseq] = ("intern", req[8:8 + w.u16(req, 4)].decode("latin-1"))
        elif op == 17:
            pending[cseq] = ("atomname", w.u32(req, 4))
        elif op == 98:
            pending[cseq] = ("extension", req[8:8 + w.u16(req, 4)].decode("latin-1"))
        elif op == 99 and self.own_only:
            pending[cseq] = ("extensions", None)
        elif op == 18:
            note_property(sess, req)
        elif op >= 128 and self.shared.extensions.get(op) == P.BIG_REQUESTS and req[1] == 0:
            state["bigreq"] = True

    async def server_to_client(self, sr, cw, sess, wire, seq, pending, state):
        try:
            while True:
                msg = bytearray(await sr.readexactly(32))
                size = P.reply_size(msg, wire)
                if size > 32:
                    msg += await sr.readexactly(size - 32)
                if msg[0] == 1 and seq.full_server(wire.u16(msg, 2)) in state["barriers"]:
                    cw.write(state["barriers"].pop(seq.full_server(wire.u16(msg, 2))))
                    await cw.drain()                          # our own reply: swallow it
                    continue
                cseq = None
                if P.has_sequence(msg[0]):
                    cseq = seq.client_number(wire.u16(msg, 2))
                    msg[2:4] = wire.pack16(cseq)
                if cseq is not None and msg[0] in (0, 1):
                    what = pending.pop(cseq, None)
                    if what and what[0] == "extensions" and msg[0] == 1:
                        # list only what the guard lets through: a client that is told an extension exists
                        # and then that it is "not present" may not cope (python-xlib does not)
                        msg = P.make_extension_list_reply(wire, cseq & 0xFFFF, [
                            name for name in P.extension_names(msg) if name in guard.EXTENSIONS])
                    self.learn(sess, wire, msg, what)
                cw.write(bytes(msg))
                await cw.drain()
        finally:
            cw.close()

    def learn(self, sess, wire, msg, what):
        if what is None or msg[0] != 1:
            return
        kind, value = what
        if kind == "intern":
            self.shared.atoms.learn(wire.u32(msg, 8), value)
        elif kind == "atomname":
            self.shared.atoms.learn(value, bytes(msg[32:32 + wire.u16(msg, 8)]).decode("latin-1"))
        elif kind == "extension" and msg[8]:
            self.shared.extensions[msg[9]] = value
