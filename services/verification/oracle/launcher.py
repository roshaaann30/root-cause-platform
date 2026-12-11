# Executed inside the sandbox as `python -E -s -c <this source> <checks source>`; never stored in the tree.
import builtins
import importlib.abc
import json
import os
import sys
import time
import traceback

for k in [k for k in os.environ if k.startswith(("PYTEST", "_PYTEST"))]:
    del os.environ[k]
BLOCKED = ("pytest", "_pytest", "unittest", "py.test", "nose")


class _BlockTestRunners(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"{name} is not available in hidden validation")
        return None


sys.meta_path.insert(0, _BlockTestRunners())
for m in [m for m in sys.modules if m.split(".")[0] in BLOCKED]:
    del sys.modules[m]
sys.path.insert(0, os.getcwd())

namespace: dict = {"__name__": "rcp_holdout", "__builtins__": builtins}
exec(compile(sys.argv[1], "<holdout>", "exec"), namespace)  # noqa: S102  # nosec B102 - trusted platform source
results: dict[str, dict] = {}
for name, fn in namespace["CHECKS"].items():
    t0 = time.monotonic()
    try:
        fn()
        results[name] = {"status": "passed"}
    except AssertionError as exc:
        results[name] = {"status": "failed", "detail": str(exc)[:500]}
    except Exception as exc:  # noqa: BLE001
        results[name] = {
            "status": "error",
            "detail": f"{type(exc).__name__}: {exc}"[:500],
            "trace": traceback.format_exc(limit=4)[-1500:],
        }
    results[name]["seconds"] = round(time.monotonic() - t0, 3)
print("RCP_HOLDOUT=" + json.dumps(results))
