import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pip_vm_hostpath import NotShared, hostpath, jailed, shares


class HostpathTest(unittest.TestCase):
    def jail(self, mapping):
        info = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, info)
        if mapping is not None:
            (info / "shares.json").write_text(json.dumps({"shares": mapping}))
        patcher = mock.patch.dict(os.environ, {"PIPVM_INFO": str(info)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_outside_a_jail_the_path_is_unchanged(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(jailed())
            self.assertEqual(hostpath("/sys/bus/usb/devices"), Path("/sys/bus/usb/devices"))
            self.assertEqual(shares(), {})

    def test_a_moved_share_is_translated(self):
        self.jail({"/sys": "/run/pipvm-shares/sys"})
        self.assertTrue(jailed())
        self.assertEqual(hostpath("/sys/bus/usb/devices"), Path("/run/pipvm-shares/sys/bus/usb/devices"))
        self.assertEqual(hostpath("/sys"), Path("/run/pipvm-shares/sys"))
        self.assertEqual(hostpath(Path("/sys/")), Path("/run/pipvm-shares/sys"))

    def test_the_result_is_a_path_that_can_be_opened(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "idVendor").write_text("062a\n")
        self.jail({"/sys/bus/usb/devices/1-1": str(root)})
        self.assertEqual(hostpath("/sys/bus/usb/devices/1-1/idVendor").read_text(), "062a\n")
        with hostpath("/sys/bus/usb/devices/1-1/idVendor").open() as f:
            self.assertEqual(f.read(), "062a\n")

    def test_a_share_at_its_own_path_is_unchanged(self):
        self.jail({"/home/me/data": "/home/me/data"})
        self.assertEqual(hostpath("/home/me/data/x"), Path("/home/me/data/x"))

    def test_a_path_not_shared_is_refused_not_read_from_the_guest(self):
        self.jail({"/sys": "/run/pipvm-shares/sys"})
        with self.assertRaises(NotShared):
            hostpath("/proc/cpuinfo")
        with self.assertRaises(NotShared):
            hostpath("/system")          # starts with "/sys" but is not inside it

    def test_the_longest_share_wins(self):
        self.jail({"/home/me": "/mnt/a", "/home/me/.config/app": "/home/pipvm/.config/app"})
        self.assertEqual(hostpath("/home/me/.config/app/db"), Path("/home/pipvm/.config/app/db"))
        self.assertEqual(hostpath("/home/me/other"), Path("/mnt/a/other"))

    def test_dot_dot_cannot_step_out_of_a_share(self):
        self.jail({"/sys": "/run/pipvm-shares/sys"})
        with self.assertRaises(NotShared):
            hostpath("/sys/../etc/passwd")

    def test_a_jail_with_no_info_file_has_nothing_shared(self):
        self.jail(None)
        self.assertEqual(shares(), {})
        with self.assertRaises(NotShared):
            hostpath("/sys")

    def test_relative_paths_are_refused(self):
        with self.assertRaises(ValueError):
            hostpath("sys/bus")


if __name__ == "__main__":
    unittest.main()
