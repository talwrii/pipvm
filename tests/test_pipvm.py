import contextlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipvm import apps, cli
from pipvm.util import Error
from pipvm.vm import GUEST_USER, Machine


class Names(unittest.TestCase):
    def test_default_name_is_the_normalised_package_name(self):
        self.assertEqual(apps.default_name("cowsay"), "cowsay")
        self.assertEqual(apps.default_name("Foo_Bar.baz[extra]==1.2"), "foo-bar-baz")
        self.assertEqual(apps.default_name("httpie>=3"), "httpie")

    def test_cannot_name_something_unsafe(self):
        for bad in ("", "../x", "a b", "-x", "A"):
            with self.assertRaises(Error):
                apps.check_name(bad)

    def test_no_package_name_in_a_url_or_path(self):
        for bad in ("", "/tmp/thing", "./thing"):
            with self.assertRaises(Error):
                apps.default_name(bad)


class Image(unittest.TestCase):
    def test_the_guest_allows_the_host_to_forward_its_display_socket_in(self):
        # Alpine's sshd refuses remote forwards by default, and uses the first value it finds in its
        # config, so the default line must be removed and not just overridden.
        from pipvm import image
        self.assertIn("AllowTcpForwarding remote", image.PROVISION)
        self.assertIn("-e '/^#\\?AllowTcpForwarding/d'", image.PROVISION)
        self.assertIn("StreamLocalBindUnlink yes", image.PROVISION)

    def test_a_guest_can_draw_windows(self):
        from pipvm import image
        self.assertIn("python3-tkinter", image.PROVISION)


class MachineCommand(unittest.TestCase):
    def machine(self, **kwargs):
        return Machine("/d/disk.qcow2", "/d/logs", key="/d/key", **kwargs)

    def netdev(self, machine):
        command = machine.command()
        return command[command.index("-netdev") + 1]

    def test_no_network_by_default_but_ssh_is_forwarded(self):
        netdev = self.netdev(self.machine())
        self.assertIn("restrict=on", netdev)
        self.assertIn("hostfwd=tcp:127.0.0.1:", netdev)

    def test_net_removes_the_restriction(self):
        self.assertNotIn("restrict=on", self.netdev(self.machine(net=True)))

    def test_snapshot_discards_writes(self):
        self.assertIn("-snapshot", self.machine(snapshot=True).command())
        self.assertNotIn("-snapshot", self.machine().command())

    def test_runs_in_the_guest_as_the_unprivileged_user(self):
        machine = self.machine()
        command = machine.run_command(["cowsay", "hello world"])
        self.assertIn(f"{GUEST_USER}@127.0.0.1", command)
        self.assertNotIn("root@127.0.0.1", command)
        self.assertIn("-T", command)   # no terminal: stdout and stderr stay separate
        self.assertEqual(command[-1], 'PATH="$HOME/.local/bin:$PATH" exec cowsay \'hello world\'')

    def test_extra_environment_is_quoted(self):
        command = self.machine().run_command(["env"], env={"MESSAGE": "two words; rm -rf /"})
        self.assertIn("MESSAGE='two words; rm -rf /' ", command[-1])

    def test_extra_qemu_flags_are_added_last_and_as_they_are(self):
        flags = ["-device", "qemu-xhci", "-device", "usb-host,vendorid=0x0a12,productid=0x0001"]
        command = self.machine(qemu_flags=flags).command()
        self.assertEqual(command[-4:], flags)
        self.assertEqual(len(self.machine().command()), len(command) - 4)      # and nothing else is added

    def test_shared_directories_become_virtfs_arguments(self):
        from pipvm.vm import Share
        machine = self.machine(shares=[Share(Path("/h/a"), "a", "/home/pipvm/.config/a"),
                                       Share(Path("/h/b"), "b", "/home/pipvm/.config/b", readonly=True)])
        command = machine.command()
        virtfs = [command[index + 1] for index, word in enumerate(command) if word == "-virtfs"]
        self.assertEqual(len(virtfs), 2)
        self.assertIn("path=/h/a,mount_tag=a", virtfs[0])
        self.assertNotIn("readonly", virtfs[0])
        self.assertIn("readonly=on", virtfs[1])

    def test_shares_are_mounted_by_root_and_read_only_ones_stay_read_only(self):
        from pipvm.vm import Share
        machine = self.machine(shares=[Share(Path("/h/a"), "a", "/home/pipvm/.config/a", readonly=True)])
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            machine.mount_shares()
        command = run.call_args.args[0]
        self.assertIn("root@127.0.0.1", command)
        self.assertIn("trans=virtio,version=9p2000.L,msize=262144,ro a /home/pipvm/.config/a", command[-1])
        # the directory above the mount point was made by root, so it is handed back to the user
        self.assertIn("chown pipvm:pipvm /home/pipvm/.config ", command[-1])

    def test_with_no_shares_only_the_info_is_written(self):
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            self.machine().mount_shares()
        script = run.call_args.args[0][-1]
        self.assertNotIn("mount -t 9p", script)
        self.assertIn(""""shares": {}""", script)
        self.assertIn("> /run/pipvm-info/shares.json", script)

    def test_the_info_maps_each_share_and_is_written_last(self):
        from pipvm.vm import Share
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            self.machine(shares=[Share(Path("/sys"), "share0", "/run/pipvm-shares/sys", True)]).mount_shares()
        script = run.call_args.args[0][-1]
        self.assertIn("""{"shares": {"/sys": "/run/pipvm-shares/sys"}}""", script)
        self.assertLess(script.index("mount -t 9p"), script.index("shares.json"))    # no info about a failed mount
        self.assertIn("chmod 644 /run/pipvm-info/shares.json", script)               # root's, read-only to the program

    def test_guest_mountpoint_moves_only_shares_that_would_hide_the_guests_own_files(self):
        from pipvm.vm import guest_mountpoint
        self.assertEqual(guest_mountpoint(Path("/sys")), "/run/pipvm-shares/sys")
        self.assertEqual(guest_mountpoint(Path("/etc/foo")), "/run/pipvm-shares/etc/foo")
        self.assertEqual(guest_mountpoint(Path("/home/me/data")), "/home/me/data")
        self.assertEqual(guest_mountpoint(Path("/tmp/x")), "/tmp/x")
        self.assertEqual(guest_mountpoint(Path("/system")), "/system")

    def test_a_failed_mount_is_reported(self):
        from pipvm.vm import Share
        with patch("subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "mount: no such device"
            with self.assertRaises(Error) as caught:
                self.machine(shares=[Share(Path("/h"), "a", "/home/pipvm/.config/a")]).mount_shares()
        self.assertIn("no such device", str(caught.exception))

    def test_no_display_is_forwarded_unless_asked(self):
        command = self.machine().run_command(["xeyes"])
        self.assertNotIn("-R", command)
        self.assertNotIn("DISPLAY", command[-1])

    def test_a_display_is_forwarded_into_the_guest_as_display_zero(self):
        command = self.machine().run_command(["xeyes"], x_socket="/tmp/.X11-unix/X93")
        self.assertEqual(command[command.index("-R") + 1], "/tmp/.X11-unix/X0:/tmp/.X11-unix/X93")
        self.assertIn("ExitOnForwardFailure=yes", command)   # no silent run without a display
        self.assertTrue(command[-1].startswith("DISPLAY=:0 "))

    def test_the_readiness_probe_makes_the_directories_for_forwarded_sockets(self):
        machine = self.machine()
        machine.proc = type("Running", (), {"poll": lambda self: None})()
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            machine.wait_ready()
        self.assertEqual(run.call_args.args[0][-1], "mkdir -p /tmp/.X11-unix /tmp/.pip-vm")

    def test_other_sockets_are_forwarded_beside_the_display(self):
        command = self.machine().run_command(
            ["tool"], x_socket="/tmp/.X11-unix/X93",
            forwards=[("/tmp/.pip-vm/hostrun.sock", "/run/user/1/pip-vm-hostrun/tool/hostrun.sock")])
        forwarded = [command[i + 1] for i, word in enumerate(command) if word == "-R"]
        self.assertEqual(forwarded, ["/tmp/.X11-unix/X0:/tmp/.X11-unix/X93",
                                     "/tmp/.pip-vm/hostrun.sock:/run/user/1/pip-vm-hostrun/tool/hostrun.sock"])
        self.assertEqual(command.count("ExitOnForwardFailure=yes"), 1)

    def test_a_forward_works_without_a_display(self):
        command = self.machine().run_command(["tool"], forwards=[("/tmp/.pip-vm/a.sock", "/h/a.sock")])
        self.assertEqual(command[command.index("-R") + 1], "/tmp/.pip-vm/a.sock:/h/a.sock")
        self.assertFalse(command[-1].startswith("DISPLAY="))

    def test_shell_gets_a_terminal(self):
        command = self.machine().run_command([], tty=True)
        self.assertIn("-tt", command)
        self.assertEqual(command[-1], "exec sh -l")

    def test_readiness_probe_does_not_consume_the_programs_stdin(self):
        machine = self.machine()
        machine.proc = type("Running", (), {"poll": lambda self: None})()
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            machine.wait_ready()
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_run_returns_the_programs_exit_status(self):
        with patch("subprocess.call", return_value=3) as call:
            self.assertEqual(self.machine().run(["false"]), 3)
        call.assert_called_once()


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class AppDisks(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.base = self.directory / "base.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(self.base), "1M"], check=True)
        self.root = self.directory / "apps"

    def test_create_list_and_remove(self):
        app = apps.create("cowsay", self.base, "cowsay==6", self.root)
        self.assertTrue(app.exists())
        self.assertEqual(app.spec(), "cowsay==6")
        info = subprocess.run(["qemu-img", "info", str(app.disk)], capture_output=True, text=True).stdout
        self.assertIn(str(self.base), info)   # an overlay: the shared image is not copied
        self.assertEqual([a.name for a in apps.installed(self.root)], ["cowsay"])
        app.remove()
        self.assertEqual(apps.installed(self.root), [])

    def test_cannot_install_the_same_name_twice(self):
        apps.create("cowsay", self.base, "cowsay", self.root)
        with self.assertRaises(Error):
            apps.create("cowsay", self.base, "cowsay", self.root)

    def test_unknown_app(self):
        with self.assertRaises(Error):
            apps.get("nothing", self.root)


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class Shims(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        base = self.directory / "base.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True)
        self.bin = self.directory / "bin"
        self.app = apps.create("cowsay", base, "cowsay", self.directory / "apps")

    def test_shim_runs_the_program_in_the_vm(self):
        written, skipped = apps.write_shims(self.app, ["cowsay"], self.bin, pipvm="/opt/my bin/pipvm")
        self.assertEqual((written, skipped), (["cowsay"], []))
        shim = self.bin / "cowsay"
        self.assertTrue(os.access(shim, os.X_OK))
        self.assertEqual(shim.read_text().splitlines()[-1],
                         "exec '/opt/my bin/pipvm' run --exe cowsay cowsay -- \"$@\"")
        self.assertEqual(self.app.exes(), ["cowsay"])

    def test_never_overwrites_something_that_is_not_its_own(self):
        self.bin.mkdir()
        (self.bin / "cowsay").write_text("#!/bin/sh\necho mine\n")
        written, skipped = apps.write_shims(self.app, ["cowsay", "moo"], self.bin, pipvm="pipvm")
        self.assertEqual((written, skipped), (["moo"], ["cowsay"]))
        self.assertIn("echo mine", (self.bin / "cowsay").read_text())

    def test_another_apps_shim_is_not_taken_over(self):
        other = apps.create("other", self.directory / "base.qcow2", "other", self.directory / "apps")
        apps.write_shims(other, ["tool"], self.bin, pipvm="pipvm")
        self.assertEqual(apps.write_shims(self.app, ["tool"], self.bin, pipvm="pipvm"), ([], ["tool"]))

    def test_unsafe_command_names_are_skipped(self):
        self.assertEqual(apps.write_shims(self.app, ["../evil", "ok"], self.bin, pipvm="pipvm"), (["ok"], ["../evil"]))

    def test_removing_the_app_removes_only_its_own_shims(self):
        apps.write_shims(self.app, ["cowsay"], self.bin, pipvm="pipvm")
        (self.bin / "unrelated").write_text("keep me")
        self.app.remove()
        self.assertFalse((self.bin / "cowsay").exists())
        self.assertTrue((self.bin / "unrelated").exists())

    def test_a_replaced_shim_is_left_alone_on_removal(self):
        apps.write_shims(self.app, ["cowsay"], self.bin, pipvm="pipvm")
        (self.bin / "cowsay").write_text("#!/bin/sh\necho later replaced by me\n")
        self.app.remove()
        self.assertTrue((self.bin / "cowsay").exists())


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class XephyrSetting(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        base = self.directory / "alpine-3.24.1-pipvm-r4.qcow2"   # an image new enough for every feature
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True)
        self.environment = patch.dict(os.environ, {"XDG_DATA_HOME": str(self.directory),
                                                   "XDG_CACHE_HOME": str(self.directory),
                                                   "XDG_CONFIG_HOME": str(self.directory / "config")})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.app = apps.create("tool", base, "tool")
        old = self.directory / "alpine-3.24.1-pipvm-r1.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(old), "1M"], check=True)
        self.old_app = apps.create("old", old, "old-package")

    def set(self, value):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "xephyr", value]))

    def run_tool(self, *options):
        """Run the app through pipvm's run command, returning which way it ran (display or plain)."""
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.run_with_display", return_value=0) as display:
            plain = machine.return_value.__enter__.return_value.run
            plain.return_value = 0
            cli.run(cli.parser().parse_args(["run", *options, "tool"]))
        return "display" if display.called else ("plain" if plain.called else "neither")

    def test_xephyr_is_on_by_default(self):
        self.assertTrue(cli.xephyr_wanted(None, self.app))
        self.assertEqual(self.run_tool(), "display")

    def test_the_saved_setting_changes_the_default(self):
        self.set("off")
        self.assertFalse(self.app.setting("xephyr"))
        self.assertEqual(self.run_tool(), "plain")

    def test_the_flag_beats_the_saved_setting(self):
        self.set("off")
        self.assertEqual(self.run_tool("--xephyr"), "display")
        self.set("on")
        self.assertEqual(self.run_tool("--no-xephyr"), "plain")

    def test_default_forgets_the_saved_value(self):
        self.set("off")
        self.set("default")
        self.assertIsNone(self.app.setting("xephyr"))
        self.assertEqual(self.run_tool(), "display")

    def test_unknown_settings_and_values_are_refused(self):
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            cli.parser().parse_args(["set", "tool", "nonsense", "on"])
        with self.assertRaises(Error):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "xephyr", "maybe"]))

    def test_list_shows_the_setting(self):
        self.set("off")
        with patch("builtins.print") as shown:
            cli.list_apps(None)
        self.assertIn("xephyr off", shown.call_args.args[0])


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class SidecarRuns(unittest.TestCase):
    def setUp(self):
        XephyrSetting.setUp(self)

    def test_saved_sidecar_wraps_a_vm_run(self):
        self.app.set_setting("sidecar", ["sleep 10"])
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, patch("pipvm.cli.sidecars") as sidecar:
            machine.return_value.__enter__.return_value.run.return_value = 7
            status = cli.run(cli.parser().parse_args(["run", "--no-xephyr", "tool"]))
        self.assertEqual(status, 7)
        sidecar.assert_called_once_with([["sleep", "10"]])


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class InfoCommand(XephyrSetting):
    POLICY = "# rules\nallow podman ps\nask   sudo ...\n"

    def info(self, *options):
        """(exit status, what was printed, what was logged) of `pip-vm info ... tool`."""
        with patch("builtins.print") as shown, patch("pipvm.cli.log") as logged:
            status = cli.info(cli.parser().parse_args(["info", *options, "tool"]))
        out = "".join(call.args[0] + call.kwargs.get("end", "\n") for call in shown.call_args_list)
        return status, out, " ".join(call.args[0] for call in logged.call_args_list)

    def write_policy(self, text):
        path = cli.hostrun_policy_file("tool")
        path.parent.mkdir(parents=True)
        path.write_text(text)
        return path

    def test_the_policy_is_printed_exactly_and_its_path_is_logged(self):
        path = self.write_policy(self.POLICY)
        status, out, logged = self.info("--hostrun-policy")
        self.assertEqual((status, out), (0, self.POLICY))
        self.assertIn(str(path), logged)

    def test_a_policy_without_a_final_newline_still_ends_one(self):
        self.write_policy("allow podman ps")
        self.assertEqual(self.info("--hostrun-policy")[1], "allow podman ps\n")

    def test_no_policy_file_is_said_and_is_a_failure(self):
        status, out, logged = self.info("--hostrun-policy")
        self.assertEqual((status, out), (1, ""))
        self.assertIn("no policy file", logged)
        self.assertIn("refused", logged)

    def test_it_says_when_hostrun_is_off_and_not_when_it_is_on(self):
        self.write_policy(self.POLICY)
        self.assertIn("hostrun is off", self.info("--hostrun-policy")[2])
        cli.set_setting(cli.parser().parse_args(["set", "tool", "hostrun", "on"]))
        self.assertNotIn("hostrun is off", self.info("--hostrun-policy")[2])

    def test_the_summary_shows_the_settings_and_the_policy(self):
        self.write_policy(self.POLICY)
        status, out, _ = self.info()
        self.assertEqual(status, 0)
        self.assertIn("name\ttool", out)
        self.assertIn("hostrun\toff", out)
        self.assertIn(f"policy\t{cli.hostrun_policy_file('tool')} (2 rules)", out)

    def test_the_summary_says_when_there_is_no_policy(self):
        self.assertIn("(no file)", self.info()[1])

    def test_an_app_that_is_not_installed(self):
        with self.assertRaises(Error):
            cli.info(cli.parser().parse_args(["info", "nothing"]))


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class QemuFlags(XephyrSetting):
    FLAGS = "-device qemu-xhci -device 'usb-host,vendorid=0x0a12,productid=0x0001'"

    def flags_of_run(self, *options):
        """The qemu_flags given to the Machine of a run."""
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, patch("pipvm.cli.run_with_display", return_value=0), \
             patch("pipvm.cli.log"):
            cli.run(cli.parser().parse_args(["run", *options, "tool"]))
        return machine.call_args.kwargs["qemu_flags"]

    def save(self, value):
        with patch("pipvm.cli.log"):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "qemu-flags", value]))

    def test_none_by_default(self):
        self.assertEqual(self.flags_of_run(), [])

    def test_the_flag_is_split_like_a_shell_would(self):
        self.assertEqual(self.flags_of_run("--qemu-flags", self.FLAGS),
                         ["-device", "qemu-xhci", "-device", "usb-host,vendorid=0x0a12,productid=0x0001"])

    def test_a_value_that_starts_with_dashes_is_accepted(self):
        self.assertEqual(self.flags_of_run("--qemu-flags", "--usb blah"), ["--usb", "blah"])

    def test_the_saved_setting_is_used_and_the_flag_beats_it(self):
        self.save(self.FLAGS)
        self.assertEqual(self.flags_of_run()[:2], ["-device", "qemu-xhci"])
        self.assertEqual(self.flags_of_run("--qemu-flags=-no-reboot"), ["-no-reboot"])
        self.assertEqual(self.flags_of_run("--qemu-flags="), [])      # an empty flag is none, not the setting

    def test_default_forgets_them(self):
        self.save(self.FLAGS)
        self.save("default")
        self.assertEqual(self.flags_of_run(), [])
        self.assertIsNone(cli.apps.get("tool").setting("qemu-flags"))

    def test_text_that_cannot_be_split_is_refused_and_not_saved(self):
        with self.assertRaises(Error):
            self.save("-device 'unclosed")
        self.assertIsNone(cli.apps.get("tool").setting("qemu-flags"))
        with self.assertRaises(Error):
            self.flags_of_run("--qemu-flags", "-device 'unclosed")

    def test_the_run_says_what_it_added(self):
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine"), patch("pipvm.cli.run_with_display", return_value=0), \
             patch("pipvm.cli.log") as logged:
            cli.run(cli.parser().parse_args(["run", "--qemu-flags=-no-reboot", "tool"]))
        self.assertIn("extra QEMU flags: -no-reboot", [call.args[0] for call in logged.call_args_list])

    def test_exec_takes_them_too(self):
        parsed = cli.parser().parse_args(["exec", "--qemu-flags=-no-reboot", "--", "true"])
        self.assertEqual(parsed.qemu_flags, "-no-reboot")
        self.assertEqual(cli.qemu_flags_wanted(parsed.qemu_flags, None), ["-no-reboot"])
        self.assertEqual(cli.qemu_flags_wanted(None, None), [])        # anonymous: no saved setting to fall back on

    def test_info_shows_them(self):
        self.save("-no-reboot --verbose")
        with patch("builtins.print") as shown:
            cli.info(cli.parser().parse_args(["info", "tool"]))
        self.assertIn("qemu-flags\t-no-reboot --verbose", [call.args[0] for call in shown.call_args_list])

    def test_install_takes_them_too_and_they_start_out_unset(self):
        parse = cli.parser().parse_args
        self.assertEqual(parse(["install", f"--qemu-flags={self.FLAGS}", "tool"]).qemu_flags, self.FLAGS)
        self.assertEqual(parse(["install", "--qemu-flags", "--usb blah", "tool"]).qemu_flags, "--usb blah")
        self.assertIsNone(parse(["install", "tool"]).qemu_flags)

    def test_install_refuses_text_that_cannot_be_split_before_building_anything(self):
        with patch("pipvm.cli.image.ensure_prepared", side_effect=AssertionError("built a disk")):
            with self.assertRaises(Error):
                cli.install(cli.parser().parse_args(["install", "--qemu-flags=-device 'unclosed", "cowsay"]))

    def test_a_podman_app_has_no_qemu_to_give_flags_to(self):
        with patch("pipvm.cli.podman.build", side_effect=AssertionError("built an image")):
            with self.assertRaises(Error):
                cli.install(cli.parser().parse_args(["install", "--podman", f"--qemu-flags={self.FLAGS}", "cowsay"]))

    def test_a_vm_app_has_no_podman_to_give_flags_to(self):
        with patch("pipvm.cli.image.ensure_prepared", side_effect=AssertionError("built a disk")):
            with self.assertRaisesRegex(Error, "podman apps"):
                cli.install(cli.parser().parse_args(["install", "--podman-flags=--device /dev/null", "cowsay"]))
        with self.assertRaisesRegex(Error, "podman app"):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "podman-flags", "--device /dev/null"]))
        self.assertIsNone(cli.apps.get("tool").setting("podman-flags"))
        with self.assertRaisesRegex(Error, "podman app"):
            self.flags_of_run("--podman-flags", "--device /dev/null")


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class XephyrSize(XephyrSetting):
    def size_of_run(self, *options):
        """The size the display of a run is started with."""
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine"), patch("pipvm.cli.log"), \
             patch("pipvm.cli.run_with_display", return_value=0) as display:
            cli.run(cli.parser().parse_args(["run", *options, "tool"]))
        return display.call_args.kwargs["size"]

    def save(self, value):
        from types import SimpleNamespace      # not parsed: a value like -5x40 would be taken for an option
        with patch("pipvm.cli.log"):
            cli.set_setting(SimpleNamespace(name="tool", setting="xephyr-size", value=value))

    def test_the_default_is_640x400(self):
        self.assertEqual(self.size_of_run(), "640x400")

    def test_the_flag_sets_it_for_one_run(self):
        self.assertEqual(self.size_of_run("--xephyr-size=480x64"), "480x64")
        self.assertEqual(self.size_of_run(), "640x400")

    def test_the_saved_setting_is_used_and_the_flag_beats_it(self):
        self.save("480x64")
        self.assertEqual(self.size_of_run(), "480x64")
        self.assertEqual(self.size_of_run("--xephyr-size=300x40"), "300x40")

    def test_default_forgets_it(self):
        self.save("480x64")
        self.save("default")
        self.assertEqual(self.size_of_run(), "640x400")
        self.assertIsNone(cli.apps.get("tool").setting("xephyr-size"))

    def test_bad_sizes_are_refused_and_not_saved(self):
        for bad in ("480", "x64", "480x", "axb", "0x0", "15x400", "99999x400", "480x64x2", "-5x40"):
            with self.assertRaises(Error, msg=bad):
                self.save(bad)
            with self.assertRaises(Error, msg=bad):
                self.size_of_run(f"--xephyr-size={bad}")
        self.assertIsNone(cli.apps.get("tool").setting("xephyr-size"))

    def test_info_shows_it(self):
        self.save("480x64")
        with patch("builtins.print") as shown:
            cli.info(cli.parser().parse_args(["info", "tool"]))
        self.assertIn("xephyr-size\t480x64", [call.args[0] for call in shown.call_args_list])


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class NetSetting(XephyrSetting):
    def net_of_run(self, *options):
        """Whether the machine of a run was given the network."""
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.run_with_display", return_value=0):
            cli.run(cli.parser().parse_args(["run", *options, "tool"]))
        return machine.call_args.kwargs["net"]

    def set_net(self, value):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "net", value]))

    def test_no_network_by_default(self):
        self.assertFalse(self.net_of_run())

    def test_the_flag_gives_the_network(self):
        self.assertTrue(self.net_of_run("--net"))

    def test_the_saved_setting_gives_the_network(self):
        self.set_net("on")
        self.assertTrue(self.net_of_run())

    def test_no_net_beats_the_saved_setting(self):
        self.set_net("on")
        self.assertFalse(self.net_of_run("--no-net"))

    def test_default_forgets_the_saved_setting(self):
        self.set_net("on")
        self.set_net("default")
        self.assertFalse(self.net_of_run())

    def test_list_shows_the_network(self):
        self.set_net("on")
        with patch("builtins.print") as shown:
            cli.list_apps(None)
        self.assertIn("net on", shown.call_args.args[0])


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class HostrunSetting(XephyrSetting):
    def run_plain(self, *options):
        """Run the app without a display, with a fake hostrun server; returns the call to Machine.run."""
        import contextlib

        @contextlib.contextmanager
        def server(name, ask_unknown=False, ask_gui=False):
            self.asked_unknown = ask_unknown
            self.asked_gui = ask_gui
            yield Path(f"/run/user/1/pip-vm-hostrun/{name}/hostrun.sock")

        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, patch("pipvm.cli.hostrun_server", server):
            plain = machine.return_value.__enter__.return_value.run
            plain.return_value = 0
            cli.run(cli.parser().parse_args(["run", "--no-xephyr", *options, "tool"]))
        return plain.call_args

    def test_off_by_default(self):
        call = self.run_plain()
        self.assertEqual(call.kwargs["forwards"], [])
        self.assertEqual(call.kwargs["env"], cli.INFO_ENV)

    def test_the_flag_forwards_the_socket_and_names_it(self):
        call = self.run_plain("--hostrun")
        self.assertEqual(call.kwargs["forwards"],
                         [(cli.HOSTRUN_GUEST_SOCKET, "/run/user/1/pip-vm-hostrun/tool/hostrun.sock")])
        self.assertEqual(call.kwargs["env"], {**cli.INFO_ENV, "HOSTRUN_SOCKET": cli.HOSTRUN_GUEST_SOCKET})

    def test_the_saved_setting_and_no_hostrun(self):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "hostrun", "on"]))
        self.assertTrue(self.run_plain().kwargs["forwards"])
        self.assertEqual(self.run_plain("--no-hostrun").kwargs["forwards"], [])

    def test_unknown_commands_are_refused_by_default(self):
        self.run_plain("--hostrun")
        self.assertFalse(self.asked_unknown)

    def test_ask_unknown_turns_hostrun_on_for_that_run_only(self):
        call = self.run_plain("--hostrun-ask-unknown")
        self.assertTrue(self.asked_unknown)
        self.assertFalse(self.asked_gui)
        self.assertEqual(call.kwargs["env"], {**cli.INFO_ENV, "HOSTRUN_SOCKET": cli.HOSTRUN_GUEST_SOCKET})
        self.assertEqual(self.run_plain().kwargs["forwards"], [])      # nothing was saved
        self.assertIsNone(self.app.setting("hostrun"))

    def test_ask_gui_uses_gui_approval_and_unknown_mode_for_this_run(self):
        call = self.run_plain("--ask-gui")
        self.assertTrue(self.asked_unknown)
        self.assertTrue(self.asked_gui)
        self.assertEqual(call.kwargs["env"], {**cli.INFO_ENV, "HOSTRUN_SOCKET": cli.HOSTRUN_GUEST_SOCKET})
        self.assertEqual(self.run_plain().kwargs["forwards"], [])

    def test_ask_unknown_contradicts_no_hostrun(self):
        for flag in ("--hostrun-ask-unknown", "--ask-gui"):
            with self.subTest(flag=flag), self.assertRaises(Error):
                self.run_plain("--no-hostrun", flag)

    def test_the_server_is_started_with_the_flag_only_when_asked(self):
        socket = self.directory / "hostrun.sock"
        socket.touch()
        with patch("pipvm.cli.hostrun_command", return_value=["/bin/pip-vm-hostrun"]), \
             patch("pipvm.cli.hostrun_socket", return_value=socket), \
             patch("pipvm.cli.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None
            with cli.hostrun_server("tool", ask_unknown=True):
                pass
            self.assertEqual(popen.call_args.args[0], ["/bin/pip-vm-hostrun", "serve", "--quiet", "--ask-unknown", "tool"])
            with cli.hostrun_server("tool", ask_unknown=True, ask_gui=True):
                pass
            self.assertEqual(popen.call_args.args[0],
                             ["/bin/pip-vm-hostrun", "serve", "--quiet", "--ask-unknown", "--ask-gui", "tool"])
            with cli.hostrun_server("tool"):
                pass
            self.assertEqual(popen.call_args.args[0], ["/bin/pip-vm-hostrun", "serve", "--quiet", "tool"])

    def test_the_install_hint_says_how_a_policy_gets_made_or_where_it_is(self):
        self.assertIn("pip-vm run --hostrun-ask-unknown tool", cli.hostrun_policy_hint("tool"))
        self.assertIn("refused", cli.hostrun_policy_hint("tool"))
        path = cli.hostrun_policy_file("tool")
        path.parent.mkdir(parents=True)
        path.write_text("allow true\n")
        hint = cli.hostrun_policy_hint("tool")
        self.assertIn(str(path), hint)
        self.assertIn("pip-vm info tool --hostrun-policy", hint)

    def test_a_missing_hostrun_package_is_explained(self):
        with patch("pipvm.cli.importlib.util.find_spec", return_value=None), self.assertRaises(Error) as caught:
            with cli.hostrun_server("tool"):
                pass
        self.assertIn("pip-vm-hostrun", str(caught.exception))


class DbusNames(unittest.TestCase):
    def test_well_known_names_pass_and_duplicates_go(self):
        from pipvm import dbus
        self.assertEqual(dbus.validate_names(["org.a.B", "org.a.B", "net.c.D"]), ["org.a.B", "net.c.D"])

    def test_wildcards_unique_names_and_bare_words_are_refused(self):
        from pipvm import dbus
        for bad in ("org.a.*", ":1.42", "nodots", "org..a", ""):
            with self.assertRaises(Error, msg=bad):
                dbus.validate_names([bad])

    def test_a_missing_proxy_binary_is_explained(self):
        from pipvm import dbus
        with patch("shutil.which", return_value=None), self.assertRaises(Error) as caught:
            with dbus.dbus_proxy(["org.a.B"]):
                pass
        self.assertIn("xdg-dbus-proxy", str(caught.exception))

    @unittest.skipUnless(shutil.which("xdg-dbus-proxy"), "xdg-dbus-proxy is not installed")
    def test_the_proxy_starts_and_is_cleaned_up(self):
        from pipvm import dbus
        runtime = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, runtime, True)
        bus = runtime / "real-bus"
        bus.touch()
        with patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}",
                                     "XDG_RUNTIME_DIR": str(runtime)}):
            with dbus.dbus_proxy(["org.freedesktop.Notifications"]) as socket:
                self.assertTrue(Path(socket).exists())
                self.assertEqual(Path(socket).parent.parent, runtime)
            self.assertFalse(Path(socket).exists())


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class DbusRun(XephyrSetting):
    def run_plain(self, *options):
        import contextlib

        @contextlib.contextmanager
        def proxy(names):
            self.names = names
            yield "/run/user/1/pip-vm-dbus-x/bus"

        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, patch("pipvm.dbus.dbus_proxy", proxy):
            plain = machine.return_value.__enter__.return_value.run
            plain.return_value = 0
            cli.run(cli.parser().parse_args(["run", "--no-xephyr", *options, "tool"]))
        return plain.call_args

    def test_no_bus_without_the_flag(self):
        call = self.run_plain()
        self.assertEqual(call.kwargs["forwards"], [])
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", call.kwargs["env"])

    def test_the_services_are_filtered_forwarded_and_named(self):
        call = self.run_plain("--dbus", "org.a.B", "--dbus", "org.c.D")
        self.assertEqual(self.names, ["org.a.B", "org.c.D"])
        self.assertEqual(call.kwargs["forwards"], [("/tmp/.pip-vm/session-bus.sock", "/run/user/1/pip-vm-dbus-x/bus")])
        self.assertEqual(call.kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/.pip-vm/session-bus.sock")

    def test_a_bad_name_stops_the_run_before_any_machine_starts(self):
        with patch("pipvm.cli.Machine") as machine, self.assertRaises(Error):
            cli.run(cli.parser().parse_args(["run", "--dbus", "org.a.*", "tool"]))
        machine.assert_not_called()


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class ConfigDirectory(XephyrSetting):
    """~/.config/<app> from the host, shared with the program read-write. Reuses the setup of XephyrSetting."""

    def setUp(self):
        super().setUp()
        self.config = self.directory / "config" / "tool"
        self.config.mkdir(parents=True)

    def test_the_apps_config_directory_is_mounted_read_write_where_the_app_expects_it(self):
        share = cli.config_share(None, self.app)
        self.assertEqual(share.host, self.config)
        self.assertEqual(share.mountpoint, "/home/pipvm/.config/tool")
        self.assertFalse(share.readonly)     # so the program can keep its settings

    def test_nothing_is_mounted_when_you_have_no_such_directory(self):
        self.config.rmdir()
        self.assertIsNone(cli.config_share(None, self.app))

    def test_it_can_be_turned_off_by_setting_and_by_flag(self):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "config", "off"]))
        self.assertIsNone(cli.config_share(None, self.app))
        self.assertIsNotNone(cli.config_share(True, self.app))      # the flag beats the saved setting
        cli.set_setting(cli.parser().parse_args(["set", "tool", "config", "default"]))
        self.assertIsNotNone(cli.config_share(None, self.app))
        self.assertIsNone(cli.config_share(False, self.app))

    def test_the_setting_is_separate_from_the_xephyr_one(self):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "config", "off"]))
        self.assertTrue(cli.xephyr_wanted(None, self.app))

    def test_an_app_on_an_old_image_gets_neither_feature_but_still_runs(self):
        (self.directory / "config" / "old").mkdir()
        self.assertIsNone(cli.config_share(None, self.old_app))
        self.assertFalse(cli.xephyr_wanted(None, self.old_app))

    def test_asking_for_a_feature_an_old_image_cannot_do_is_an_error(self):
        for ask in (lambda: cli.config_share(True, self.old_app), lambda: cli.xephyr_wanted(True, self.old_app)):
            with self.assertRaises(Error) as caught:
                ask()
            self.assertIn("pip-vm reinstall old", str(caught.exception))
        self.assertFalse(cli.xephyr_wanted(False, self.old_app))     # opting out is always fine

    def test_revisions_are_read_from_the_image_name(self):
        from pipvm import image
        self.assertEqual(image.base_revision("/x/alpine-3.24.1-pipvm-r4.qcow2"), 4)
        self.assertEqual(image.base_revision("/x/alpine-3.24.1-pipvm-r12.qcow2"), 12)
        self.assertEqual(image.base_revision("/x/base.qcow2"), 0)

    def test_run_mounts_the_config_directory_and_the_flag_can_stop_it(self):
        for options, expected in (([], True), (["--no-config"], False)):
            with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
                 patch("pipvm.cli.run_with_display", return_value=0), \
                 patch("pipvm.cli.Machine") as machine:
                cli.run(cli.parser().parse_args(["run", *options, "tool"]))
            shares = machine.call_args.kwargs["shares"]
            self.assertEqual(len(shares) == 1, expected)
            self.assertEqual(machine.return_value.__enter__.return_value.mount_shares.called, True)

    def test_the_guest_user_gets_the_hosts_uid_so_shared_files_are_readable(self):
        from pipvm import image
        self.assertIn("-u @UID@ pipvm", image.PROVISION)


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class MountCwd(XephyrSetting):
    """The directory you run from, shared with the program at the same path. Reuses the setup of XephyrSetting."""

    def setUp(self):
        super().setUp()
        self.home = self.directory / "home"
        self.project = self.home / "project"
        self.project.mkdir(parents=True)
        home = patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)
        before = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, before)

    def set_mount(self, value, app="tool"):
        cli.set_setting(cli.parser().parse_args(["set", app, "mount-cwd", value]))

    def test_off_by_default(self):
        self.assertIsNone(cli.cwd_share(None, self.app))

    def test_the_flag_mounts_the_directory_at_the_same_path_read_only_or_read_write(self):
        share = cli.cwd_share("ro", self.app)
        self.assertEqual((share.host, share.mountpoint, share.readonly), (self.project, str(self.project), True))
        self.assertFalse(cli.cwd_share("rw", self.app).readonly)

    def test_the_saved_setting_is_used_and_the_flag_beats_it(self):
        self.set_mount("rw")
        self.assertFalse(cli.cwd_share(None, self.app).readonly)
        self.assertTrue(cli.cwd_share("ro", self.app).readonly)
        self.assertIsNone(cli.cwd_share("off", self.app))
        self.set_mount("ro")
        self.assertTrue(cli.cwd_share(None, self.app).readonly)

    def test_off_and_default_forget_the_setting(self):
        for value in ("off", "default"):
            self.set_mount("rw")
            self.set_mount(value)
            self.assertIsNone(self.app.setting("mount-cwd"))
            self.assertIsNone(cli.cwd_share(None, self.app))

    def test_your_home_directory_and_everything_above_it_are_refused(self):
        for directory in (self.home, self.home.parent, Path("/")):
            with self.subTest(directory=str(directory)), self.assertRaisesRegex(Error, "refusing to mount"):
                cli.cwd_share("ro", self.app, cwd=directory)
        self.assertIsNotNone(cli.cwd_share("ro", self.app, cwd=self.project))

    def test_an_app_on_an_old_image_cannot_have_it(self):
        with self.assertRaisesRegex(Error, "older image"):
            cli.cwd_share("ro", self.old_app)
        self.set_mount("ro", "old")
        self.assertIsNone(cli.cwd_share(None, self.old_app))      # a saved setting just does not apply

    def test_the_install_flags_and_the_setting_values(self):
        parse = cli.parser().parse_args
        self.assertIsNone(parse(["install", "cowsay"]).mount_cwd)
        self.assertEqual(parse(["install", "--mount-cwd", "cowsay"]).mount_cwd, "ro")    # does not eat the package
        self.assertEqual(parse(["install", "--mount-cwd-rw", "cowsay"]).mount_cwd, "rw")
        self.assertEqual(parse(["run", "--mount-cwd", "off", "tool"]).mount_cwd, "off")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(open(os.devnull, "w")):
            parse(["run", "--mount-cwd", "sideways", "tool"])

    def test_the_program_starts_in_the_directory_and_the_vm_gets_the_share(self):
        self.set_mount("ro")
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.run_with_display", return_value=0) as display:
            cli.run(cli.parser().parse_args(["run", "tool", "--", "--help"]))
        shares = machine.call_args.kwargs["shares"]
        self.assertEqual([(s.host, s.readonly) for s in shares], [(self.project, True)])
        argv = display.call_args.args[1]
        self.assertEqual(argv[:2], ["sh", "-c"])
        self.assertEqual(argv[3:], ["sh", str(self.project), "tool", "--help"])
        self.assertNotIn(str(self.project), argv[2])      # the directory is an argument, never part of the script

    def test_nothing_is_wrapped_or_mounted_when_it_is_off(self):
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.run_with_display", return_value=0) as display:
            cli.run(cli.parser().parse_args(["run", "tool"]))
        self.assertEqual(machine.call_args.kwargs["shares"], [])
        self.assertEqual(display.call_args.args[1], ["tool"])

    def test_running_from_your_home_directory_is_refused_before_any_machine_starts(self):
        self.set_mount("rw")
        os.chdir(self.home)
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, self.assertRaisesRegex(Error, "refusing to mount"):
            cli.run(cli.parser().parse_args(["run", "tool"]))
        machine.assert_not_called()

    def test_info_shows_it(self):
        self.set_mount("rw")
        with patch("builtins.print") as shown:
            cli.info(cli.parser().parse_args(["info", "tool"]))
        self.assertIn("mount-cwd\trw", [call.args[0] for call in shown.call_args_list])

    def test_the_host_terminal_window_is_told_which_directory_to_start_in(self):
        from pipvm import hostterm
        command = hostterm.window_command(["pip-vm"], "t", None, cwd="/work/here")
        self.assertIn("--working-directory=/work/here", command)
        self.assertFalse([a for a in hostterm.window_command(["pip-vm"], "t") if "working-directory" in a])


class CommandLine(unittest.TestCase):
    def test_arguments_after_the_name_are_the_programs(self):
        args = cli.parser().parse_args(["run", "--net", "cowsay", "--", "-t", "hi"])
        self.assertTrue(args.net)
        self.assertEqual(args.name, "cowsay")
        self.assertEqual(args.args[-2:], ["-t", "hi"])   # some Python versions keep a leading "--"

    def test_run_is_offline_and_not_persistent_by_default(self):
        args = cli.parser().parse_args(["run", "cowsay"])
        self.assertFalse(args.net)

    def test_run_uses_a_throwaway_machine(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)/"base.qcow2"
            if shutil.which("qemu-img"):
                subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True)
            with patch.dict(os.environ, {"XDG_DATA_HOME": directory, "XDG_CACHE_HOME": directory}), \
                 patch("pipvm.cli.image.ensure_key", return_value=Path(directory)/"key"), \
                 patch("pipvm.cli.Machine") as machine:
                apps.create("cowsay", base, "cowsay")
                machine.return_value.__enter__.return_value.run.return_value = 0
                self.assertEqual(cli.run(cli.parser().parse_args(["run", "--no-xephyr", "cowsay", "--", "-t", "hi"])), 0)
            options = machine.call_args.kwargs
            self.assertTrue(options["snapshot"])
            self.assertFalse(options["net"])
            run = machine.return_value.__enter__.return_value.run
            self.assertEqual(run.call_args.args[0], ["cowsay", "-t", "hi"])


class LocalProject(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.project = self.directory / "My_Tool"
        self.project.mkdir()
        (self.project / "pyproject.toml").write_text("[project]\nname='x'\n")

    def test_only_path_like_specs_are_local(self):
        self.assertEqual(cli.local_source(str(self.project)), self.project.resolve())
        self.assertIsNone(cli.local_source("cowsay"))
        with patch("pathlib.Path.cwd", return_value=self.directory):
            (self.directory / "cowsay").mkdir()                          # a directory called cowsay in the cwd
            self.assertIsNone(cli.local_source("cowsay"))                 # is still the package on PyPI

    def test_a_path_that_is_not_a_project_is_refused(self):
        (self.directory / "empty").mkdir()
        for bad in (str(self.directory / "empty"), str(self.directory / "missing"), "./nope"):
            with self.assertRaises(Error):
                cli.local_source(bad)

    def test_install_shares_the_directory_read_only_and_builds_it_in_the_vm(self):
        environment = {"XDG_DATA_HOME": str(self.directory / "data"), "XDG_CACHE_HOME": str(self.directory),
                       "PIPVM_BIN_DIR": str(self.directory / "bin")}
        base = self.directory / "alpine-3.24.1-pipvm-r5.qcow2"
        if shutil.which("qemu-img"):
            subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True)
        else:
            self.skipTest("qemu-img is not installed")
        with patch.dict(os.environ, environment), \
             patch("pipvm.cli.image.ensure_prepared", return_value=base), \
             patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, patch("pipvm.cli.log"):
            vm = machine.return_value.__enter__.return_value
            vm.run.return_value = 0
            vm.output.return_value = "my-tool\n"
            cli.install(cli.parser().parse_args(["install", str(self.project)]))
            app = apps.get("my-tool")                                       # named after the directory
            self.assertEqual(app.spec(), str(self.project.resolve()))
        share = machine.call_args.kwargs["shares"][0]
        self.assertTrue(share.readonly)
        self.assertEqual(share.host, self.project.resolve())
        vm.mount_shares.assert_called_once()
        command = vm.run.call_args.args[0]
        self.assertEqual(command[:2], ["sh", "-c"])
        self.assertIn("pipx install /tmp/pipvm-src", command[2])           # built in the VM, not on the host


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class Reinstall(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.project = self.directory / "my-tool"
        self.project.mkdir()
        (self.project / "pyproject.toml").write_text("[project]\nname='my-tool'\n")
        environment = {"XDG_DATA_HOME": str(self.directory / "data"), "XDG_CACHE_HOME": str(self.directory),
                       "PIPVM_BIN_DIR": str(self.directory / "bin")}
        self.base = self.directory / "alpine-3.24.1-pipvm-r5.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(self.base), "1M"], check=True)
        self.patches = [patch.dict(os.environ, environment),
                        patch("pipvm.cli.image.ensure_prepared", return_value=self.base),
                        patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"),
                        patch("pipvm.cli.log")]
        for each in self.patches:
            each.start()
            self.addCleanup(each.stop)
        machine = patch("pipvm.cli.Machine")
        self.machine = machine.start()
        self.addCleanup(machine.stop)
        self.vm = self.machine.return_value.__enter__.return_value
        self.vm.run.return_value = 0
        self.vm.output.return_value = "my-tool\n"

    def run_cli(self, *argv):
        return cli.main_args(cli.parser().parse_args(argv)) if hasattr(cli, "main_args") else \
            {"install": cli.install, "reinstall": cli.reinstall}[argv[0]](cli.parser().parse_args(argv))

    def test_the_install_remembers_memory_and_cpus(self):
        self.run_cli("install", "--memory", "2G", "--cpus", "4", str(self.project))
        self.assertEqual(apps.get("my-tool").info()["memory"], "2G")
        self.assertEqual(apps.get("my-tool").info()["cpus"], 4)

    def test_reinstall_keeps_the_settings_and_the_sizes_and_builds_a_new_disk(self):
        self.run_cli("install", "--allow-net", "--memory", "2G", "--cpus", "4", str(self.project))
        app = apps.get("my-tool")
        app.set_setting("xephyr", False)
        app.set_setting("transport", "serial")
        old_disk_stamp = app.info()["installed"]
        self.machine.reset_mock()
        self.run_cli("reinstall", "my-tool")
        again = apps.get("my-tool")
        self.assertEqual(again.spec(), str(self.project.resolve()))        # the same package
        self.assertEqual(again.info().get("settings"), {"net": True, "xephyr": False, "transport": "serial"})
        self.assertGreater(again.info()["installed"], old_disk_stamp)       # really built again
        self.assertEqual(self.machine.call_args.kwargs["memory"], "2G")
        self.assertEqual(self.machine.call_args.kwargs["cpus"], 4)
        self.assertEqual(again.exes(), ["my-tool"])
        self.assertTrue((self.directory / "bin" / "my-tool").exists())
        self.assertFalse((self.directory / "data" / "pipvm" / "replaced" / "my-tool").exists())   # tidied up

    def test_qemu_flags_given_at_install_are_saved_and_survive_a_reinstall(self):
        flags = "-device qemu-xhci -device usb-host,vendorid=0x8087,productid=0x0026"
        self.run_cli("install", f"--qemu-flags={flags}", str(self.project))
        self.assertEqual(apps.get("my-tool").setting("qemu-flags"), flags)
        self.run_cli("reinstall", "my-tool")
        self.assertEqual(apps.get("my-tool").setting("qemu-flags"), flags)

    def test_sizes_can_be_changed_when_reinstalling(self):
        self.run_cli("install", str(self.project))
        self.machine.reset_mock()
        self.run_cli("reinstall", "--memory", "3G", "my-tool")
        self.assertEqual(self.machine.call_args.kwargs["memory"], "3G")
        self.assertEqual(apps.get("my-tool").info()["memory"], "3G")

    def test_a_failed_reinstall_puts_the_old_app_back(self):
        self.run_cli("install", "--allow-net", str(self.project))
        before = apps.get("my-tool").info()
        self.vm.run.return_value = 1                                        # pipx fails
        with self.assertRaises(Error):
            self.run_cli("reinstall", "my-tool")
        app = apps.get("my-tool")
        self.assertEqual(app.info(), before)                                 # settings, exes and all
        self.assertTrue((self.directory / "bin" / "my-tool").exists())      # the command still works
        self.assertFalse((self.directory / "data" / "pipvm" / "replaced" / "my-tool").exists())

    def test_reinstalling_something_that_is_not_installed_is_an_error(self):
        with self.assertRaises(Error):
            self.run_cli("reinstall", "nothing")

    def test_a_command_the_package_no_longer_has_is_removed(self):
        self.vm.output.return_value = "my-tool\nold-extra\n"
        self.run_cli("install", str(self.project))
        self.assertTrue((self.directory / "bin" / "old-extra").exists())
        self.vm.output.return_value = "my-tool\n"
        self.run_cli("reinstall", "my-tool")
        self.assertFalse((self.directory / "bin" / "old-extra").exists())
        self.assertTrue((self.directory / "bin" / "my-tool").exists())


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class VmEmulator(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.environment = patch.dict(os.environ, {"XDG_DATA_HOME": str(self.directory),
                                                   "XDG_CACHE_HOME": str(self.directory),
                                                   "XDG_CONFIG_HOME": str(self.directory / "config")})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def app(self, name, revision):
        base = self.directory / f"alpine-3.24.1-pipvm-r{revision}.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(base), "1M"], check=True)
        return apps.create(name, base, name)

    def run_app(self, app, *options):
        """Run the app through pipvm's run command; returns the commands handed to the display and to a plain run."""
        with patch("pipvm.cli.image.ensure_key", return_value=self.directory / "key"), \
             patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.run_with_display", return_value=0) as display:
            plain = machine.return_value.__enter__.return_value.run
            plain.return_value = 0
            cli.run(cli.parser().parse_args(["run", *options, app.name, "--", "-x"]))
        return display, plain

    def test_off_by_default(self):
        app = self.app("tool", 5)
        self.assertFalse(cli.vm_emulator_wanted(app))
        display, _ = self.run_app(app)
        self.assertEqual(display.call_args.args[1], ["tool", "-x"])      # a plain display run: no xterm

    def test_install_flag_is_known_and_the_setting_can_be_changed_later(self):
        self.assertTrue(cli.parser().parse_args(["install", "--vm-emulator", "tool"]).vm_emulator)
        self.assertFalse(cli.parser().parse_args(["install", "tool"]).vm_emulator)
        app = self.app("tool", 5)
        cli.set_setting(cli.parser().parse_args(["set", "tool", "vm-emulator", "on"]))
        self.assertTrue(app.setting("vm-emulator"))
        cli.set_setting(cli.parser().parse_args(["set", "tool", "vm-emulator", "default"]))
        self.assertIsNone(app.setting("vm-emulator"))

    def test_the_saved_setting_runs_the_program_in_an_xterm_in_the_display(self):
        app = self.app("tool", 5)
        app.set_setting("vm-emulator", True)
        display, plain = self.run_app(app)
        command = display.call_args.args[1]
        self.assertEqual(command[0], "xterm")
        self.assertEqual(command[command.index("-e") + 1:], ["tool", "-x"])   # the program, and its arguments
        self.assertFalse(plain.called)

    def test_the_command_for_a_shell_has_no_program_to_run(self):
        command = cli.vm_emulator_command([], "tool")
        self.assertNotIn("-e", command)
        self.assertIn("-ls", command)

    def test_an_app_on_an_old_image_runs_without_it_instead_of_failing(self):
        app = self.app("old", 4)
        app.set_setting("vm-emulator", True)
        with patch("pipvm.cli.log") as said:
            self.assertFalse(cli.vm_emulator_wanted(app))
        self.assertIn("pip-vm reinstall old", said.call_args.args[0])         # it says how to get the feature
        display, _ = self.run_app(app)
        self.assertEqual(display.call_args.args[1], ["old", "-x"])

    def test_it_cannot_be_combined_with_no_xephyr(self):
        app = self.app("tool", 5)
        app.set_setting("vm-emulator", True)
        with self.assertRaises(Error):
            self.run_app(app, "--no-xephyr")


if __name__ == "__main__":
    unittest.main()
