"""Find the MIT-MAGIC-COOKIE-1 for a display in an Xauthority file."""
import os
import socket
import struct
from pathlib import Path

FAMILY_LOCAL, FAMILY_WILD = 256, 65535
COOKIE = b"MIT-MAGIC-COOKIE-1"


def entries(data):
    """(family, address, number, name, data) for each record."""
    pos = 0
    while pos + 2 <= len(data):
        family = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        fields = []
        for _ in range(4):
            (n,) = struct.unpack_from(">H", data, pos)
            fields.append(data[pos + 2:pos + 2 + n])
            pos += 2 + n
        yield (family, *fields)


def find_cookie(display_number, path=None, hostname=None):
    """The cookie bytes to authenticate to local display N, or None."""
    path = Path(path or os.environ.get("XAUTHORITY") or Path.home() / ".Xauthority")
    try:
        data = path.read_bytes()
    except OSError:
        return None
    host = (hostname or socket.gethostname()).encode()
    wanted = str(display_number).encode()
    for family, address, number, name, cookie in entries(data):
        if name == COOKIE and number in (wanted, b"") and (
                family == FAMILY_WILD or (family == FAMILY_LOCAL and address == host)):
            return cookie
    return None
