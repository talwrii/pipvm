import signal
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from pipvm import cli
from pipvm.util import Error


class SidecarCommands(unittest.TestCase):
    def test_install_option_is_repeatable_and_commands_are_split_without_a_shell(self):
        args = cli.parser().parse_args([
            "install", "--sidecar", "udev-cli --run 'my helper'", "--sidecar", "sleep 10", "tool",
        ])
        self.assertEqual(args.sidecar, ["udev-cli --run 'my helper'", "sleep 10"])
        self.assertEqual(cli.sidecar_commands(args.sidecar),
                         [["udev-cli", "--run", "my helper"], ["sleep", "10"]])
        self.assertEqual(cli.sidecar_commands(None), [])

    def test_invalid_commands_are_rejected(self):
        for text in ("", "  ", "command 'unclosed"):
            with self.subTest(text=text), self.assertRaises(Error):
                cli.sidecar_commands([text])

    def test_saved_setting_can_be_replaced_and_removed(self):
        app = Mock()
        with patch("pipvm.cli.apps.get", return_value=app), patch("pipvm.cli.log"):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "sidecar", "sleep 10"]))
            app.set_setting.assert_called_with("sidecar", ["sleep 10"])
            with self.assertRaises(Error):
                cli.set_setting(cli.parser().parse_args(["set", "tool", "sidecar", "bad 'quote"]))
            cli.set_setting(cli.parser().parse_args(["set", "tool", "sidecar", "default"]))
            app.set_setting.assert_called_with("sidecar", None)


class SidecarLifetime(unittest.TestCase):
    def test_starts_without_shell_and_stops_each_process_group_then_waits(self):
        first, second = Mock(pid=101), Mock(pid=102)
        first.poll.return_value = second.poll.return_value = None
        with patch("pipvm.cli.subprocess.Popen", side_effect=[first, second]) as start, \
             patch("pipvm.cli.os.killpg") as kill:
            with cli.sidecars([["helper", "an argument"], ["other"]]):
                self.assertEqual(start.call_count, 2)
                self.assertEqual(start.call_args_list[0].args[0], ["helper", "an argument"])
                self.assertEqual(start.call_args_list[0].kwargs["start_new_session"], True)
                self.assertEqual(start.call_args_list[0].kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(start.call_args_list[0].kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kill.call_args_list, [call(102, signal.SIGTERM), call(101, signal.SIGTERM)])
            first.wait.assert_called_once_with(timeout=3)
            second.wait.assert_called_once_with(timeout=3)

    def test_stops_started_sidecars_if_another_cannot_start(self):
        first = Mock(pid=101)
        first.poll.return_value = None
        with patch("pipvm.cli.subprocess.Popen", side_effect=[first, OSError("missing")]), \
             patch("pipvm.cli.os.killpg") as kill:
            with self.assertRaisesRegex(Error, "cannot start sidecar"):
                with cli.sidecars([["first"], ["missing"]]):
                    self.fail("a failed start must not enter the app")
        kill.assert_called_once_with(101, signal.SIGTERM)
        first.wait.assert_called_once_with(timeout=3)

    def test_kills_and_waits_if_sigterm_does_not_stop_the_process(self):
        proc = Mock(pid=101)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("helper", 3), 0]
        with patch("pipvm.cli.subprocess.Popen", return_value=proc), patch("pipvm.cli.os.killpg") as kill:
            with cli.sidecars([["helper"]]):
                pass
        self.assertEqual(kill.call_args_list, [call(101, signal.SIGTERM), call(101, signal.SIGKILL)])
        self.assertEqual(proc.wait.call_count, 2)

    def test_cleanup_also_happens_when_the_app_fails(self):
        proc = Mock(pid=101)
        proc.poll.return_value = None
        with patch("pipvm.cli.subprocess.Popen", return_value=proc), patch("pipvm.cli.os.killpg") as kill:
            with self.assertRaisesRegex(RuntimeError, "app failed"):
                with cli.sidecars([["helper"]]):
                    raise RuntimeError("app failed")
        kill.assert_called_once_with(101, signal.SIGTERM)
        proc.wait.assert_called_once_with(timeout=3)


if __name__ == "__main__":
    unittest.main()
