import os
import struct
import tempfile
import unittest

from pipvm.x11_filter import protocol as P
from pipvm.x11_filter.describe import Session, Shared, detail, summarise
from pipvm.x11_filter.rules import Rules, normalise
from pipvm.x11_filter.xauth import find_cookie

LE = P.Wire("l")


def change_property(window, prop, ptype, fmt, data):
    body = struct.pack("<IIIB3xI", window, prop, ptype, fmt, len(data)) + data
    body += bytes((-len(body)) % 4)
    return struct.pack("<BBH", 18, 0, (len(body) + 4) // 4) + body


class SequenceTest(unittest.TestCase):
    def test_denied_requests_do_not_shift_the_clients_numbering(self):
        seq = P.SequenceMap()
        self.assertEqual(seq.next_client(), 1); seq.forwarded()          # forwarded: server 1 = client 1
        self.assertEqual(seq.next_client(), 2)                           # denied: never forwarded
        self.assertEqual(seq.next_client(), 3); seq.forwarded()          # server 2 = client 3
        self.assertEqual(seq.client_number(1), 1)
        self.assertEqual(seq.client_number(2), 3)

    def test_sixteen_bit_wraparound(self):
        seq = P.SequenceMap()
        for _ in range(70000):
            seq.next_client(); seq.forwarded()
        self.assertEqual(seq.client_number(70000 & 0xFFFF), 70000)
        self.assertEqual(seq.client_number((70000 - 5) & 0xFFFF), 69995)


class FramingTest(unittest.TestCase):
    def test_request_size(self):
        self.assertEqual(P.request_size(struct.pack("<BBH", 8, 0, 2), LE, False), 8)
        self.assertIsNone(P.request_size(struct.pack("<BBH", 8, 0, 0), LE, True))
        with self.assertRaises(ValueError):
            P.request_size(struct.pack("<BBH", 8, 0, 0), LE, False)

    def test_reply_size_and_sequence(self):
        reply = bytes([1, 0]) + bytes(2) + struct.pack("<I", 3) + bytes(24)
        self.assertEqual(P.reply_size(reply, LE), 32 + 12)
        self.assertEqual(P.reply_size(bytes([12]) + bytes(31), LE), 32)
        self.assertFalse(P.has_sequence(11))
        self.assertTrue(P.has_sequence(0x80 | 2))

    def test_error_and_missing_extension_messages(self):
        error = P.make_error(LE, P.BAD_ACCESS, 7, major=43)
        self.assertEqual((len(error), error[0], error[1], LE.u16(error, 2), error[10]), (32, 0, 10, 7, 43))
        reply = P.make_no_extension_reply(LE, 9)
        self.assertEqual((len(reply), reply[0], LE.u16(reply, 2), reply[8]), (32, 1, 9, 0))

    def test_extension_lists_are_read_and_rebuilt(self):
        reply = P.make_extension_list_reply(LE, 5, ["BIG-REQUESTS", "XTEST", "XKEYBOARD"])
        self.assertEqual((reply[0], reply[1], LE.u16(reply, 2)), (1, 3, 5))
        self.assertEqual(P.reply_size(reply, LE), len(reply))
        self.assertEqual(len(reply) % 4, 0)
        self.assertEqual(P.extension_names(reply), ["BIG-REQUESTS", "XTEST", "XKEYBOARD"])
        self.assertEqual(P.extension_names(P.make_extension_list_reply(LE, 5, [])), [])

    def test_big_endian_clients(self):
        self.assertEqual(P.Wire("B").pack16(1), b"\0\1")


class RulesTest(unittest.TestCase):
    def test_newest_rule_wins_and_unmatched_is_none(self):
        r = Rules()
        self.assertIsNone(r.decide("xterm/MapWindow"))
        r.add("allow", "xterm/*")
        r.add("deny", "xterm/GetImage")
        self.assertEqual(r.decide("xterm/GetImage"), "deny")
        self.assertEqual(r.decide("xterm/MapWindow"), "allow")
        self.assertEqual(r.undo(), ("deny", "xterm/GetImage"))
        self.assertEqual(r.decide("xterm/GetImage"), "allow")

    def test_pattern_without_app_matches_any_app(self):
        self.assertEqual(normalise("ChangeProperty:*"), "*/ChangeProperty:*")
        r = Rules()
        r.add("deny", "GetImage")
        self.assertEqual(r.decide("anything/GetImage"), "deny")

    def test_rules_persist(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rules.json")
            Rules(path).add("allow", "xterm/*")
            self.assertEqual(Rules(path).decide("xterm/Bell"), "allow")


class DescribeTest(unittest.TestCase):
    def session(self):
        return Session(1, LE, Shared(), "xterm")

    def test_change_property_kind_and_summary(self):
        sess = self.session()
        sess.shared.atoms.learn(300, "_NET_WM_NAME")
        req = change_property(0x600001, 300, 31, 8, b"hello")
        self.assertEqual(detail(sess, 18, req), "_NET_WM_NAME")
        summary = summarise(sess, 18, req)
        for part in ("ChangeProperty", "0x600001", "property=_NET_WM_NAME", "type=STRING", "'hello'"):
            self.assertIn(part, summary)

    def test_query_extension_names_the_extension(self):
        req = struct.pack("<BBHH2x", 98, 0, 4, 6) + b"RENDER\0\0"
        self.assertEqual(detail(self.session(), 98, req), "RENDER")

    def test_malformed_requests_do_not_raise(self):
        self.assertIn("ChangeProperty", summarise(self.session(), 18, bytes([18, 0, 1, 0])))


class XauthTest(unittest.TestCase):
    def entry(self, family, address, number, name, data):
        out = struct.pack(">H", family)
        for field in (address, number, name, data):
            out += struct.pack(">H", len(field)) + field
        return out

    def test_finds_the_cookie_for_this_host_and_display(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(self.entry(256, b"other", b"0", P.__name__.encode()[:0] + b"MIT-MAGIC-COOKIE-1", b"x" * 16))
            f.write(self.entry(256, b"me", b"1", b"MIT-MAGIC-COOKIE-1", b"y" * 16))
            f.write(self.entry(256, b"me", b"0", b"MIT-MAGIC-COOKIE-1", b"z" * 16))
            f.flush()
            self.assertEqual(find_cookie(0, f.name, "me"), b"z" * 16)
            self.assertIsNone(find_cookie(5, f.name, "me"))


if __name__ == "__main__":
    unittest.main()
