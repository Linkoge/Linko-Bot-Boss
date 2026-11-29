"""Run one remote action on a VM from Main, over SSH (Main -> VM only).

    python scripts/remote_machine.py ACTION MACHINE          # ACTION: test status update restart logs task
    echo "objective" | python scripts/remote_machine.py task MACHINE

Reads Main's `<data>/remote/` (key + config.json written by Settings/Machines); refuses when this machine has no key,
i.e. on any VM. For `task` the objective is read from stdin (never argv). The output is untrusted data from the VM.
Exit status: 0 on success, 1 when the remote command failed, 2 on a refused request. Standard library plus ai_manager.remote.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_manager import remote  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('action', choices=remote.ACTIONS)
    parser.add_argument('machine', help='machine name or id from Settings > Machines')
    parser.add_argument('--data-dir', default=os.getenv('AI_MANAGER_DATA', '~/.local/share/linko-bot-manager'))
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).expanduser()
    try:
        if os.getenv('AI_MANAGER_MACHINE_ROLE', 'main').strip().lower() not in ('', 'main'):
            raise remote.RemoteError('Remote access is Main only; this machine is not Main')
        if not (remote.directory(data_dir) / 'id_ed25519').exists():
            raise remote.RemoteError('No remote access key here: open Settings > Machines on Main first (Main only)')
        text = sys.stdin.read() if args.action == 'task' else ''
        result = remote.run(data_dir, remote.find(data_dir, args.machine), args.action, text)
    except remote.RemoteError as error:
        print(f'refused: {error}', file=sys.stderr)
        return 2
    print(result['output'])
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
