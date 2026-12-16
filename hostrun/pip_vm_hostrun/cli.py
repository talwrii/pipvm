import argparse
import os
import sys

from .client import run
from .common import Denied, HostrunError
from .server import Server, command_approver, gui_approver, tty_approver


def client_main(argv=None):
    """`hostrun CMD ARGS...`: run it on the host if jailed, else here."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        print("usage: hostrun CMD [ARGS...]", file=sys.stderr)
        return 2
    try:
        return run(argv).returncode
    except Denied as e:
        print(f"hostrun: {e}", file=sys.stderr)
        return 126
    except HostrunError as e:
        print(f"hostrun: {e}", file=sys.stderr)
        return 127
    except FileNotFoundError:
        print(f"hostrun: command not found: {argv[0]}", file=sys.stderr)
        return 127


def server_parser():
    parser = argparse.ArgumentParser(
        prog="pip-vm-hostrun",
        description="Serve one jail's requests to run commands on this host.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="listen on the jail's own socket, $XDG_RUNTIME_DIR/pip-vm-hostrun/NAME/")
    serve.add_argument("name", help="the tool or jail name")
    approver = serve.add_mutually_exclusive_group()
    approver.add_argument("--approve-cmd", metavar="COMMAND", default=os.environ.get("HOSTRUN_APPROVE_CMD") or None,
                          help="ask by running COMMAND with the exact command line as its argument "
                               "(exit 0 = allow) instead of asking on this terminal "
                               "(default: $HOSTRUN_APPROVE_CMD)")
    approver.add_argument("--ask-gui", action="store_true",
                          help="ask in a scrollable Tkinter popup; closing it denies approval")
    serve.add_argument("--ask-unknown", action="store_true",
                       help="ask about a command no rule matches, and accept a proposed policy "
                            "(by default such a command is refused)")
    serve.add_argument("--timeout", type=int, default=300, help="seconds a command may run (default 300)")
    serve.add_argument("-q", "--quiet", action="store_true", help="do not print where it is serving")
    where = sub.add_parser("policy", help="show where a jail's policy file is")
    where.add_argument("name")
    return parser


def server_main(argv=None):
    parser = server_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "policy":
            print(Server(args.name).policy_file)
            return 0
        approver = (gui_approver if args.ask_gui else
                    command_approver(args.approve_cmd) if args.approve_cmd else tty_approver)
        server = Server(args.name, approver=approver, timeout=args.timeout, ask_unknown=args.ask_unknown,
                        log=lambda message: print(message, file=sys.stderr))
        server.bind()
        if not args.quiet:
            print(f"hostrun: serving {server.socket_path}\n         policy {server.policy_file} "
                  f"(commands matching nothing are "
                  f"{'asked about' if args.ask_unknown else 'refused'})", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    except HostrunError as e:
        print(f"pip-vm-hostrun: {e}", file=sys.stderr)
        return 1
