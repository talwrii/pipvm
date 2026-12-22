# pip-vm-hostpath
If running in a pip-vm jail, open shared volumes for collision avoidance. Otherwise transparently open the path.

    from pip_vm_hostpath import hostpath
    usb = hostpath("/sys/bus/usb/devices")     # a Path; the host's /sys is /run/pipvm-shares/sys in the jail
    (usb / "1-1" / "idVendor").read_text()



pip-vm is a convenience tool similar to pipx to run code in jails.
