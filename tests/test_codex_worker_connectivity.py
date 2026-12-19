"""Provider-specific startup and recovery across Settings changes."""

import socket
from unittest.mock import AsyncMock

import pytest

from ai_manager import claude_host, model_settings, resume
from ai_manager.codex import safe_config


def test_native_config_does_not_pass_removed_cli_feature():
    config = safe_config(native=True)
    assert 'features.request_user_input' not in config
    assert config['features.unified_exec'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('model,pool,expected', [
    ('gpt-6-luna', 'claude', 'codex'),
    ('claude-sonnet-5-5', 'codex', 'claude'),
    (None, 'codex', 'codex'),
    (None, 'claude', 'claude'),
])
async def test_worker_start_respects_retained_provider_before_current_pool(monkeypatch, model, pool, expected):
    monkeypatch.setattr(model_settings, 'saved', lambda *_: {'worker': {'mode': 'automatic', 'provider': pool}})
    start = AsyncMock()
    monkeypatch.setattr(model_settings, 'start_for', start)
    server = object()
    await model_settings.start_worker(object(), server, 'project', {'model': model} if model else None)
    start.assert_awaited_once_with(server, expected)


@pytest.mark.asyncio
async def test_recovery_gate_leaves_connectivity_and_login_to_the_worker(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('the queue gate must not contact a provider or inspect the owner login')

    from types import SimpleNamespace

    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(claude_host, 'owner_token', forbidden)
    task = {'id': 'task', 'project_id': 'project', 'state': 'queued'}
    core = SimpleNamespace(db=SimpleNamespace(all=lambda *_: [task], setting=lambda *_: {'pending': True}))
    gate = resume.Resume(core)
    monkeypatch.setattr(gate, 'active', lambda *_: True)
    monkeypatch.setattr(gate, 'over', lambda: False)
    await gate.gate()
