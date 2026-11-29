import asyncio
import os
import pty
import threading
import time
import unittest

from pipvm.x11_filter.proxy import Prompter


class PrompterTest(unittest.IsolatedAsyncioTestCase):
    async def test_asks_and_reads_on_a_real_terminal(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        threading.Thread(target=lambda: (time.sleep(0.2), os.write(master, b"a 2\n"))).start()
        answer = await asyncio.wait_for(Prompter(os.ttyname(slave)).ask("question> "), 5)
        self.assertEqual(answer, "a 2\n")
        self.assertIn(b"question> ", os.read(master, 4096))

    async def test_no_terminal_means_deny_not_a_crash(self):
        self.assertEqual(await Prompter("/nonexistent/tty").ask("question> "), "")


if __name__ == "__main__":
    unittest.main()
