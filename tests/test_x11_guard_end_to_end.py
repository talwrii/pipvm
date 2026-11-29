"""--own-only against a real, invisible Xvfb server: two clients connect through the proxy and try things."""
import asyncio
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

from pipvm.x11_filter import guard
from pipvm.x11_filter import protocol as P
from pipvm.x11_filter.cli import (CLIPBOARD_READ_EXCEPTIONS, DEFAULT_EXCEPTIONS, GEOMETRY_EXCEPTIONS,
                                   PRIMARY_READ_EXCEPTIONS)
from pipvm.x11_filter.proxy import Proxy
from pipvm.x11_filter.rules import Rules

REAL = 86
BAD_ACCESS = P.BAD_ACCESS
ERROR, REPLY = 0, 1
ZPIXMAP, DEPTH = 2, 24
WM_NAME, STRING, RESOURCE_MANAGER = 39, 31, 23         # predefined atoms
OPCODE = guard.OPCODE


def message(name, byte1=0, *words, tail=b""):
    """A request: its opcode, byte1, its 32-bit words, then raw bytes (padded)."""
    body = b"".join(struct.pack("<I", word) for word in words) + tail
    body += bytes(-len(body) % 4)
    return struct.pack("<BBH", OPCODE[name], byte1, 1 + len(body) // 4) + body


class Client:
    def __init__(self, reader, writer, ids):
        self.reader, self.writer, self.ids = reader, writer, ids
        self.sent = 0
        self.counter = 0

    @property
    def root(self):
        return next(iter(self.ids.roots))

    def new_id(self):
        self.counter += 1
        return self.ids.base | self.counter


@unittest.skipUnless(shutil.which("Xvfb"), "needs Xvfb")
class OwnOnly(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.xvfb = subprocess.Popen(["Xvfb", f":{REAL}", "-ac", "-nolisten", "tcp", "-screen", "0", "320x200x24"],
                                    stderr=subprocess.DEVNULL)
        for _ in range(50):
            if os.path.exists(f"/tmp/.X11-unix/X{REAL}"):
                break
            time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.xvfb.terminate()
        cls.xvfb.wait()

    async def start(self, exceptions=()):
        self.tmp = tempfile.mkdtemp()
        rules = Rules()
        rules.defaults = list(exceptions)
        self.proxy = Proxy(f":{REAL}", rules, None, False, False, own_only=True)
        self.path = os.path.join(self.tmp, "X")
        self.server = await asyncio.start_unix_server(self.proxy.handle, path=self.path)
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def client(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        writer.write(struct.pack("<BxHHHHxx", 0x6C, 11, 0, 0, 0))
        head = await reader.readexactly(8)
        body = await reader.readexactly(4 * struct.unpack_from("<H", head, 6)[0])
        self.assertEqual(head[0], 1, "setup was refused")
        self.addAsyncCleanup(lambda: writer.close())
        return Client(reader, writer, guard.parse_setup(P.Wire("l"), body))

    async def call(self, client, request):
        """Send a request, then a GetInputFocus as a marker; return the errors and replies that came
        back before the marker's reply, as (ERROR|REPLY, code or byte1, whole message)."""
        client.writer.write(request + message("GetInputFocus"))
        client.sent += 2
        wire, seen = P.Wire("l"), []
        while True:
            head = bytearray(await client.reader.readexactly(32))
            size = P.reply_size(head, wire)
            if size > 32:
                head += await client.reader.readexactly(size - 32)
            kind = head[0] & 0x7F
            if kind == REPLY and wire.u16(head, 2) == client.sent & 0xFFFF:
                return seen
            if kind in (ERROR, REPLY):
                seen.append((kind, head[1], bytes(head)))

    async def refused(self, client, request):
        seen = await self.call(client, request)
        return [(kind, code) for kind, code, _ in seen] == [(ERROR, BAD_ACCESS)]

    async def window(self, client, size=10):
        wid = client.new_id()
        request = struct.pack("<BBHIIhhHHHHII", OPCODE["CreateWindow"], 0, 8, wid, client.root, 0, 0, size, size, 0,
                              1, 0, 0)
        self.assertEqual(await self.call(client, request), [])
        return wid

    async def pixmap(self, client):
        pid = client.new_id()
        request = message("CreatePixmap", DEPTH, pid, client.root, tail=struct.pack("<HH", 4, 4))
        self.assertEqual(await self.call(client, request), [])
        return pid

    @staticmethod
    def get_image(drawable):
        return message("GetImage", ZPIXMAP, drawable, tail=struct.pack("<hhHHI", 0, 0, 4, 4, 0xFFFFFFFF))

    @staticmethod
    def get_property(window, atom):
        return message("GetProperty", 0, window, atom, 0, tail=struct.pack("<II", 0, 16))

    @staticmethod
    def change_property(window, atom, text):
        data = text.encode()
        return message("ChangeProperty", 0, window, atom, STRING, tail=struct.pack("<B3xI", 8, len(data)) + data)

    async def test_a_client_can_use_its_own_windows_and_pixmaps(self):
        await self.start()
        a = await self.client()
        window = await self.window(a)
        self.assertEqual(await self.call(a, message("MapWindow", 0, window)), [])
        self.assertEqual(await self.call(a, self.change_property(window, WM_NAME, "mine")), [])
        reply = await self.call(a, message("GetGeometry", 0, window))
        self.assertEqual([(kind, code) for kind, code, _ in reply], [(REPLY, DEPTH)])
        pixmap = await self.pixmap(a)
        image = await self.call(a, self.get_image(pixmap))
        self.assertEqual([kind for kind, _, _ in image], [REPLY])      # its own pixmap may be read

    async def test_screenshots_are_refused_of_the_root_and_of_its_own_windows(self):
        await self.start()
        a = await self.client()
        window = await self.window(a)
        await self.call(a, message("MapWindow", 0, window))
        self.assertTrue(await self.refused(a, self.get_image(a.root)))
        self.assertTrue(await self.refused(a, self.get_image(window)))      # covered parts can show other windows
        gc = a.new_id()
        self.assertEqual(await self.call(a, message("CreateGC", 0, gc, window, 0)), [])
        pixmap = await self.pixmap(a)
        copy = message("CopyArea", 0, a.root, pixmap, gc, tail=struct.pack("<hhhhHH", 0, 0, 0, 0, 4, 4))
        self.assertTrue(await self.refused(a, copy))                         # root pixels copied into its own pixmap

    async def test_keys_are_not_readable(self):
        await self.start()
        a = await self.client()
        window = await self.window(a)
        for request in (message("QueryKeymap"), message("GrabKeyboard", 0, window, 0, 0),
                        message("SetInputFocus", 1, window, 0)):
            self.assertTrue(await self.refused(a, request), request[:1])

    async def test_another_clients_window_is_out_of_reach_and_stays_untouched(self):
        await self.start()
        a, b = await self.client(), await self.client()
        theirs = await self.window(b)
        self.assertTrue(await self.refused(a, self.change_property(theirs, WM_NAME, "pwned")))
        self.assertTrue(await self.refused(a, self.get_property(theirs, WM_NAME)))
        self.assertTrue(await self.refused(a, message("GetGeometry", 0, theirs)))
        self.assertTrue(await self.refused(a, message("DestroyWindow", 0, theirs)))
        self.assertTrue(await self.refused(a, message("SendEvent", 0, theirs, 0, tail=bytes(32))))
        seen = await self.call(b, self.get_property(theirs, WM_NAME))       # b's window was never touched
        self.assertEqual(struct.unpack_from("<I", seen[0][2], 16)[0], 0)

    async def test_the_root_windows_geometry_and_children_are_refused_by_default(self):
        await self.start()
        a, b = await self.client(), await self.client()
        await self.window(b)
        self.assertTrue(await self.refused(a, message("GetGeometry", 0, a.root)))
        self.assertTrue(await self.refused(a, message("QueryTree", 0, a.root)))

    async def test_the_geometry_exception_shows_other_windows_sizes_and_nothing_else(self):
        await self.start(DEFAULT_EXCEPTIONS + GEOMETRY_EXCEPTIONS)
        a, b = await self.client(), await self.client()
        theirs = await self.window(b, size=37)
        tree = await self.call(a, message("QueryTree", 0, a.root))
        self.assertEqual([kind for kind, _, _ in tree], [REPLY])
        self.assertIn(struct.pack("<I", theirs), tree[0][2])                 # it can now find b's window
        geometry = await self.call(a, message("GetGeometry", 0, theirs))
        self.assertEqual(struct.unpack_from("<HH", geometry[0][2], 16), (37, 37))
        self.assertTrue(await self.refused(a, self.get_property(theirs, WM_NAME)))     # but not what it holds
        self.assertTrue(await self.refused(a, self.get_image(theirs)))
        self.assertTrue(await self.refused(a, message("SendEvent", 0, theirs, 0, tail=bytes(32))))

    async def test_the_default_exception_lets_xlib_read_the_resource_manager_and_nothing_more_of_the_root(self):
        await self.start(DEFAULT_EXCEPTIONS)
        a = await self.client()
        reply = await self.call(a, self.get_property(a.root, RESOURCE_MANAGER))
        self.assertEqual([kind for kind, _, _ in reply], [REPLY])
        self.assertTrue(await self.refused(a, self.get_property(a.root, WM_NAME)))

    async def test_the_default_exceptions_cover_the_root_windows_size_and_attributes_but_not_its_children(self):
        await self.start(DEFAULT_EXCEPTIONS)
        a, b = await self.client(), await self.client()
        theirs = await self.window(b)
        for request in (message("GetGeometry", 0, a.root), message("GetWindowAttributes", 0, a.root)):
            reply = await self.call(a, request)
            self.assertEqual([kind for kind, _, _ in reply], [REPLY])
        self.assertTrue(await self.refused(a, message("QueryTree", 0, a.root)))           # who is on the screen
        self.assertTrue(await self.refused(a, message("GetGeometry", 0, theirs)))
        self.assertTrue(await self.refused(a, message("GetWindowAttributes", 0, theirs)))

    async def atom(self, client, name):
        data = name.encode()
        reply = await self.call(client, message("InternAtom", 0, tail=struct.pack("<H2x", len(data)) + data))
        return struct.unpack_from("<I", reply[0][2], 8)[0]

    async def test_reading_the_clipboard_is_refused_unless_that_exception_is_given(self):
        await self.start(DEFAULT_EXCEPTIONS)
        a = await self.client()
        window, clipboard = await self.window(a), await self.atom(a, "CLIPBOARD")
        convert = message("ConvertSelection", 0, window, clipboard, STRING, WM_NAME, 0)
        self.assertTrue(await self.refused(a, convert))

    async def test_the_clipboard_exception_lets_a_program_read_but_never_write_it(self):
        await self.start(DEFAULT_EXCEPTIONS + CLIPBOARD_READ_EXCEPTIONS)
        a = await self.client()
        window, clipboard = await self.window(a), await self.atom(a, "CLIPBOARD")
        primary = next(n for n, name in P.Atoms().names.items() if name == "PRIMARY")
        self.assertEqual(await self.call(a, message("ConvertSelection", 0, window, clipboard, STRING, WM_NAME, 0)), [])
        self.assertTrue(await self.refused(a, message("SetSelectionOwner", 0, window, clipboard, 0)))
        self.assertTrue(await self.refused(a, message("ConvertSelection", 0, window, primary, STRING, WM_NAME, 0)))
        self.assertTrue(await self.refused(a, message("SetSelectionOwner", 0, window, primary, 0)))

    async def test_the_primary_exception_is_separate_from_the_clipboard_one(self):
        await self.start(DEFAULT_EXCEPTIONS + PRIMARY_READ_EXCEPTIONS)
        a = await self.client()
        window, clipboard = await self.window(a), await self.atom(a, "CLIPBOARD")
        primary = next(n for n, name in P.Atoms().names.items() if name == "PRIMARY")
        self.assertEqual(await self.call(a, message("ConvertSelection", 0, window, primary, STRING, WM_NAME, 0)), [])
        self.assertTrue(await self.refused(a, message("ConvertSelection", 0, window, clipboard, STRING, WM_NAME, 0)))

    async def test_a_conversion_cannot_ask_for_the_answer_in_another_programs_window(self):
        await self.start(DEFAULT_EXCEPTIONS + CLIPBOARD_READ_EXCEPTIONS)
        a, b = await self.client(), await self.client()
        theirs, clipboard = await self.window(b), await self.atom(a, "CLIPBOARD")
        self.assertTrue(await self.refused(a, message("ConvertSelection", 0, theirs, clipboard, STRING, WM_NAME, 0)))

    async def test_extensions_are_present_only_when_listed(self):
        await self.start()
        a = await self.client()

        def query(name):
            data = name.encode()
            return message("QueryExtension", 0, len(data), tail=data)

        present = {}
        for name in ("BIG-REQUESTS", "XTEST", "RECORD"):
            reply = await self.call(a, query(name))
            present[name] = reply[0][2][8]
        self.assertEqual(present, {"BIG-REQUESTS": 1, "XTEST": 0, "RECORD": 0})

    async def test_a_refusal_is_the_only_thing_the_server_never_hears_of(self):
        """The client's later requests still work after a refusal: sequence numbers stay in step."""
        await self.start()
        a = await self.client()
        window = await self.window(a)
        self.assertTrue(await self.refused(a, message("QueryKeymap")))
        self.assertTrue(await self.refused(a, self.get_image(a.root)))
        reply = await self.call(a, message("GetGeometry", 0, window))
        self.assertEqual([kind for kind, _, _ in reply], [REPLY])


if __name__ == "__main__":
    unittest.main()
