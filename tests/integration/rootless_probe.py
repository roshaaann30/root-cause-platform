"""Run by test_rootless_sandbox as an unprivileged uid (not collected by pytest)."""

import json
import os
import sys

sys.path.insert(0, sys.argv[1])

from rcp.config import get_settings  # noqa: E402
from services.verification.sandbox import NamespaceSandbox  # noqa: E402

backend = NamespaceSandbox(get_settings())
probe = backend.preflight()
ws = backend.workspace()
code = ("import os, pathlib, socket, subprocess\n"
        f"print('SECRET', pathlib.Path({sys.argv[1]!r}, 'rcp').exists())\n"
        "s = socket.socket(); s.settimeout(1)\n"
        "try:\n    s.connect(('1.1.1.1', 80)); print('NET open')\nexcept OSError: print('NET blocked')\n"
        "print('UMOUNT', subprocess.run(['umount', '/home'], capture_output=True).returncode)\n"
        "print('UID', os.getuid())\n")
r = backend.run(ws, backend.python_cmd("-c", code), timeout=30)
backend.release(ws)
print(json.dumps({"euid": os.geteuid(), "rootless": backend.rootless, "probe": probe, "output": r.output}))
