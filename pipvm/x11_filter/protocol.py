"""The parts of the X11 wire protocol the proxy needs: names, framing, sequence numbers, decoding.

Everything here is pure (bytes in, values out) so it can be tested without an X server.
"""
import struct

REQUESTS = {
    1: "CreateWindow", 2: "ChangeWindowAttributes", 3: "GetWindowAttributes", 4: "DestroyWindow",
    5: "DestroySubwindows", 6: "ChangeSaveSet", 7: "ReparentWindow", 8: "MapWindow",
    9: "MapSubwindows", 10: "UnmapWindow", 11: "UnmapSubwindows", 12: "ConfigureWindow",
    13: "CirculateWindow", 14: "GetGeometry", 15: "QueryTree", 16: "InternAtom",
    17: "GetAtomName", 18: "ChangeProperty", 19: "DeleteProperty", 20: "GetProperty",
    21: "ListProperties", 22: "SetSelectionOwner", 23: "GetSelectionOwner", 24: "ConvertSelection",
    25: "SendEvent", 26: "GrabPointer", 27: "UngrabPointer", 28: "GrabButton", 29: "UngrabButton",
    30: "ChangeActivePointerGrab", 31: "GrabKeyboard", 32: "UngrabKeyboard", 33: "GrabKey",
    34: "UngrabKey", 35: "AllowEvents", 36: "GrabServer", 37: "UngrabServer", 38: "QueryPointer",
    39: "GetMotionEvents", 40: "TranslateCoordinates", 41: "WarpPointer", 42: "SetInputFocus",
    43: "GetInputFocus", 44: "QueryKeymap", 45: "OpenFont", 46: "CloseFont", 47: "QueryFont",
    48: "QueryTextExtents", 49: "ListFonts", 50: "ListFontsWithInfo", 51: "SetFontPath",
    52: "GetFontPath", 53: "CreatePixmap", 54: "FreePixmap", 55: "CreateGC", 56: "ChangeGC",
    57: "CopyGC", 58: "SetDashes", 59: "SetClipRectangles", 60: "FreeGC", 61: "ClearArea",
    62: "CopyArea", 63: "CopyPlane", 64: "PolyPoint", 65: "PolyLine", 66: "PolySegment",
    67: "PolyRectangle", 68: "PolyArc", 69: "FillPoly", 70: "PolyFillRectangle",
    71: "PolyFillArc", 72: "PutImage", 73: "GetImage", 74: "PolyText8", 75: "PolyText16",
    76: "ImageText8", 77: "ImageText16", 78: "CreateColormap", 79: "FreeColormap",
    80: "CopyColormapAndFree", 81: "InstallColormap", 82: "UninstallColormap",
    83: "ListInstalledColormaps", 84: "AllocColor", 85: "AllocNamedColor", 86: "AllocColorCells",
    87: "AllocColorPlanes", 88: "FreeColors", 89: "StoreColors", 90: "StoreNamedColor",
    91: "QueryColors", 92: "LookupColor", 93: "CreateCursor", 94: "CreateGlyphCursor",
    95: "FreeCursor", 96: "RecolorCursor", 97: "QueryBestSize", 98: "QueryExtension",
    99: "ListExtensions", 100: "ChangeKeyboardMapping", 101: "GetKeyboardMapping",
    102: "ChangeKeyboardControl", 103: "GetKeyboardControl", 104: "Bell",
    105: "ChangePointerControl", 106: "GetPointerControl", 107: "SetScreenSaver",
    108: "GetScreenSaver", 109: "ChangeHosts", 110: "ListHosts", 111: "SetAccessControl",
    112: "SetCloseDownMode", 113: "KillClient", 114: "RotateProperties", 115: "ForceScreenSaver",
    116: "SetPointerMapping", 117: "GetPointerMapping", 118: "SetModifierMapping",
    119: "GetModifierMapping", 127: "NoOperation",
}

PREDEFINED_ATOMS = (
    "PRIMARY SECONDARY ARC ATOM BITMAP CARDINAL COLORMAP CURSOR CUT_BUFFER0 CUT_BUFFER1 "
    "CUT_BUFFER2 CUT_BUFFER3 CUT_BUFFER4 CUT_BUFFER5 CUT_BUFFER6 CUT_BUFFER7 DRAWABLE FONT "
    "INTEGER PIXMAP POINT RECTANGLE RESOURCE_MANAGER RGB_COLOR_MAP RGB_BEST_MAP RGB_BLUE_MAP "
    "RGB_DEFAULT_MAP RGB_GRAY_MAP RGB_GREEN_MAP RGB_RED_MAP STRING VISUALID WINDOW WM_COMMAND "
    "WM_HINTS WM_CLIENT_MACHINE WM_ICON_NAME WM_ICON_SIZE WM_NAME WM_NORMAL_HINTS "
    "WM_SIZE_HINTS WM_ZOOM_HINTS MIN_SPACE NORM_SPACE MAX_SPACE END_SPACE SUPERSCRIPT_X "
    "SUPERSCRIPT_Y SUBSCRIPT_X SUBSCRIPT_Y UNDERLINE_POSITION UNDERLINE_THICKNESS "
    "STRIKEOUT_ASCENT STRIKEOUT_DESCENT ITALIC_ANGLE X_HEIGHT QUAD_WIDTH WEIGHT POINT_SIZE "
    "RESOLUTION COPYRIGHT NOTICE FONT_NAME FAMILY_NAME FULL_NAME CAP_HEIGHT WM_CLASS "
    "WM_TRANSIENT_FOR").split()

BAD_ACCESS = 10
BIG_REQUESTS = "BIG-REQUESTS"
PROPERTY_MODES = {0: "Replace", 1: "Prepend", 2: "Append"}


class Wire:
    """Reads and writes integers in the byte order the client announced ('l' or 'B')."""

    def __init__(self, order):
        self.e = "<" if order in ("l", b"l", 0x6C) else ">"

    def u8(self, b, o):
        return b[o]

    def u16(self, b, o):
        return struct.unpack_from(self.e + "H", b, o)[0]

    def u32(self, b, o):
        return struct.unpack_from(self.e + "I", b, o)[0]

    def pack16(self, v):
        return struct.pack(self.e + "H", v & 0xFFFF)

    def pack32(self, v):
        return struct.pack(self.e + "I", v & 0xFFFFFFFF)


class Atoms:
    """atom number -> name, learned from InternAtom / GetAtomName replies."""

    def __init__(self):
        self.names = {i + 1: n for i, n in enumerate(PREDEFINED_ATOMS)}

    def learn(self, atom, name):
        if atom:
            self.names[atom] = name

    def name(self, atom):
        return self.names.get(atom, f"atom#{atom}")


def request_size(header, wire, bigreq):
    """Total request length in bytes, from its 4-byte header. None means 'the next 4 bytes say'."""
    units = wire.u16(header, 2)
    if units:
        return units * 4
    if bigreq:
        return None
    raise ValueError("request with length 0 but BIG-REQUESTS is not enabled")


def reply_size(header32, wire):
    """Total size of one server->client message from its first 32 bytes."""
    kind = header32[0] & 0x7F
    if header32[0] == 1 or kind == 35:        # reply, GenericEvent: extra length in 4-byte units
        return 32 + 4 * wire.u32(header32, 4)
    return 32


def has_sequence(first_byte):
    """Replies, errors and events carry a sequence number, except KeymapNotify (11)."""
    return (first_byte & 0x7F) != 11


class SequenceMap:
    """Keeps the client's request numbering straight when some requests are never forwarded.

    The client counts every request it sends; the real server only counts the ones we pass on.
    Server messages carry the server's count, so we translate them back to the client's.
    """

    def __init__(self):
        self.client = 0
        self.server = 0
        self.to_client = {}

    def next_client(self):
        self.client = (self.client + 1) & 0xFFFFFFFF
        return self.client

    def forwarded(self):
        self.server = (self.server + 1) & 0xFFFFFFFF
        self.to_client[self.server] = self.client
        self.to_client.pop((self.server - 70000) & 0xFFFFFFFF, None)

    def internal(self, client_number):
        """A request of our own (a barrier): it takes a server number but no client number.

        Events stamped with its number are reported to the client as the request it stands behind.
        """
        self.server = (self.server + 1) & 0xFFFFFFFF
        self.to_client[self.server] = client_number
        return self.server

    def full_server(self, low16):
        n = (self.server & ~0xFFFF) | low16
        return n - 0x10000 if n > self.server else n

    def client_number(self, low16):
        """The client's full sequence number for a server message carrying low16."""
        return self.to_client.get(self.full_server(low16) & 0xFFFFFFFF, self.client)


def make_error(wire, code, seq, bad_value=0, minor=0, major=0):
    return (bytes([0, code]) + wire.pack16(seq) + wire.pack32(bad_value)
            + wire.pack16(minor) + bytes([major]) + bytes(21))


def make_no_extension_reply(wire, seq):
    """A QueryExtension reply saying the extension is not present."""
    return bytes([1, 0]) + wire.pack16(seq) + wire.pack32(0) + bytes(24)


def extension_names(reply):
    """The extension names in a ListExtensions reply (LISTofSTR: a length byte, then that many bytes)."""
    names, at = [], 32
    for _ in range(reply[1]):
        size = reply[at]
        names.append(bytes(reply[at + 1:at + 1 + size]).decode("latin-1"))
        at += 1 + size
    return names


def make_extension_list_reply(wire, seq, names):
    """A ListExtensions reply naming only `names`."""
    data = b"".join(bytes([len(n)]) + n.encode("latin-1") for n in names)
    data += bytes(-len(data) % 4)
    return bytes([1, len(names)]) + wire.pack16(seq) + wire.pack32(len(data) // 4) + bytes(24) + data


def cstrings(data):
    return [p.decode("latin-1") for p in data.split(b"\0") if p]


def text(data, limit=60):
    s = data.decode("utf-8", "replace")
    return repr(s if len(s) <= limit else s[:limit] + "...")


def window_name(table, wid):
    name = table.get(wid)
    return f"0x{wid:x}" + (f" {name!r}" if name else "")
