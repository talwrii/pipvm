"""keep-warm: a VM that stays up between runs (pipvm.warm). Needs neither qemu nor a real VM."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pipvm import apps, cli, vm, warm
from pipvm.util import Error
from pipvm.vm import Share

OPTIONS = dict(net=False, memory="1G", cpus=2, shares=[Share(Path("/cfg"), "config", "/home/x/.config/tool")],
               transport="net", boot=None, qemu_flags=[])


class WarmCase(unittest.TestCase):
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
        self.processes = []
        self.addCleanup(self.kill_processes)

    def kill_processes(self):
        for process in self.processes:
            process.kill()
            process.wait()

    def fake_server(self, signature=None, idle="forever", port=2222):
        """A real process that looks like the server to pipvm.warm, and a state file for it."""
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "warm-serve"])
        self.processes.append(process)
        deadline = time.time() + 5
        while not warm._is_server(process.pid) and time.time() < deadline:
            time.sleep(0.02)
        warm.directory(self.app).mkdir(parents=True, exist_ok=True)
        state = {"pid": process.pid, "qemu": None, "port": port, "started": time.time(), "idle": idle,
                 "signature": signature if signature is not None else warm.signature(OPTIONS)}
        (warm.directory(self.app) / "state.json").write_text(json.dumps(state))
        return process


class Settings(WarmCase):
    def test_times_forever_and_never(self):
        self.assertEqual(warm.parse_keep_warm("forever"), "forever")
        self.assertEqual(warm.parse_keep_warm("90s"), 90)
        self.assertEqual(warm.parse_keep_warm("30m"), 1800)
        self.assertEqual(warm.parse_keep_warm("2H"), 7200)
        self.assertEqual(warm.parse_keep_warm("1d"), 86400)
        self.assertEqual(warm.parse_keep_warm("45"), 45)
        for off in ("never", "off", "default", "", None):
            self.assertIsNone(warm.parse_keep_warm(off))

    def test_nonsense_is_refused(self):
        for bad in ("0", "0m", "-5m", "soon", "5x", "m"):
            with self.assertRaises(Error, msg=bad):
                warm.parse_keep_warm(bad)

    def test_the_saved_setting_decides_and_fresh_overrides_it(self):
        self.assertIsNone(warm.wanted(self.app))
        self.app.set_setting("keep-warm", "30m")
        self.assertEqual(warm.wanted(self.app), 1800)
        self.assertIsNone(warm.wanted(self.app, fresh=True))

    def test_pip_vm_set_saves_it_and_never_forgets_it(self):
        with patch("pipvm.cli.log"):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "keep-warm", "30m"]))
            self.assertEqual(self.app.setting("keep-warm"), "30m")
            cli.set_setting(cli.parser().parse_args(["set", "tool", "keep-warm", "never"]))
        self.assertIsNone(self.app.setting("keep-warm"))
        with self.assertRaises(Error):
            cli.set_setting(cli.parser().parse_args(["set", "tool", "keep-warm", "5x"]))

    def test_the_install_flag_and_the_run_flag_exist(self):
        parsed = cli.parser().parse_args(["install", "--keep-warm", "forever", "tool"])
        self.assertEqual(parsed.keep_warm, "forever")
        self.assertTrue(cli.parser().parse_args(["run", "--fresh", "tool"]).fresh)


class Signature(WarmCase):
    def test_it_is_the_same_for_the_same_options_however_they_are_spelled(self):
        other = dict(OPTIONS, cpus="2", net=0, qemu_flags=(),
                     shares=[Share("/cfg", "config", "/home/x/.config/tool", False)])    # str path, explicit False
        self.assertEqual(warm.signature(OPTIONS), warm.signature(other))

    def test_what_is_decided_when_qemu_starts_changes_it(self):
        base = warm.signature(OPTIONS)
        for change in (dict(net=True), dict(memory="2G"), dict(cpus=4), dict(transport="serial"),
                       dict(qemu_flags=["-device", "x"]), dict(boot=("k", "i", "a")),
                       dict(shares=[Share(Path("/other"), "config", "/home/x/.config/tool")])):
            self.assertNotEqual(warm.signature(dict(OPTIONS, **change)), base, change)


class State(WarmCase):
    def test_no_state_means_no_warm_vm(self):
        self.assertIsNone(warm.read_state(self.app))
        self.assertIsNone(warm.status(self.app))

    def test_a_state_file_whose_server_died_is_removed(self):
        warm.directory(self.app).mkdir(parents=True)
        path = warm.directory(self.app) / "state.json"
        path.write_text(json.dumps({"pid": 2 ** 22 + 12345, "started": 0, "idle": "forever", "signature": {}}))
        self.assertIsNone(warm.read_state(self.app))
        self.assertFalse(path.exists())

    def test_a_live_server_is_found(self):
        process = self.fake_server()
        self.assertEqual(warm.read_state(self.app)["pid"], process.pid)
        self.assertIn("running since", warm.status(self.app))
        self.assertIn("forever", warm.status(self.app))

    def test_a_pid_that_is_some_other_program_is_not_taken_for_the_server(self):
        warm.directory(self.app).mkdir(parents=True)
        (warm.directory(self.app) / "state.json").write_text(
            json.dumps({"pid": os.getpid(), "started": 0, "idle": "forever", "signature": {}}))
        self.assertIsNone(warm.read_state(self.app))

    def test_stop_ends_the_server_and_forgets_it(self):
        process = self.fake_server()
        self.assertTrue(warm.stop(self.app))
        process.wait(5)
        self.assertEqual(process.returncode, -signal.SIGTERM)
        self.assertIsNone(warm.read_state(self.app))
        self.assertFalse(warm.stop(self.app))     # nothing left to stop


class Ensure(WarmCase):
    def ensure(self, options=OPTIONS, idle="forever"):
        machine_class = MagicMock()
        machine = warm.ensure(self.app, "key", options, idle, machine_class=machine_class)
        return machine, machine_class

    def test_a_running_warm_vm_with_the_right_signature_is_used_without_starting_anything(self):
        self.fake_server(port=4321)
        with patch("pipvm.warm.start", side_effect=AssertionError("must not start")):
            machine, machine_class = self.ensure()
        machine_class.return_value.attach.assert_called_once_with(4321)
        self.assertIs(machine, machine_class.return_value.attach.return_value)

    def test_the_first_run_starts_it(self):
        def start(app, key, options, idle, want):
            self.fake_server(signature=want, idle=idle, port=5555)
        with patch("pipvm.warm.start", side_effect=start) as started:
            _, machine_class = self.ensure()
        started.assert_called_once()
        machine_class.return_value.attach.assert_called_once_with(5555)

    def test_one_started_differently_is_replaced(self):
        old = self.fake_server(signature={"net": True})
        def start(app, key, options, idle, want):
            self.fake_server(signature=want, idle=idle, port=6666)
        with patch("pipvm.warm.start", side_effect=start), patch("pipvm.warm.log"):
            _, machine_class = self.ensure()
        old.wait(5)                                # it was stopped
        machine_class.return_value.attach.assert_called_once_with(6666)

    def test_a_changed_idle_time_replaces_it_too(self):
        old = self.fake_server(idle=60)
        def start(app, key, options, idle, want):
            self.fake_server(signature=want, idle=idle, port=7777)
        with patch("pipvm.warm.start", side_effect=start), patch("pipvm.warm.log"):
            self.ensure(idle="forever")
        old.wait(5)


class Session(WarmCase):
    def test_not_kept_warm_is_a_fresh_vm_that_is_stopped_after_the_run(self):
        machine_class = MagicMock()
        fresh = machine_class.return_value.__enter__.return_value
        with warm.session(self.app, self.directory / "logs", "key", OPTIONS, None, machine_class=machine_class) as machine:
            self.assertIs(machine, fresh)
            fresh.wait_ready.assert_called_once()
            fresh.mount_shares.assert_called_once()
            self.assertEqual(machine_class.call_args.kwargs["snapshot"], True)
        machine_class.return_value.__exit__.assert_called_once()

    def test_kept_warm_is_attached_and_never_stopped_and_the_run_is_marked(self):
        self.fake_server(port=4242)
        machine_class = MagicMock()
        with warm.session(self.app, self.directory / "logs", "key", OPTIONS, "forever",
                          machine_class=machine_class) as machine:
            self.assertEqual(os.listdir(warm.directory(self.app) / "clients"), [str(os.getpid())])
            self.assertIs(machine, machine_class.return_value.attach.return_value)
        machine_class.return_value.__exit__.assert_not_called()
        self.assertEqual(os.listdir(warm.directory(self.app) / "clients"), [])
        self.assertTrue((warm.directory(self.app) / "used").exists())

    def test_runs_that_share_a_forwarded_socket_take_turns(self):
        self.fake_server()
        with warm.in_use(self.app, exclusive=True):
            blocked = subprocess.run(
                [sys.executable, "-c", "import fcntl,sys; f=open(sys.argv[1],'a'); "
                 "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)", str(warm.directory(self.app) / "run.lock")],
                capture_output=True)
        self.assertNotEqual(blocked.returncode, 0)     # the lock was held while the run was in progress


class Idle(WarmCase):
    def test_a_run_in_progress_means_not_idle(self):
        with warm.in_use(self.app):
            self.assertEqual(warm._idle_for(self.app, time.time() - 1000), 0)

    def test_a_mark_left_by_a_dead_run_is_cleaned_up(self):
        clients = warm.directory(self.app) / "clients"
        clients.mkdir(parents=True)
        (clients / str(2 ** 22 + 54321)).touch()
        self.assertGreater(warm._idle_for(self.app, time.time() - 100), 99)
        self.assertEqual(os.listdir(clients), [])

    def test_idle_time_counts_from_the_last_run_or_the_start(self):
        base = warm.directory(self.app)
        base.mkdir(parents=True)
        (base / "used").touch()
        os.utime(base / "used", (time.time() - 30, time.time() - 30))
        self.assertAlmostEqual(warm._idle_for(self.app, time.time() - 500), 30, delta=2)    # the last run, 30s ago
        os.utime(base / "used", (time.time() - 900, time.time() - 900))
        self.assertAlmostEqual(warm._idle_for(self.app, time.time() - 5), 5, delta=2)       # started after it: 5s ago


class Serve(WarmCase):
    def run_server(self, idle):
        (warm.directory(self.app)).mkdir(parents=True)
        (warm.directory(self.app) / "params.json").write_text(json.dumps({
            "disk": str(self.app.disk), "key": "key", "idle": idle, "signature": warm.signature(OPTIONS),
            "options": {"net": False, "memory": "1G", "cpus": 2, "transport": "net",
                        "shares": [["/cfg", "config", "/home/x/.config/tool", False]], "boot": None,
                        "qemu_flags": []}}))
        seen = {}
        fake = MagicMock()
        fake.__enter__.return_value = fake
        fake.alive.return_value = True
        fake.port = 3333
        fake.proc.pid = 4242

        def machine_class(*args, **kwargs):
            seen["kwargs"] = kwargs
            return fake
        with patch("pipvm.warm.Machine", machine_class), patch("pipvm.warm.POLL", 0.05):
            status = warm.serve("tool")
        return status, fake, seen

    def test_it_stops_itself_when_idle_and_removes_its_state(self):
        started = time.time()
        status, fake, seen = self.run_server(idle=1)
        self.assertEqual(status, 0)
        self.assertGreaterEqual(time.time() - started, 1)
        fake.wait_ready.assert_called_once()
        fake.mount_shares.assert_called_once()
        fake.__exit__.assert_called_once()                     # the VM was stopped
        self.assertFalse((warm.directory(self.app) / "state.json").exists())
        self.assertTrue(seen["kwargs"]["snapshot"])            # still a throwaway disk
        self.assertEqual(seen["kwargs"]["shares"], [Share(Path("/cfg"), "config", "/home/x/.config/tool", False)])

    def test_the_state_says_what_is_up_and_it_stops_when_the_vm_dies(self):
        stopper = {}

        def alive():
            stopper["state"] = json.loads((warm.directory(self.app) / "state.json").read_text())
            return False                                       # the VM "dies" on the first check

        (warm.directory(self.app)).mkdir(parents=True)
        status = None
        with patch("pipvm.warm.POLL", 0.05), patch("pipvm.warm.Machine") as machine_class:
            fake = machine_class.return_value
            fake.__enter__.return_value = fake
            fake.alive.side_effect = alive
            fake.port = 3333
            fake.proc.pid = 4242
            (warm.directory(self.app) / "params.json").write_text(json.dumps({
                "disk": str(self.app.disk), "key": "key", "idle": "forever", "signature": {"x": 1},
                "options": {"net": False, "memory": "1G", "cpus": 2, "transport": "net", "shares": [],
                            "boot": None, "qemu_flags": []}}))
            status = warm.serve("tool")
        self.assertEqual(status, 0)
        self.assertEqual(stopper["state"]["port"], 3333)
        self.assertEqual(stopper["state"]["qemu"], 4242)
        self.assertEqual(stopper["state"]["signature"], {"x": 1})
        self.assertEqual(stopper["state"]["idle"], "forever")
        self.assertFalse((warm.directory(self.app) / "state.json").exists())


class MachineAttach(unittest.TestCase):
    def test_attaching_only_sets_the_port_and_returns_the_machine(self):
        machine = vm.Machine("disk", "logs", key="key")
        self.assertIs(machine.attach(4444), machine)
        self.assertEqual(machine.port, 4444)
        self.assertIn("4444", machine._ssh())


if __name__ == "__main__":
    unittest.main()
