"""The guard: may this client make this request, judging by whose resources it names?

Every X11 resource (window, pixmap, GC, ...) has a 32-bit id, and a client can only *create* ids in the
range the server gave it at connection (resource-id-base and -mask). It can still *name* anyone's id, which is
what makes the protocol leaky: GetImage on another program's window, SendEvent to it, reading its properties,
grabbing the keyboard. The guard refuses a request unless every id it names is the client's own (or, where that is
harmless, the server's: the root window as the parent of a new window, a default colormap).

What it refuses, besides other people's resources:
  * keys: QueryKeymap, GrabKeyboard, SetInputFocus (a focused window reads everything typed), keyboard and
    pointer remapping, WarpPointer;
  * pixels: GetImage unless the drawable is one of the client's own pixmaps. A window's covered parts can hold
    other windows' pixels, so a window is not a safe source;
  * clipboard: the PRIMARY, SECONDARY and CLIPBOARD selections, and XdndSelection;
  * every extension that is not on a short list (so XTEST, RECORD, XInput2, Composite, RENDER and the rest are
    "not present"), and any core request the tables below do not name.

A refusal carries a *tag* (foreign, root, keys, window, clipboard, extension, server, unknown). The proxy turns
it into the rule subject `app/Request[:detail]@tag`, so an `allow` rule can make one exception on purpose
(for example `*/GetGeometry@foreign` to let a program read other windows' sizes).

Requests are named as in protocol.REQUESTS, and turned into opcodes once, here: a misspelt name is an error
when this module is imported. Pure functions on bytes: no X server is needed to test it. Assumes Xorg-style
ids: the server's own resources have none of the client bits set.
"""
import struct
from collections import namedtuple

from .protocol import REQUESTS

Verdict = namedtuple("Verdict", "allowed tag reason")
ALLOW = Verdict(True, "", "")

OPCODE = {name: number for number, name in REQUESTS.items()}


def opcodes(*names):
    return {OPCODE[name] for name in names}


# --- where things are in a request: the 32-bit arguments that follow the 4-byte header ------------------------
ARG1, ARG2, ARG3, ARG4 = 4, 8, 12, 16
MINOR_OPCODE = 1                       # the second byte of an extension request

# --- roles an id can play ----------------------------------------------------------------------------------------
OWN = "own"      # the client's own resource
NEW = "new"      # an id the client is creating: it must be in the client's range
REF = "ref"      # the client's own, the server's (root, default colormap) or 0 for none

# --- tags of a refusal -------------------------------------------------------------------------------------------
FOREIGN, ROOT, KEYS, WINDOW, CLIPBOARD, EXTENSION, SERVER, UNKNOWN = (
    "foreign", "root", "keys", "window", "clipboard", "extension", "server", "unknown")
ROOT_PROPERTY_EVENTS = "root-property-events"    # see ROOT_PROPERTY_EVENT_ONLY
TOPLEVEL = "toplevel"                            # a window of the screen, refused to a client that is confined

# --- requests the guard treats specially ---------------------------------------------------------------------------
GET_IMAGE, QUERY_EXTENSION, SEND_EVENT = OPCODE["GetImage"], OPCODE["QueryExtension"], OPCODE["SendEvent"]
CREATE_PIXMAP, FREE_PIXMAP = OPCODE["CreatePixmap"], OPCODE["FreePixmap"]
CHANGE_WINDOW_ATTRIBUTES = OPCODE["ChangeWindowAttributes"]
SELECTION_REQUESTS = {OPCODE["GetSelectionOwner"]: ARG1, OPCODE["SetSelectionOwner"]: ARG2,
                      OPCODE["ConvertSelection"]: ARG2}      # request -> where its selection atom is
POINTER_WINDOW, INPUT_FOCUS = 0, 1                           # SendEvent destinations that mean "whoever"

PROTECTED_SELECTIONS = {"PRIMARY", "SECONDARY", "CLIPBOARD", "XdndSelection"}

# --- extensions: name -> the minor opcodes allowed (None: all). Everything else is "not present". --------------
XKB_USE_EXTENSION, XKB_SELECT_EVENTS, XKB_GET_MAP, XKB_GET_NAMES = 0, 1, 8, 17    # the keymap, but not its state
EXTENSIONS = {"BIG-REQUESTS": None, "XC-MISC": None, "Generic Event Extension": None,
              "XKEYBOARD": {XKB_USE_EXTENSION, XKB_SELECT_EVENTS, XKB_GET_MAP, XKB_GET_NAMES}}
# XkbSelectEvents: libX11 calls it at start-up to hear when the keymap changes. That is harmless; the event kinds
# that report modifier state, key presses (AccessX) and indicators are not, so a request that touches any of those
# is refused. XKB_AFFECT_WHICH is the 16-bit mask of the event kinds a SelectEvents request changes.
XKB_AFFECT_WHICH = 6
XKB_NEW_KEYBOARD_NOTIFY, XKB_MAP_NOTIFY, XKB_NAMES_NOTIFY, XKB_COMPAT_MAP_NOTIFY = 1 << 0, 1 << 1, 1 << 6, 1 << 7
XKB_SAFE_EVENTS = XKB_NEW_KEYBOARD_NOTIFY | XKB_MAP_NOTIFY | XKB_NAMES_NOTIFY | XKB_COMPAT_MAP_NOTIFY

# --- always refused ------------------------------------------------------------------------------------------------
_DENIED = {
    "GrabKeyboard": (KEYS, "GrabKeyboard would route every key to this client"),
    "SetInputFocus": (KEYS, "SetInputFocus would route every key to this client"),
    "QueryKeymap": (KEYS, "QueryKeymap shows which keys are down"),
    "ChangeKeyboardMapping": (KEYS, "ChangeKeyboardMapping changes the keyboard for everyone"),
    "ChangeKeyboardControl": (KEYS, "ChangeKeyboardControl changes the keyboard for everyone"),
    "SetPointerMapping": (KEYS, "SetPointerMapping changes the buttons for everyone"),
    "SetModifierMapping": (KEYS, "SetModifierMapping changes the keyboard for everyone"),
    "WarpPointer": (SERVER, "WarpPointer moves the pointer for everyone"),
    "GrabServer": (SERVER, "GrabServer freezes the display for everyone"),
    "SetFontPath": (SERVER, "SetFontPath changes the server"),
    "ChangePointerControl": (SERVER, "ChangePointerControl changes the pointer for everyone"),
    "SetScreenSaver": (SERVER, "SetScreenSaver changes the server"),
    "ForceScreenSaver": (SERVER, "ForceScreenSaver changes the server"),
    "ChangeHosts": (SERVER, "ChangeHosts changes who may connect"),
    "ListHosts": (SERVER, "ListHosts shows who may connect"),
    "SetAccessControl": (SERVER, "SetAccessControl changes who may connect"),
}
DENIED = {OPCODE[name]: why for name, why in _DENIED.items()}
# Refused requests that get no reply, and that toolkits make as a matter of course (Tk moves the focus to another of
# its windows when one closes). An error for them makes Tk exit, so the proxy drops them without one: refused all
# the same, but the client carries on as if the window manager had ignored it.
QUIET_REFUSALS = opcodes("SetInputFocus", "WarpPointer")

# --- requests that name no resource and read nothing private ------------------------------------------------------
PLAIN = opcodes(
    "InternAtom", "GetAtomName", "UngrabPointer", "UngrabKeyboard", "AllowEvents", "UngrabServer",
    "GetInputFocus", "ListFonts", "ListFontsWithInfo", "GetFontPath", "ListExtensions",
    "GetKeyboardMapping", "GetKeyboardControl", "Bell", "GetPointerControl", "GetScreenSaver",
    "SetCloseDownMode", "GetPointerMapping", "GetModifierMapping", "NoOperation")

# --- requests that name resources: request -> [(where, role)] -------------------------------------------------------
DRAWING = ("PolyPoint", "PolyLine", "PolySegment", "PolyRectangle", "PolyArc", "FillPoly", "PolyFillRectangle",
           "PolyFillArc", "PutImage", "PolyText8", "PolyText16", "ImageText8", "ImageText16")   # drawable, gc
COLORMAP_USERS = ("AllocColor", "AllocNamedColor", "AllocColorCells", "AllocColorPlanes", "FreeColors",
                  "StoreColors", "StoreNamedColor", "QueryColors", "LookupColor")                # colormap
_FIELDS = {
    "CreateWindow": [(ARG1, NEW), (ARG2, REF)],                # the window, its parent (the root is fine)
    "ChangeWindowAttributes": [(ARG1, OWN)], "GetWindowAttributes": [(ARG1, OWN)],
    "DestroyWindow": [(ARG1, OWN)], "DestroySubwindows": [(ARG1, OWN)], "ChangeSaveSet": [(ARG1, OWN)],
    "ReparentWindow": [(ARG1, OWN), (ARG2, REF)],
    "MapWindow": [(ARG1, OWN)], "MapSubwindows": [(ARG1, OWN)], "UnmapWindow": [(ARG1, OWN)],
    "UnmapSubwindows": [(ARG1, OWN)], "ConfigureWindow": [(ARG1, OWN)], "CirculateWindow": [(ARG1, OWN)],
    "GetGeometry": [(ARG1, OWN)], "QueryTree": [(ARG1, OWN)],
    "ChangeProperty": [(ARG1, OWN)], "DeleteProperty": [(ARG1, OWN)], "GetProperty": [(ARG1, OWN)],
    "ListProperties": [(ARG1, OWN)], "RotateProperties": [(ARG1, OWN)],
    "SetSelectionOwner": [(ARG1, REF)], "ConvertSelection": [(ARG1, OWN)], "SendEvent": [(ARG1, OWN)],
    "GrabPointer": [(ARG1, OWN), (ARG3, REF), (ARG4, REF)],    # grab window, confine-to, cursor
    "GrabButton": [(ARG1, OWN), (ARG3, REF), (ARG4, REF)],
    "UngrabButton": [(ARG1, OWN)], "ChangeActivePointerGrab": [(ARG1, REF)],
    "GrabKey": [(ARG1, OWN)], "UngrabKey": [(ARG1, OWN)],
    "QueryPointer": [(ARG1, OWN)], "GetMotionEvents": [(ARG1, OWN)],
    "TranslateCoordinates": [(ARG1, REF), (ARG2, REF)],        # the root is fine; another program's window is not
    "OpenFont": [(ARG1, NEW)], "CloseFont": [(ARG1, OWN)], "QueryFont": [(ARG1, REF)],
    "QueryTextExtents": [(ARG1, REF)],
    "CreatePixmap": [(ARG1, NEW), (ARG2, REF)], "FreePixmap": [(ARG1, OWN)],
    "CreateGC": [(ARG1, NEW), (ARG2, REF)], "ChangeGC": [(ARG1, OWN)],
    "CopyGC": [(ARG1, OWN), (ARG2, OWN)], "SetDashes": [(ARG1, OWN)], "SetClipRectangles": [(ARG1, OWN)],
    "FreeGC": [(ARG1, OWN)],
    "ClearArea": [(ARG1, OWN)],
    "CopyArea": [(ARG1, OWN), (ARG2, OWN), (ARG3, OWN)],       # source, destination, gc
    "CopyPlane": [(ARG1, OWN), (ARG2, OWN), (ARG3, OWN)],
    "GetImage": [(ARG1, OWN)],
    "CreateColormap": [(ARG1, NEW), (ARG2, REF)], "FreeColormap": [(ARG1, OWN)],
    "CopyColormapAndFree": [(ARG1, NEW), (ARG2, REF)], "InstallColormap": [(ARG1, REF)],
    "UninstallColormap": [(ARG1, REF)], "ListInstalledColormaps": [(ARG1, OWN)],
    "CreateCursor": [(ARG1, NEW), (ARG2, OWN), (ARG3, REF)],   # the cursor, its source pixmap, its mask
    "CreateGlyphCursor": [(ARG1, NEW), (ARG2, REF), (ARG3, REF)],
    "FreeCursor": [(ARG1, OWN)], "RecolorCursor": [(ARG1, OWN)], "QueryBestSize": [(ARG1, REF)],
    "KillClient": [(ARG1, OWN)],
    **{name: [(ARG1, OWN), (ARG2, OWN)] for name in DRAWING},
    **{name: [(ARG1, REF)] for name in COLORMAP_USERS},
}
FIELDS = {OPCODE[name]: fields for name, fields in _FIELDS.items()}

# --- another program's window the client has been given leave to use (--allow-window-class) --------------------------
# The proxy decides which foreign windows these are: it asks the server for the window's WM_CLASS, and puts the id in
# ids.trusted for the length of one request when the class is on the client's list. Only two uses are then allowed:
# as the parent of a new window of the client's own (the way work-movie draws buttons on a video), and selecting the
# window's structure events (its resizes and its destruction) to keep those windows in place. Everything else about
# it stays refused as foreign: its pixels, its input, its properties, moving, mapping or destroying it.
TRUSTED_FIELDS = {(OPCODE["CreateWindow"], ARG2), (OPCODE["ChangeWindowAttributes"], ARG1)}
STRUCTURE_NOTIFY = 1 << 17


def trust_candidates(wire, op, req):
    """The ids this request names where a trusted window would be allowed: those the proxy should look up."""
    return [wire.u32(req, offset) for code, offset in TRUSTED_FIELDS if code == op]

# --- value lists: ids hidden in the "set these attributes" tail of a request --------------------------------------
ValueList = namedtuple("ValueList", "mask_at mask_bytes values_at roles")
# bits of the value masks (X11 protocol, CreateWindow / CreateGC / ConfigureWindow)
BACKGROUND_PIXMAP, BORDER_PIXMAP, WINDOW_COLORMAP, WINDOW_CURSOR = 0, 2, 13, 14
GC_TILE, GC_STIPPLE, GC_FONT, GC_CLIP_MASK = 10, 11, 14, 19
CONFIGURE_SIBLING = 5
WINDOW_EVENT_MASK = 11                      # the bit for "which events I want from this window"
PROPERTY_CHANGE_MASK = 1 << 22              # the event kind: a property of the window changed (its name, not its value)
WINDOW_VALUES = {BACKGROUND_PIXMAP: REF, BORDER_PIXMAP: REF, WINDOW_COLORMAP: REF, WINDOW_CURSOR: REF}
GC_VALUES = {GC_TILE: REF, GC_STIPPLE: REF, GC_FONT: REF, GC_CLIP_MASK: REF}
_VALUES = {
    "CreateWindow": ValueList(mask_at=28, mask_bytes=4, values_at=32, roles=WINDOW_VALUES),
    "ChangeWindowAttributes": ValueList(mask_at=ARG2, mask_bytes=4, values_at=ARG3, roles=WINDOW_VALUES),
    "CreateGC": ValueList(mask_at=ARG3, mask_bytes=4, values_at=ARG4, roles=GC_VALUES),
    "ChangeGC": ValueList(mask_at=ARG2, mask_bytes=4, values_at=ARG3, roles=GC_VALUES),
    "ConfigureWindow": ValueList(mask_at=ARG2, mask_bytes=2, values_at=ARG3, roles={CONFIGURE_SIBLING: OWN}),
}
VALUES = {OPCODE[name]: spec for name, spec in _VALUES.items()}

# --- the connection setup reply: where the id range and the screens are (offsets into its body) ------------------
SETUP_RESOURCE_ID_BASE, SETUP_RESOURCE_ID_MASK = 4, 8
SETUP_VENDOR_LENGTH, SETUP_SCREENS, SETUP_FORMATS, SETUP_VENDOR = 16, 20, 21, 32
FORMAT_SIZE, SCREEN_SIZE, SCREEN_DEPTH_COUNT = 8, 40, 39
DEPTH_SIZE, DEPTH_VISUAL_COUNT, VISUAL_SIZE = 8, 2, 24
ALL_BITS = 0xFFFFFFFF


class Ids:
    """A client's id range and the screens' root windows."""

    def __init__(self, base, mask, roots):
        if not base or base & mask:
            raise ValueError("this server gave the client no usable resource id range")
        self.base, self.mask, self.roots = base, mask, set(roots)
        self.trusted = set()      # other programs' windows this client may use in two ways (see TRUSTED_FIELDS)
        self.confined = False     # True: the client may make no top-level windows, only children of windows it may use

    def kind(self, ident):
        """none, own, root, server (another server-made resource) or foreign (someone else's)."""
        if ident == 0:
            return "none"
        if ident in self.roots:
            return "root"
        client_bits = ident & ~self.mask & ALL_BITS
        if client_bits == self.base:
            return "own"
        return "server" if client_bits == 0 else "foreign"


def parse_setup(wire, body):
    """The Ids from the body of a successful connection setup reply (the bytes after its 8-byte header)."""
    base, mask = wire.u32(body, SETUP_RESOURCE_ID_BASE), wire.u32(body, SETUP_RESOURCE_ID_MASK)
    vendor, screens, formats = wire.u16(body, SETUP_VENDOR_LENGTH), body[SETUP_SCREENS], body[SETUP_FORMATS]
    offset = SETUP_VENDOR + vendor + (-vendor) % 4 + FORMAT_SIZE * formats
    roots = []
    for _ in range(screens):
        roots.append(wire.u32(body, offset))                 # the root window is a screen's first field
        depths = body[offset + SCREEN_DEPTH_COUNT]
        offset += SCREEN_SIZE
        for _ in range(depths):
            offset += DEPTH_SIZE + VISUAL_SIZE * wire.u16(body, offset + DEPTH_VISUAL_COUNT)
    return Ids(base, mask, roots)


def refuse(tag, reason):
    return Verdict(False, tag, reason)


def judge(ids, role, ident, what):
    """None if `ident` may play `role`, else the refusal."""
    kind = ids.kind(ident)
    if role == REF:
        if kind in ("none", "own", "server", "root"):
            return None
        return refuse(FOREIGN, f"{what} 0x{ident:x} belongs to another program")
    if kind == "own":
        return None
    if role == NEW:
        return refuse(FOREIGN, f"0x{ident:x} is not in this client's id range")
    return refuse(ROOT if kind == "root" else FOREIGN,
                  f"{what} 0x{ident:x} is " + ("the root window" if kind == "root" else "not this client's own"))


def _makes_top_level_window(ids, wire, op, req):
    """A new window, or a moved one, whose parent is the root: a window of the screen, not one inside another."""
    if op == OPCODE["CreateWindow"]:
        return ids.kind(wire.u32(req, ARG2)) == "root"
    if op == OPCODE["ReparentWindow"]:
        return ids.kind(wire.u32(req, ARG2)) == "root"
    return False


def _trusted_use(wire, op, req):
    """None if this use of a trusted window is one of the two allowed, else the refusal."""
    if op == CHANGE_WINDOW_ATTRIBUTES and not (wire.u32(req, ARG2) == 1 << WINDOW_EVENT_MASK
                                              and not wire.u32(req, ARG3) & ~STRUCTURE_NOTIFY):
        return refuse(FOREIGN, "only structure events (resize, destroy) may be selected on this window")
    return None


def value_fields(wire, req, spec):
    """[(role, id)] for the id-valued entries of a value list."""
    mask = wire.u16(req, spec.mask_at) if spec.mask_bytes == 2 else wire.u32(req, spec.mask_at)
    found, position = [], 0
    for bit in range(32):
        if mask & (1 << bit):
            if bit in spec.roles:
                found.append((spec.roles[bit], wire.u32(req, spec.values_at + 4 * position)))
            position += 1
    return found


def check(ids, wire, atoms, extensions, op, req, pixmaps=()):
    """The verdict on one request. Malformed or unknown requests are refused. `pixmaps` are the client's own
    pixmap ids (see note_forwarded)."""
    try:
        return _check(ids, wire, atoms, extensions, op, req, pixmaps)
    except (struct.error, IndexError):
        return refuse(UNKNOWN, f"request {op} is too short to read")


def _check(ids, wire, atoms, extensions, op, req, pixmaps):
    if op >= 128:
        return _check_extension(wire, extensions, op, req)
    if op in DENIED:
        return refuse(*DENIED[op])
    if op == QUERY_EXTENSION:
        name = req[ARG2:ARG2 + wire.u16(req, ARG1)].decode("latin-1")
        return ALLOW if name in EXTENSIONS else refuse(EXTENSION, f"the extension {name} is not on the guard's list")
    if op == CHANGE_WINDOW_ATTRIBUTES and ids.kind(wire.u32(req, ARG1)) == "root" \
            and wire.u32(req, ARG2) == 1 << WINDOW_EVENT_MASK and not wire.u32(req, ARG3) & ~PROPERTY_CHANGE_MASK:
        # Tk does this at start-up. It reveals that *some* root property changed (not which value), so it gets a
        # tag of its own and a default exception; every other change to the root stays refused as "root".
        return refuse(ROOT_PROPERTY_EVENTS, "selecting property-change events on the root window")
    if op == SEND_EVENT and ids.kind(wire.u32(req, ARG1)) == "root" and _asks_wm_about_own_window(ids, wire, req):
        return ALLOW
    if op in PLAIN:
        return ALLOW
    if ids.confined and _makes_top_level_window(ids, wire, op, req):
        return refuse(TOPLEVEL, "this program may only draw inside windows it has been given, not make windows of "
                                "its own on the screen")
    if op not in FIELDS and op not in SELECTION_REQUESTS:
        return refuse(UNKNOWN, f"request {op} is not on the guard's list")
    # Whose resources come first. A refusal's tag is the reason an `allow` rule can relax, so the reasons that
    # follow (clipboard, screenshot) must only be reached once every id is the client's own: otherwise an
    # exception for the clipboard would also let through a conversion into another program's window.
    for offset, role in FIELDS.get(op, ()):
        ident = wire.u32(req, offset)
        if ident in ids.trusted and (op, offset) in TRUSTED_FIELDS:
            verdict = _trusted_use(wire, op, req)
        else:
            verdict = judge(ids, role, ident, "the resource")
        if verdict:
            return verdict
    if op in VALUES:
        for role, ident in value_fields(wire, req, VALUES[op]):
            verdict = judge(ids, role, ident, "a resource in the value list")
            if verdict:
                return verdict
    if op == GET_IMAGE and wire.u32(req, ARG1) not in pixmaps:
        return refuse(WINDOW, "GetImage is only for the client's own pixmaps: a window's covered parts can "
                              "hold other windows' pixels")
    if op in SELECTION_REQUESTS:
        selection = atoms.name(wire.u32(req, SELECTION_REQUESTS[op]))
        if selection in PROTECTED_SELECTIONS:
            return refuse(CLIPBOARD, f"the {selection} selection is the host's clipboard")
    return ALLOW


# ICCCM / EWMH: a client asks the window manager to do something to its own window by sending an event to the root:
# a synthetic UnmapNotify to withdraw it (Tk does this, and exits if refused), a ClientMessage such as _NET_WM_STATE
# to change it. Event type -> where in the event the window it is about sits.
SENT_EVENT = 12                       # the 32-byte event inside a SendEvent request
WM_REQUEST_WINDOW = {18: 8, 33: 4}    # UnmapNotify: its `window`; ClientMessage: its `window`


def _asks_wm_about_own_window(ids, wire, req):
    kind = req[SENT_EVENT] & 0x7F
    return (kind in WM_REQUEST_WINDOW and len(req) >= SENT_EVENT + 32
            and ids.kind(wire.u32(req, SENT_EVENT + WM_REQUEST_WINDOW[kind])) == "own")


def _check_extension(wire, extensions, op, req):
    name = extensions.get(op)
    if name not in EXTENSIONS:
        return refuse(EXTENSION, f"requests of {name or 'an unknown extension'} are not on the guard's list")
    allowed = EXTENSIONS[name]
    if allowed is not None and req[MINOR_OPCODE] not in allowed:
        return refuse(EXTENSION, f"{name} request {req[MINOR_OPCODE]} is not on the guard's list")
    if name == "XKEYBOARD" and req[MINOR_OPCODE] == XKB_SELECT_EVENTS \
            and wire.u16(req, XKB_AFFECT_WHICH) & ~XKB_SAFE_EVENTS:
        return refuse(KEYS, "XkbSelectEvents for state, indicator or AccessX events would report key activity")
    return ALLOW


def note_forwarded(wire, pixmaps, op, req):
    """Keep `pixmaps` (a set) in step with the pixmaps the client makes and frees. Call after a request is passed on."""
    try:
        if op == CREATE_PIXMAP:
            pixmaps.add(wire.u32(req, ARG1))
        elif op == FREE_PIXMAP:
            pixmaps.discard(wire.u32(req, ARG1))
    except struct.error:
        pass
