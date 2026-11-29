"""Run clients through the proxy against a real, invisible Xvfb server."""
import asyncio
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

from pipvm.x11_filter.proxy import Proxy
from pipvm.x11_filter.rules import Rules

REAL, FRONT = 87, 88


class Scripted:
    """Stands in for the terminal: answers prompts from a list and records what it was asked."""

    def __init__(self, answers):
        self.answers, self.asked, self.lock = list(answers), [], asyncio.Lock()

    async def ask(self, text):
        self.asked.append(text)
        return self.answers.pop(0) if self.answers else ""

    def say(self, text):
        pass


@unittest.skipUnless(shutil.which("Xvfb"), "needs Xvfb")
class EndToEnd(unittest.IsolatedAsyncioTestCase):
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

    async def start(self, rules=None, answers=(), fail_new=False):
        self.tmp = tempfile.mkdtemp()
        self.prompter = Scripted(answers)
        self.proxy = Proxy(f":{REAL}", rules or Rules(), self.prompter, fail_new)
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
        await reader.readexactly(4 * struct.unpack_from("<H", head, 6)[0])
        self.assertEqual(head[0], 1, "setup was refused")
        self.addAsyncCleanup(lambda: writer.close())
        return reader, writer

    @staticmethod
    def intern(name):
        data = name.encode()
        return struct.pack("<BBHHxx", 16, 0, 2 + (len(data) + 3) // 4, len(data)) + data + bytes((-len(data)) % 4)

    @staticmethod
    def get_input_focus():
        return struct.pack("<BxH", 43, 1)

    async def test_denied_request_gets_bad_access_and_numbering_survives(self):
        rules = Rules()
        rules.add("allow", "*/*")
        rules.add("deny", "*/GetInputFocus")
        await self.start(rules)
        reader, writer = await self.client()
        writer.write(self.intern("ZZ_ONE") + self.get_input_focus() + self.intern("ZZ_TWO"))
        first = await reader.readexactly(32)
        error = await reader.readexactly(32)
        third = await reader.readexactly(32)
        self.assertEqual((first[0], struct.unpack_from("<H", first, 2)[0]), (1, 1))
        self.assertEqual((error[0], error[1], struct.unpack_from("<H", error, 2)[0], error[10]), (0, 10, 2, 43))
        self.assertEqual((third[0], struct.unpack_from("<H", third, 2)[0]), (1, 3))
        self.assertEqual(struct.unpack_from("<I", third, 8)[0], struct.unpack_from("<I", first, 8)[0] + 1)

    async def test_unmatched_requests_block_until_answered_and_y_is_one_off(self):
        await self.start(answers=["y", "n"])
        reader, writer = await self.client()
        writer.write(self.intern("ZZ_A"))
        reply = await asyncio.wait_for(reader.readexactly(32), 5)
        self.assertEqual(reply[0], 1)
        writer.write(self.intern("ZZ_B"))
        error = await asyncio.wait_for(reader.readexactly(32), 5)
        self.assertEqual((error[0], error[1]), (0, 10))
        self.assertEqual(len(self.prompter.asked), 2)             # "y" created no standing rule
        self.assertIn("InternAtom", self.prompter.asked[0])
        self.assertIn("ZZ_A", self.prompter.asked[0])

    async def test_always_rule_stops_the_questions(self):
        await self.start(answers=["a 2"])
        reader, writer = await self.client()
        for name in ("ZZ_C", "ZZ_D", "ZZ_E"):
            writer.write(self.intern(name))
            self.assertEqual((await asyncio.wait_for(reader.readexactly(32), 5))[0], 1)
        self.assertEqual(len(self.prompter.asked), 1)
        self.assertEqual(self.proxy.rules.rules[0][0], "allow")

    async def test_fail_new_denies_without_asking(self):
        await self.start(fail_new=True)
        reader, writer = await self.client()
        writer.write(self.intern("ZZ_F"))
        error = await asyncio.wait_for(reader.readexactly(32), 5)
        self.assertEqual((error[0], error[1]), (0, 10))
        self.assertEqual(self.prompter.asked, [])

    async def test_a_real_client_works_when_allowed_and_fails_when_denied(self):
        rules = Rules()
        rules.add("allow", "*/*")
        await self.start(rules)
        link = f"/tmp/.X11-unix/X{FRONT}"
        os.symlink(self.path, link)
        self.addCleanup(os.unlink, link)
        outputs = []
        for rule in (None, ("deny", "*/ListExtensions")):
            if rule:
                rules.add(*rule)
            proc = await asyncio.create_subprocess_exec(
                "xdpyinfo", "-display", f":{FRONT}", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 20)
            self.assertEqual(proc.returncode, 0, err.decode())
            outputs.append(out)
        self.assertIn(b"dimensions:    320x200", outputs[0])
        self.assertIn(b"BIG-REQUESTS", outputs[0])             # the server's extension list got through
        self.assertIn(b"dimensions:    320x200", outputs[1])   # setup data still works
        self.assertNotIn(b"BIG-REQUESTS", outputs[1])          # but the denied ListExtensions did not


if __name__ == "__main__":
    unittest.main()
