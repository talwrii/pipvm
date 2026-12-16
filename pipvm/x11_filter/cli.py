"""An X11 proxy that blocks every request until you approve it.

    x11-approve-proxy [--display :0] [--listen :9] [--rules FILE] [--fail-new] [--tcp-port PORT] [-v]

Point a program at the proxy with DISPLAY=:9. Each request is checked against your rules
(glob patterns over `app/Request:detail`, newest first). If none matches, the request blocks and
you are asked on the terminal; --fail-new denies instead of asking. A denied request is never sent
to the real server: the client gets a BadAccess error (or "extension not present" for QueryExtension).
"""
import argparse
import asyncio
import os
import stat
import sys

from .proxy import SOCKET_DIR, Prompter, Proxy, connect_display, parse_display
from .rules import Rules


async def unix_listener(proxy, number):
    path = f"{SOCKET_DIR}/X{number}"
    if os.path.exists(path):
        try:
            _, w = await asyncio.open_unix_connection(path)
        except OSError:
            os.unlink(path)                                   # stale socket from a dead server
        else:
            w.close()
            sys.exit(f"x11-approve-proxy: display :{number} is already in use")
    server = await asyncio.start_unix_server(proxy.handle, path=path)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)               # only you: there is no cookie check
    return server, path


# Exceptions that --own-only grants unless a rule says otherwise, because programs fail to start without them.
# Xlib reads RESOURCE_MANAGER from the root window when it opens a display (the xrdb settings: fonts, colours); Tk
# and others ask for the root window's size and attributes, which the connection setup reply already tells them.
DEFAULT_EXCEPTIONS = [("allow", "*/GetProperty:RESOURCE_MANAGER@root"),
                      ("allow", "*/GetGeometry@root"),
                      ("allow", "*/GetWindowAttributes@root"),
                      ("allow", "*/ChangeWindowAttributes@root-property-events")]     # Tk, at start-up
# --allow-geometry: let a program find other windows and see where they are and how big (not their contents or
# titles): the list of windows, which one has focus, their WM_CLASS (which program each is), and where the pointer is.
# QueryPointer also tells it which modifier keys (shift, ctrl...) are held, but no other keys.
GEOMETRY_EXCEPTIONS = ([("allow", f"*/{request}@*")
                        for request in ("GetGeometry", "QueryTree", "TranslateCoordinates", "GetWindowAttributes")]
                       + [("allow", "*/GetProperty:_NET_CLIENT_LIST@root"),
                          ("allow", "*/GetProperty:_NET_ACTIVE_WINDOW@root"),
                          ("allow", "*/GetProperty:WM_CLASS@foreign"),
                          ("allow", "*/QueryPointer@root")])


# --allow-clipboard-read / --allow-primary-read: let a program read (never write) what you copied / highlighted.
# It asks the selection's owner for it, and the owner answers into the program's own window.
CLIPBOARD_READ_EXCEPTIONS = [("allow", "*/ConvertSelection:CLIPBOARD@clipboard")]
PRIMARY_READ_EXCEPTIONS = [("allow", "*/ConvertSelection:PRIMARY@clipboard")]


async def run(args):
    _, number = parse_display(args.listen)
    rules = Rules(args.rules)
    if args.own_only:
        rules.defaults = (DEFAULT_EXCEPTIONS + (GEOMETRY_EXCEPTIONS if args.allow_geometry else [])
                          + (CLIPBOARD_READ_EXCEPTIONS if args.allow_clipboard_read else [])
                          + (PRIMARY_READ_EXCEPTIONS if args.allow_primary_read else []))
    prompter = None if (args.fail_new or args.own_only) else Prompter()
    proxy = Proxy(args.display, rules, prompter, args.fail_new, args.verbose, own_only=args.own_only,
                  window_classes=args.allow_window_class)
    try:
        _, w = await connect_display(args.display)
        w.close()
    except OSError as e:
        sys.exit(f"x11-approve-proxy: cannot reach the real display {args.display}: {e}")
    server, path = await unix_listener(proxy, number)
    servers = [server]
    if args.tcp_port:
        servers.append(await asyncio.start_server(proxy.handle, "127.0.0.1", args.tcp_port))
    proxy.log(f"{len(rules.rules)} rules; DISPLAY={args.listen} -> {args.display}"
              + (" (--fail-new: unmatched requests are denied)" if args.fail_new else ""))
    if not proxy.cookie:
        proxy.log(f"no cookie for {args.display} in Xauthority: connecting without authentication")
    try:
        await asyncio.gather(*(s.serve_forever() for s in servers))
    finally:
        os.unlink(path) if os.path.exists(path) else None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="x11-approve-proxy", description=__doc__.split("\n\n")[0])
    parser.add_argument("--display", default=os.environ.get("DISPLAY", ":0"),
                        help="the real X server (default: $DISPLAY)")
    parser.add_argument("--listen", default=":9", help="display the proxy provides (default: :9)")
    parser.add_argument("--rules", metavar="FILE",
                        help="load and save rules here (default: rules last only for this run)")
    parser.add_argument("--fail-new", action="store_true",
                        help="deny any request no rule matches, without asking")
    parser.add_argument("--own-only", action="store_true",
                        help="the guard decides, and nothing is asked: a program may use only its own windows and "
                             "pixmaps, cannot read keys or the clipboard, and gets only a short list of extensions. "
                             "A refusal is logged with the rule that would allow it (see guard.py)")
    parser.add_argument("--allow-geometry", action="store_true",
                        help="with --own-only: let programs find other windows (the window list, the focused "
                             "window, each one's WM_CLASS) and read their position and size, and where the pointer "
                             "is and which modifier keys are held")
    parser.add_argument("--allow-window-class", action="append", default=[], metavar="CLASS",
                        help="with --own-only: let programs put windows of their own inside other programs' windows "
                             "whose WM_CLASS (instance or class, any case) is CLASS, and watch those windows' "
                             "resizes, so as to draw on them. Nothing else about such a window: not its pixels, "
                             "input or properties, and not moving, mapping or destroying it. Repeatable. To find the "
                             "windows at all it needs --allow-geometry as well")
    parser.add_argument("--allow-clipboard-read", action="store_true",
                        help="with --own-only: let programs read the CLIPBOARD selection (what you copied), "
                             "never write it")
    parser.add_argument("--allow-primary-read", action="store_true",
                        help="with --own-only: let programs read the PRIMARY selection (what you highlighted), "
                             "never write it")
    parser.add_argument("--tcp-port", type=int, metavar="PORT",
                        help="also listen on 127.0.0.1:PORT (for a VM; anything local can connect)")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every decision")
    args = parser.parse_args(argv)
    if args.listen == args.display:
        parser.error("--listen and --display are the same display")
    if args.allow_window_class and not args.own_only:
        parser.error("--allow-window-class needs --own-only")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        os._exit(130)                                         # a thread may be waiting on the terminal
    return 0
