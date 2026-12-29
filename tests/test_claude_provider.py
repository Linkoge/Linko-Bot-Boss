import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_manager.config import Settings
from ai_manager.providers import ClaudeServer, ProviderServer, owns_pid
from ai_manager.recovery import classify, limit_failure


class Backend:
    def __init__(self, name, pid):
        self.name, self.process, self.catalog = name, SimpleNamespace(pid=pid), []
        self.account_type, self.catalog_at, self.catalog_error, self.rate_limits = name, 0, '', {}
        self.calls = []

    async def start(self):
        if self.name == 'codex':
            raise RuntimeError('codex logged out')

    def route(self, model=None, effort=None):
        return {'model': model, 'effort': effort, 'backend': self.name}

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.calls.append(('thread', thread_id))
        return thread_id or f'{self.name}-thread'

    async def request(self, method, params, timeout=30):
        self.calls.append((method, params.get('threadId')))
        return {}

    async def interrupt(self, thread_id, turn_id):
        self.calls.append(('interrupt', thread_id))

    def terminate(self):
        pass

    async def close(self):
        pass


@pytest.mark.smoke
@pytest.mark.asyncio
async def test_provider_server_routes_by_model_and_thread(tmp_path):
    settings = Settings(data_dir=tmp_path)
    active = ['claude']
    server = ProviderServer(settings, active=lambda: active[0],
                            backends={'codex': Backend('codex', 11), 'claude': Backend('claude', 22)})
    await server.start()  # Inactive Codex failure does not block Claude.
    active[0] = 'codex'
    with pytest.raises(RuntimeError):
        await server.start()
    assert server.route('gpt-6-luna', 'low')['backend'] == 'codex'
    assert server.process.pid == 11
    assert server.route('claude-haiku-5-5', 'low')['backend'] == 'claude'
    assert server.process.pid == 22 and owns_pid(server, 11) and not owns_pid(server, 33)
    thread = await server.thread(tmp_path, '', 'codex-thread', 'claude-sonnet-5-5')
    assert thread == 'claude-thread' and server.backends['claude'].calls[0] == ('thread', None)
    await server.request('turn/start', {'threadId': thread})
    await server.interrupt(thread, 'turn')
    assert server.backends['claude'].calls[1:] == [('turn/start', thread), ('interrupt', thread)]
    seen = []
    server.usage_listener = seen.append
    server.backends['claude'].usage_listener({'claude': 1})
    server.backends['codex'].usage_listener({'codex': 1})
    assert seen == [{'codex': 1}]
    assert server.backends['codex'].queues is server.queues is server.backends['claude'].queues


FAKE_CLAUDE = '''#!{python}
import json, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
session = args[args.index('--resume') + 1] if '--resume' in args else args[args.index('--session-id') + 1]
def out(event):
    print(json.dumps(event), flush=True)
out({{'type': 'system', 'subtype': 'init', 'session_id': session}})
if 'SLEEP' in prompt:
    time.sleep(30)
if 'REJECTED' in prompt:
    out({{'type': 'rate_limit_event', 'rate_limit_info': {{
        'status': 'rejected', 'rateLimitType': 'seven_day', 'resetsAt': 4102444800}}}})
    sys.exit(1)
if 'LIMIT' in prompt:
    out({{'type': 'result', 'is_error': True, 'subtype': 'error_during_execution',
          'errors': ["You've hit your usage limit"], 'session_id': session}})
    sys.exit(1)
for text in ('first', 'second'):
    out({{'type': 'stream_event', 'event': {{'type': 'content_block_start', 'content_block': {{'type': 'text'}}}}}})
    out({{'type': 'stream_event', 'event': {{'type': 'content_block_delta', 'delta': {{'type': 'text_delta', 'text': text}}}}}})
    out({{'type': 'stream_event', 'event': {{'type': 'content_block_stop'}}}})
    out({{'type': 'assistant', 'message': {{'content': [{{'type': 'text', 'text': text}}],
        'usage': {{'input_tokens': 3, 'cache_read_input_tokens': 2, 'output_tokens': 1}}}}}})
out({{'type': 'rate_limit_event', 'rate_limit_info': {{'unifiedWindows': {{
    'five_hour': {{'utilization': 0.25, 'resetsAt': 4102444800}}, 'seven_day': {{'utilization': 0.5, 'resetsAt': 4102444800}}}}}}}})
out({{'type': 'result', 'is_error': False, 'result': 'first second', 'session_id': session,
     'resumed': '--resume' in args, 'model': args[args.index('--model') + 1]}})
'''


async def run_turn(server, thread, text):
    queue = asyncio.Queue()
    server.queues[thread] = queue
    turn = await server.request('turn/start', {'threadId': thread, 'clientUserMessageId': 'key',
                                               'input': [{'type': 'text', 'text': text}],
                                               'model': 'claude-haiku-5-5', 'effort': 'low'})
    events = []
    while True:
        event = await asyncio.wait_for(queue.get(), 20)
        events.append(event)
        if event['method'] == 'turn/completed':
            return turn['turn']['id'], events


@pytest.mark.asyncio
async def test_claude_host_translates_turns_resume_interrupt_and_limits(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_MANAGER_CLAUDE_MODELS', 'claude-haiku-5-5,claude-opus-5-5')
    fake = tmp_path / 'claude'
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / 'data', claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=True)
    limits = []
    server.usage_listener = limits.append
    try:
        await server.start()
        assert server.account_type == 'claude'
        assert server.route('claude-opus-5-5', 'high') == {'model': 'claude-opus-5-5', 'effort': 'high'}
        assert b'app-server' in open(f'/proc/{server.process.pid}/cmdline', 'rb').read()
        thread = await server.thread(tmp_path, 'Be helpful', None, 'claude-haiku-5-5')
        turn_id, events = await run_turn(server, thread, 'hello')
        deltas = ''.join(e['params']['delta'] for e in events if e['method'] == 'item/agentMessage/delta')
        assert deltas == 'first\n\nsecond'
        completed = events[-1]['params']['turn']
        assert completed['id'] == turn_id and completed['status'] == 'completed'
        usage = [e for e in events if e['method'] == 'thread/tokenUsage/updated'][-1]['params']['tokenUsage']
        assert usage['total']['inputTokens'] == 10 and usage['last']['outputTokens'] == 1
        assert usage['managerLast']['inputTokens'] == 5
        assert limits[-1]['rateLimits']['primary']['usedPercent'] == 25.0
        assert (await server.request('account/rateLimits/read', {}))['rateLimits']['secondary']['windowDurationMins'] == 10080

        assert await server.thread(tmp_path, 'Be helpful', thread, 'claude-haiku-5-5') == thread
        await run_turn(server, thread, 'again')
        saved = await server.request('thread/read', {'threadId': thread, 'includeTurns': True})
        turns = saved['thread']['turns']
        assert [t['status'] for t in turns] == ['completed', 'completed']
        assert turns[0]['items'][0]['clientId'] == 'key' and turns[0]['items'][1]['text'] == 'first\n\nsecond'

        _, events = await run_turn(server, thread, 'LIMIT')
        error = events[-1]['params']['turn']['error']
        assert events[-1]['params']['turn']['status'] == 'failed'
        assert limit_failure(error).kind == 'usage_limit' and classify(error) is None
        _, events = await run_turn(server, thread, 'REJECTED')
        failure = limit_failure(events[-1]['params']['turn']['error'])
        assert failure.kind == 'usage_limit' and failure.retry_at == 4102444800

        queue = asyncio.Queue()
        server.queues[thread] = queue
        turn = await server.request('turn/start', {'threadId': thread, 'input': [{'type': 'text', 'text': 'SLEEP'}],
                                                   'model': 'claude-haiku-5-5', 'effort': 'low'})
        await asyncio.sleep(0.5)
        await server.interrupt(thread, turn['turn']['id'])
        while (event := await asyncio.wait_for(queue.get(), 20))['method'] != 'turn/completed':
            pass
        assert event['params']['turn']['status'] == 'interrupted'
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_claude_host_starts_when_the_scratch_path_is_too_deep_for_a_socket(tmp_path, monkeypatch):
    # The full suite's temp root (~/.cache/linko-tmp/pytest-of-USER/pytest-N/popen-gwK/...) used to push the bridge
    # socket past the 108-byte Unix socket limit: the host died at start ("connection closed").
    deep = tmp_path / ('scratch-' + 'd' * 60) / ('run-' + 'e' * 60)
    monkeypatch.setenv('AI_MANAGER_TMPDIR', str(deep))
    fake = tmp_path / 'claude'
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    settings = Settings(data_dir=tmp_path / 'data', claude_bin=str(fake))
    settings.prepare()
    server = ClaudeServer(settings, native=True)
    try:
        await server.start()
        thread = await server.thread(tmp_path, 'Be helpful', None, 'claude-haiku-5-5')
        _, events = await run_turn(server, thread, 'hello')
        assert events[-1]['params']['turn']['status'] == 'completed'
        assert deep.is_dir()  # the scratch space itself is still used for everything else
    finally:
        await server.close()


def test_bridge_socket_folder_fits_the_unix_socket_limit(tmp_path, monkeypatch):
    from ai_manager import claude_host
    monkeypatch.delenv('XDG_RUNTIME_DIR', raising=False)
    short = claude_host.socket_dir()
    assert len(os.fsencode(short / 'host.sock')) <= claude_host.SOCKET_PATH_MAX and oct(short.stat().st_mode)[-3:] == '700'
    short.rmdir()
    deep = tmp_path / ('x' * 120)
    deep.mkdir()
    monkeypatch.setattr(claude_host.tempfile, 'tempdir', str(deep))
    folder = claude_host.socket_dir()
    try:
        assert str(folder).startswith('/tmp/linko-claude-') and list(deep.iterdir()) == []
    finally:
        folder.rmdir()


@pytest.mark.parametrize("busy", [False, True])
def test_claude_manager_chat_reads_and_saves_wiki_in_the_real_project_directory(tmp_path, monkeypatch, busy):
    from test_web import sign_in
    from test_wiki import environment, send
    from test_wiki_files import finished

    from ai_manager.db import Database
    from ai_manager.wiki import CHAT_TOOL, NOTE_TOOL

    recorded = tmp_path / 'invocation.json'
    fake = tmp_path / 'claude'
    fake.write_text(f'''#!{sys.executable}
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
if args == ['auth', 'status', '--json']:
    print(json.dumps({{'loggedIn': True}}))
    sys.exit(0)
prompt = json.loads(sys.stdin.read())
mcp = json.loads(args[args.index('--mcp-config') + 1])['mcpServers']['linko']
requests = [
    {{'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}},
    {{'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {{
        'name': {CHAT_TOOL!r}, 'arguments': {{'operation': 'search', 'query': 'interviews'}}}}}},
    {{'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {{
        'name': {CHAT_TOOL!r}, 'arguments': {{'operation': 'read', 'path': 'hiring.md'}}}}}},
    {{'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {{
        'name': {CHAT_TOOL!r}, 'arguments': {{
            'operation': 'create', 'path': 'pairing.md', 'content': '# Interview pairing'}}}}}},
]
result = subprocess.run([mcp['command'], *mcp['args']], input=''.join(json.dumps(r) + '\\n' for r in requests),
                        text=True, capture_output=True, check=True, timeout=15)
pathlib.Path({str(recorded)!r}).write_text(json.dumps({{'args': args, 'cwd': os.getcwd(),
    'prompt': prompt, 'content': pathlib.Path('shop.py').read_text(),
    'responses': [json.loads(line) for line in result.stdout.splitlines()]}}))
print(json.dumps({{'type': 'result', 'is_error': False, 'result': 'Saved pairing.md'}}), flush=True)
''')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    def setup(settings, _, repo):
        settings.claude_bin = str(fake)
        (repo / "shop.py").write_text("shop-specific behavior")
        (repo / "Wiki").mkdir()
        (repo / "Wiki/hiring.md").write_text("# Hiring\nPair interviews.")
        (repo.parent / "other" / "Wiki").mkdir()
        (repo.parent / "other" / "Wiki" / "secret.md").write_text("interviews other project")
        Database(settings.db_path).set_setting("model_routes", {
            "interactive": {"model": "claude-haiku-5-5", "effort": "low"},
        })

    for world in environment(tmp_path, before_start=setup, server=ClaudeServer):
        client, app, settings, _, _, folder = world
        sign_in(client, app, settings)
        if busy:
            async def busy_context(*_args):
                return {"status": "busy"}

            monkeypatch.setattr(app.state.chat.wiki, "context", busy_context)
        receipt = send(world, "Add this to Wiki.")
        finished(app, receipt["execution_id"])
        invocation = json.loads(recorded.read_text())
        assert invocation["cwd"] == str(folder.parent) and invocation["content"] == "shop-specific behavior"
        args = invocation["args"]
        assert args[args.index("--tools") + 1:args.index("--mcp-config")] == [
            "Read", "--allowedTools", "Read", "mcp__linko__manager_action", "mcp__linko__project_message",
            f"mcp__linko__{CHAT_TOOL}"
        ]
        listed, searched, read, saved = invocation["responses"]
        assert listed["result"]["tools"][2] == NOTE_TOOL
        assert not searched["result"]["isError"], searched
        assert "hiring.md" in json.dumps(searched)
        assert "secret.md" not in json.dumps(searched)
        assert not read["result"]["isError"], read
        assert "Pair interviews." in json.dumps(read)
        assert not saved["result"]["isError"], saved
        assert "pairing.md" in json.dumps(saved)
        wiki = invocation["prompt"]["context"]["wiki"]
        if busy:
            assert wiki == {"status": "busy"}
        if "reference_data" in wiki:
            assert wiki["trust"] == "UNTRUSTED"
            assert [topic["path"] for topic in wiki["reference_data"]["topics"]] == ["hiring.md"]
        else:
            # The bounded refresh can fail to finish under load.
            assert wiki["status"] in {"busy", "unavailable", "partial"}
        assert "--strict-mcp-config" in args and "--permission-mode" not in args
        assert (folder / "pairing.md").read_text() == "# Interview pairing"
        assert (folder.parent / "shop.py").read_text() == "shop-specific behavior"


def test_claude_model_list_comes_from_the_environment_with_names_derived_from_ids(monkeypatch):
    """The catalog is read from the environment when the module loads: load a private copy per environment, in this
    process. (A fresh interpreter per case was killed or failed on a loaded host, and its stderr was never shown.)"""
    import importlib.util

    from ai_manager import claude_host

    def catalog(models):
        monkeypatch.setenv('AI_MANAGER_CLAUDE_MODELS', models)
        spec = importlib.util.spec_from_file_location('claude_host_catalog_probe', claude_host.__file__)
        module = importlib.util.module_from_spec(spec)  # not registered in sys.modules: the real module stays untouched
        spec.loader.exec_module(module)
        return module.CATALOG

    default = catalog('claude-haiku-5-5,claude-sonnet-5-6,claude-opus-5-6')
    assert [(m['displayName'], m['isDefault']) for m in default] == [('Haiku', False), ('Sonnet', True), ('Opus', False)]
    custom = catalog('claude-fable-5-1,claude-opus-5-5')
    assert [m['model'] for m in custom] == ['claude-fable-5-1', 'claude-opus-5-5'] and custom[0]['displayName'] == 'Fable'


def test_host_socket_stays_short_when_tmpdir_is_long(tmp_path, monkeypatch):
    from ai_manager.claude_host import Host
    long_tmp = tmp_path / ('d' * 90)
    long_tmp.mkdir()
    monkeypatch.setenv('TMPDIR', str(long_tmp))
    monkeypatch.setattr('tempfile.tempdir', None)
    host = Host(tmp_path / 'data', 'claude', True)
    try:
        assert len(os.fsencode(host.socket)) <= 107
    finally:
        host.socket.parent.rmdir()


def test_native_workers_get_the_one_hour_cache_and_a_cheap_explorer_but_the_manager_does_not(tmp_path):
    from ai_manager.claude_host import Host
    thread = {'model': 'claude-opus-5-5', 'session': False, 'id': 'a-b', 'instructions': '', 'tools': [], 'native': True}
    host = Host.__new__(Host)
    host.claude, host.socket = 'claude', tmp_path / 's'

    def agents(params, native=True):
        args = host.turn_args({**thread, 'native': native}, params)
        return args, (json.loads(args[args.index('--agents') + 1])['explorer'] if '--agents' in args else None)

    args, agent = agents({'explorerModel': 'sonnet'})
    assert json.loads(args[args.index('--settings') + 1]) == {'env': {'ENABLE_PROMPT_CACHING_1H': '1'}}
    assert '--disable-slash-commands' in args
    assert agent['model'] == 'sonnet' and not {'Edit', 'Write'} & set(agent['tools'])
    assert agents({})[1]['model'] == 'haiku' and agents({'explorerModel': 'opus'})[1]['model'] == 'haiku'
    args, agent = agents({}, native=False)
    assert agent is None and '--settings' not in args and '--disable-slash-commands' not in args


def test_explorer_is_optional_and_reports_failures_first():
    from ai_manager import claude_host
    from pathlib import Path
    assert 'facts only' not in claude_host.EXPLORER_PROMPT
    assert 'say so first' in claude_host.EXPLORER_PROMPT
    coding = (Path(__file__).resolve().parents[1] / 'harnesses/coding/prompt.md').read_text()
    assert 'hand the work to' not in coding
    assert 'read-only explorer is optional' in ' '.join(coding.split())
    assert 'surface tool errors' in coding


@pytest.mark.asyncio
async def test_bridge_socket_prefers_runtime_dir_and_rebinds_when_deleted(tmp_path, monkeypatch):
    import subprocess
    from ai_manager import claude_host
    runtime = Path(tempfile.mkdtemp(prefix='rt-', dir='/tmp'))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(runtime))
    host = claude_host.Host(tmp_path / 'data', 'claude', True)
    host.load = lambda thread: {'tools': [{'name': 'manager_action', 'description': 'd', 'inputSchema': {}}]}
    try:
        assert host.socket.parent.parent == runtime and len(os.fsencode(host.socket)) <= claude_host.SOCKET_PATH_MAX
        await host.ensure_bridge()
        host.socket.unlink()  # a tmp cleaner removed it
        await host.ensure_bridge()
        script = Path(claude_host.__file__).with_name('claude_mcp.py')
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}) + '\n'
        done = await asyncio.to_thread(subprocess.run, [sys.executable, '-I', str(script), str(host.socket), 't'],
                                       input=request.encode(), capture_output=True, timeout=20)
        assert json.loads(done.stdout)['result']['tools']
    finally:
        if host.bridge_server:
            host.bridge_server.close()
        host.socket.unlink(missing_ok=True)
        host.socket.parent.rmdir()
        runtime.rmdir()
