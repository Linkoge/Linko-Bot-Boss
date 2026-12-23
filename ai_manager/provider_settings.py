"""Instance-local checks for changing the provider that new work inherits."""
import asyncio
import re
import time

from . import isolation, model_settings
from .db import new_id
from .emergency_repair import Repair
from .providers import AppServer, start_for


def validate_provider(provider):
    if provider not in tuple(model_settings.FAMILIES):
        raise ValueError('Choose codex or claude')


async def readiness(settings, manager_factory, worker_factory, provider):
    validate_provider(provider)
    if getattr(settings, provider + '_bin') == 'off':
        reason = (f'{provider.title()} is disabled. Remove AI_MANAGER_{provider.upper()}=off from this '
                  "instance's service configuration and restart.")
        return {role: {'ready': False, 'reason': reason} for role in ('manager', 'worker')}

    async def check(role, factory):
        worker = role == 'worker'
        server = factory(settings, native=worker)
        backend = server.backend(provider) if hasattr(server, 'backend') else server
        tag = 'provider-check-' + new_id()
        try:
            async with asyncio.timeout(10):
                if worker and (found := isolation.detect()):
                    isolation.check_launcher(found)
                    if not hasattr(server, 'isolate'):
                        raise ValueError('The provider does not support the installed worker launcher.')
                    server.isolate(found, tag)
                await start_for(server, provider)
                if worker and provider == 'claude' and hasattr(backend, 'check_worker_login'):
                    await backend.check_worker_login(tag)
                if worker and provider == 'claude':
                    pool = model_settings.initial_pool(backend, provider)
                    if not pool['allowed_models'] or not pool['allowed_efforts']:
                        raise ValueError('The Claude worker catalog has no selectable model and effort.')
                elif worker:
                    model_settings.codex_delegation(backend, None, None)
                else:
                    backend.route(None, 'low')
        except (ValueError, PermissionError) as error:
            return {'ready': False, 'reason': str(error)}
        except Exception:
            catalog_error = backend.catalog_error if isinstance(backend, AppServer) else ''
            reason = catalog_error or (f'{provider.title()} did not start in the {role} runtime. '
                                       'Check that runtime’s CLI, launcher and login.')
            return {'ready': False, 'reason': reason}
        finally:
            await server.close()
        return {'ready': True}

    manager, worker = await asyncio.gather(check('manager', manager_factory), check('worker', worker_factory))
    return {'manager': manager, 'worker': worker}


# The parts of an instance that one provider switch moves. Admin (the emergency host agent) follows the workers.
SWITCHED = ('manager', 'worker', 'compaction')
# Our own fixed texts: AppServer.login_error, ClaudeServer.check_worker_login and emergency_repair.runtime_report.
SIGN_IN = re.compile(r'login is required|is not signed in', re.I)
USAGE_SECONDS = 10


def usage_limit(view, provider, now=None):
    """{'resets_at': time or None} while the account reading shows an exhausted allowance, else None."""
    now = time.time() if now is None else now
    full = []
    for bucket in (view or {}).get('buckets', []):
        credits = bucket.get('credits') or {}
        if bucket['id'] != provider or credits.get('unlimited') or credits.get('has_credits'):
            continue
        for window in bucket['windows']:
            reset = window['resets_at']
            # A full window stays full until its reset, also when a newer reading failed.
            if (window['used_percent'] or 0) >= 100 and (reset > now if reset is not None else not window['stale']):
                full.append(reset)
    return {'resets_at': None if None in full else max(full)} if full else None


async def usage_reading(usage):
    """The existing cached account reading, bounded; no reading means no known limit."""
    if usage is None:
        return None
    try:
        return await asyncio.wait_for(usage.read(), USAGE_SECONDS)
    except Exception:
        return usage.view()


def has_agent(settings):
    return not settings.restricted and (settings.data_dir / 'repair' / 'installed.json').is_file()


def agent_check(settings, provider):
    """Can the emergency host agent run on `provider`? None where this instance has no such agent."""
    from .repair_agent import agent_status
    if not has_agent(settings):
        return None
    try:
        check = Repair(settings.data_dir).availability(provider)
        if check['ready'] and not agent_status(settings.data_dir).get('launcher_live'):
            return {'ready': False, 'reason': 'The host repair launcher has not reported recently; check its repair timer.'}
    except (OSError, ValueError, AttributeError):
        return {'ready': False, 'reason': 'The host agent files are unreadable; check the repair installation.'}
    return {k: check[k] for k in ('ready', 'reason') if k in check}


def parts(checks, limit=None, agent=None):
    """Readiness per part with a `state`: ready, sign_in, limit or unavailable. Compaction runs in the manager's runtime.
    An allowance belongs to the provider account, so a reached limit applies to every part."""
    found = {'manager': checks['manager'], 'worker': checks['worker'], 'compaction': checks['manager'],
             **({'admin': agent} if agent else {})}
    result = {}
    for part, check in found.items():
        if not check['ready']:
            state = 'sign_in' if SIGN_IN.search(check.get('reason') or '') else 'unavailable'
            result[part] = {**check, 'state': state}
        elif limit:
            result[part] = {'ready': False, 'state': 'limit', 'reason': 'The usage limit is reached.', **limit}
        else:
            result[part] = {'ready': True, 'state': 'ready'}
    return result
