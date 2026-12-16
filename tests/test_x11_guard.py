"""The guard's decisions, on hand-built requests: no X server involved."""
import struct
import unittest

from pipvm.x11_filter import guard
from pipvm.x11_filter.guard import (CLIPBOARD, EXTENSION, FOREIGN, KEYS, OPCODE, ROOT, SERVER, SETUP_VENDOR,
                                    UNKNOWN, WINDOW)
from pipvm.x11_filter.protocol import Atoms, Wire
from pipvm.x11_filter.rules import Rules

WIRE = Wire("l")
ROOT_ID = 0x1B5
MASK = 0x1FFFFF
MINE, THEIRS = 0x400000, 0x600000          # the resource-id bases of this client and of another one
SERVER_MADE = 0x20                          # e.g. the default colormap: no client bits set
IDS = guard.Ids(MINE, MASK, [ROOT_ID])
MY_WINDOW, MY_PIXMAP, MY_GC = MINE | 1, MINE | 2, MINE | 3
YOUR_WINDOW, YOUR_PIXMAP = THEIRS | 1, THEIRS | 2
LISTED_EXTENSION = 200                       # a major opcode the proxy has learnt for an extension


def request(name, *args, byte1=0, tail=b""):
    """A request of that name whose 32-bit arguments (from offset 4) are `args`."""
    body = b"".join(struct.pack("<I", arg) for arg in args) + tail
    body += bytes(-len(body) % 4)
    return struct.pack("<BBH", OPCODE[name], byte1, 1 + len(body) // 4) + body


def verdict(name, *args, pixmaps=(), atoms=None, extensions=None, **kw):
    req = request(name, *args, **kw)
    return guard.check(IDS, WIRE, atoms or Atoms(), extensions or {}, req[0], req, pixmaps)


class Setup(unittest.TestCase):
    def test_the_id_range_and_the_roots_are_read_from_the_setup_reply(self):
        vendor = b"Test Vendor"
        formats = struct.pack("<BBB5x", 24, 32, 32) * 2
        depth = struct.pack("<BxH4x", 24, 2) + bytes(24 * 2)
        screen = struct.pack("<IIIII", ROOT_ID, 0x20, 1, 0, 0) + struct.pack("<HHHHHH", 320, 200, 85, 53, 1, 1) \
            + struct.pack("<IBBBB", 0x21, 0, 0, 24, 1)
        root2 = struct.pack("<I", 0x2B5) + screen[4:]
        body = (struct.pack("<IIIIHHBB", 11, MINE, MASK, 256, len(vendor), 65535, 2, 2) + bytes(SETUP_VENDOR - 22)
                + vendor + bytes(-len(vendor) % 4) + formats + screen + depth + root2 + depth)
        ids = guard.parse_setup(WIRE, body)
        self.assertEqual((ids.base, ids.mask, ids.roots), (MINE, MASK, {ROOT_ID, 0x2B5}))

    def test_a_server_that_gives_no_usable_range_is_refused(self):
        for base in (0, MASK):
            with self.assertRaises(ValueError):
                guard.Ids(base, MASK, [])

    def test_kinds_of_ids(self):
        expected = {0: "none", ROOT_ID: "root", MY_WINDOW: "own", SERVER_MADE: "server", YOUR_WINDOW: "foreign"}
        for ident, kind in expected.items():
            self.assertEqual(IDS.kind(ident), kind, hex(ident))


class OwnResources(unittest.TestCase):
    def test_a_client_may_use_its_own_windows(self):
        for name in ("MapWindow", "DestroyWindow", "GetGeometry", "QueryTree", "GetWindowAttributes", "ClearArea"):
            with self.subTest(name):
                self.assertTrue(verdict(name, MY_WINDOW).allowed)

    def test_another_programs_window_is_refused_as_foreign(self):
        for name in ("MapWindow", "DestroyWindow", "GetGeometry", "ListProperties", "QueryPointer", "KillClient"):
            with self.subTest(name):
                self.assertEqual(verdict(name, YOUR_WINDOW)[1], FOREIGN)

    def test_the_root_window_is_refused_with_its_own_tag_so_a_rule_can_name_it(self):
        self.assertEqual(verdict("GetGeometry", ROOT_ID)[1:], (ROOT, "the resource 0x1b5 is the root window"))
        self.assertFalse(verdict("QueryTree", ROOT_ID).allowed)

    def test_properties_of_other_windows_are_refused_on_every_route(self):
        for name in ("ChangeProperty", "GetProperty", "DeleteProperty", "RotateProperties"):
            with self.subTest(name):
                self.assertFalse(verdict(name, YOUR_WINDOW, 1, 2).allowed)
                self.assertTrue(verdict(name, MY_WINDOW, 1, 2).allowed)


class Creating(unittest.TestCase):
    def test_a_window_needs_an_own_id_and_may_hang_off_the_root_or_its_own_windows(self):
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, ROOT_ID, tail=bytes(24)).allowed)
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, MY_WINDOW, tail=bytes(24)).allowed)
        self.assertFalse(verdict("CreateWindow", MY_WINDOW + 10, YOUR_WINDOW, tail=bytes(24)).allowed)
        self.assertFalse(verdict("CreateWindow", YOUR_WINDOW + 10, ROOT_ID, tail=bytes(24)).allowed)

    def test_reparenting_into_another_programs_window_is_refused(self):
        self.assertTrue(verdict("ReparentWindow", MY_WINDOW, ROOT_ID).allowed)
        self.assertFalse(verdict("ReparentWindow", MY_WINDOW, YOUR_WINDOW).allowed)
        self.assertFalse(verdict("ReparentWindow", YOUR_WINDOW, ROOT_ID).allowed)

    def test_pixmaps_and_gcs_may_use_the_root_to_say_which_screen(self):
        self.assertTrue(verdict("CreatePixmap", MY_PIXMAP, ROOT_ID).allowed)
        self.assertTrue(verdict("CreateGC", MY_GC, ROOT_ID, 0).allowed)
        self.assertFalse(verdict("CreatePixmap", MY_PIXMAP, YOUR_WINDOW).allowed)


class Pixels(unittest.TestCase):
    def test_getimage_is_only_for_the_clients_own_pixmaps(self):
        self.assertTrue(verdict("GetImage", MY_PIXMAP, pixmaps={MY_PIXMAP}).allowed)
        window = verdict("GetImage", MY_WINDOW, pixmaps={MY_PIXMAP})
        self.assertEqual(window[1], WINDOW)                     # its covered parts can hold other windows' pixels
        self.assertEqual(verdict("GetImage", ROOT_ID, pixmaps={MY_PIXMAP})[1], ROOT)
        self.assertEqual(verdict("GetImage", YOUR_PIXMAP, pixmaps={MY_PIXMAP})[1], FOREIGN)

    def test_pixmaps_are_tracked_as_they_are_made_and_freed(self):
        pixmaps = set()
        for name, args in (("CreatePixmap", (MY_PIXMAP, ROOT_ID)),):
            req = request(name, *args)
            guard.note_forwarded(WIRE, pixmaps, req[0], req)
        self.assertEqual(pixmaps, {MY_PIXMAP})
        free = request("FreePixmap", MY_PIXMAP)
        guard.note_forwarded(WIRE, pixmaps, free[0], free)
        self.assertEqual(pixmaps, set())
        guard.note_forwarded(WIRE, pixmaps, OPCODE["GetImage"], b"\x49")      # a short request does not raise

    def test_copying_from_another_programs_pixmap_or_window_is_refused(self):
        self.assertTrue(verdict("CopyArea", MY_PIXMAP, MY_WINDOW, MY_GC).allowed)
        for source in (YOUR_PIXMAP, YOUR_WINDOW, ROOT_ID):
            with self.subTest(source=hex(source)):
                self.assertFalse(verdict("CopyArea", source, MY_WINDOW, MY_GC).allowed)
                self.assertFalse(verdict("CopyPlane", source, MY_WINDOW, MY_GC).allowed)

    def test_drawing_on_the_root_or_on_another_programs_window_is_refused(self):
        for name in ("PolyLine", "PolyFillRectangle", "PutImage", "ImageText8"):
            with self.subTest(name):
                self.assertTrue(verdict(name, MY_WINDOW, MY_GC).allowed)
                self.assertEqual(verdict(name, ROOT_ID, MY_GC)[1], ROOT)
                self.assertEqual(verdict(name, YOUR_WINDOW, MY_GC)[1], FOREIGN)


class ValueLists(unittest.TestCase):
    """Ids hidden in a request's attribute list: a foreign pixmap as a tile or a background reads its pixels."""

    def gc(self, name, mask, *values):
        head = (MY_GC, ROOT_ID) if name == "CreateGC" else (MY_GC,)
        return verdict(name, *head, mask, *values)

    def test_a_gc_may_not_tile_with_another_programs_pixmap(self):
        tile = 1 << guard.GC_TILE
        self.assertFalse(self.gc("ChangeGC", tile, YOUR_PIXMAP).allowed)
        self.assertFalse(self.gc("CreateGC", tile, YOUR_PIXMAP).allowed)
        self.assertTrue(self.gc("ChangeGC", tile, MY_PIXMAP).allowed)
        self.assertTrue(self.gc("ChangeGC", tile, 0).allowed)

    def test_values_are_matched_to_their_bits_even_after_other_values(self):
        foreground, clip_mask = 1 << 2, 1 << guard.GC_CLIP_MASK
        self.assertFalse(self.gc("ChangeGC", foreground | clip_mask, 0xFF, YOUR_PIXMAP).allowed)
        self.assertTrue(self.gc("ChangeGC", foreground | clip_mask, YOUR_PIXMAP, MY_PIXMAP).allowed)   # a colour

    def test_a_window_may_not_use_another_programs_pixmap_as_its_background(self):
        mask = 1 << guard.BACKGROUND_PIXMAP
        self.assertFalse(verdict("ChangeWindowAttributes", MY_WINDOW, mask, YOUR_PIXMAP).allowed)
        self.assertTrue(verdict("ChangeWindowAttributes", MY_WINDOW, mask, MY_PIXMAP).allowed)
        self.assertTrue(verdict("ChangeWindowAttributes", MY_WINDOW, mask, 1).allowed)   # ParentRelative
        event_mask = 1 << 11
        self.assertTrue(verdict("ChangeWindowAttributes", MY_WINDOW, event_mask, YOUR_PIXMAP).allowed)

    def test_the_default_colormap_is_fine_another_programs_colormap_is_not(self):
        mask = 1 << guard.WINDOW_COLORMAP
        self.assertTrue(verdict("ChangeWindowAttributes", MY_WINDOW, mask, SERVER_MADE).allowed)
        self.assertFalse(verdict("ChangeWindowAttributes", MY_WINDOW, mask, THEIRS | 9).allowed)

    def test_restacking_against_another_programs_window_is_refused(self):
        x, sibling = 1 << 0, 1 << guard.CONFIGURE_SIBLING
        header = struct.pack("<BBHII", OPCODE["ConfigureWindow"], 0, 5, MY_WINDOW, x | sibling)
        for sibling_id, allowed in ((MY_WINDOW + 1, True), (YOUR_WINDOW, False)):
            req = header + struct.pack("<II", 10, sibling_id)
            self.assertEqual(guard.check(IDS, WIRE, Atoms(), {}, req[0], req).allowed, allowed)


class RootAttributes(unittest.TestCase):
    """Tk selects property-change events on the root at start-up; nothing else about the root may be changed."""

    def change(self, mask, value):
        return verdict("ChangeWindowAttributes", ROOT_ID, mask, value)

    def test_only_the_property_change_event_alone_gets_its_own_tag(self):
        events = 1 << guard.WINDOW_EVENT_MASK
        self.assertEqual(self.change(events, guard.PROPERTY_CHANGE_MASK)[1], guard.ROOT_PROPERTY_EVENTS)

    def test_anything_more_is_refused_as_plain_root(self):
        events = 1 << guard.WINDOW_EVENT_MASK
        key_press, substructure = 1 << 0, 1 << 19
        for value in (key_press, substructure, guard.PROPERTY_CHANGE_MASK | key_press):
            with self.subTest(events=hex(value)):
                self.assertEqual(self.change(events, value)[1], ROOT)
        background = 1 << guard.BACKGROUND_PIXMAP
        both = verdict("ChangeWindowAttributes", ROOT_ID, background | events, MY_PIXMAP, guard.PROPERTY_CHANGE_MASK)
        self.assertEqual(both[1], ROOT)
        self.assertEqual(self.change(1 << 9, 1)[1], ROOT)       # override-redirect

    def test_the_same_request_on_the_clients_own_window_is_just_allowed(self):
        events = 1 << guard.WINDOW_EVENT_MASK
        self.assertTrue(verdict("ChangeWindowAttributes", MY_WINDOW, events, guard.PROPERTY_CHANGE_MASK).allowed)


class TrustedWindows(unittest.TestCase):
    """A window of an allowed class (the proxy puts its id in ids.trusted) may be the parent of the client's own windows
    and have its structure events selected: those two uses, and nothing else."""

    def setUp(self):
        IDS.trusted = {YOUR_WINDOW}
        self.addCleanup(IDS.trusted.clear)

    def test_it_may_be_the_parent_of_a_window_of_the_clients_own(self):
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, YOUR_WINDOW, tail=bytes(24)).allowed)

    def test_the_client_still_cannot_make_a_window_with_a_foreign_id(self):
        self.assertFalse(verdict("CreateWindow", YOUR_WINDOW + 10, YOUR_WINDOW, tail=bytes(24)).allowed)

    def test_another_window_of_theirs_that_is_not_trusted_is_still_refused(self):
        self.assertFalse(verdict("CreateWindow", MY_WINDOW + 10, THEIRS | 9, tail=bytes(24)).allowed)

    def test_only_its_structure_events_may_be_selected(self):
        events = 1 << guard.WINDOW_EVENT_MASK
        self.assertTrue(verdict("ChangeWindowAttributes", YOUR_WINDOW, events, guard.STRUCTURE_NOTIFY).allowed)
        key_press, button_press, substructure = 1 << 0, 1 << 2, 1 << 19
        for wanted in (key_press, button_press, substructure, guard.STRUCTURE_NOTIFY | key_press):
            with self.subTest(events=hex(wanted)):
                refusal = verdict("ChangeWindowAttributes", YOUR_WINDOW, events, wanted)
                self.assertEqual((refusal.allowed, refusal.tag), (False, FOREIGN))

    def test_no_other_attribute_may_be_changed_with_it(self):
        events, background, override_redirect = 1 << guard.WINDOW_EVENT_MASK, 1 << 1, 1 << 9
        self.assertFalse(verdict("ChangeWindowAttributes", YOUR_WINDOW, override_redirect, 1).allowed)
        self.assertFalse(verdict("ChangeWindowAttributes", YOUR_WINDOW, background | events, 0xFF00,
                                 guard.STRUCTURE_NOTIFY).allowed)

    def test_everything_else_about_it_stays_refused(self):
        for name in ("MapWindow", "UnmapWindow", "DestroyWindow", "ConfigureWindow", "GetProperty", "ChangeProperty",
                     "DeleteProperty", "SendEvent", "GetImage", "ClearArea", "GrabButton", "QueryPointer"):
            with self.subTest(name):
                self.assertFalse(verdict(name, YOUR_WINDOW).allowed)
        self.assertFalse(verdict("ReparentWindow", MY_WINDOW, YOUR_WINDOW).allowed)    # making one, not moving one in
        self.assertFalse(verdict("ReparentWindow", YOUR_WINDOW, ROOT_ID).allowed)

    def test_the_proxy_is_told_which_ids_to_look_up(self):
        create = request("CreateWindow", MY_WINDOW + 10, YOUR_WINDOW, tail=bytes(24))
        change = request("ChangeWindowAttributes", YOUR_WINDOW, 0)
        self.assertEqual(guard.trust_candidates(WIRE, create[0], create), [YOUR_WINDOW])
        self.assertEqual(guard.trust_candidates(WIRE, change[0], change), [YOUR_WINDOW])
        for name in ("MapWindow", "GetImage", "ReparentWindow"):
            req = request(name, YOUR_WINDOW, ROOT_ID)
            self.assertEqual(guard.trust_candidates(WIRE, req[0], req), [], name)


class Confined(unittest.TestCase):
    """A client given windows to draw in (ids.confined) makes no windows of its own on the screen."""

    def setUp(self):
        IDS.confined, IDS.trusted = True, {YOUR_WINDOW}
        self.addCleanup(lambda: (setattr(IDS, "confined", False), IDS.trusted.clear()))

    def test_a_window_under_the_root_is_refused_with_its_own_tag(self):
        refusal = verdict("CreateWindow", MY_WINDOW + 10, ROOT_ID, tail=bytes(24))
        self.assertEqual((refusal.allowed, refusal.tag), (False, guard.TOPLEVEL))

    def test_moving_a_window_to_the_root_is_refused_too(self):
        self.assertEqual(verdict("ReparentWindow", MY_WINDOW, ROOT_ID).tag, guard.TOPLEVEL)

    def test_windows_inside_its_own_or_the_given_window_are_fine(self):
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, MY_WINDOW, tail=bytes(24)).allowed)
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, YOUR_WINDOW, tail=bytes(24)).allowed)

    def test_everything_else_is_as_before(self):
        self.assertTrue(verdict("CreatePixmap", MY_PIXMAP, ROOT_ID).allowed)
        self.assertTrue(verdict("MapWindow", MY_WINDOW).allowed)

    def test_an_unconfined_client_may_still_make_top_level_windows(self):
        IDS.confined = False
        self.assertTrue(verdict("CreateWindow", MY_WINDOW + 10, ROOT_ID, tail=bytes(24)).allowed)


class Keys(unittest.TestCase):
    def test_nothing_that_reads_or_steers_the_keyboard_is_allowed(self):
        for name in ("QueryKeymap", "GrabKeyboard", "SetInputFocus"):
            with self.subTest(name):
                self.assertEqual(verdict(name, MY_WINDOW)[1], KEYS)
        for name in ("ChangeKeyboardMapping", "ChangeKeyboardControl", "SetModifierMapping", "SetPointerMapping"):
            with self.subTest(name):
                self.assertEqual(verdict(name)[1], KEYS)

    def test_things_that_affect_everyone_else_are_refused(self):
        for name in ("WarpPointer", "GrabServer", "SetFontPath", "ChangeHosts", "ListHosts", "SetAccessControl",
                     "SetScreenSaver", "ForceScreenSaver", "ChangePointerControl"):
            with self.subTest(name):
                self.assertEqual(verdict(name)[1], SERVER)

    def test_passive_key_grabs_are_only_for_the_clients_own_windows(self):
        self.assertTrue(verdict("GrabKey", MY_WINDOW).allowed)
        self.assertFalse(verdict("GrabKey", ROOT_ID).allowed)          # a global hot key
        self.assertFalse(verdict("GrabKey", YOUR_WINDOW).allowed)

    def test_sending_events_needs_a_window_of_its_own(self):
        self.assertTrue(verdict("SendEvent", MY_WINDOW, 0).allowed)
        for whoever in (guard.POINTER_WINDOW, guard.INPUT_FOCUS):
            self.assertFalse(verdict("SendEvent", whoever, 0).allowed)
        self.assertFalse(verdict("SendEvent", YOUR_WINDOW, 0).allowed)
        self.assertFalse(verdict("SendEvent", ROOT_ID, 0).allowed)

    def test_asking_the_window_manager_about_its_own_window_through_the_root(self):
        def unmap(window):         # ICCCM withdraw: a synthetic UnmapNotify, sent to the root
            return struct.pack("<BBHII", 18, 0, 0, ROOT_ID, window) + bytes(20)

        def client_message(window):
            return struct.pack("<BBHII", 33, 32, 0, window, 1) + bytes(20)

        for event in (unmap(MY_WINDOW), client_message(MY_WINDOW)):
            self.assertTrue(verdict("SendEvent", ROOT_ID, 0, tail=event).allowed)
        for event in (unmap(YOUR_WINDOW), client_message(YOUR_WINDOW),
                      struct.pack("<BBHII", 2, 38, 0, 0, ROOT_ID) + bytes(20)):     # a fake key press
            self.assertFalse(verdict("SendEvent", ROOT_ID, 0, tail=event).allowed)


class Clipboard(unittest.TestCase):
    def setUp(self):
        self.atoms = Atoms()
        self.atoms.learn(500, "CLIPBOARD")
        self.atoms.learn(501, "MY_OWN_SELECTION")

    def test_the_hosts_selections_are_refused_whatever_the_request(self):
        primary = self.atoms.names and next(n for n, name in self.atoms.names.items() if name == "PRIMARY")
        for selection in (primary, 500):
            with self.subTest(selection=self.atoms.name(selection)):
                self.assertEqual(verdict("GetSelectionOwner", selection, atoms=self.atoms)[1], CLIPBOARD)
                self.assertEqual(verdict("SetSelectionOwner", MY_WINDOW, selection, atoms=self.atoms)[1], CLIPBOARD)
                self.assertEqual(verdict("ConvertSelection", MY_WINDOW, selection, 31, 0, atoms=self.atoms)[1],
                                 CLIPBOARD)

    def test_a_selection_of_the_programs_own_is_fine(self):
        self.assertTrue(verdict("SetSelectionOwner", MY_WINDOW, 501, atoms=self.atoms).allowed)
        self.assertTrue(verdict("ConvertSelection", MY_WINDOW, 501, 31, 0, atoms=self.atoms).allowed)

    def test_the_requestor_of_a_conversion_must_be_the_clients_own_window(self):
        self.assertFalse(verdict("ConvertSelection", YOUR_WINDOW, 501, 31, 0, atoms=self.atoms).allowed)

    def test_ownership_is_judged_before_the_clipboard_so_a_clipboard_exception_cannot_skip_it(self):
        """An allow rule for the clipboard tag must never let a conversion deliver into someone else's window."""
        primary = next(n for n, name in self.atoms.names.items() if name == "PRIMARY")
        for selection in (500, primary):
            with self.subTest(selection=self.atoms.name(selection)):
                for requestor, tag in ((YOUR_WINDOW, FOREIGN), (ROOT_ID, ROOT), (0, FOREIGN)):
                    got = verdict("ConvertSelection", requestor, selection, 31, 0, atoms=self.atoms)
                    self.assertEqual(got[1], tag, hex(requestor))
                self.assertEqual(verdict("ConvertSelection", MY_WINDOW, selection, 31, 0, atoms=self.atoms)[1],
                                 CLIPBOARD)

    def test_asking_who_owns_an_ordinary_selection_is_fine_the_clipboard_is_not(self):
        self.assertTrue(verdict("GetSelectionOwner", 501, atoms=self.atoms).allowed)
        self.assertEqual(verdict("GetSelectionOwner", 500, atoms=self.atoms)[1], CLIPBOARD)


class Extensions(unittest.TestCase):
    def query(self, name):
        data = name.encode()
        return verdict("QueryExtension", len(data), tail=data)

    def test_only_listed_extensions_are_present(self):
        for name in guard.EXTENSIONS:
            self.assertTrue(self.query(name).allowed, name)
        for name in ("XTEST", "RECORD", "XInputExtension", "Composite", "RENDER", "MIT-SHM", "DRI3", "XFIXES"):
            with self.subTest(name):
                self.assertEqual(self.query(name)[1], EXTENSION)

    def test_an_extension_request_is_judged_by_the_extension_and_its_minor_opcode(self):
        def ext_request(minor):
            return struct.pack("<BBH", LISTED_EXTENSION, minor, 1)
        for extensions, minor, allowed in (({LISTED_EXTENSION: "XKEYBOARD"}, guard.XKB_GET_MAP, True),
                                           ({LISTED_EXTENSION: "XKEYBOARD"}, guard.XKB_GET_NAMES, True),
                                           ({LISTED_EXTENSION: "XKEYBOARD"}, 4, False),      # GetState: modifier state
                                           ({LISTED_EXTENSION: "BIG-REQUESTS"}, 0, True),
                                           ({LISTED_EXTENSION: "XTEST"}, 2, False),
                                           ({}, 0, False)):
            req = ext_request(minor)
            with self.subTest(extensions=extensions, minor=minor):
                self.assertEqual(guard.check(IDS, WIRE, Atoms(), extensions, LISTED_EXTENSION, req).allowed, allowed)

    def test_xkb_select_events_is_allowed_for_keymap_changes_only(self):
        """libX11 selects keymap-change events at start-up; state, indicator and AccessX events report keys."""
        extensions = {LISTED_EXTENSION: "XKEYBOARD"}

        def select(affect):
            return struct.pack("<BBHHHHHHH", LISTED_EXTENSION, guard.XKB_SELECT_EVENTS, 3, 0x100, affect, 0, affect, 0, 0)

        def verdict_for(affect):
            return guard.check(IDS, WIRE, Atoms(), extensions, LISTED_EXTENSION, select(affect))

        self.assertTrue(verdict_for(guard.XKB_NEW_KEYBOARD_NOTIFY | guard.XKB_MAP_NOTIFY).allowed)
        self.assertTrue(verdict_for(guard.XKB_SAFE_EVENTS).allowed)
        state, indicator, access = 1 << 2, 1 << 4, 1 << 10
        for unsafe in (state, indicator, access, guard.XKB_MAP_NOTIFY | state):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(verdict_for(unsafe)[1], KEYS)


class Defaults(unittest.TestCase):
    def test_an_unknown_or_truncated_request_is_refused(self):
        self.assertEqual(guard.check(IDS, WIRE, Atoms(), {}, 120, struct.pack("<BBH", 120, 0, 1))[1], UNKNOWN)
        self.assertEqual(guard.check(IDS, WIRE, Atoms(), {}, OPCODE["GetGeometry"], b"\x0e\x00\x01")[1], UNKNOWN)

    def test_every_request_the_guard_names_exists(self):
        for table in (guard.DENIED, guard.PLAIN, guard.FIELDS, guard.VALUES):
            for op in table:
                self.assertIn(op, guard.REQUESTS)

    def test_a_request_is_never_both_always_refused_and_on_a_list_of_allowed_ones(self):
        self.assertFalse(set(guard.DENIED) & (set(guard.PLAIN) | set(guard.FIELDS)))
        self.assertFalse(set(guard.PLAIN) & set(guard.FIELDS))

    def test_geometry_of_other_windows_is_refused_with_tags_that_rules_can_name(self):
        self.assertEqual(verdict("GetGeometry", YOUR_WINDOW)[1], FOREIGN)
        self.assertEqual(verdict("TranslateCoordinates", MY_WINDOW, YOUR_WINDOW)[1], FOREIGN)
        self.assertTrue(verdict("TranslateCoordinates", MY_WINDOW, ROOT_ID).allowed)   # own window to root coordinates


class RuleDefaults(unittest.TestCase):
    def test_built_in_exceptions_come_after_saved_rules_and_are_never_saved(self):
        import json, tempfile
        from pathlib import Path
        path = Path(tempfile.mkdtemp()) / "rules.json"
        rules = Rules(path)
        rules.defaults = [("allow", "*/GetProperty:RESOURCE_MANAGER@root")]
        subject = "xterm/GetProperty:RESOURCE_MANAGER@root"
        self.assertEqual(rules.decide(subject), "allow")
        rules.add("deny", "xterm/GetProperty:*")               # the user's own rule wins
        self.assertEqual(rules.decide(subject), "deny")
        self.assertNotIn("RESOURCE_MANAGER", path.read_text())
        self.assertEqual(json.loads(path.read_text()), [["deny", "xterm/GetProperty:*"]])
        self.assertIsNone(Rules().decide("xterm/GetProperty:WM_NAME@root"))


if __name__ == "__main__":
    unittest.main()
