"""Instance-local checks for changing the provider that new work inherits."""
import asyncio

from . import isolation, model_settings
from .db import new_id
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
