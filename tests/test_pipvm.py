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

    def test_nothing_is_run_when_there_are_no_shares(self):
        with patch("subprocess.run") as run:
            self.machine().mount_shares()
        run.assert_not_called()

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
        for arguments in (["set", "tool", "nonsense", "on"], ["set", "tool", "xephyr", "maybe"]):
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                cli.parser().parse_args(arguments)

    def test_list_shows_the_setting(self):
        self.set("off")
        with patch("builtins.print") as shown:
            cli.list_apps(None)
        self.assertIn("xephyr off", shown.call_args.args[0])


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
        def server(name):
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
        self.assertEqual(call.kwargs["env"], {})

    def test_the_flag_forwards_the_socket_and_names_it(self):
        call = self.run_plain("--hostrun")
        self.assertEqual(call.kwargs["forwards"],
                         [(cli.HOSTRUN_GUEST_SOCKET, "/run/user/1/pip-vm-hostrun/tool/hostrun.sock")])
        self.assertEqual(call.kwargs["env"], {"HOSTRUN_SOCKET": cli.HOSTRUN_GUEST_SOCKET})

    def test_the_saved_setting_and_no_hostrun(self):
        cli.set_setting(cli.parser().parse_args(["set", "tool", "hostrun", "on"]))
        self.assertTrue(self.run_plain().kwargs["forwards"])
        self.assertEqual(self.run_plain("--no-hostrun").kwargs["forwards"], [])

    def test_a_missing_hostrun_binary_is_explained(self):
        with patch("shutil.which", return_value=None), self.assertRaises(Error) as caught:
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
            self.assertIn("pip-vm uninstall old && pip-vm install old-package", str(caught.exception))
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
        self.assertIn("pip-vm install old", said.call_args.args[0])         # it says how to get the feature
        display, _ = self.run_app(app)
        self.assertEqual(display.call_args.args[1], ["old", "-x"])

    def test_it_cannot_be_combined_with_no_xephyr(self):
        app = self.app("tool", 5)
        app.set_setting("vm-emulator", True)
        with self.assertRaises(Error):
            self.run_app(app, "--no-xephyr")


if __name__ == "__main__":
    unittest.main()
