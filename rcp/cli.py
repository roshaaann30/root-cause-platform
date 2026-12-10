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
    wk = sub.add_parser("worker", help="run a background worker (durable job queue)")
    wk.add_argument("--kinds", nargs="*", default=None, help="only these job kinds")
    wk.add_argument(
        "--lease", type=float, default=None, help="lease seconds (default RCP_WORKER_LEASE_SECONDS)"
    )
    wk.add_argument("--max-jobs", type=int, default=None, help="exit after N jobs (tests / batch)")
    wk.add_argument("--poll", type=float, default=1.0)
    parts = sub.add_parser("partitions", help="daily partitions of logs/spans (PostgreSQL)")
    parts_sub = parts.add_subparsers(dest="partitions_cmd", required=True)
    pm = parts_sub.add_parser("maintain", help="create upcoming partitions and drop expired ones")
    pm.add_argument("--days-ahead", type=int, default=None)
    pm.add_argument("--retain-days", type=int, default=None)
    parts_sub.add_parser("status", help="partitions with estimated rows and size")
    users = sub.add_parser("users", help="manage platform accounts (no default accounts exist)")
    users_sub = users.add_subparsers(dest="users_cmd", required=True)
    uc = users_sub.add_parser("create", help="create an account; password is read from stdin or prompted")
    uc.add_argument("username")
    uc.add_argument("--role", choices=["viewer", "reviewer", "admin"], required=True)
    uc.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    users_sub.add_parser("list", help="list accounts")
    ur = users_sub.add_parser("revoke-tokens", help="revoke every active token of a user")
    ur.add_argument("username")
    aud = sub.add_parser("audit", help="audit log utilities")
    aud_sub = aud.add_subparsers(dest="audit_cmd", required=True)
    aud_sub.add_parser("verify", help="verify the audit hash chain (exit 1 if tampered)")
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
    elif args.cmd == "worker":
        from services.worker import Worker

        w = Worker(kinds=args.kinds, lease_s=args.lease, poll_s=args.poll)
        w.install_signal_handlers()
        w.run_forever(max_jobs=args.max_jobs)
    elif args.cmd == "users":
        _users(args)
    elif args.cmd == "partitions":
        from rcp.db import session_scope
        from rcp.partitions import maintain, stats

        cfg = get_settings()
        with session_scope() as session:
            if args.partitions_cmd == "maintain":
                out = maintain(
                    session,
                    args.days_ahead if args.days_ahead is not None else cfg.partition_days_ahead,
                    args.retain_days if args.retain_days is not None else cfg.telemetry_retention_days,
                )
                print(json.dumps(out, indent=2))
            else:
                for st in stats(session):
                    print(f"{st.partition:20s} rows~{st.rows_estimate:>10d}  {st.bytes / 1e6:8.2f} MB")
    elif args.cmd == "audit":
        from rcp.db import session_scope
        from rcp.security import verify_audit_chain

        with session_scope() as session:
            r = verify_audit_chain(session)
        print(json.dumps(r.__dict__, indent=2))
        if not r.ok:
            raise SystemExit(1)
    elif args.cmd == "models":
        from ml.artifacts import library_versions, verify_directory
        from services.detection.models import artifact_dir

        directory = args.dir or artifact_dir()
        status = verify_directory(directory) if directory.exists() else {}
        print(
            json.dumps(
                {"directory": str(directory), "installed": library_versions(), "artifacts": status}, indent=2
            )
        )
        if not status or any(v != "ok" for v in status.values()):
            raise SystemExit(1)


def _users(args: argparse.Namespace) -> None:
    import getpass
    import sys

    from sqlalchemy import select

    from rcp.db import session_scope
    from rcp.models import User
    from rcp.security import audit, create_user, revoke_user_tokens

    with session_scope() as s:
        if args.users_cmd == "create":
            if args.password_stdin:
                password = sys.stdin.readline().rstrip("\n")
            else:
                password = getpass.getpass("password: ")
                if getpass.getpass("repeat: ") != password:
                    raise SystemExit("passwords do not match")
            try:
                u = create_user(s, args.username, password, args.role)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            print(json.dumps({"id": u.id, "username": u.username, "role": u.role}))
        elif args.users_cmd == "list":
            for u in s.scalars(select(User).order_by(User.id)):
                print(f"{u.id:4d} {u.username:24s} {u.role:9s} {'active' if u.is_active else 'disabled'}")
        elif args.users_cmd == "revoke-tokens":
            target = s.scalar(select(User).where(User.username == args.username))
            if target is None:
                raise SystemExit("no such user")
            n = revoke_user_tokens(s, target.id)
            audit(s, None, "user.tokens_revoked", "user", target.id, {"count": n, "via": "cli"})
            print(json.dumps({"revoked": n}))


if __name__ == "__main__":
    main()
