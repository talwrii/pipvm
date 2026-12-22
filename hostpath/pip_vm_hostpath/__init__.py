"""If running in a pip-vm jail, open shared volumes for collision avoidance. Otherwise transparently open the path.

    from pip_vm_hostpath import hostpath
    usb = hostpath("/sys/bus/usb/devices")    # a Path: /run/pipvm-shares/sys/... in the jail, /sys/... outside
"""
from .hostpath import INFO_ENV, NotShared, hostpath, jailed, shares

__all__ = ["hostpath", "shares", "jailed", "NotShared", "INFO_ENV"]
