"""Real Chromium: the model picker as the owner sees it. Disposable server and data; the provider is a protocol fixture.

Provider cards, pool toggles, persistence and exact manual choices at desktop and mobile widths."""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import sync_playwright

from ai_manager.claude_host import CATALOG
from ai_manager.db import Database

PROGRAM = '''
import sys
sys.path.insert(0, 'tests')
import uvicorn
from test_model_settings import CatalogServer
from ai_manager import provider_settings
from ai_manager.config import Settings
from ai_manager.web import create_app
s = Settings()
server = CatalogServer(s)


async def ready(*args):  # Never probe this machine's own CLIs; tests route the readiness they need.
    return {'manager': {'ready': True}, 'worker': {'ready': True}}
provider_settings.readiness = ready
for model, efforts in (('gpt-5.6-sol', ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')), ('gpt-5.6-terra', ('low', 'xhigh', 'ultra'))):
    server.catalog.append({'model': model, 'displayName': model, 'isDefault': False, 'defaultReasoningEffort': 'low',
                           'supportedReasoningEfforts': [{'reasoningEffort': e} for e in efforts]})
uvicorn.run(create_app(s, server, CatalogServer), host='127.0.0.1', port=PORT, log_level='error')
'''
ROOT = Path(__file__).resolve().parents[1]
FAMILIES = ['Luna', 'Sol', 'Astra', 'Low', 'Medium', 'High', 'Haiku', 'Sonnet', 'Opus', 'Low', 'Medium', 'High']
LUNA, SOL = 'gpt-6-luna', 'gpt-6.1-sol'
SONNET = next(m['model'] for m in CATALOG if '-sonnet-' in m['model'])  # the version this build offers
WORKER_SUMMARY = 'Workers and emergency agent: Automatic'
CODEX_AUTO = {'mode': 'automatic', 'provider': 'codex', 'favor_savings': False}


@contextmanager
def serving(root, program):
    """A disposable application process; yields (url, root)."""
    (root / 'projects').mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    # The shared fixture exercises the unconfigured role. Main-only browser tests set their role separately.
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'),
           'AI_MANAGER_SECURE_COOKIE': '0', 'AI_MANAGER_MACHINE_ROLE': '', 'PYTHONPATH': str(ROOT)}
    process = subprocess.Popen([sys.executable, '-c', program.replace('PORT', str(port))], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        yield url, root
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    with serving(tmp_path_factory.mktemp('model-picker'), PROGRAM) as running:
        yield running


@pytest.fixture(scope='module')
def browser_context(server):
    url, root = server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={'width': 393, 'height': 851})
        page = context.new_page()
        page.set_default_timeout(10000)
        page.goto(url)
        page.locator('#username').fill('owner')
        page.locator('#password').fill('disposable-browser-password')
        page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
        page.locator('#login-button').click()
        page.wait_for_function('()=>state.ready&&!!state.history')
        page.close()
        yield context, url, root
        browser.close()


@pytest.fixture
def page(browser_context):
    context, url, _ = browser_context
    page = context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function('()=>state.ready&&!!state.history')
    yield page
    assert errors == []
    page.close()


def open_panel(page):
    page.locator('#model-settings-button').click()
    page.wait_for_function('()=>modelDialog.open&&!modelOpening&&!modelSaving')


def choose(page, key):
    page.locator(f'[data-choice="{key}"]').click()
    page.wait_for_function('()=>!modelSaving')
    assert page.locator('#model-error').inner_text() == ''


def pressed(page, container):
    return page.locator(f'{container} button[aria-pressed=true]:not(.provider-logo)').all_inner_texts()


def saved(page):
    return page.evaluate("()=>api('/api/model-settings')")['settings']


@pytest.mark.parametrize('width,height,dialog_width', [(1200, 900, 420), (390, 851, 358), (320, 640, 304)])
def test_menu_has_the_known_good_layout_at_desktop_and_narrow_widths(page, width, height, dialog_width):
    page.set_viewport_size({'width': width, 'height': height})
    open_panel(page)
    box = page.locator('#model-dialog').bounding_box()
    assert box['width'] == dialog_width and box['height'] <= height - 16, box
    assert page.evaluate("()=>modelDialog.scrollWidth<=modelDialog.clientWidth")
    heads = page.locator('.model-section-head h2:visible, .model-favorites h2:visible').all_inner_texts()
    assert heads == ['Worker', 'Favorites']
    assert page.locator('#manager-choices').bounding_box()['y'] > page.locator('.model-scope').bounding_box()['y']
    assert page.locator('#repair-settings, [data-choice^="repair-"]').count() == 0
    assert 'Privileged Administration' not in page.locator('#model-dialog').inner_text()
    assert page.locator('#manager-choices .model-choice-row button').all_inner_texts() == FAMILIES
    assert page.locator('#manager-choices .model-choice-row').count() == 4
    assert page.locator('#worker-mode button').count() == 0
    assert page.locator('.worker-summary').inner_text() == WORKER_SUMMARY
    assert page.locator('.worker-tiers span').all_inner_texts() == [
        'Luna · gpt-6-luna', 'Terra · gpt-6.1-terra', 'Sol · gpt-6.1-sol', 'Astra · gpt-6-astra']
    assert page.locator('[data-choice="manager-Sol"]').get_attribute('title') == SOL
    assert page.locator('#worker-choices .model-family, #worker-choices .effort-choice').count() == 0
    control = page.get_by_role('button', name='Favor savings', exact=True)
    assert control.is_visible() and control.get_attribute('aria-pressed') == 'false'
    assert page.locator('.favorite-row').count() == 2
    if evidence := os.environ.get('LINKO_VISUAL_OUTPUT'):
        if width in (1200, 390):
            page.locator('#model-dialog').screenshot(path=str(Path(evidence) / f'worker-settings-{width}.png'))
    page.locator('#model-close').click()


def test_manager_and_worker_are_independent_and_automatic_persists(page, browser_context):
    _, _, root = browser_context
    open_panel(page)
    choose(page, 'manager-Sonnet')
    choose(page, 'manager-claude-high')
    assert saved(page)['manager'] == {'model': SONNET, 'effort': 'high'}
    assert saved(page)['worker'] == {**CODEX_AUTO, 'provider': 'claude'}
    choose(page, 'worker-codex-provider')
    choose(page, 'worker-favor-savings')
    auto = {**CODEX_AUTO, 'favor_savings': True}
    assert saved(page)['worker'] == auto
    page.locator('#model-close').click()
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    open_panel(page)
    assert saved(page)['worker'] == auto and pressed(page, '#worker-choices') == ['Favor savings']
    # The manager choice and favorites keep working while the worker is Automatic.
    choose(page, 'favorite-insert-0')
    choose(page, 'manager-Opus')
    choose(page, 'manager-claude-low')
    assert saved(page)['worker'] == auto
    page.locator('[data-choice="favorite-recall-0"]').click()
    page.wait_for_function('()=>!modelSaving')
    open_panel(page)
    assert pressed(page, '#manager-choices') == ['Sonnet', 'High'] and saved(page)['worker'] == auto
    assert page.locator('[data-choice="favorite-recall-0"]').get_attribute('aria-pressed') == 'true'
    # Fast Send is unaffected: the message goes out at once on the manager's pair, with no worker involved.
    page.locator('#model-close').click()
    started = time.monotonic()
    requests = []
    page.on('request', lambda request: requests.append(time.monotonic()) if request.url.endswith('/api/chat') else None)
    page.locator('#message-input').fill('Send while the worker is Automatic')
    page.locator('#send').click()
    page.wait_for_function('()=>!state.pending.size', timeout=5000)
    assert requests and requests[0] - started < 1.5
    page.wait_for_function('()=>!state.execution')
    with sqlite3.connect(root / 'data/manager.sqlite3') as connection:
        route = connection.execute("SELECT model,effort FROM executions WHERE task_id IS NULL ORDER BY started_at DESC LIMIT 1").fetchone()
    assert route == (SONNET, 'high')
    open_panel(page)
    choose(page, 'worker-claude-provider')
    assert saved(page)['worker'] == {**auto, 'provider': 'claude'}
    assert 'Sonnet · ' + SONNET in page.locator('.worker-tiers').inner_text()
    assert page.locator('#worker-choices .model-family, #worker-mode button').count() == 0
    choose(page, 'worker-favor-savings')
    page.locator('#model-close').click()
    open_panel(page)
    assert saved(page)['worker'] == {**CODEX_AUTO, 'provider': 'claude'}
    assert saved(page)['manager'] == {'model': SONNET, 'effort': 'high'}
    choose(page, 'worker-codex-provider')
    assert saved(page)['worker'] == CODEX_AUTO
    page.locator('#model-close').click()


def test_saved_terra_stays_pressed_in_manager_picker_without_a_worker_model_button(page):
    original = saved(page)
    terra = {'model': 'gpt-5.6-terra', 'effort': 'ultra'}
    try:
        page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})",
                      {**original, 'manager': terra, 'worker': terra})
        open_panel(page)
        assert pressed(page, '#manager-choices') == ['gpt-5.6-terra', 'Ultra']
        assert saved(page)['worker'] == CODEX_AUTO
        assert page.locator('#worker-choices .model-family').count() == 0
        page.locator('#model-close').click()
    finally:
        now = saved(page)
        page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})",
                      {**original, 'revision': now['revision']})
        save_worker(page, original['worker'])


def test_retained_opus_55_uses_the_opus_button(page, browser_context):
    original = saved(page)
    db = Database(browser_context[2] / 'data' / 'manager.sqlite3')
    favorites = db.setting('manager_favorites')
    old = {'model': 'claude-opus-5-5', 'effort': 'high'}
    try:
        page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})",
                      {**original, 'manager': old})
        open_panel(page)
        card = page.locator('#manager-choices [data-provider="claude"]')
        assert card.locator('.model-family').all_inner_texts() == ['Haiku', 'Sonnet', 'Opus']
        assert pressed(page, '#manager-choices') == ['Opus', 'High']
        assert card.locator('[data-choice="manager-Opus"]').get_attribute('title') == old['model']
        choose(page, 'manager-claude-low')
        assert saved(page)['manager'] == {**old, 'effort': 'low'}
        choose(page, 'favorite-insert-0')
        choose(page, 'manager-Sonnet')
        assert card.locator('.model-family').all_inner_texts() == ['Haiku', 'Sonnet', 'Opus']
        assert card.locator('[data-choice="manager-Opus"]').get_attribute('title') != old['model']
        if evidence := os.environ.get('LINKO_OPUS_PICKER_SHOT'):
            page.locator('#model-dialog').screenshot(path=evidence)
        choose(page, 'favorite-recall-0')
        assert saved(page)['manager'] == {**old, 'effort': 'low'}
        open_panel(page)
        assert pressed(page, '#manager-choices') == ['Opus', 'Low']
    finally:
        db.set_setting('manager_favorites', favorites or [None, None])
        now = saved(page)
        page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})",
                      {**original, 'revision': now['revision']})


def test_repo_toggle_scopes_every_pick_and_discards_local_state(page, browser_context):
    _, _, root = browser_context
    projects = []
    for name in ('lock-one', 'lock-two'):
        path = root / 'projects' / name
        path.mkdir()
        projects.append(page.evaluate("path=>api('/api/projects',{method:'POST',body:JSON.stringify({path})})", str(path))['id'])
    one, two = projects
    original = saved(page)
    page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})",
                  {**original, 'manager': {'model': SOL, 'effort': 'low'}, 'worker': {'model': SOL, 'effort': 'medium'}})

    def select(project):
        page.evaluate('id=>selectProject(id)', project)
        open_panel(page)

    def panel(project):
        return page.evaluate("id=>api('/api/model-settings?project_id='+id)", project)

    select(one)
    toggle = page.locator('[data-choice="repo-lock"]')
    assert toggle.inner_text() == 'lock-one' and toggle.get_attribute('aria-pressed') == 'false'
    off_style = toggle.evaluate('n=>getComputedStyle(n).backgroundColor')
    choose(page, 'repo-lock')
    assert toggle.get_attribute('aria-pressed') == 'true'
    assert toggle.evaluate('n=>getComputedStyle(n).backgroundColor') != off_style
    assert panel(one)['settings'] == saved(page)
    choose(page, 'manager-Sonnet')
    choose(page, 'manager-claude-high')
    choose(page, 'worker-favor-savings')
    assert panel(one)['settings']['worker'] == {**CODEX_AUTO, 'provider': 'claude', 'favor_savings': True}
    assert saved(page)['worker'] == CODEX_AUTO
    assert saved(page)['manager'] == {'model': SOL, 'effort': 'low'}
    page.locator('#model-close').click()
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    select(one)
    assert toggle.get_attribute('aria-pressed') == 'true'
    assert pressed(page, '#manager-choices') == ['Sonnet', 'High']
    assert pressed(page, '#worker-choices') == ['Favor savings']
    choose(page, 'favorite-insert-1')
    choose(page, 'manager-Sol')
    choose(page, 'favorite-recall-1')
    open_panel(page)
    assert pressed(page, '#manager-choices') == ['Sonnet', 'High']
    assert saved(page)['manager']['model'] == SOL
    page.locator('#model-close').click()
    # A failed refresh must clear the previous repo's settings and lock button.
    page.evaluate('id=>selectProject(id)', two)
    failed_url = '**/api/model-settings?project_id=' + two
    page.route(failed_url, lambda route: route.fulfill(status=503, json={'detail': 'Refresh unavailable'}))
    open_panel(page)
    assert page.locator('#worker-choices button, #manager-choices button, #repo-lock-container button').count() == 0
    page.locator('#model-close').click()
    page.unroute(failed_url)
    open_panel(page)
    assert toggle.inner_text() == 'lock-two' and toggle.get_attribute('aria-pressed') == 'false'
    choose(page, 'manager-Opus')
    choose(page, 'manager-claude-low')
    choose(page, 'worker-favor-savings')
    assert panel(one)['settings']['manager']['model'] == SONNET
    assert panel(two)['settings'] == saved(page)
    page.locator('#model-close').click()
    select(one)
    choose(page, 'repo-lock')
    assert toggle.get_attribute('aria-pressed') == 'false'
    assert pressed(page, '#manager-choices') == ['Opus', 'Low']
    assert pressed(page, '#worker-choices') == ['Favor savings']
    choose(page, 'repo-lock')
    assert panel(one)['settings'] == saved(page)  # no previous local manager, worker or Manual is restored
    choose(page, 'repo-lock')
    page.locator('#model-close').click()
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    select(one)
    assert toggle.get_attribute('aria-pressed') == 'false'
    assert panel(one)['settings'] == saved(page)
    page.locator('#model-close').click()
    now = saved(page)
    page.evaluate("choice=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(choice)})", {**original, 'revision': now['revision']})
    save_worker(page, original['worker'])
    page.evaluate('()=>selectProject(null)')


def select_environment(page, name):
    page.locator('#model-environment').select_option(label=name)
    page.wait_for_function('(n)=>modelEnv===(n==="Main"?"":n)&&(n==="Main"||!!modelEnvPanel||!!modelEnvError)&&!modelSaving', arg=name)


def test_environment_selector_edits_that_instance_and_shows_unreachable(page, browser_context, tmp_path):
    _, _, root = browser_context
    data = tmp_path / 'writer'
    user_db = Database(data / 'manager.sqlite3')
    manifest = root / 'data' / 'deploy' / 'installed.json'
    manifest.parent.mkdir(exist_ok=True)
    import json
    entries = [{'name': 'Kaxa', 'data': str(data), 'url': 'http://127.0.0.1:1', 'service': 'offline.service'},
               {'name': 'Missing', 'data': str(tmp_path / 'missing'), 'url': 'http://127.0.0.1:2', 'service': 'missing.service'}]
    manifest.write_text(json.dumps({'instances': entries}))
    original = saved(page)
    controls = '#manager-choices, #worker-mode, #worker-choices'
    try:
        open_panel(page)
        select = page.locator('#model-environment')
        page.wait_for_function('()=>!document.getElementById("model-environment").hidden')
        assert select.locator('option').all_inner_texts() == ['Main', 'Kaxa', 'Missing']
        assert select.bounding_box()['y'] < page.locator('#provider-visibility').bounding_box()['y']  # on top
        assert page.locator('#instance-models').count() == 0  # the separate Users section is gone
        select_environment(page, 'Kaxa')
        # The same controls as Main, without Main-only favorites and the repository toggle.
        assert page.locator('#manager-choices .model-choice-row button').all_inner_texts() == FAMILIES
        assert page.locator('#worker-mode button').count() == 0
        choose(page, 'worker-favor-savings')
        assert user_db.setting('model_choice')['worker'] == {**CODEX_AUTO, 'favor_savings': True}
        assert saved(page) == original
        assert page.locator('#favorites-section').is_hidden() and page.locator('#repo-lock-container button').count() == 0
        choose(page, 'manager-Luna')
        choose(page, 'manager-codex-high')
        choose(page, 'worker-claude-provider')
        assert page.locator('#worker-choices .model-family, #worker-mode button').count() == 0
        expected = user_db.setting('model_choice')
        assert expected['manager'] == {'model': LUNA, 'effort': 'high'}
        assert expected['worker'] == {**CODEX_AUTO, 'provider': 'claude', 'favor_savings': True}
        assert saved(page) == original  # Main is untouched
        assert user_db.setting('model_choice')['worker']['provider'] == 'claude'
        page.locator('#model-close').click()
        page.reload()
        page.wait_for_function('()=>state.ready&&!!state.history')
        open_panel(page)
        page.wait_for_function('()=>!document.getElementById("model-environment").hidden')
        select_environment(page, 'Kaxa')
        lit = ', '.join(f'{c} button[aria-pressed=true]:not(.provider-logo)' for c in controls.split(', '))
        assert page.locator(lit).all_inner_texts() == ['Luna', 'High', 'Favor savings']
        assert user_db.setting('model_choice')['worker'] == expected['worker']
        page.screenshot(path=str(tmp_path / 'environment-writer.png'))
        # A real filesystem denial after opening produces an inline error and retains the saved pair.
        before = user_db.setting('model_choice')
        data.joinpath('manager.sqlite3').chmod(0o400)
        page.locator('[data-choice="manager-Sol"]').click()
        page.wait_for_function('()=>!modelSaving')
        assert 'read/write access' in page.locator('#model-error').inner_text()
        assert user_db.setting('model_choice') == before
        data.joinpath('manager.sqlite3').chmod(0o600)
        # An unreachable environment says so clearly and offers no controls.
        select_environment(page, 'Missing')
        error = page.locator('#model-environment-error')
        assert error.is_visible() and 'Missing is unreachable' in error.inner_text() and 'cannot access' in error.inner_text()
        assert page.locator(', '.join(f'{c} button' for c in controls.split(', '))).count() == 0
        page.screenshot(path=str(tmp_path / 'environment-missing.png'))
        # Back to Main: its own panel, favorites and repository toggle return.
        select_environment(page, 'Main')
        assert error.is_hidden() and page.locator('#favorites-section').is_visible()
        assert page.locator('#manager-choices .model-choice-row button').all_inner_texts() == FAMILIES
        page.locator('#model-close').click()
        # A restricted page never shows the selector.
        page.evaluate('()=>{state.restricted=true;renderModels();}')
        assert select.is_hidden()
        page.evaluate('()=>{state.restricted=false;renderModels();}')
    finally:
        data.joinpath('manager.sqlite3').chmod(0o600)
        for path in data.glob('manager.sqlite3-*'):
            path.chmod(0o600)
        manifest.unlink()


def test_provider_show_hide_is_display_only_and_persists(page, browser_context):
    _, _, root = browser_context
    original, db = saved(page), Database(root / 'data' / 'manager.sqlite3')
    before = db.setting('manager_favorites')
    db.set_setting('manager_favorites', [{'provider': 'codex', 'pair': {'model': LUNA, 'effort': 'low'}}, None])
    try:
        open_panel(page)
        assert page.locator('#provider-visibility button').count() == 2
        assert page.locator('[data-choice="show-codex"]').get_attribute('aria-pressed') == 'true'
        page.locator('[data-choice="show-codex"]').click()
        page.wait_for_function("()=>modelPanel.provider_visibility.saved&&!modelSaving")
        assert page.locator('#manager-choices .provider-card').evaluate_all('ns=>ns.map(n=>n.dataset.provider)') == ['claude']
        assert page.locator('#worker-choices .worker-tiers').count() == 0
        assert page.get_by_role('button', name='Use Claude').is_visible()
        assert page.locator('.favorite-row').count() == 1  # the ChatGPT favorite is hidden, the empty slot stays
        # At least one provider stays visible: the last shown one cannot be hidden.
        assert page.locator('[data-choice="show-claude"]').is_disabled()
        assert saved(page) == original  # hiding never changes the saved model choice
        page.locator('#model-close').click()
        page.reload()  # a saved setting: the same on every device and after reload
        page.wait_for_function('()=>state.ready&&!!state.history')
        open_panel(page)
        assert page.locator('#manager-choices .provider-card').count() == 1
        assert page.locator('[data-choice="show-codex"]').get_attribute('aria-pressed') == 'false'
        page.locator('[data-choice="show-codex"]').click()
        page.wait_for_function("()=>!modelPanel.provider_visibility.hidden.length")
        assert page.locator('#manager-choices .provider-card').count() == 2 and page.locator('.favorite-row').count() == 2
        page.locator('#model-close').click()
    finally:
        page.evaluate("()=>api('/api/model-picker/providers',{method:'PUT',body:JSON.stringify({hidden:[]})})")
        db.set_setting('manager_favorites', before or [None, None])


def test_worker_switch_moves_the_emergency_agent_and_leaves_no_separate_choice(page, browser_context):
    """The one worker choice is also the emergency agent's: switching it updates the copy the host launcher reads."""
    _, _, root = browser_context
    before, durable = saved(page), root / 'data/repair/worker-provider.json'
    assert json.loads(durable.read_text())['provider'] == before['worker']['provider']  # written at startup
    open_panel(page)
    try:
        for provider in ('claude', 'codex'):
            choose(page, f'worker-{provider}-provider')
            assert saved(page)['worker']['provider'] == provider
            assert json.loads(durable.read_text())['provider'] == provider
            assert page.locator('.worker-summary').inner_text() == WORKER_SUMMARY
            assert page.locator('#repair-settings').count() == 0
    finally:
        save_worker(page, before['worker'])
    page.locator('#model-close').click()


def test_restricted_page_keeps_the_worker_only_wording(page):
    open_panel(page)
    page.evaluate("()=>{state.restricted=true;renderModels();}")
    assert page.locator('.worker-summary').inner_text() == 'Automatic — manager chooses per task'
    page.evaluate("()=>{state.restricted=false;renderModels();}")
    assert page.locator('.worker-summary').inner_text() == WORKER_SUMMARY


@pytest.mark.parametrize('legacy', [{}, {'settings': {'selection': {'mode': 'automatic'}, 'revision': 1}}, None])
def test_model_opens_with_a_payload_from_before_the_section_was_removed(page, legacy):
    def older(route):
        if route.request.method != "GET":
            route.continue_()
            return
        response = route.fetch()
        panel = {**response.json(), 'privileged_administration': legacy}
        panel.pop('provider_visibility', None)
        route.fulfill(response=response, json=panel)

    page.route('**/api/model-settings', older)
    open_panel(page)
    assert page.locator('#repair-settings').count() == 0
    assert page.locator('[data-choice="worker-favor-savings"]').is_enabled()
    choose(page, 'worker-favor-savings')
    choose(page, 'worker-favor-savings')
    choose(page, 'show-claude')
    choose(page, 'show-claude')
    page.unroute('**/api/model-settings', older)


def test_manager_displays_the_provider_diagnostic_inside_the_picker(page):
    diagnostic = "Codex unavailable. Set AI_MANAGER_CODEX to a stable executable for the instance user."

    def unavailable(route):
        response = route.fetch()
        panel = response.json()
        provider = panel["providers"]["codex"]
        provider["error"] = diagnostic
        provider["efforts"] = []
        for choice in provider["choices"]:
            choice["levels"] = []
        route.fulfill(response=response, json=panel)

    page.route("**/api/model-settings", unavailable)
    page.set_viewport_size({"width": 320, "height": 640})
    open_panel(page)
    message = page.locator('#manager-choices [data-provider="codex"] .provider-error')
    assert message.inner_text() == diagnostic
    assert page.locator('#manager-choices [data-choice="manager-Luna"]').is_disabled()
    assert page.locator('#manager-choices [data-choice="manager-Sonnet"]').is_enabled()
    assert page.evaluate("()=>modelDialog.scrollWidth<=modelDialog.clientWidth")


NOT_SIGNED_IN = 'Claude is not signed in for the worker user.'


def save_worker(page, worker):
    current = saved(page)
    page.evaluate("(body)=>api('/api/model-settings',{method:'PUT',body:JSON.stringify(body)})",
                  {**current, 'worker': worker})


def assert_picker_populated(page, favorites=True):
    """The picker drew every section; nothing threw (the page fixture also fails on page errors)."""
    assert page.locator('#notice').is_hidden()
    assert page.locator('#stale-build').is_hidden()
    assert page.locator('#manager-choices .provider-card').count() >= 1
    assert page.locator('#manager-choices .model-family').count() >= 1
    assert page.locator('.worker-summary').inner_text() == WORKER_SUMMARY
    assert page.locator('#favorites-section').is_visible()
    assert page.locator('#manager-favorites .favorite-row').count() >= (1 if favorites else 0)
    assert page.locator('.model-scope #provider-visibility button').count() == 2  # the All view: no project button


def unready_claude(route):
    route.fulfill(json={'provider': 'claude', 'readiness': {'worker': {'ready': False, 'reason': NOT_SIGNED_IN}}})


def without_claude(route):
    response = route.fetch()
    panel = response.json()
    claude = panel['providers']['claude']
    claude.update(tiers=[], efforts=[], error='Claude catalog unavailable: not signed in')
    for choice in claude['choices']:
        choice['levels'] = []
    route.fulfill(response=response, json=panel)


def legacy_shapes(route):
    # A payload from before Automatic tiers: the worker as a pool missing its effort list.
    response = route.fetch()
    panel = response.json()
    panel['settings']['worker'] = {'mode': 'automatic', 'provider': 'claude', 'allowed_models': [SONNET]}
    route.fulfill(response=response, json=panel)


@pytest.mark.parametrize('state', ['claude-not-signed-in', 'claude-hidden', 'claude-catalog-missing', 'legacy-shapes'])
@pytest.mark.parametrize('width,height', [(1200, 900), (390, 851)])
def test_picker_opens_for_a_saved_claude_worker_in_every_unready_state(page, state, width, height):
    """Regression: the picker opened empty with `reading 'includes'` after workers were saved as Claude."""
    before = saved(page)
    page.set_viewport_size({'width': width, 'height': height})
    page.route('**/api/model-settings/provider-readiness*', unready_claude)
    save_worker(page, {'mode': 'automatic', 'provider': 'claude', 'favor_savings': False})
    try:
        if state == 'claude-hidden':
            page.evaluate("()=>api('/api/model-picker/providers',{method:'PUT',body:JSON.stringify({hidden:['claude']})})")
        elif state == 'claude-catalog-missing':
            page.route('**/api/model-settings', without_claude)
        elif state == 'legacy-shapes':
            page.route('**/api/model-settings', legacy_shapes)
        open_panel(page)
        page.wait_for_function("()=>!Object.values(providerReadiness).includes(null)")
        assert_picker_populated(page, favorites=state != 'claude-hidden')  # hidden providers' favorites are not drawn
        notes = ' '.join(page.locator('#worker-choices .worker-note').all_inner_texts())
        use_codex = page.locator('[data-choice="worker-codex-provider"]')
        assert use_codex.is_enabled()  # the owner can always move workers back to a ready provider
        if state == 'claude-catalog-missing':
            assert 'Claude is not available for workers: Claude catalog unavailable: not signed in.' in notes
        elif state == 'legacy-shapes':
            assert 'older version (Claude)' in notes
            assert page.locator('[data-choice="worker-claude-provider"]').is_enabled()
        elif state == 'claude-hidden':
            # Claude rows stay hidden, but the saved Claude worker and its sign-in problem are still named.
            assert page.locator('#worker-choices .worker-tiers').count() == 0
            assert f'Workers use Claude (hidden above). Claude is not ready for workers: {NOT_SIGNED_IN}' in notes
        else:
            assert 'Sonnet · ' + SONNET in page.locator('.worker-tiers').inner_text()
            assert f'Claude is not ready for workers: {NOT_SIGNED_IN}' in notes
        page.unroute('**/api/model-settings')
        # Opening the picker never rewrites the owner's saved worker choice.
        assert saved(page)['worker'] == {'mode': 'automatic', 'provider': 'claude', 'favor_savings': False}
        if state != 'legacy-shapes':
            choose(page, 'worker-codex-provider')
            assert saved(page)['worker'] == CODEX_AUTO
            assert_picker_populated(page, favorites=state != 'claude-hidden')
        page.locator('#model-close').click()
    finally:
        page.unroute('**/api/model-settings')
        page.unroute('**/api/model-settings/provider-readiness*')
        page.evaluate("()=>api('/api/model-picker/providers',{method:'PUT',body:JSON.stringify({hidden:[]})})")
        save_worker(page, before['worker'])


def test_page_from_an_older_deploy_asks_to_reload_instead_of_misreading_settings(browser_context):
    """A tab opened before a deploy runs the old scripts against the new payload; it must offer a reload."""
    context, url, _ = browser_context
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def older(route):
        response = route.fetch()
        html = re.sub(r'(<meta name="asset-build" content=")[0-9a-f]+', r'\g<1>0000000000000000', response.text())
        route.fulfill(response=response, body=html)

    page.route(url + '/', older)
    try:
        page.goto(url)
        page.wait_for_function('()=>state.ready&&state.staleBuild')
        assert page.locator('#stale-build').is_visible()
        page.locator('#model-settings-button').click()
        page.wait_for_function('()=>modelDialog.open&&!modelOpening')
        assert page.locator('.stale-build-note').inner_text().startswith('Bot Boss was updated')
        assert page.locator('[data-choice="stale-reload"]').is_enabled()
        assert page.locator('#manager-choices .provider-card, #worker-choices *').count() == 0
        assert page.locator('#notice').is_hidden()
        page.unroute(url + '/', older)
        page.locator('[data-choice="stale-reload"]').click()
        page.wait_for_function('()=>state.ready&&!!state.history&&!state.staleBuild')
        assert page.locator('#stale-build').is_hidden()
        assert errors == []
    finally:
        page.close()
