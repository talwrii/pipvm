"""`python -m pip_vm_hostrun serve NAME`: the same as the `pip-vm-hostrun` command, run from whatever environment
has this package, so pip-vm can start the server without it being on PATH."""
from .cli import server_main

raise SystemExit(server_main())
