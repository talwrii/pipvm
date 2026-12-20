"""`pip-vm policy`, `pip-vm install-policy` and the policy a project ships (hostrun.policy)."""
import os
import shutil
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

import tempfile

from pipvm import apps, cli
from pipvm.util import Error

SHIPPED = "# shipped\nallow i3-msg -t get_tree\nallow i3-msg -t get_workspaces\n"


class StoredPolicy(unittest.TestCase):
    """Needs no qemu-img: the app is a directory with an empty disk file, which is all `apps.get` looks for."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        environment = patch.dict(os.environ, {"XDG_DATA_HOME": str(self.directory),
                                              "XDG_CACHE_HOME": str(self.directory),
                                              "XDG_CONFIG_HOME": str(self.directory / "config")})
        environment.start()
        self.addCleanup(environment.stop)
        self.app = apps.App("tool")
        self.app.directory.mkdir(parents=True)
        self.app.disk.touch()
        self.app.meta.write_text('{"spec": "tool"}')

    def project(self, text=SHIPPED):
        directory = self.directory / "project"
        directory.mkdir(exist_ok=True)
        if text is not None:
            (directory / "hostrun.policy").write_text(text)
        return directory

    def run_command(self, *words, tty=False, answer="y"):
        """(status, printed, logged) for `pip-vm WORDS... tool`."""
        with patch("builtins.print") as shown, patch("pipvm.cli.log") as logged, \
             patch("pipvm.cli.sys.stdin.isatty", return_value=tty), patch("builtins.input", return_value=answer):
            args = cli.parser().parse_args([words[0], *words[1:], "tool"])
            status = {"policy": cli.policy, "install-policy": cli.install_policy}[words[0]](args)
        out = "".join(call.args[0] + call.kwargs.get("end", "\n") for call in shown.call_args_list)
        return status, out, "\n".join(call.args[0] for call in logged.call_args_list)

    def installed(self):
        return cli.hostrun_policy_file("tool")

    # storing at install time

    def test_a_project_policy_is_stored_but_not_installed(self):
        cli.store_shipped_policy(self.app, self.project())
        self.assertEqual(self.app.stored_policy.read_text(), SHIPPED)
        self.assertFalse(self.installed().exists())

    def test_the_stored_copy_is_what_was_there_at_install_not_what_the_file_became(self):
        project = self.project()
        cli.store_shipped_policy(self.app, project)
        (project / "hostrun.policy").write_text("allow rm -rf ...\n")
        status, out, _ = self.run_command("install-policy", "--show")
        self.assertEqual((status, out), (0, SHIPPED))

    def test_no_policy_in_the_project_stores_nothing(self):
        cli.store_shipped_policy(self.app, self.project(None))
        cli.store_shipped_policy(self.app, None)    # a package that is not a local directory
        self.assertFalse(self.app.stored_policy.exists())

    # install-policy --show

    def test_show_prints_the_policy_and_changes_nothing(self):
        cli.store_shipped_policy(self.app, self.project())
        status, out, logged = self.run_command("install-policy", "--show")
        self.assertEqual((status, out), (0, SHIPPED))
        self.assertIn("new policy", logged)
        self.assertFalse(self.installed().exists())

    def test_show_says_how_it_differs_from_the_installed_policy(self):
        cli.store_shipped_policy(self.app, self.project())
        self.installed().parent.mkdir(parents=True)
        self.installed().write_text("# shipped\nallow i3-msg -t get_tree\nallow rm ...\n")
        _, _, logged = self.run_command("install-policy", "--show")
        self.assertIn("-allow rm ...", logged)
        self.assertIn("+allow i3-msg -t get_workspaces", logged)

    def test_show_says_when_it_is_already_installed(self):
        cli.store_shipped_policy(self.app, self.project())
        self.installed().parent.mkdir(parents=True)
        self.installed().write_text(SHIPPED)
        status, _, logged = self.run_command("install-policy", "--show")
        self.assertEqual(status, 0)
        self.assertIn("already installed", logged)

    def test_no_stored_policy_is_an_error_that_says_what_to_do(self):
        with self.assertRaises(Error) as caught:
            self.run_command("install-policy", "--show")
        self.assertIn("reinstall", str(caught.exception))

    # install-policy

    def test_install_asks_and_writes_a_private_file_on_yes(self):
        cli.store_shipped_policy(self.app, self.project())
        status, _, _ = self.run_command("install-policy", tty=True, answer="y")
        self.assertEqual(status, 0)
        self.assertEqual(self.installed().read_text(), SHIPPED)
        self.assertEqual(stat.S_IMODE(self.installed().stat().st_mode), 0o600)

    def test_install_writes_nothing_on_no(self):
        cli.store_shipped_policy(self.app, self.project())
        status, _, logged = self.run_command("install-policy", tty=True, answer="n")
        self.assertEqual(status, 1)
        self.assertIn("not installed", logged)
        self.assertFalse(self.installed().exists())

    def test_install_without_a_terminal_refuses_unless_yes(self):
        cli.store_shipped_policy(self.app, self.project())
        with self.assertRaises(Error):
            self.run_command("install-policy", tty=False)
        self.assertFalse(self.installed().exists())
        status, _, _ = self.run_command("install-policy", "--yes", tty=False)
        self.assertEqual(status, 0)
        self.assertEqual(self.installed().read_text(), SHIPPED)

    def test_install_keeps_the_old_policy_beside_it(self):
        cli.store_shipped_policy(self.app, self.project())
        self.installed().parent.mkdir(parents=True)
        self.installed().write_text("allow echo hi\n")
        self.run_command("install-policy", "--yes")
        self.assertEqual(self.installed().read_text(), SHIPPED)
        self.assertEqual(self.installed().with_name("tool.policy.old").read_text(), "allow echo hi\n")

    # policy, and the info summary

    def test_policy_prints_the_current_policy_with_its_edits(self):
        cli.store_shipped_policy(self.app, self.project())
        self.run_command("install-policy", "--yes")
        self.installed().write_text(SHIPPED + "allow my own edit\n")
        status, out, _ = self.run_command("policy")
        self.assertEqual((status, out), (0, SHIPPED + "allow my own edit\n"))

    def test_info_says_whether_the_shipped_policy_is_installed(self):
        cli.store_shipped_policy(self.app, self.project())
        with patch("builtins.print") as shown, patch("pipvm.cli.log"):
            cli.info(cli.parser().parse_args(["info", "tool"]))
        self.assertIn("not installed", "".join(call.args[0] for call in shown.call_args_list))
        self.run_command("install-policy", "--yes")
        with patch("builtins.print") as shown, patch("pipvm.cli.log"):
            cli.info(cli.parser().parse_args(["info", "tool"]))
        shipped_line = [call.args[0] for call in shown.call_args_list if call.args[0].startswith("shipped-policy")]
        self.assertEqual(shipped_line, ["shipped-policy\t2 rules, installed"])


if __name__ == "__main__":
    unittest.main()
