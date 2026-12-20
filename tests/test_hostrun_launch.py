"""How pip-vm starts the hostrun server: from its own environment, not from PATH. Needs no qemu."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipvm import cli
from pipvm.util import Error


class HostrunLaunch(unittest.TestCase):
    def test_the_server_is_the_package_pip_vm_depends_on_run_from_its_own_environment(self):
        with patch("pipvm.cli.importlib.util.find_spec", return_value=object()):
            self.assertEqual(cli.hostrun_command(), [sys.executable, "-m", "pip_vm_hostrun"])

    def test_it_does_not_look_on_the_path(self):
        with patch("pipvm.cli.importlib.util.find_spec", return_value=object()), \
             patch("pipvm.cli.shutil.which", side_effect=AssertionError("PATH must not be searched")):
            cli.hostrun_command()

    def test_a_missing_package_is_explained(self):
        with patch("pipvm.cli.importlib.util.find_spec", return_value=None), self.assertRaises(Error) as caught:
            cli.hostrun_command()
        self.assertIn("pip-vm-hostrun", str(caught.exception))
        self.assertIn("reinstalling pip-vm", str(caught.exception))

    def test_the_server_is_started_with_the_module_command_and_the_flags_asked_for(self):
        socket = Path(tempfile.mkdtemp()) / "hostrun.sock"
        socket.touch()
        with patch("pipvm.cli.importlib.util.find_spec", return_value=object()), \
             patch("pipvm.cli.hostrun_socket", return_value=socket), \
             patch("pipvm.cli.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None
            with cli.hostrun_server("tool", ask_unknown=True, ask_gui=True):
                pass
        self.assertEqual(popen.call_args.args[0], [sys.executable, "-m", "pip_vm_hostrun", "serve", "--quiet",
                                                   "--ask-unknown", "--ask-gui", "tool"])


if __name__ == "__main__":
    unittest.main()
