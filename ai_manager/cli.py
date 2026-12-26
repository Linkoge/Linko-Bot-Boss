import argparse
import getpass
import json
import sqlite3
from pathlib import Path

from .config import Settings
from .db import Database
from .registry import Registry


def main():
    parser = argparse.ArgumentParser(description="Linko Bot Boss local administration")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Read-only installation checks (no secrets)")
    commands.add_parser("discover")
    commands.add_parser("overview")
    add = commands.add_parser("add")
    add.add_argument("path")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("project_id")
    backup = commands.add_parser("backup")
    backup.add_argument("destination", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("source", type=Path)
    restore.add_argument("destination", type=Path)
    owner = commands.add_parser("setup-owner")
    owner.add_argument("--username", help="Owner username (non-interactive)")
    owner.add_argument(
        "--generate-password", action="store_true", help="Generate a random password and print it once (needs --username)"
    )
    commands.add_parser("revoke-sessions")
    commands.add_parser("serve")
    usage = commands.add_parser("usage-summary", help="Export local daily usage")
    usage.add_argument("--start", metavar="YYYY-MM-DD")
    usage.add_argument("--end", metavar="YYYY-MM-DD")
    args = parser.parse_args()
    if args.command == "doctor":
        from .doctor import main as doctor

        raise SystemExit(doctor())
    settings = Settings()
    if args.command == "usage-summary":
        from .usage_summary import daily_summary

        try:
            summary = daily_summary(settings.data_dir, start=args.start, end=args.end)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.exit(1, f"Usage summary unavailable: {error}\n")
        print(json.dumps(summary, separators=(",", ":")))
        return
    settings.prepare()
    if args.command == "restore":
        Database.restore(args.source, args.destination)
        return
    db = Database(settings.db_path)
    registry = Registry(db, settings.project_roots, settings.fixed_project)
    if args.command == "discover":
        print(json.dumps(registry.discover(), indent=2))
    elif args.command == "overview":
        for project in registry.list():
            print(
                f"{project['id'][:8]}  {project['status']:8}  {project['priority']:3}  {project['name']}  {project['path']}"
            )
    elif args.command == "add":
        print(json.dumps(registry.add(args.path), indent=2))
    elif args.command == "reconcile":
        print(json.dumps(registry.reconcile(args.project_id), indent=2))
    elif args.command == "backup":
        db.backup(args.destination)
        print("Verified backup created")
    elif args.command == "setup-owner":
        from .auth import Auth

        if args.generate_password:
            import secrets

            if not args.username:
                raise SystemExit("--generate-password needs --username")
            username, password = args.username.strip(), secrets.token_urlsafe(18)
        else:
            username = (args.username or input("Owner username: ")).strip()
            password = getpass.getpass("Password (at least 12 characters): ")
            if password != getpass.getpass("Repeat password: "):
                raise SystemExit("Passwords differ")
        try:
            Auth(db, settings).setup(username, password)
        except ValueError as error:
            raise SystemExit(str(error))
        print("Owner account created; web signup is disabled")
        if args.generate_password:
            print(f"INITIAL_PASSWORD={password}")
    elif args.command == "revoke-sessions":
        with db.transaction() as conn:
            conn.execute("DELETE FROM sessions")
            db.event(conn, "owner.sessions_revoked", {})
        print("All owner sessions revoked")
    elif args.command == "serve":
        import uvicorn

        from . import scratch

        scratch.apply()  # every spawned process inherits a temp dir on the normal disk, not /tmp

        uvicorn.run(
            "ai_manager.web:create_app", factory=True, host="127.0.0.1", port=settings.port, workers=1, proxy_headers=False
        )


if __name__ == "__main__":
    main()
