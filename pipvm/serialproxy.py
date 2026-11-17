"""ssh's ProxyCommand for the serial transport: relay stdin and stdout to the VM's unix socket.

    ssh -o ProxyCommand="python serialproxy.py /path/to/control.sock" pipvm@guest

Standard library only and run as a plain script, so that it starts fast (it runs once per ssh connection).
"""
import os
import select
import socket
import sys


def relay(path):
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(path)
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    open_ends = [stdin, sock]
    while sock in open_ends:
        ready, _, _ = select.select(open_ends, [], [])
        if stdin in ready:
            data = os.read(stdin, 65536)
            if not data:                      # ssh closed its end: tell the VM, keep reading what is left
                sock.shutdown(socket.SHUT_WR)
                open_ends.remove(stdin)
            else:
                sock.sendall(data)
        if sock in ready:
            data = sock.recv(65536)
            if not data:
                return
            while data:
                data = data[os.write(stdout, data):]


if __name__ == "__main__":
    try:
        relay(sys.argv[1])
    except OSError as error:
        print(f"pip-vm: serial transport: {error}", file=sys.stderr)
        sys.exit(1)
