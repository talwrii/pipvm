"""Turn a request into the pieces a person decides on: a kind (for rules) and a readable summary."""
import struct

from .protocol import PROPERTY_MODES, REQUESTS, Atoms, cstrings, text


class Shared:
    """What every connection to one X server has in common."""

    def __init__(self):
        self.atoms = Atoms()
        self.extensions = {}            # major opcode -> extension name


class Session:
    """One client connection."""

    def __init__(self, number, wire, shared, proc=""):
        self.number, self.wire, self.shared, self.proc = number, wire, shared, proc
        self.pid = None
        self.hint = ""                  # an app name the client gave itself (WM_CLASS / title)
        self.windows = {}               # window id -> title

    @property
    def app(self):
        return self.proc or self.hint or "unknown"

    def win(self, wid):
        title = self.windows.get(wid)
        return f"0x{wid:x}" + (f" {title!r}" if title else "")


def request_name(sess, op, req):
    if op < 128:
        return REQUESTS.get(op, f"Opcode{op}")
    return f"{sess.shared.extensions.get(op, f'ext{op}')}.{req[1]}"


def detail(sess, op, req):
    """Part of the kind that rules can match on: a property, selection or extension name."""
    w, atoms = sess.wire, sess.shared.atoms
    try:
        if op in (18, 19, 20, 22, 24):
            return atoms.name(w.u32(req, 8))
        if op == 23:
            return atoms.name(w.u32(req, 4))
        if op == 98:
            return req[8:8 + w.u16(req, 4)].decode("latin-1")
    except (struct.error, IndexError):
        pass
    return ""


def note_property(sess, req):
    """Learn the app's name and window titles from ChangeProperty (only called once allowed)."""
    w = sess.wire
    try:
        window, prop = w.u32(req, 4), sess.shared.atoms.name(w.u32(req, 8))
        fmt, count = req[16], w.u32(req, 20)
        data = req[24:24 + count]
    except (struct.error, IndexError):
        return
    if fmt != 8:
        return
    if prop == "WM_CLASS":
        parts = cstrings(data)
        if parts:
            sess.hint = parts[1] if len(parts) > 1 else parts[0]
    elif prop in ("WM_NAME", "_NET_WM_NAME"):
        sess.windows[window] = data.decode("utf-8", "replace")
        sess.hint = sess.hint or sess.windows[window]


CONFIGURE_FIELDS = ("x", "y", "width", "height", "border", "sibling", "stack")


def summarise(sess, op, req):
    """Name plus decoded arguments, for the approval prompt. Never raises."""
    name = request_name(sess, op, req)
    try:
        args = _args(sess, op, req)
    except (struct.error, IndexError, UnicodeError):
        args = ""
    if args is None:
        args = f"{len(req)} bytes: {req[4:36].hex(' ')}{' ...' if len(req) > 36 else ''}"
    return f"{name}  {args}".rstrip()


def _args(sess, op, req):
    w, atoms, win = sess.wire, sess.shared.atoms, sess.win
    u16, u32 = w.u16, w.u32

    def s16(o):
        return struct.unpack_from(w.e + "h", req, o)[0]

    if op == 1:
        return (f"window={win(u32(req, 4))} parent={win(u32(req, 8))} at ({s16(12)},{s16(14)}) "
                f"size {u16(req, 16)}x{u16(req, 18)} depth={req[1]} class={u16(req, 22)}")
    if op in (3, 4, 5, 8, 9, 10, 11, 14, 15, 21, 38):
        return f"window={win(u32(req, 4))}"
    if op == 2:
        return f"window={win(u32(req, 4))} value-mask=0x{u32(req, 8):x}"
    if op == 7:
        return f"window={win(u32(req, 4))} new-parent={win(u32(req, 8))} at ({s16(12)},{s16(14)})"
    if op == 12:
        mask, offset, fields = u16(req, 8), 12, []
        for bit, field in enumerate(CONFIGURE_FIELDS):
            if mask & (1 << bit):
                value = u32(req, offset)
                fields.append(f"{field}={struct.unpack(w.e + 'i', struct.pack(w.e + 'I', value))[0]}"
                              if field in ("x", "y") else f"{field}={value}")
                offset += 4
        return f"window={win(u32(req, 4))} " + " ".join(fields)
    if op == 16:
        return f"name={text(req[8:8 + u16(req, 4)])}" + (" only-if-exists" if req[1] else "")
    if op == 17:
        return f"atom={atoms.name(u32(req, 4))}"
    if op == 18:
        fmt, count, ptype = req[16], u32(req, 20), atoms.name(u32(req, 12))
        if fmt == 8:
            shown = text(req[24:24 + count])
        elif fmt == 32:
            values = struct.unpack_from(w.e + f"{min(count, 6)}I", req, 24)
            shown = str([atoms.name(v) for v in values] if ptype == "ATOM" else list(values))
        else:
            shown = f"{count} items"
        return (f"window={win(u32(req, 4))} property={atoms.name(u32(req, 8))} type={ptype} "
                f"format={fmt} mode={PROPERTY_MODES.get(req[1], req[1])} data={shown}")
    if op in (19, 20):
        extra = f" delete={bool(req[1])}" if op == 20 else ""
        return f"window={win(u32(req, 4))} property={atoms.name(u32(req, 8))}{extra}"
    if op == 22:
        return f"selection={atoms.name(u32(req, 8))} owner={win(u32(req, 4))}"
    if op == 23:
        return f"selection={atoms.name(u32(req, 4))}"
    if op == 24:
        return (f"selection={atoms.name(u32(req, 8))} target={atoms.name(u32(req, 12))} "
                f"property={atoms.name(u32(req, 16))} requestor={win(u32(req, 4))}")
    if op == 25:
        return (f"destination={win(u32(req, 4))} event-type={req[12] & 0x7F} "
                f"propagate={bool(req[1])}")
    if op in (26, 31):
        return f"grab-window={win(u32(req, 4))}"
    if op == 33:
        return f"grab-window={win(u32(req, 4))} key={req[10]} modifiers=0x{u16(req, 8):x}"
    if op == 41:
        return f"src={win(u32(req, 4))} dst={win(u32(req, 8))} dx={s16(20)} dy={s16(22)}"
    if op == 42:
        return f"focus={win(u32(req, 4))}"
    if op == 45:
        return f"name={text(req[12:12 + u16(req, 8)])}"
    if op == 53:
        return f"size {u16(req, 12)}x{u16(req, 14)} depth={req[1]}"
    if op == 55:
        return f"drawable=0x{u32(req, 8):x}"
    if op == 62:
        return (f"from 0x{u32(req, 4):x} ({s16(16)},{s16(18)}) to 0x{u32(req, 8):x} "
                f"({s16(20)},{s16(22)}) size {u16(req, 24)}x{u16(req, 26)}")
    if op == 72:
        return f"drawable=0x{u32(req, 4):x} size {u16(req, 12)}x{u16(req, 14)} at ({s16(16)},{s16(18)})"
    if op == 73:
        return f"drawable=0x{u32(req, 4):x} area ({s16(8)},{s16(10)}) {u16(req, 12)}x{u16(req, 14)}"
    if op in (64, 65, 66, 67, 68, 69, 70, 71):
        return f"drawable=0x{u32(req, 4):x} ({len(req)} bytes of shapes)"
    if op == 98:
        return f"name={req[8:8 + u16(req, 4)].decode('latin-1')!r}"
    if op >= 128:
        return f"{len(req)} bytes: {req[4:36].hex(' ')}{' ...' if len(req) > 36 else ''}"
    return None if len(req) > 4 else ""
