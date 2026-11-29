"""Install only this repository's user service; preserve all other services."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def install_instance(repo, home, directory, codex, name, start):
    """The shared template unit plus one enabled instance; the instance's settings live in its own env file."""
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in name):
        raise SystemExit("Instance names use lowercase letters, digits and dashes")
    env = home / f".config/linko-bot-manager-{name}.env"
    if not env.is_file():
        raise SystemExit(f"Create {env} first (copy deploy/instance.env.example)")
    unit = (
        (repo / "deploy/linko-bot-manager@.service.in")
        .read_text()
        .replace("@REPO@", str(repo))
        .replace("@PYTHON@", str(repo / ".venv/bin/python"))
        .replace("@CODEX@", codex)
    )
    (directory / "linko-bot-manager@.service").write_text(unit)
    service = f"linko-bot-manager@{name}.service"
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", *(["--now"] if start else []), service], check=True)
    print(f"Installed {service}. Add it to the deploy list: python3 scripts/install_deploy.py --instance {name}")


def set_role(home, role):
    """Write AI_MANAGER_MACHINE_ROLE=<role> into the service env file (created 0600 if missing; other lines kept)."""
    if role not in ("main", "vm"):
        raise SystemExit("--role is main or vm")
    path = home / ".config/linko-bot-manager.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [line for line in lines if not line.strip().startswith("AI_MANAGER_MACHINE_ROLE=")]
    lines.append(f"AI_MANAGER_MACHINE_ROLE={role}")
    old = os.umask(0o077)
    try:
        path.write_text("\n".join(lines) + "\n")
    finally:
        os.umask(old)
    path.chmod(0o600)


def install_deploy_step(repo, home):
    """The deploy mechanism is part of a normal install (idempotent, user systemd, no sudo); never fails the install."""
    try:
        sys.path.insert(0, str(repo / "scripts"))
        import install_deploy

        data = Path(os.getenv("AI_MANAGER_DATA", "~/.local/share/linko-bot-manager")).expanduser()
        install_deploy.install(repo, data, home)
    except (Exception, SystemExit) as error:
        print(f"Deploy was not installed ({error}). Next step: python3 scripts/install_deploy.py")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hostname")
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--role", choices=["main", "vm"],
                        help="Write AI_MANAGER_MACHINE_ROLE into the service env file (vm: this machine pulls updates)")
    parser.add_argument("--instance", help="Install and enable linko-bot-manager@NAME (a restricted work instance)")
    parser.add_argument("--replace-manager-unit", action="store_true", help="Replace this manager's reviewed unit only")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    home = Path.home()
    codex = shutil.which(os.getenv("AI_MANAGER_CODEX", "codex"))
    if not codex and not shutil.which(os.getenv("AI_MANAGER_CLAUDE", "claude")):
        raise SystemExit("Install at least one provider CLI (Claude Code or Codex), or set AI_MANAGER_CLAUDE / AI_MANAGER_CODEX")
    codex = codex or "codex"  # Claude-only host: the unit keeps a placeholder; Codex simply stays unavailable
    if any(ch in codex for ch in '\n\r"% '):
        raise SystemExit("Provider path contains unsafe characters")
    # This known repository has no spaces. Refuse ambiguous systemd path interpolation.
    if any(ch in str(repo) + str(home) for ch in '\n\r"%') or " " in str(repo) + str(home):
        raise SystemExit("Use a repository/home path without spaces or systemd escape characters")
    directory = home / ".config/systemd/user"
    directory.mkdir(parents=True, exist_ok=True)
    if args.instance:
        install_instance(repo, home, directory, codex, args.instance, args.start)
        return
    if args.role:
        set_role(home, args.role)
    hostname = args.hostname
    if not hostname:
        status = json.loads(
            subprocess.run(["tailscale", "status", "--json"], check=True, capture_output=True, text=True).stdout
        )
        hostname = status["Self"]["DNSName"].rstrip(".")
    if not hostname or any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for ch in hostname
    ):
        raise SystemExit("Provide a valid private hostname")
    unit = (
        (repo / "deploy/linko-bot-manager.service.in")
        .read_text()
        .replace("@REPO@", str(repo))
        .replace("@PYTHON@", str(repo / ".venv/bin/python"))
        .replace("@HOME@", str(home))
        .replace("@HOST@", hostname)
        .replace("@CODEX@", codex)
    )
    destination = directory / "linko-bot-manager.service"
    if destination.exists() and destination.read_text() != unit and not args.replace_manager_unit:
        raise SystemExit("Existing unit differs; review it before replacing")
    destination.write_text(unit)
    for name in ("linko-bot-manager-backup.service", "linko-bot-manager-backup.timer"):
        template = (
            (repo / "deploy" / (name + ".in"))
            .read_text()
            .replace("@REPO@", str(repo))
            .replace("@PYTHON@", str(repo / ".venv/bin/python"))
            .replace("@HOME@", str(home))
        )
        target = directory / name
        if target.exists() and target.read_text() != template:
            raise SystemExit("Existing backup unit differs; review before replacement")
        target.write_text(template)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "linko-bot-manager-backup.timer"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "linko-bot-manager.service"], check=True)
    if args.start:
        subprocess.run(["systemctl", "--user", "start", "linko-bot-manager.service"], check=True)
    print("Installed dedicated private manager user service")
    install_deploy_step(repo, home)


if __name__ == "__main__":
    main()
