"""Reading another window's WM_CLASS from the server: the bytes it sends and reads, against a scripted server."""
import asyncio
import struct
import unittest

from pipvm.x11_filter import windowclass


class Writer:
    def __init__(self):
        self.sent, self.closed = b"", False

    def write(self, data):
        self.sent += data

    def close(self):
        self.closed = True


def setup_reply(success=1, extra=b"\0" * 8):
    return struct.pack("<BxHHH", success, 11, 0, len(extra) // 4) + extra


def property_reply(value=b"", error=False, length=None):
    if error:
        return struct.pack("<BB", 0, 3) + bytes(30)                     # BadWindow
    padded = value + bytes(-len(value) % 4)
    return (struct.pack("<BBHIIII", 1, 8, 1, len(padded) // 4, 31 if value else 0, 0,
                        len(value) if length is None else length) + bytes(12) + padded)


def server(*messages, never=False):
    """A `connect` that gives a reader holding what the server would send, and a writer that notes what we sent."""
    reader, writer = asyncio.StreamReader(), Writer()
    for message in messages:
        reader.feed_data(message)
    if not never:
        reader.feed_eof()

    async def connect(display):
        connect.display = display
        return reader, writer
    connect.writer = writer
    return connect


class WindowClass(unittest.IsolatedAsyncioTestCase):
    async def ask(self, connect, cookie=None, timeout=2.0):
        return await windowclass.window_class(connect, ":9", cookie, 0x400001, timeout)

    async def test_the_instance_and_the_class_are_returned(self):
        connect = server(setup_reply(), property_reply(b"gopro-video\0mpv\0"))
        self.assertEqual(await self.ask(connect), ("gopro-video", "mpv"))
        self.assertEqual(connect.display, ":9")
        self.assertTrue(connect.writer.closed)

    async def test_what_is_sent_is_a_setup_and_one_getproperty_for_wm_class(self):
        connect = server(setup_reply(), property_reply(b"a\0b\0"))
        await self.ask(connect)
        sent = connect.writer.sent
        self.assertEqual(sent[:1], b"l")                                          # little endian
        request = sent[-24:]
        opcode, delete, length, window, prop, kind, offset, size = struct.unpack("<BBHIIIII", request)
        self.assertEqual((opcode, delete, length, window, prop, kind, offset), (20, 0, 6, 0x400001, 67, 31, 0))
        self.assertEqual(size, windowclass.LONGEST)

    async def test_the_cookie_is_sent_with_its_name(self):
        connect = server(setup_reply(), property_reply(b"a\0b\0"))
        await self.ask(connect, cookie=b"\x01" * 16)
        self.assertIn(windowclass.COOKIE, connect.writer.sent)
        self.assertIn(b"\x01" * 16, connect.writer.sent)

    async def test_no_window_no_property_a_refusal_or_nonsense_is_none(self):
        self.assertIsNone(await self.ask(server(setup_reply(), property_reply(error=True))))      # no such window
        self.assertIsNone(await self.ask(server(setup_reply(), property_reply(b""))))             # no WM_CLASS
        self.assertIsNone(await self.ask(server(setup_reply(success=0))))                          # setup refused
        self.assertIsNone(await self.ask(server(setup_reply())))                                   # hung up
        self.assertIsNone(await self.ask(server(setup_reply(), property_reply(b"\0\0"))))          # empty names

    async def test_a_server_that_does_not_answer_is_none_after_the_timeout(self):
        self.assertIsNone(await self.ask(server(never=True), timeout=0.05))

    async def test_a_connection_that_fails_is_none(self):
        async def connect(display):
            raise OSError("no server")
        self.assertIsNone(await self.ask(connect))


if __name__ == "__main__":
    unittest.main()
