"""A deploy's side of the installed cloud approval service (scripts/cloud_approver.py, class Updater). Standard library only.

The app user cannot write the root-owned copy. The updater's socket, set up by `cloud_approver.py install`, takes two words:
`update` (install the fixed list of files from the commit the checkout is at) and `restore` (put the version before it back).
scripts/deploy.py uses them so that the app and the root copy always change, and go back, together.
"""
import ast
import hashlib
import json
import os
import socket
from pathlib import Path

DIR = ('AI_MANAGER_CLOUD_APPROVER_DIR', '/usr/local/lib/linko-cloud-approver')
STATUS = ('AI_MANAGER_CLOUD_APPROVER_SOCKET', '/run/linko-cloud-approver/approver.sock')
SOCKET = ('AI_MANAGER_CLOUD_UPDATER_SOCKET', '/run/linko-cloud-update/update.sock')
SECONDS = 1230  # a little longer than the updater's own limit (RuntimeMaxSec of its unit)


def place(name):
    return os.getenv(name[0]) or name[1]


def installed():
    """{path in the repository: sha256} of the installed copy, or None where there is none."""
    try:
        return json.loads((Path(place(DIR)) / 'manifest.json').read_text())['files']
    except (OSError, ValueError, KeyError, TypeError):
        return None


def wanted(repo):
    """The same for a clean checkout, by the list its own cloud_approver.py declares; None for a release without the service."""
    try:
        tree = ast.parse((Path(repo) / 'scripts/cloud_approver.py').read_bytes())
        listed = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') in ('SOURCES', 'TOOL')}
        names = [*listed['SOURCES'].values(), *(source for source, _ in listed['TOOL'].values())]
        return {name: hashlib.sha256((Path(repo) / name).read_bytes()).hexdigest() for name in names}
    except FileNotFoundError:
        return None


def available():
    """The one install that sets the updater up was done here."""
    return os.path.exists(place(SOCKET))


def ask(where, request, seconds):
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(seconds)
        link.connect(place(where))
        link.sendall((json.dumps(request) + '\n').encode())
        with link.makefile('rb') as stream:
            return json.loads(stream.readline())


def status():
    """What the running service says about itself; {} without an answer."""
    try:
        return ask(STATUS, {'action': 'status', 'args': {}}, 5).get('result') or {}
    except (OSError, ValueError):
        return {}


def update(files):
    """Installs `files` ({path: sha256}, what this deploy brings). Raises with the reason when that did not work."""
    try:
        reply = ask(SOCKET, {'action': 'update'}, SECONDS)
    except (OSError, ValueError) as error:
        raise RuntimeError(f'the updater of the cloud approval service gave no answer ({type(error).__name__})') from None
    if not reply.get('ok'):
        raise RuntimeError(str(reply.get('error')))
    if installed() != files:
        raise RuntimeError('the updated cloud approval service is not the deployed one')


def restore(before):
    """Puts the version `before` back, unless the updater already did."""
    if installed() != before or status().get('version', {}).get('files') != before:
        reply = ask(SOCKET, {'action': 'restore'}, SECONDS)
        if not reply.get('ok') and reply.get('code') != 'nothing':
            raise RuntimeError(str(reply.get('error')))
    if installed() != before:
        raise RuntimeError('the cloud approval service is not the previous version')
