import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from pip_vm_hostrun import Denied, HostrunError, call, jailed, output, propose_policy, run
from pip_vm_hostrun import cli, policy
from pip_vm_hostrun.common import check_argv, display
from pip_vm_hostrun.server import Server


class ServeOptions(unittest.TestCase):
    def parse(self, *argv, env=None):
        with patch.dict(os.environ, env or {}, clear=False):
            if env is None:
                os.environ.pop("HOSTRUN_APPROVE_CMD", None)
            return cli.server_parser().parse_args(["serve", *argv, "tool"])

    def test_no_approver_and_refusing_unknown_commands_by_default(self):
        args = self.parse()
        self.assertIsNone(args.approve_cmd)
        self.assertFalse(args.ask_unknown)

    def test_the_approver_comes_from_the_environment(self):
        self.assertEqual(self.parse(env={"HOSTRUN_APPROVE_CMD": "my-approver --gui"}).approve_cmd,
                         "my-approver --gui")

    def test_the_flag_beats_the_environment(self):
        args = self.parse("--approve-cmd", "other", env={"HOSTRUN_APPROVE_CMD": "mine"})
        self.assertEqual(args.approve_cmd, "other")

    def test_an_empty_environment_variable_means_the_terminal(self):
        self.assertIsNone(self.parse(env={"HOSTRUN_APPROVE_CMD": ""}).approve_cmd)

    def test_ask_unknown_is_a_flag(self):
        self.assertTrue(self.parse("--ask-unknown").ask_unknown)

    def test_gui_asker_overrides_the_environment_approver(self):
        args = self.parse("--ask-gui", env={"HOSTRUN_APPROVE_CMD": "other"})
        self.assertTrue(args.ask_gui)
        with patch("pip_vm_hostrun.cli.Server") as server:
            cli.server_main(["serve", "--ask-gui", "tool"])
        self.assertIs(server.call_args.kwargs["approver"], cli.gui_approver)

    def test_gui_and_explicit_approver_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            self.parse("--ask-gui", "--approve-cmd", "other")


class PolicyTests(unittest.TestCase):
    def test_first_match_wins_and_unknown_is_refused_by_default(self):
        rules = policy.parse("""
            # comment
            deny  sudo ...
            allow podman ps ...
            ask   iw phy * set netns *
        """)
        self.assertEqual(policy.decide(rules, ["sudo", "ls"]), "deny")
        self.assertEqual(policy.decide(rules, ["podman", "ps", "-a"]), "allow")
        self.assertEqual(policy.decide(rules, ["podman", "ps"]), "allow")
        self.assertEqual(policy.decide(rules, ["podman", "rm"]), "deny")
        self.assertEqual(policy.decide(rules, ["iw", "phy", "phy1", "set", "netns", "12"]), "ask")   # an explicit ask
        self.assertEqual(policy.decide([], ["anything"]), "deny")
        self.assertEqual(policy.decide([], ["anything"], unknown="ask"), "ask")
        self.assertIsNone(policy.find(rules, ["podman", "rm"]))
        self.assertEqual(policy.find(rules, ["sudo", "ls"]).action, "deny")

    def test_globs_do_not_span_words_and_lengths_must_match(self):
        rules = policy.parse("allow echo *")
        self.assertEqual(policy.decide(rules, ["echo", "a"]), "allow")
        self.assertEqual(policy.decide(rules, ["echo", "a", "b"]), "deny")   # no `...`
        self.assertEqual(policy.decide(rules, ["echo"]), "deny")

    def test_a_regexp_word_must_match_the_whole_word(self):
        rules = policy.parse(r"allow echo 'regexp:[a-z]{1,3}'")
        self.assertEqual(policy.decide(rules, ["echo", "abc"]), "allow")
        self.assertEqual(policy.decide(rules, ["echo", "abcd"]), "deny")     # too long, not a prefix match
        self.assertEqual(policy.decide(rules, ["echo", "xabc"]), "deny")     # nor a suffix match
        self.assertEqual(policy.decide(rules, ["echo", "ab;c"]), "deny")

    def test_a_regexp_word_can_stop_a_command_language_chaining(self):
        rules = policy.parse(r"""allow i3-msg 'regexp:exec flatpak run [A-Za-z.]+'""")
        self.assertEqual(policy.decide(rules, ["i3-msg", "exec flatpak run org.signal.Signal"]), "allow")
        self.assertEqual(policy.decide(rules, ["i3-msg", "exec flatpak run x; exec rm -rf /"]), "deny")
        self.assertEqual(policy.decide(rules, ["i3-msg", "exec flatpak run x\nexec y"]), "deny")   # . and $ stay on a line

    def test_regexps_and_globs_mix_and_a_regexp_does_not_span_words(self):
        rules = policy.parse("allow podman 'regexp:ps|images' ...")
        self.assertEqual(policy.decide(rules, ["podman", "ps", "-a"]), "allow")
        self.assertEqual(policy.decide(rules, ["podman", "images"]), "allow")
        self.assertEqual(policy.decide(rules, ["podman", "rm"]), "deny")
        self.assertEqual(policy.decide(rules, ["podman", "ps -a"]), "deny")

    def test_a_bad_regexp_is_an_error_naming_the_line(self):
        with self.assertRaises(HostrunError) as caught:
            policy.parse("allow ls\nallow echo 'regexp:[unclosed'")
        self.assertIn("policy line 2", str(caught.exception))
        self.assertIn("bad regexp", str(caught.exception))

    def test_exact_rule_does_not_turn_a_regexp_looking_word_into_a_regexp(self):
        argv = ["echo", "regexp:.*"]
        rules = policy.parse(policy.exact_rule(argv))
        self.assertEqual(policy.decide(rules, argv), "allow")
        self.assertEqual(policy.decide(rules, ["echo", "regexp:anything"]), "deny")

    def test_allow_everything_is_not_expressible_by_accident(self):
        with self.assertRaises(HostrunError):
            policy.parse("allow ...")
        with self.assertRaises(HostrunError):
            policy.parse("allow")
        with self.assertRaises(HostrunError):
            policy.parse("permit ls")

    def test_exact_rule_matches_only_that_argv(self):
        argv = ["echo", "a*b", "it's [x]"]
        rules = policy.parse(policy.exact_rule(argv))
        self.assertEqual(policy.decide(rules, argv), "allow")
        self.assertEqual(policy.decide(rules, ["echo", "aXb", "it's [x]"]), "deny")


class ValidationTests(unittest.TestCase):
    def test_bad_argv_is_refused(self):
        for bad in ([], "ls", [""], ["ls", 1], ["a\0b"], ["x"] * 1001, ["x" * 200000]):
            with self.assertRaises(HostrunError):
                check_argv(bad)

    def test_display_spells_out_unprintable(self):
        self.assertEqual(display(["echo", "a b"]), "echo 'a b'")
        self.assertIn("\\n", display(["echo", "a\nb"]))


class LocalTests(unittest.TestCase):
    def test_not_jailed_just_runs_here(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HOSTRUN_SOCKET", None)
            self.assertFalse(jailed())
            self.assertEqual(output(["echo", "hi"]), "hi\n")
            self.assertEqual(call(["sh", "-c", "exit 3"]), 3)


class Roundtrip(unittest.TestCase):
    """A real server on a real unix socket, with a scripted approver."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hr"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.asked = []
        self.answer = "no"
        self.server = Server("t", approver=self.approve, policy_file=self.tmp / "t.policy",
                             directory=self.tmp / "d", timeout=5, ask_unknown=True)
        self.server.bind()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        env = patch.dict(os.environ, {"HOSTRUN_SOCKET": str(self.server.socket_path)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.server.close)

    def approve(self, shown, argv, heading=None):
        self.asked.append(argv)
        self.shown = (shown, heading)
        return self.answer

    def policy(self, text):
        (self.tmp / "t.policy").write_text(text)

    def test_socket_and_dir_are_private(self):
        self.assertEqual(stat.S_IMODE(self.server.socket_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.server.directory.stat().st_mode), 0o700)

    def test_allowed_command_runs_and_streams_output_and_exit(self):
        self.policy("allow sh -c ...\n")
        self.assertTrue(jailed())
        done = run(["sh", "-c", "echo out; echo err >&2; exit 4"], capture_output=True, text=True)
        self.assertEqual((done.stdout, done.stderr, done.returncode), ("out\n", "err\n", 4))
        self.assertEqual(self.asked, [])   # allowed by policy: nobody was asked

    def test_stdin_and_binary_output(self):
        self.policy("allow cat\nallow printf ...\n")
        self.assertEqual(run(["cat"], input="hello", capture_output=True, text=True).stdout, "hello")
        done = run(["printf", r"\000\377"], capture_output=True)
        self.assertEqual(done.stdout, b"\x00\xff")

    def test_unmatched_is_asked_and_no_means_denied(self):
        self.answer = "no"
        with self.assertRaises(Denied):
            run(["echo", "hi"], capture_output=True)
        self.assertEqual(self.asked, [["echo", "hi"]])

    def test_yes_once_runs_but_does_not_remember(self):
        self.answer = "once"
        self.assertEqual(output(["echo", "hi"]), "hi\n")
        output(["echo", "hi"])
        self.assertEqual(len(self.asked), 2)

    def test_always_remembers_only_that_exact_command(self):
        self.answer = "always"
        output(["echo", "hi"])
        self.answer = "no"
        self.assertEqual(output(["echo", "hi"]), "hi\n")          # remembered: not asked again
        with self.assertRaises(Denied):
            output(["echo", "other"])                              # a different argv is
        self.assertEqual(len(self.asked), 2)

    def test_deny_rule_beats_everything_and_never_asks(self):
        self.policy("deny rm ...\n")
        self.answer = "once"
        with self.assertRaises(Denied):
            run(["rm", "-rf", "/nonexistent"])
        self.assertEqual(self.asked, [])

    def test_no_shell_so_metacharacters_are_just_text(self):
        self.policy("allow echo ...\n")
        self.assertEqual(output(["echo", "a; touch /tmp/should-not-exist-hostrun"]),
                         "a; touch /tmp/should-not-exist-hostrun\n")
        self.assertFalse(os.path.exists("/tmp/should-not-exist-hostrun"))

    def test_only_the_argv_is_sent_never_environment_or_cwd(self):
        import json
        import socket
        path = self.tmp / "fake.sock"
        fake = socket.socket(socket.AF_UNIX)
        fake.bind(str(path))
        fake.listen(1)
        got = []

        def serve():
            conn, _ = fake.accept()
            with conn, conn.makefile("rwb") as f:
                got.append(json.loads(f.readline()))
                f.write(b'{"exit": 0}\n')
                f.flush()
        thread = threading.Thread(target=serve)
        thread.start()
        with patch.dict(os.environ, {"HOSTRUN_SOCKET": str(path), "SECRET_FROM_JAIL": "x"}):
            run(["echo", "hi"], capture_output=True)
        thread.join()
        fake.close()
        self.assertEqual(got, [{"v": 1, "argv": ["echo", "hi"], "tty": [False, False, False]}])

    def test_server_does_not_pass_a_jail_chosen_environment_to_popen(self):
        self.policy("allow true\n")
        real = subprocess.Popen
        seen = {}

        def spy(argv, **kw):
            seen.update(kw)
            return real(argv, **kw)
        with patch("pip_vm_hostrun.server.subprocess.Popen", spy):
            call(["true"])
        self.assertNotIn("env", seen)
        self.assertNotIn("cwd", seen)

    def test_missing_command_is_an_error_not_a_crash(self):
        self.policy("allow no-such-command-hostrun ...\nallow true\n")
        with self.assertRaises(HostrunError):
            run(["no-such-command-hostrun"])
        self.assertEqual(call(["true"]), 0)

    def test_malformed_request_gets_an_error_and_server_survives(self):
        import socket
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(self.server.socket_path))
        s.sendall(b"not json\n")
        self.assertIn(b"error", s.recv(1000))
        s.close()
        self.policy("allow true\n")
        self.assertEqual(call(["true"]), 0)

    def test_timeout_kills_the_command(self):
        self.policy("allow sleep ...\n")
        self.server.timeout = 0.3
        with self.assertRaises(HostrunError):
            run(["sleep", "5"])

    def test_one_server_per_jail(self):
        other = Server("t", directory=self.server.directory)
        with self.assertRaises(HostrunError):
            other.bind()

    def test_stale_socket_is_replaced(self):
        self.server.close()
        d = self.tmp / "d2"
        d.mkdir(mode=0o700)
        (d / "hostrun.sock").write_text("stale")
        s = Server("t2", directory=d)
        s.bind()
        self.addCleanup(s.close)
        self.assertTrue(stat.S_ISSOCK((d / "hostrun.sock").stat().st_mode))

    def test_group_accessible_directory_is_refused(self):
        d = self.tmp / "open"
        d.mkdir()
        d.chmod(0o755)
        with self.assertRaises(HostrunError):
            Server("t3", directory=d).bind()


class DefaultDeny(unittest.TestCase):
    """A host that was not told to ask about unknown commands refuses them, and says so."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hr"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.asked, self.logged = [], []
        self.server = Server("t", approver=lambda shown, argv, heading=None: self.asked.append(argv) or "once",
                             policy_file=self.tmp / "t.policy", directory=self.tmp / "d", timeout=5,
                             log=self.logged.append)
        self.server.bind()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        env = patch.dict(os.environ, {"HOSTRUN_SOCKET": str(self.server.socket_path)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.server.close)

    def policy(self, text):
        (self.tmp / "t.policy").write_text(text)

    def test_an_unknown_command_is_refused_without_asking_and_the_refusal_is_logged(self):
        self.policy("allow true\n")
        with self.assertRaises(Denied) as caught:
            output(["echo", "hi"])
        self.assertEqual(self.asked, [])
        self.assertIn("no policy rule matches: echo hi", str(caught.exception))
        self.assertIn("--ask-unknown", str(caught.exception))
        self.assertEqual(self.logged, ["hostrun: refused, no policy rule matches: echo hi"])

    def test_with_no_policy_file_at_all_everything_is_refused(self):
        with self.assertRaises(Denied):
            output(["true"])
        self.assertEqual(self.asked, [])

    def test_allowed_commands_still_run(self):
        self.policy("allow echo ...\n")
        self.assertEqual(output(["echo", "hi"]), "hi\n")
        self.assertEqual(self.logged, [])

    def test_an_explicit_ask_rule_still_asks(self):
        self.policy("ask echo ...\n")
        self.assertEqual(output(["echo", "hi"]), "hi\n")
        self.assertEqual(self.asked, [["echo", "hi"]])

    def test_a_deny_rule_is_reported_as_one(self):
        self.policy("deny rm ...\n")
        with self.assertRaises(Denied) as caught:
            output(["rm", "x"])
        self.assertIn("not allowed on the host", str(caught.exception))
        self.assertEqual(self.logged, ["hostrun: refused: rm x"])

    def test_a_proposed_policy_is_refused_and_nothing_is_asked_or_written(self):
        with self.assertRaises(Denied) as caught:
            propose_policy("allow true\n")
        self.assertIn("--ask-unknown", str(caught.exception))
        self.assertEqual(self.asked, [])
        self.assertFalse((self.tmp / "t.policy").exists())


class Proposals(Roundtrip):
    """A host that asks about unknown commands also takes a proposed policy, after showing all of it."""

    POLICY = "# rules\nallow echo ...\nask   sudo ...\n"

    def test_a_new_policy_is_shown_whole_and_written_private_when_accepted(self):
        self.answer = "once"
        self.assertEqual(propose_policy(self.POLICY), ("installed", str(self.tmp / "t.policy")))
        shown, heading = self.shown
        self.assertIn("allow echo ...", shown)
        self.assertIn("ask   sudo ...", shown)
        self.assertIn("2 rules", heading)
        self.assertEqual((self.tmp / "t.policy").read_text(), self.POLICY)
        self.assertEqual(stat.S_IMODE((self.tmp / "t.policy").stat().st_mode), 0o600)
        self.assertEqual(self.asked, [None])
        self.assertEqual(output(["echo", "hi"]), "hi\n")     # and it is the policy from now on

    def test_declining_writes_nothing(self):
        self.answer = "no"
        with self.assertRaises(Denied):
            propose_policy(self.POLICY)
        self.assertFalse((self.tmp / "t.policy").exists())

    def test_the_same_policy_again_asks_nothing(self):
        self.policy(self.POLICY)
        self.assertEqual(propose_policy(self.POLICY), ("unchanged", str(self.tmp / "t.policy")))
        self.assertEqual(self.asked, [])

    def test_a_different_policy_is_replaced_after_showing_what_changes_and_the_old_one_is_kept(self):
        self.policy("allow mine ...\n")
        self.answer = "once"
        what, path = propose_policy(self.POLICY)
        self.assertEqual((what, path), ("replaced", str(self.tmp / "t.policy")))
        self.assertEqual((self.tmp / "t.policy").read_text(), self.POLICY)
        self.assertEqual((self.tmp / "t.policy.old").read_text(), "allow mine ...\n")
        self.assertEqual(stat.S_IMODE((self.tmp / "t.policy.old").stat().st_mode), 0o600)
        shown, heading = self.shown
        self.assertIn("REPLACES", heading)
        self.assertIn("t.policy.old", heading)
        self.assertIn("-allow mine ...", shown)         # what goes
        self.assertIn("+allow echo ...", shown)         # what comes
        self.assertIn("ask   sudo ...", shown)          # and the whole new text

    def test_declining_a_replacement_leaves_the_existing_policy_alone(self):
        self.policy("allow mine ...\n")
        self.answer = "no"
        with self.assertRaises(Denied):
            propose_policy(self.POLICY)
        self.assertEqual((self.tmp / "t.policy").read_text(), "allow mine ...\n")
        self.assertFalse((self.tmp / "t.policy.old").exists())

    def test_a_new_policy_has_no_diff_and_no_backup(self):
        self.answer = "once"
        propose_policy(self.POLICY)
        self.assertNotIn("what changes", self.shown[0])
        self.assertNotIn("REPLACES", self.shown[1])
        self.assertFalse((self.tmp / "t.policy.old").exists())

    def test_an_invalid_policy_is_an_error_and_nobody_is_asked(self):
        for bad in ("", "# only a comment\n", "permit ls\n", "allow ...\n", "allow ls\0\n", "allow x\n" * 100000):
            with self.assertRaises(HostrunError, msg=bad[:20]):
                propose_policy(bad)
        self.assertEqual(self.asked, [])
        self.assertFalse((self.tmp / "t.policy").exists())

    def test_no_temporary_file_is_left_behind(self):
        self.answer = "once"
        propose_policy(self.POLICY)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.is_file()), ["t.policy"])

    def test_not_in_a_jail_there_is_nobody_to_propose_to(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HOSTRUN_SOCKET")
            with self.assertRaises(HostrunError):
                propose_policy(self.POLICY)

    def test_the_request_must_be_well_formed(self):
        import json
        import socket
        for request in ({"v": 1, "op": "propose-policy"}, {"v": 1, "op": "propose-policy", "text": 5},
                        {"v": 1, "op": "something-else"}, [1]):
            conn = socket.socket(socket.AF_UNIX)
            conn.connect(str(self.server.socket_path))
            with conn, conn.makefile("rwb") as f:
                f.write(json.dumps(request).encode() + b"\n")
                f.flush()
                self.assertIn("malformed", json.loads(f.readline())["error"], request)
        self.assertEqual(self.asked, [])


class Approvers(unittest.TestCase):
    """The terminal approver, with /dev/tty faked."""

    def ask(self, typed, shown, argv, heading=None):
        import io

        class Fake(io.StringIO):
            written = ""

            def write(self, text):
                Fake.written += text
                return len(text)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False
        tty = Fake(typed)
        with patch("builtins.open", lambda path, mode="r": tty):
            from pip_vm_hostrun.server import tty_approver
            return tty_approver(shown, argv, heading), Fake.written

    def test_a_command_can_be_allowed_once_or_always(self):
        self.assertEqual(self.ask("y\n", "echo hi", ["echo", "hi"])[0], "once")
        self.assertEqual(self.ask("a\n", "echo hi", ["echo", "hi"])[0], "always")
        self.assertEqual(self.ask("\n", "echo hi", ["echo", "hi"])[0], "no")

    def test_a_policy_can_only_be_accepted_or_not_never_always(self):
        answer, written = self.ask("a\n", "allow x\nask y", None, "the jail proposes this policy:")
        self.assertEqual(answer, "no")
        self.assertIn("the jail proposes this policy:", written)
        self.assertIn("    allow x\n    ask y", written)
        self.assertNotIn("always", written)
        self.assertEqual(self.ask("y\n", "allow x", None, "h")[0], "once")

    def test_the_command_approver_gets_the_heading_and_the_whole_text(self):
        from pip_vm_hostrun.server import command_approver
        with patch("pip_vm_hostrun.server.subprocess.run") as ran:
            ran.return_value.returncode = 0
            self.assertEqual(command_approver("my-approver --gui")("allow x", None, "the heading"), "once")
            self.assertEqual(ran.call_args.args[0], ["my-approver", "--gui", "the heading\nallow x"])
            self.assertEqual(command_approver("a")("echo hi", ["echo", "hi"]), "once")
            self.assertEqual(ran.call_args.args[0], ["a", "echo hi"])
            ran.return_value.returncode = 1
            self.assertEqual(command_approver("a")("echo hi", ["echo", "hi"]), "no")
    def test_gui_approval_survives_the_button_destroying_its_window(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from pip_vm_hostrun.server import gui_approver

        class TclError(Exception):
            pass

        root = Mock()
        root.winfo_screenwidth.return_value = 1200
        root.winfo_screenheight.return_value = 800
        root.destroy.side_effect = [None, TclError("already destroyed")]
        buttons = []

        def button(*args, **kwargs):
            buttons.append(kwargs)
            return Mock()

        root.mainloop.side_effect = lambda: buttons[-1]["command"]()
        ttk = SimpleNamespace(Frame=Mock(), Label=Mock(), Scrollbar=Mock(), Button=button)
        tk = SimpleNamespace(Tk=lambda: root, Text=Mock(), TclError=TclError, ttk=ttk)
        with patch.dict(sys.modules, {"tkinter": tk, "tkinter.ttk": ttk}):
            self.assertEqual(gui_approver("allow true", None, "Replace policy?"), "once")
        self.assertEqual(buttons[-1]["text"], "Replace policy")


class TerminalSharing(Roundtrip):
    """A stream the jailed caller has on a terminal gets the server's terminal; others are piped."""

    def spy(self, server_isatty):
        real = subprocess.Popen
        seen = {}

        def popen(argv, **kw):
            seen.update(kw)
            return real(argv, **kw)
        return seen, patch("pip_vm_hostrun.server.subprocess.Popen", popen), \
            patch("pip_vm_hostrun.server._isatty", lambda fd: server_isatty)

    def request(self, tty, **kw):
        import pip_vm_hostrun.client as client
        with patch.object(client.os, "isatty", lambda fd: tty[fd]):
            return run(["true"], **kw)

    def test_terminals_on_both_sides_are_shared(self):
        self.policy("allow true\n")
        seen, popen, isatty = self.spy(True)
        with popen, isatty:
            self.assertEqual(self.request([True, True, True]).returncode, 0)
        self.assertEqual((seen["stdin"], seen["stdout"], seen["stderr"]), (None, None, None))
        self.assertFalse(seen["start_new_session"])   # stays in our foreground process group

    def test_not_a_terminal_in_the_jail_means_piped(self):
        self.policy("allow true\n")
        seen, popen, isatty = self.spy(True)
        with popen, isatty:
            self.request([False, False, False])
        self.assertEqual(seen["stdout"], subprocess.PIPE)
        self.assertEqual(seen["stdin"], subprocess.DEVNULL)
        self.assertTrue(seen["start_new_session"])

    def test_no_terminal_on_the_host_means_piped(self):
        self.policy("allow true\n")
        seen, popen, isatty = self.spy(False)
        with popen, isatty:
            self.request([True, True, True])
        self.assertEqual(seen["stdout"], subprocess.PIPE)

    def test_capturing_never_shares_the_terminal(self):
        self.policy("allow true\n")
        seen, popen, isatty = self.spy(True)
        with popen, isatty:
            self.request([True, True, True], capture_output=True)
        self.assertEqual((seen["stdout"], seen["stderr"]), (subprocess.PIPE, subprocess.PIPE))

    def test_input_is_never_a_terminal(self):
        self.policy("allow cat\n")
        seen, popen, isatty = self.spy(True)
        import pip_vm_hostrun.client as client
        with popen, isatty, patch.object(client.os, "isatty", lambda fd: True):
            self.assertEqual(run(["cat"], input="x", capture_output=True, text=True).stdout, "x")
        self.assertEqual(seen["stdin"], subprocess.PIPE)

    def test_bad_tty_field_is_refused(self):
        import socket
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(self.server.socket_path))
        s.sendall(b'{"argv": ["true"], "tty": "yes"}\n')
        self.assertIn(b"malformed", s.recv(1000))
        s.close()

    def test_real_pty_output_goes_to_the_terminal_not_the_socket(self):
        import pty
        self.policy("allow echo ...\n")
        master, slave = pty.openpty()
        real = subprocess.Popen
        # the server (this process) has its stdout on the pty for the duration
        saved = os.dup(1)
        os.dup2(slave, 1)
        try:
            with patch("pip_vm_hostrun.server._isatty", lambda fd: fd == 1):
                import pip_vm_hostrun.client as client
                with patch.object(client.os, "isatty", lambda fd: fd == 1):
                    done = run(["echo", "to-the-terminal"])
        finally:
            os.dup2(saved, 1)
            os.close(saved)
        self.assertEqual(done.returncode, 0)
        self.assertIn(b"to-the-terminal", os.read(master, 1000))
        os.close(master)
        os.close(slave)


class JailedWithoutServer(unittest.TestCase):
    def test_jailed_but_no_server_is_an_error_not_a_local_run(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with patch.dict(os.environ, {"HOSTRUN_SOCKET": d + "/hostrun.sock"}):
            with self.assertRaises(HostrunError):
                run(["echo", "would have run in the jail"])


if __name__ == "__main__":
    unittest.main()
