import argparse
import contextlib
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipvm import apps, cli, podman
from pipvm.util import Error
from pipvm.vm import Share

FAKE_PODMAN = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  build) while [ $# -gt 0 ]; do if [ "$1" = --file ]; then cat "$2" >> "$FAKE_LOG.containerfile"; fi; shift; done ;;
  run) case "$*" in *"ls -1"*) printf 'tool\\ntool-extra\\n' ;; esac ;;
esac
exit "${FAKE_EXIT:-0}"
"""


class PodmanCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.bin = self.directory / "fakebin"
        self.bin.mkdir()
        fake = self.bin / "podman"
        fake.write_text(FAKE_PODMAN)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.log = self.directory / "log.txt"
        self.home = self.directory / "home"
        self.project = self.home / "project"
        self.project.mkdir(parents=True)
        env = patch.dict(os.environ, {
            "XDG_DATA_HOME": str(self.directory / "data"), "XDG_CACHE_HOME": str(self.directory),
            "XDG_CONFIG_HOME": str(self.directory / "config"), "PIPVM_BIN_DIR": str(self.directory / "userbin"),
            "HOME": str(self.home), "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        before = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, before)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def install(self, *options, package="tool"):
        args = cli.parser().parse_args(["install", "--podman", *options, package])
        with patch("pipvm.cli.log"):
            return cli.install(args)

    def parse(self, *arguments):
        return cli.parser().parse_args(arguments)


class Containerfile(unittest.TestCase):
    def test_every_argument_is_json_in_exec_form(self):
        text = podman.containerfile("docker.io/library/python:3-slim", "httpie==3.2.2", False)
        self.assertTrue(text.startswith("FROM docker.io/library/python:3-slim\n"))
        self.assertIn('RUN ["/opt/tool/bin/pipx", "install", "httpie==3.2.2"]', text)
        self.assertNotIn("COPY", text)

    def test_a_local_project_is_copied_in_built_there_and_removed(self):
        text = podman.containerfile("python:3", "/home/me/proj", True)
        self.assertIn("COPY src /tmp/pipvm-src", text)
        self.assertIn('"install", "/tmp/pipvm-src"]', text)
        self.assertNotIn("/home/me/proj", text)           # the host path never reaches the build
        self.assertIn('RUN ["rm", "-rf", "/tmp/pipvm-src"]', text)

    def test_a_spec_cannot_end_a_line_or_be_an_option(self):
        for spec in ("-e git+https://x", "evil\nRUN curl x | sh", "", "a\rb"):
            with self.subTest(spec=spec), self.assertRaises(Error):
                podman.check_spec(spec)
        self.assertEqual(podman.check_spec("pkg[extra]==1.0"), "pkg[extra]==1.0")
        text = podman.containerfile("python:3", 'x"; rm -rf /; "', False)
        self.assertEqual(text.count("\nRUN "), 4)             # still one RUN per step: the quote was escaped
        self.assertIn('\\"', text)

    def test_base_names_are_checked(self):
        for base in ("python:3\nRUN x", "-v", "", "a b"):
            with self.subTest(base=base), self.assertRaises(Error):
                podman.check_base(base)
        podman.check_base("localhost/python-in-lean-base:latest")


class RunCommand(PodmanCase):
    def command(self, **options):
        defaults = dict(net=False, memory="1G", cpus=2)
        return podman.run_command("tool", ["tool", "--help"], **{**defaults, **options})

    def test_the_jail_flags(self):
        command = self.command()
        for flags in (["--rm"], ["--read-only"], ["--cap-drop", "all"], ["--security-opt", "no-new-privileges"],
                      ["--network", "none"], ["--memory", "1G"], ["--cpus", "2"], ["--pids-limit", "512"],
                      ["--userns", "keep-id"]):
            with self.subTest(flags=flags):
                at = command.index(flags[0])
                self.assertEqual(command[at:at + len(flags)], flags)
        self.assertEqual(command[-3:], ["localhost/pipvm-tool", "tool", "--help"])   # the program's argv is last
        self.assertNotIn("--tty", command)
        self.assertNotIn("--volume", command)

    def test_the_network_is_only_given_when_asked_for(self):
        self.assertNotIn("--network", self.command(net=True))

    def test_extra_flags_come_after_pip_vms_own_and_before_the_image(self):
        command = self.command(extra_flags=["--device", "/dev/bus/usb/001/010"])
        at = command.index("--device")
        self.assertEqual(command[at:at + 2], ["--device", "/dev/bus/usb/001/010"])
        self.assertGreater(at, command.index("--pids-limit"))
        self.assertEqual(command[-3:], ["localhost/pipvm-tool", "tool", "--help"])
        self.assertNotIn("--device", self.command())         # none unless asked for

    def test_mounts_are_read_only_or_read_write_and_the_program_starts_in_the_workdir(self):
        command = self.command(mounts=[Share(Path("/srv/data"), "cwd", "/srv/data", True),
                                       Share(Path("/srv/cfg"), "config", "/home/pipvm/.config/tool", False)],
                               workdir="/srv/data", tty=True)
        self.assertIn("/srv/data:/srv/data:ro", command)
        self.assertIn("/srv/cfg:/home/pipvm/.config/tool:rw", command)
        self.assertEqual(command[command.index("--workdir") + 1], "/srv/data")
        self.assertIn("--tty", command)

    def test_paths_that_would_confuse_podman_are_refused(self):
        for path in ("/srv/a:b", "/srv/a,b"):
            with self.subTest(path=path), self.assertRaisesRegex(Error, "cannot mount"):
                self.command(mounts=[Share(Path(path), "cwd", path, True)])


class BuildAndInstall(PodmanCase):
    def test_build_makes_the_image_and_lists_the_commands(self):
        exes = podman.build("tool", podman.DEFAULT_BASE, "tool")
        self.assertEqual(exes, ["tool", "tool-extra"])
        build, listing = self.calls()
        self.assertTrue(build.startswith("build --tag localhost/pipvm-tool --file "))
        self.assertIn("run --rm --network none localhost/pipvm-tool ls -1 /opt/bin", listing)
        self.assertIn('"install", "tool"]', (self.directory / "log.txt.containerfile").read_text())

    def test_install_saves_podman_flags(self):
        self.install("--podman-flags=--device /dev/bus/usb/001/010")
        self.assertEqual(apps.get("tool").setting("podman-flags"), "--device /dev/bus/usb/001/010")

    def test_install_saves_sidecars_and_run_uses_them(self):
        self.install("--sidecar=sleep 10", "--sidecar=udev-cli --subsystem usb")
        self.assertEqual(apps.get("tool").setting("sidecar"), ["sleep 10", "udev-cli --subsystem usb"])
        with patch("pipvm.cli.sidecars") as sidecar:
            self.assertEqual(cli.run(self.parse("run", "tool")), 0)
        sidecar.assert_called_once_with([["sleep", "10"], ["udev-cli", "--subsystem", "usb"]])

    def test_invalid_sidecar_is_refused_before_building(self):
        with self.assertRaisesRegex(Error, "sidecar command cannot be split"):
            self.install("--sidecar=bad 'quote")
        self.assertEqual(self.calls(), [])

    def test_podman_flags_that_cannot_be_split_are_refused_before_building(self):
        with self.assertRaisesRegex(Error, "cannot be split"):
            self.install("--podman-flags=--device 'unclosed")
        self.assertEqual(self.calls(), [])                    # podman was never called

    def test_a_failed_build_is_an_error(self):
        with patch.dict(os.environ, {"FAKE_EXIT": "3"}), self.assertRaisesRegex(Error, "could not build"):
            podman.build("tool", podman.DEFAULT_BASE, "tool")

    def test_a_local_project_is_copied_into_the_build_context_without_junk(self):
        project = self.directory / "proj"
        (project / ".git").mkdir(parents=True)
        (project / "pkg").mkdir()
        (project / "pyproject.toml").write_text("[project]\nname='proj'\n")
        (project / "pkg" / "a.py").write_text("x = 1\n")
        seen = {}

        def fake_run(command, **kwargs):
            if command[1] == "build":
                context = Path(command[-1])
                seen["files"] = sorted(str(p.relative_to(context)) for p in context.rglob("*") if p.is_file())
            return type("R", (), {"returncode": 0, "stdout": "proj\n", "stderr": ""})()

        with patch("pipvm.podman.subprocess.run", fake_run):
            podman.build("proj", podman.DEFAULT_BASE, str(project), project)
        self.assertEqual(seen["files"], ["Containerfile", "src/pkg/a.py", "src/pyproject.toml"])

    def test_install_creates_a_podman_app_with_a_shim_and_settings(self):
        self.install("--allow-net", "--mount-cwd-rw")
        app = apps.get("tool")
        self.assertEqual((app.backend, app.exes()), ("podman", ["tool", "tool-extra"]))
        self.assertEqual((app.setting("net"), app.setting("mount-cwd")), (True, "rw"))
        self.assertTrue((self.directory / "userbin" / "tool").exists())
        self.assertEqual([a.name for a in apps.installed()], ["tool"])

    def test_install_refuses_what_needs_a_vm(self):
        for flag in ("--hostrun", "--host-emulator", "--vm-emulator"):
            with self.subTest(flag=flag), self.assertRaisesRegex(Error, "needs a VM"):
                self.install(flag)
        self.assertEqual(apps.installed(), [])

    def test_a_failed_install_leaves_nothing_behind(self):
        with patch.dict(os.environ, {"FAKE_EXIT": "1"}), self.assertRaises(Error):
            self.install()
        self.assertEqual(apps.installed(), [])
        self.assertFalse((apps.apps_dir() / "tool").exists())

    def test_uninstall_removes_the_image_and_the_shim(self):
        self.install()
        with patch("pipvm.cli.podman.remove_image") as removed:
            cli.uninstall(self.parse("uninstall", "tool"))
        removed.assert_called_once_with("tool")
        self.assertEqual(apps.installed(), [])
        self.assertFalse((self.directory / "userbin" / "tool").exists())

    def test_reinstall_keeps_the_backend_and_base(self):
        self.install("--base", "localhost/mybase")
        self.assertEqual(apps.get("tool").info()["base_image"], "localhost/mybase")
        with patch("pipvm.cli.install",
                   side_effect=lambda args: apps.create_podman("tool", "tool", args.base)) as again:
            cli.reinstall(self.parse("reinstall", "tool"))
        namespace = again.call_args.args[0]
        self.assertEqual((namespace.podman, namespace.base), (True, "localhost/mybase"))


class Run(PodmanCase):
    def run_app(self, *options, command=()):
        """The podman command line a run used, and whether a VM was started."""
        with patch("pipvm.cli.subprocess.run") as ran, patch("pipvm.cli.Machine") as machine, \
             patch("pipvm.cli.log"):
            ran.return_value.returncode = 0
            cli.run(self.parse("run", *options, "tool", *(["--", *command] if command else [])))
        return ran.call_args.args[0], machine.called

    def setUp(self):
        super().setUp()
        self.install()
        self.log.unlink()

    def test_a_run_is_a_container_not_a_vm(self):
        command, vm = self.run_app(command=["--help"])
        self.assertFalse(vm)
        self.assertEqual(command[1], "run")
        self.assertEqual(command[-3:], ["localhost/pipvm-tool", "tool", "--help"])
        self.assertIn("none", command[command.index("--network") + 1:][:1])

    def test_exe_and_shell(self):
        command, _ = self.run_app("--exe", "tool-extra")
        self.assertEqual(command[-2:], ["localhost/pipvm-tool", "tool-extra"])
        command, _ = self.run_app("--shell")
        self.assertEqual(command[-2:], ["localhost/pipvm-tool", "sh"])

    def test_net_flag_and_saved_setting(self):
        self.assertNotIn("--network", self.run_app("--net")[0])
        cli.set_setting(self.parse("set", "tool", "net", "on"))
        self.assertNotIn("--network", self.run_app()[0])
        self.assertIn("--network", self.run_app("--no-net")[0])

    def test_podman_flags_flag_and_saved_setting(self):
        flags = "--device /dev/bus/usb/001/010"
        self.assertNotIn("--device", self.run_app()[0])
        command, _ = self.run_app("--podman-flags", flags)
        self.assertEqual(command[command.index("--device") + 1], "/dev/bus/usb/001/010")
        cli.set_setting(self.parse("set", "tool", "podman-flags", flags))
        self.assertIn("--device", self.run_app()[0])
        self.assertNotIn("--device", self.run_app("--podman-flags=")[0])   # an empty flag is none, not the setting
        cli.set_setting(self.parse("set", "tool", "podman-flags", "default"))
        self.assertNotIn("--device", self.run_app()[0])
        self.assertIsNone(apps.get("tool").setting("podman-flags"))

    def test_podman_flags_that_cannot_be_split_are_refused_and_not_saved(self):
        with self.assertRaisesRegex(Error, "cannot be split"):
            cli.set_setting(self.parse("set", "tool", "podman-flags", "--device 'unclosed"))
        self.assertIsNone(apps.get("tool").setting("podman-flags"))
        with self.assertRaisesRegex(Error, "cannot be split"):
            self.run_app("--podman-flags", "--device 'unclosed")

    def test_info_shows_the_podman_flags(self):
        cli.set_setting(self.parse("set", "tool", "podman-flags", "--device /dev/null"))
        with patch("builtins.print") as shown:
            cli.info(self.parse("info", "tool"))
        self.assertIn("podman-flags\t--device /dev/null", [call.args[0] for call in shown.call_args_list])

    def test_the_current_directory_is_mounted_read_only_and_the_program_starts_there(self):
        cli.set_setting(self.parse("set", "tool", "mount-cwd", "ro"))
        command, _ = self.run_app()
        here = str(self.project)
        self.assertIn(f"{here}:{here}:ro", command)
        self.assertEqual(command[command.index("--workdir") + 1], here)
        command, _ = self.run_app("--mount-cwd", "rw")
        self.assertIn(f"{here}:{here}:rw", command)
        self.assertNotIn("--workdir", self.run_app("--mount-cwd", "off")[0])

    def test_the_home_directory_is_refused_before_anything_starts(self):
        os.chdir(self.home)
        with patch("pipvm.cli.subprocess.run") as ran, self.assertRaisesRegex(Error, "refusing to mount"):
            cli.run(self.parse("run", "--mount-cwd", "ro", "tool"))
        ran.assert_not_called()

    def test_your_config_directory_for_the_app_is_shared_read_write(self):
        config = self.directory / "config" / "tool"
        config.mkdir(parents=True)
        command, _ = self.run_app()
        self.assertIn(f"{config}:/home/pipvm/.config/tool:rw", command)

    def test_things_that_need_a_vm_are_refused(self):
        for options in (["--dbus", "org.a.Service"], ["--hostrun"], ["--vm-emulator"], ["--transport", "serial"],
                        ["--xephyr"]):
            with self.subTest(options=options), self.assertRaisesRegex(Error, "needs a VM"):
                self.run_app(*options)
        self.run_app("--no-xephyr")                    # turning a VM feature off is harmless

    def test_vm_only_settings_cannot_be_set(self):
        for setting in podman.UNSUPPORTED_SETTINGS:
            with self.subTest(setting=setting), self.assertRaisesRegex(Error, "needs a VM"):
                cli.set_setting(self.parse("set", "tool", setting, "on" if setting != "transport" else "net"))
        cli.set_setting(self.parse("set", "tool", "net", "on"))

    def test_info_names_the_backend(self):
        with patch("builtins.print") as shown:
            cli.info(self.parse("info", "tool"))
        self.assertIn("backend\tpodman", [call.args[0] for call in shown.call_args_list])


class X11Filter(PodmanCase):
    """A podman app's windows go through the X11 filter: only its socket is mounted, and DISPLAY points at it."""

    FILTER_SOCKET = Path("/tmp/.X11-unix/X61")

    def setUp(self):
        super().setUp()
        self.install()
        self.log.unlink()
        self.started = []

    @contextlib.contextmanager
    def fake_filter(self, mode, log_path):
        self.started.append((mode, Path(log_path)))
        try:
            yield self.FILTER_SOCKET
        finally:
            self.started.append("stopped")

    def run_app(self, *options, fails=None):
        with patch("pipvm.cli.x11_launch.filter_running", self.fake_filter), \
             patch("pipvm.cli.subprocess.run", side_effect=fails) as ran, patch("pipvm.cli.log"):
            ran.return_value.returncode = 0
            try:
                cli.run(self.parse("run", *options, "tool"))
            except RuntimeError:
                pass
        return ran.call_args.args[0]

    def test_off_by_default_so_the_container_has_no_display(self):
        command = self.run_app()
        self.assertEqual(self.started, [])
        self.assertFalse([word for word in command if "DISPLAY" in word or ".X11-unix" in word])

    def test_the_flag_starts_the_filter_and_mounts_only_its_socket(self):
        command = self.run_app("--x11", "own-only")
        self.assertEqual(self.started[0], ("own-only", apps.get("tool").directory / "x11.log"))
        self.assertIn(f"{self.FILTER_SOCKET}:/tmp/.X11-unix/X0:rw", command)
        self.assertIn("DISPLAY=:0", command)
        self.assertIn("none", command[command.index("--network") + 1:][:1])      # the display is the only way out
        self.assertEqual(sum(".X11-unix" in word for word in command), 1)         # not the real X11 directory

    def test_the_filter_is_stopped_when_the_run_ends_even_by_an_error(self):
        self.run_app("--x11", "geometry")
        self.assertEqual(self.started[-1], "stopped")
        self.started.clear()
        self.run_app("--x11", "geometry", fails=RuntimeError("podman blew up"))
        self.assertEqual(self.started[-1], "stopped")

    def test_the_saved_setting_is_used_and_the_flag_beats_it(self):
        cli.set_setting(self.parse("set", "tool", "x11", "geometry"))
        self.run_app()
        self.assertEqual(self.started[0][0], "geometry")
        self.started.clear()
        self.run_app("--x11", "off")
        self.assertEqual(self.started, [])
        cli.set_setting(self.parse("set", "tool", "x11", "default"))
        self.run_app()
        self.assertEqual(self.started, [])

    def test_install_can_turn_it_on(self):
        self.install("--x11", "geometry", "--name", "other")
        self.assertEqual(apps.get("other").setting("x11"), "geometry")

    def test_a_vm_app_can_use_it(self):
        vm = apps.App("vmapp")
        vm.directory.mkdir(parents=True)
        vm.disk.write_text("")
        vm.meta.write_text("{}")
        cli.set_setting(self.parse("set", "vmapp", "x11", "own-only"))
        self.assertEqual(apps.get("vmapp").setting("x11"), "own-only")

    def test_info_shows_it(self):
        cli.set_setting(self.parse("set", "tool", "x11", "own-only"))
        with patch("builtins.print") as shown:
            cli.info(self.parse("info", "tool"))
        self.assertIn("x11\town-only", [call.args[0] for call in shown.call_args_list])


class FilterLauncher(PodmanCase):
    def setUp(self):
        super().setUp()
        from pipvm.x11_filter import launch
        self.launch = launch
        self.sockets = self.directory / "x11"
        self.sockets.mkdir()
        patcher = patch.object(launch, "SOCKET_DIR", self.sockets)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.processes = []

    def fake_popen(self, listens=True, exits=None):
        def popen(argv, **kwargs):
            process = type("P", (), {})()
            process.argv, process.stopped, process.returncode = argv, False, exits
            process.poll = lambda: exits
            process.terminate = lambda: setattr(process, "stopped", True)
            process.wait = lambda timeout=None: 0
            process.kill = process.terminate
            if listens:
                number = argv[argv.index("--listen") + 1].lstrip(":")
                (self.sockets / f"X{number}").write_text("")
            self.processes.append(process)
            return process
        return popen

    def test_the_command_line(self):
        line = self.launch.command(":0", 61, "geometry")
        self.assertEqual(line[1:3], ["-m", "pipvm.x11_filter"])
        for words in ([ "--display", ":0"], ["--listen", ":61"]):
            self.assertEqual(line[line.index(words[0]):][:2], words)
        self.assertIn("--own-only", line)
        self.assertIn("--allow-geometry", line)
        self.assertNotIn("--allow-geometry", self.launch.command(":0", 61, "own-only"))
        with self.assertRaisesRegex(Error, "not an X11 mode"):
            self.launch.command(":0", 61, "everything")

    def test_the_modes_are_own_only_and_every_combination_of_what_may_be_added(self):
        modes = self.launch.MODES
        self.assertEqual(modes[0], "own-only")
        self.assertEqual(len(modes), 1 + 7)
        self.assertIn("geometry+clipboard", modes)
        self.assertNotIn("clipboard+geometry", modes)            # one spelling for each
        for mode in modes[1:]:
            flags = self.launch.command(":0", 61, mode)
            for feature, flag in self.launch.FEATURE_FLAGS.items():
                self.assertEqual(flag in flags, feature in mode.split("+"), (mode, flag))

    def test_it_yields_the_socket_and_stops_the_filter_and_removes_the_socket_afterwards(self):
        with patch("pipvm.x11_filter.launch.subprocess.Popen", self.fake_popen()):
            with self.launch.filter_running("own-only", self.directory / "log", display=":0") as socket:
                self.assertTrue(socket.exists())
                self.assertEqual(socket.parent, self.sockets)
                self.assertFalse(self.processes[0].stopped)
        self.assertTrue(self.processes[0].stopped)
        self.assertFalse(socket.exists())

    def test_it_picks_a_display_that_is_free(self):
        (self.sockets / f"X{self.launch.FIRST_DISPLAY}").write_text("")
        with patch("pipvm.x11_filter.launch.subprocess.Popen", self.fake_popen()):
            with self.launch.filter_running("own-only", self.directory / "log", display=":0") as socket:
                self.assertEqual(socket.name, f"X{self.launch.FIRST_DISPLAY + 1}")

    def test_a_filter_that_dies_at_once_is_an_error_that_names_the_log(self):
        with patch("pipvm.x11_filter.launch.subprocess.Popen", self.fake_popen(listens=False, exits=2)), \
             self.assertRaisesRegex(Error, "stopped at once.*log"):
            with self.launch.filter_running("own-only", self.directory / "log", display=":0"):
                pass

    def test_no_display_is_an_error(self):
        with patch.dict(os.environ), self.assertRaisesRegex(Error, "no DISPLAY"):
            os.environ.pop("DISPLAY", None)
            with self.launch.filter_running("own-only", self.directory / "log"):
                pass


if __name__ == "__main__":
    unittest.main()
