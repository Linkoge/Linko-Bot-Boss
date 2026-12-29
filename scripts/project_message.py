"""Live check of project messaging, run on the host as the service user:

    .venv/bin/python scripts/project_message.py --list
    .venv/bin/python scripts/project_message.py --from SYSadmin --to "Bot Boss" "Which version runs here?"
    .venv/bin/python scripts/project_message.py --status ID

It writes one message into the journal that the managers use, through the same function, with the same connection checks
and limits. The running service delivers it. The message is recorded and shown as sent by this check, not by the owner.
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = os.geteuid() == 0  # leaves no root-owned files in the checkout
sys.path.insert(0, str(ROOT))


def service_environment(path=None):
    """The service's own AI_MANAGER_* settings (data folder, machine role), unless this shell already has them."""
    from scripts.install_worker_user import env_file
    path = path or os.getenv("AI_MANAGER_ENV_FILE") or Path.home() / ".config/linko-bot-manager.env"
    for key, value in env_file(Path(path).expanduser()).items():
        if key.startswith("AI_MANAGER_"):
            os.environ.setdefault(key, value)


def connect(root=ROOT):
    """The live journal, without starting anything: no chat, worker, bridge or network."""
    from ai_manager.config import Settings
    from ai_manager.db import Database
    from ai_manager.project_messaging import Messaging
    from ai_manager.registry import Registry
    from ai_manager.self_update import is_main
    settings = Settings()
    if settings.restricted:
        raise ValueError("Project messaging is not available on a restricted instance")
    if not settings.db_path.is_file():
        raise ValueError(f"No Bot Boss data in {settings.data_dir}; run this as the service user")
    if settings.db_path.stat().st_uid != os.geteuid():
        raise ValueError("Run this as the service user, who owns the Bot Boss data")
    db = Database(settings.db_path)
    registry = Registry(db, settings.project_roots)
    return Messaging(db, None, None, lambda: is_main(registry, root), root)


def moment(at):
    return datetime.fromtimestamp(at).strftime("%H:%M:%S")


def connections(messaging):
    view = messaging.view()
    names = {p["id"]: p["name"] for p in view["projects"]}
    lines = [f"This machine: {'Main' if view['main'] else 'not Main'}, bridge {view['bridge']}"]
    for left, right in view["pairs"]:
        lines.append(f"{names.get(left, 'unknown')} ({left}) <-> {names.get(right, 'unknown')} ({right})")
    if not view["pairs"]:
        lines.append("No connections")
    if view["main"]:
        present = bool(view["builtin"]) and view["builtin"] in view["pairs"]
        why = "" if present else (" (deleted by the owner)" if view["builtin"] else " (not both registered here)")
        lines.append("SYSadmin and Bot Boss pair: " + ("present" if present else "missing" + why))
    else:
        lines.append("SYSadmin and Bot Boss pair: only Main has it")
    return lines


def report(status):
    lines = [f"{status['id']}: {status['state']}", f"From {status['from']} to {status['to']}, sent by {status['by']}"]
    lines += [f"{moment(at)} {kind}" for kind, at in status["steps"]]
    if status["state"] == "sent":
        lines.append(f"Waiting until {moment(status['deadline'])}")
    if status["reason"]:
        lines.append("Reason: " + status["reason"])
    if status["reply"]:
        lines += ["Reply:", status["reply"]]
    return lines


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description="Live check of project messaging on this machine")
    parser.add_argument("text", nargs="?", help="the message to send")
    parser.add_argument("--from", dest="source", metavar="PROJECT", help="a project on this machine: name or ID")
    parser.add_argument("--to", dest="target", metavar="PROJECT", help="a connected project: name or ID")
    parser.add_argument("--status", metavar="ID", help="print the states and the reply of a sent message")
    parser.add_argument("--list", action="store_true", help="print the connections and the SYSadmin and Bot Boss pair")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)
    if args.version:
        from ai_manager.self_update import label, version_info
        print(label(version_info(ROOT)))
        return 0
    sending = args.source is not None or args.target is not None or args.text is not None
    if [args.list, args.status is not None, sending].count(True) != 1 or (
            sending and None in (args.source, args.target, args.text)):
        parser.error("use --list, --status ID, or --from PROJECT --to PROJECT \"text\"")
    try:
        service_environment()
        messaging = connect(root)
        if args.list:
            print(*connections(messaging), sep="\n")
        elif args.status is not None:
            print(*report(messaging.status(args.status)), sep="\n")
        else:
            print(messaging.host_send(args.source, args.target, args.text)["message"])
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"Not done: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
