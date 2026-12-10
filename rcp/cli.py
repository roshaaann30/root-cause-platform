"""`rcp` command line: run the platform pieces individually or end to end."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from rcp.config import get_settings
from rcp.logging import configure_logging


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="rcp", description="Software failure intelligence platform")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="create tables (dev/test; production uses `alembic upgrade head`)")
    sub.add_parser("scenarios", help="list failure scenarios")
    sim = sub.add_parser("simulate", help="run the live services and inject a scenario")
    sim.add_argument("scenario")
    sim.add_argument("--baseline", type=float, default=35)
    sim.add_argument("--fault", type=float, default=30)
    sim.add_argument("--rps", type=float, default=25)
    ing = sub.add_parser("ingest", help="ingest a telemetry directory and run detection")
    ing.add_argument("telemetry_dir", type=Path)
    ing.add_argument("--keep", action="store_true", help="do not wipe existing evidence first")
    inv = sub.add_parser("investigate", help="run the investigation agent on an incident")
    inv.add_argument("incident_id", type=int)
    models = sub.add_parser("models", help="model artifact utilities")
    models_sub = models.add_subparsers(dest="models_cmd", required=True)
    mv = models_sub.add_parser("verify", help="check checksums and library compatibility of every artifact")
    mv.add_argument("--dir", type=Path, default=None)
    args = ap.parse_args(argv)
    configure_logging(get_settings().log_level)

    if args.cmd == "init-db":
        from rcp.db import create_all

        create_all()
        print("tables created")
    elif args.cmd == "scenarios":
        from services.injection.scenarios import SCENARIOS

        for s in SCENARIOS.values():
            print(f"{s.name:30s} {s.fault_type:22s} root={s.root_cause:13s} {s.description}")
    elif args.cmd == "simulate":
        from services.orchestrator import simulate

        gt, tdir = simulate(args.scenario, args.baseline, args.fault, args.rps)
        print(json.dumps({"telemetry_dir": str(tdir), "load": gt.load}, indent=2))
    elif args.cmd == "ingest":
        from services.orchestrator import ingest_and_detect

        res = ingest_and_detect(args.telemetry_dir, fresh=not args.keep)
        print(json.dumps(res.__dict__, indent=2, default=str))
    elif args.cmd == "investigate":
        from services.orchestrator import investigate

        print(json.dumps({"investigation_id": investigate(args.incident_id)}))
    elif args.cmd == "models":
        from ml.artifacts import library_versions, verify_directory
        from services.detection.models import artifact_dir

        directory = args.dir or artifact_dir()
        status = verify_directory(directory) if directory.exists() else {}
        print(json.dumps({"directory": str(directory), "installed": library_versions(), "artifacts": status},
                         indent=2))
        if not status or any(v != "ok" for v in status.values()):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
