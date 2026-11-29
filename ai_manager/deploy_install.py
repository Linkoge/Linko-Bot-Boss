"""Install the deploy mechanism (scripts/install_deploy.py) from inside the app: startup self-heal and the Update
screen's Install button. Both use the same idempotent install function the operator command uses (user systemd, no sudo)."""
import importlib.util
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
SELF_HEAL_ENV = 'AI_MANAGER_DEPLOY_SELF_HEAL'  # '0' disables, '1' forces on (tests); unset: on outside pytest
MISSING = 'Deploy not installed'


def installed(data):
    return (Path(data) / 'deploy' / 'installed.json').is_file()


def load_script(root=ROOT):
    path = Path(root) / 'scripts' / 'install_deploy.py'
    spec = importlib.util.spec_from_file_location('linko_install_deploy', path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        if str(path.parent) in sys.path:
            sys.path.remove(str(path.parent))
    return module


def owns_checkout(root=ROOT):
    try:
        return Path(root).stat().st_uid == os.getuid()
    except OSError:
        return False


def install(data, root=ROOT, home=None):
    """Run the installer for this checkout and data dir. Raises ValueError with a one-line reason on any failure."""
    try:
        load_script(root).install(Path(root), Path(data), Path(home) if home else Path.home())
    except SystemExit as error:  # the script reports problems as SystemExit(message)
        raise ValueError(str(error.code or 'install_deploy failed')) from error
    except Exception as error:
        raise ValueError(f'install_deploy failed: {error}') from error


def self_heal_enabled():
    flag = os.getenv(SELF_HEAL_ENV)
    if flag is not None:
        return flag == '1'
    return 'pytest' not in sys.modules


def self_heal(data, root=ROOT, restricted=False, home=None):
    """At startup: install deploy when missing. Returns a short status word; never raises."""
    try:
        if not self_heal_enabled():
            return 'disabled'
        if restricted or not owns_checkout(root):
            return 'skipped'
        if installed(data):
            return 'present'
        install(data, root, home)
        log.warning('deploy.self_heal installed')
        return 'installed'
    except Exception as error:
        log.warning('deploy.self_heal failed reason=%s', error)
        return 'failed'
