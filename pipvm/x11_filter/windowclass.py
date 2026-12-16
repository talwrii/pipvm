"""The WM_CLASS of a window of another program, read from the real server over a connection of our own.

The proxy sees one client's requests, and a request only names a window by id. To tell whether it names a window of an
allowed class, it asks the server itself: one short connection, one GetProperty, then it hangs up. The answer is read
at the moment of the request, so a window that is destroyed and whose id is later reused cannot keep an old answer."""
import asyncio
import struct

from .xauth import COOKIE

GET_PROPERTY, WM_CLASS, STRING = 20, 67, 31       # the request, and two predefined atoms
LONGEST = 64                                       # 32-bit units to ask for: a class is a few dozen bytes


def pad4(n):
    return (4 - n % 4) % 4


async def window_class(connect, display, cookie, window, timeout=2.0):
    """The instance name and the class of `window` as a tuple of strings, or None: it has none, it does not exist,
    or the server did not answer in time. `connect(display)` opens a stream pair to the real server."""
    try:
        return await asyncio.wait_for(_ask(connect, display, cookie, window), timeout)
    except (asyncio.TimeoutError, OSError, ValueError, asyncio.IncompleteReadError, struct.error):
        return None


async def _ask(connect, display, cookie, window):
    reader, writer = await connect(display)
    try:
        name, auth = (COOKIE, cookie) if cookie else (b"", b"")
        writer.write(b"l\0" + struct.pack("<HHHH", 11, 0, len(name), len(auth)) + b"\0\0"
                     + name + bytes(pad4(len(name))) + auth + bytes(pad4(len(auth))))
        head = await reader.readexactly(8)
        await reader.readexactly(4 * struct.unpack_from("<H", head, 6)[0])
        if head[0] != 1:                                       # refused, or it wants more authentication
            return None
        writer.write(struct.pack("<BBHIIIII", GET_PROPERTY, 0, 6, window, WM_CLASS, STRING, 0, LONGEST))
        reply = await reader.readexactly(32)
        if reply[0] != 1:                                      # an error: no such window
            return None
        extra = await reader.readexactly(4 * struct.unpack_from("<I", reply, 4)[0])
        length = struct.unpack_from("<I", reply, 16)[0]        # the value's length, in bytes for an 8-bit property
        names = [part.decode("latin-1") for part in extra[:length].split(b"\0") if part]
        return tuple(names) or None
    finally:
        writer.close()
