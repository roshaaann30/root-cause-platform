import asyncio
import json

import pytest
from shopapp.common.chaos import FaultController


def test_inactive_without_config(tmp_path):
    ctl = FaultController("payments", str(tmp_path / "missing.json"))
    assert ctl.active("latency") is None


def test_error_fault_targets_only_its_service(tmp_path):
    cfg = tmp_path / "faults.json"
    cfg.write_text(json.dumps({"faults": [{"id": "f1", "type": "error_burst", "service": "payments"}]}))
    assert FaultController("orders", str(cfg)).active("error_burst") is None
    ctl = FaultController("payments", str(cfg))
    with pytest.raises(ConnectionResetError):
        asyncio.run(ctl.before_request())
