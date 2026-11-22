"""Run commands on the host from inside a jail, through one socket, with a policy and approval.

    from pip_vm_hostrun import run, call, output

    run(["podman", "ps"])             # like subprocess.run: locally it just runs
    output(["id", "-u"])              # in a jail (HOSTRUN_SOCKET set) it goes to the host
"""
from .client import call, jailed, output, propose_policy, run
from .common import Denied, HostrunError

__all__ = ["run", "call", "output", "jailed", "propose_policy", "Denied", "HostrunError"]
