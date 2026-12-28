"""Real Chromium: the "Use for everything" switch at the top of the model settings window.

Disposable server and data. Runtime checks, account readings and their delay come from ROOT/checks.json."""
# ruff: noqa: F811
import json
import os
import time
from pathlib import Path

import pytest
from test_model_picker_browser import browser_context, choose, open_panel, page, serving  # noqa: F401
from test_provider_switch import SIGNED_OUT

from ai_manager.emergency_repair import SELECTION_PROTOCOL, sign_in_command

PROGRAM = '''
import asyncio, json, sys, time
sys.path.insert(0, 'tests')
import uvicorn
from test_model_settings import CatalogServer
from ai_manager import provider_settings
from ai_manager.config import Settings
from ai_manager.providers import ProviderServer, provider_of
from ai_manager.web import create_app

s = Settings()
def told():
    try:
        return json.loads((s.data_dir.parent / 'checks.json').read_text())
    except OSError:
        return {}
async def readiness(settings, manager_factory, worker_factory, provider):
    provider_settings.validate_provider(provider)
    await asyncio.sleep(told().get('delay', 0))
    return {role: told().get(provider + '.' + role, {'ready': True}) for role in ('manager', 'worker')}
async def reading(usage):
    return told().get('usage.' + usage.provider) if usage else None
provider_settings.readiness, provider_settings.usage_reading = readiness, reading

def providers(settings, native=False):
    backends = {name: CatalogServer(settings) for name in ('codex', 'claude')}
    for name, backend in backends.items():
        backend.catalog = [m for m in backend.catalog if provider_of(m['model']) == name]
    return ProviderServer(settings, native, active=lambda: model_settings.active(app.state.db), backends=backends)
from ai_manager import model_settings
app = create_app(s, providers(s), providers)
uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='error')
'''
ADMIN = 'Claude is not signed in for the root host agent. The owner runs: ' + sign_in_command('claude')
SIZES = [(1200, 900), (390, 844)]


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    with serving(tmp_path_factory.mktemp('provider-switch'), PROGRAM) as running:
        yield running


@pytest.fixture
def told(browser_context, page):
    """Set what the runtimes answer; every test starts with everything ready on ChatGPT and no emergency agent."""
    root = browser_context[2]

    def tell(**checks):
        (root / 'checks.json').write_text(json.dumps(checks))
    tell()
    agent = root / 'data/repair/installed.json'
    agent.unlink(missing_ok=True)
    put(page, 'codex')
    yield tell
    tell()


def install_agent(root):
    repair = root / 'data/repair'
    (repair / 'launcher.py').write_text(f'SELECTION_PROTOCOL = {SELECTION_PROTOCOL}\n')
    (repair / 'heartbeat.json').write_text(json.dumps({
        'as_root': False, 'selection_protocol': SELECTION_PROTOCOL, 'at': time.time(),
        'providers': {'codex': {'ready': True, 'reason': ''}, 'claude': {'ready': False, 'reason': ADMIN}}}))
    (repair / 'installed.json').write_text(json.dumps({'repo': 'fixture', 'as_root': False}))


def put(page, provider):
    page.evaluate("""async provider=>{const {routing}=await api('/api/model-settings');
      await api('/api/model-settings/default-provider',{method:'PUT',
        body:JSON.stringify({provider,revision:routing.revision,everything:true})});}""", provider)


def routing(page):
    return page.evaluate("()=>api('/api/model-settings')")['routing']


def settled(page):
    page.wait_for_function("()=>!modelSaving&&!modelOpening&&!Object.values(providerReadiness).includes(null)")


def lines(page):
    return dict(zip(page.locator('#provider-parts dt').all_inner_texts(), page.locator('#provider-parts dd').all_inner_texts()))


def ticked(page):
    return page.locator('#provider-switch-choices button[aria-pressed=true]').all_inner_texts()


def same(text, *parts):
    return dict.fromkeys(parts or ('Manager', 'Workers', 'Compaction'), text)


def notes(page):
    return ' '.join(page.locator('#provider-switch-notes p').all_inner_texts())


def fits(page):
    """Nothing in the section is clipped, overlapping or wider than the window."""
    assert page.evaluate("()=>modelDialog.scrollWidth<=modelDialog.clientWidth")
    assert page.evaluate("""()=>{
      const outer=modelDialog.getBoundingClientRect(),all=[...$('provider-switch').querySelectorAll('h2,button,dt,dd,p')]
        .filter(n=>n.getClientRects().length&&n.textContent);
      const boxes=all.map(n=>n.getBoundingClientRect()),close=$('model-close').getBoundingClientRect();
      const hit=(a,b)=>a.left<b.right-.5&&b.left<a.right-.5&&a.top<b.bottom-.5&&b.top<a.bottom-.5;
      return all.every(n=>n.scrollWidth<=n.clientWidth+1)&&boxes.every(b=>b.left>=outer.left&&b.right<=outer.right)
        &&!boxes.some((a,i)=>boxes.some((b,j)=>j>i&&hit(a,b)))
        &&!all.some((n,i)=>n.tagName!=='H2'&&hit(boxes[i],close));}""")


def evidence(page, name, width):
    if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
        page.evaluate("()=>{modelDialog.scrollTop=0;document.activeElement.blur();}")
        page.locator('#model-dialog').screenshot(path=str(Path(folder) / f'provider-switch-{name}-{width}.png'))


@pytest.mark.parametrize('width,height', SIZES)
def test_one_tap_moves_everything_and_survives_a_reload(page, told, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    open_panel(page)
    settled(page)
    assert ticked(page) == ['✓ ChatGPT'] and lines(page) == same('ChatGPT · ready')  # no Admin line without the agent
    section = page.locator('#provider-switch').bounding_box()
    assert section['y'] < page.locator('#manager-heading').bounding_box()['y']
    fits(page)
    choose(page, 'switch-claude')
    settled(page)
    assert ticked(page) == ['✓ Claude'] and lines(page) == same('Claude · ready')
    assert page.locator('#model-settings-button').get_attribute('data-provider') == 'claude'
    assert page.locator('#manager-choices .provider-card[data-provider=claude] [aria-pressed=true]').count() == 2
    evidence(page, 'all', width)
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    open_panel(page)
    settled(page)
    assert ticked(page) == ['✓ Claude'] and lines(page) == same('Claude · ready')
    assert routing(page)['instance'] == dict.fromkeys(('manager', 'worker', 'compaction'), 'claude')
    revision = routing(page)['revision']
    page.locator('[data-choice="switch-claude"]').click()  # the ticked button saves nothing
    settled(page)
    assert routing(page)['revision'] == revision
    choose(page, 'switch-codex')
    assert ticked(page) == ['✓ ChatGPT']


def test_checks_never_block_the_window(page, told):
    told(delay=1.5)
    open_panel(page)
    assert lines(page) == same('ChatGPT · checking…')
    assert page.locator('[data-choice="manager-Sol"]').is_enabled()  # usable while the check runs
    settled(page)
    assert lines(page) == same('ChatGPT · ready')
    page.locator('[data-choice="switch-claude"]').click()
    assert 'Checking Claude before switching…' in notes(page)
    assert ticked(page) == ['✓ ChatGPT']  # nothing is claimed before it is saved
    assert page.evaluate("()=>document.activeElement.dataset.choice") == 'switch-claude'
    settled(page)
    assert ticked(page) == ['✓ Claude']


def test_a_check_without_an_answer_says_so(page, told):
    page.route('**/provider-readiness*', lambda route: route.abort())
    open_panel(page)
    settled(page)
    assert lines(page) == same('ChatGPT · not checked') and 'could not be checked' in notes(page)
    assert page.locator('[data-choice="switch-claude"]').is_enabled()


@pytest.mark.parametrize('width,height', SIZES)
def test_refused_switch_names_the_part_and_keeps_everything(page, told, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    told(**{'claude.worker': {'ready': False, 'reason': SIGNED_OUT}})
    before = routing(page)
    open_panel(page)
    settled(page)
    page.locator('[data-choice="switch-claude"]').click()
    settled(page)
    error = page.locator('#provider-switch-error')
    assert error.inner_text() == f'Claude is not ready, so nothing was changed. Workers: sign-in needed. {SIGNED_OUT}'
    assert ticked(page) == ['✓ ChatGPT'] and routing(page) == before
    assert page.evaluate("()=>modelSelectionError") is None  # messages still go out on the unchanged choice
    fits(page)
    evidence(page, 'refused', width)
    # A used-up allowance is named with its reset and hits every part.
    told(**{'usage.claude': {'buckets': [{'id': 'claude', 'windows': [
        {'used_percent': 100, 'resets_at': time.time() + 7230, 'stale': False}]}]}})
    page.locator('[data-choice="switch-claude"]').click()
    page.wait_for_function("()=>!modelSaving&&$('provider-switch-error').textContent.includes('limit')")
    assert error.inner_text() == ('Claude is not ready, so nothing was changed. '
                                  'Manager, Workers and Compaction: limit reached, resets in 2h 1m.')
    assert routing(page) == before
    # Once the provider is ready the same tap works and the refusal is gone.
    told()
    choose(page, 'switch-claude')
    assert ticked(page) == ['✓ Claude'] and error.is_hidden()


@pytest.mark.parametrize('width,height', SIZES)
def test_mixed_parts_tick_neither_button(page, told, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    open_panel(page)
    choose(page, 'worker-claude-provider')
    settled(page)
    assert ticked(page) == []
    assert lines(page) == {**same('ChatGPT · ready'), 'Workers': 'Claude · ready'}
    assert 'Parts use different providers.' in notes(page)
    fits(page)
    evidence(page, 'mixed', width)
    choose(page, 'switch-codex')
    settled(page)
    assert ticked(page) == ['✓ ChatGPT'] and lines(page) == same('ChatGPT · ready')


@pytest.mark.parametrize('width,height', SIZES)
def test_only_admin_needing_sign_in_lets_the_switch_through(page, told, browser_context, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    install_agent(browser_context[2])
    open_panel(page)
    settled(page)
    everyone = ('Manager', 'Workers', 'Compaction', 'Admin')
    assert lines(page) == same('ChatGPT · ready', *everyone)
    choose(page, 'switch-claude')
    settled(page)
    assert ticked(page) == ['✓ Claude'] and page.locator('#provider-switch-error').is_hidden()
    assert lines(page) == {**same('Claude · ready', *everyone), 'Admin': 'Claude · sign-in needed'}
    assert notes(page) == 'Admin: ' + ADMIN  # a command to copy: nothing is added to it
    fits(page)
    evidence(page, 'admin-sign-in', width)


def test_locked_project_is_named_and_not_shown_as_switched(page, told, browser_context):
    path = browser_context[2] / 'projects' / 'shop'
    path.mkdir()
    project = page.evaluate("path=>api('/api/projects',{method:'POST',body:JSON.stringify({path})})", str(path))['id']
    page.evaluate('id=>selectProject(id)', project)
    open_panel(page)
    choose(page, 'repo-lock')
    choose(page, 'switch-claude')
    settled(page)
    assert ticked(page) == ['✓ Claude']
    assert 'shop is locked to its own model settings, so this switch does not change it: Manager ChatGPT, Workers ChatGPT.' \
        in notes(page)
    assert page.locator('#model-settings-button').get_attribute('data-provider') == 'codex'  # this project's own manager
    fits(page)
    choose(page, 'repo-lock')
    assert 'locked' not in notes(page)
    assert page.locator('#model-settings-button').get_attribute('data-provider') == 'claude'


def test_another_tab_with_old_settings_cannot_overwrite_the_switch(page, told):
    open_panel(page)
    settled(page)
    put(page, 'claude')  # another device switched, and back
    put(page, 'codex')
    page.locator('[data-choice="switch-claude"]').click()
    settled(page)
    assert 'Settings changed' in page.locator('#provider-switch-error').inner_text()
    assert ticked(page) == ['✓ ChatGPT'] and set(routing(page)['instance'].values()) == {'codex'}
    choose(page, 'switch-claude')  # the window now holds the current revision
    assert ticked(page) == ['✓ Claude']


def test_keyboard_reaches_and_uses_the_switch(page, told):
    open_panel(page)
    settled(page)
    focused = "()=>document.activeElement.dataset.choice||document.activeElement.id"
    assert page.evaluate(focused) == 'model-close'
    page.keyboard.press('Tab')
    assert page.evaluate(focused) == 'switch-codex'
    page.keyboard.press('ArrowRight')
    assert page.evaluate(focused) == 'switch-claude'
    page.keyboard.press('Enter')
    page.wait_for_function("()=>modelPanel.routing.instance.worker==='claude'")
    settled(page)
    assert ticked(page) == ['✓ Claude'] and page.evaluate(focused) == 'switch-claude'
    button = page.get_by_role('button', name='Claude for everything', exact=True)
    assert button.get_attribute('aria-pressed') == 'true'


def test_show_and_hide_buttons_sit_beside_the_model_list_and_never_switch(page, told):
    open_panel(page)
    settled(page)
    before, top = routing(page), page.locator('.model-top')
    assert top.locator('[data-provider]').count() == 0
    hide = page.get_by_role('button', name='Show Claude models', exact=True)
    assert page.locator('#manager-heading').bounding_box()['y'] < hide.bounding_box()['y'] \
        < page.locator('#manager-choices').bounding_box()['y']
    assert hide.get_attribute('title') == 'Claude models are shown; tap to hide. This does not switch providers.'
    assert page.get_by_role('group', name='Show or hide models in this window').is_visible()
    choose(page, 'show-claude')
    assert page.locator('#manager-choices .provider-card').count() == 1
    assert hide.get_attribute('title') == 'Claude models are hidden; tap to show. This does not switch providers.'
    assert page.locator('#provider-switch-choices button').count() == 2 and routing(page) == before
    choose(page, 'show-claude')


def test_window_opens_without_routing_details_or_on_a_restricted_page(page, told):
    def partial(route):
        response = route.fetch()
        panel = response.json()
        del panel['routing']
        route.fulfill(response=response, json=panel)
    page.route('**/api/model-settings*', partial)
    open_panel(page)
    assert page.locator('#provider-switch').is_hidden() and page.locator('#manager-choices .provider-card').count() == 2
    page.unroute('**/api/model-settings*', partial)
    page.locator('#model-close').click()
    open_panel(page)
    assert page.locator('#provider-switch').is_visible()
    page.evaluate("()=>{state.restricted=true;renderModels();}")
    assert page.locator('#provider-switch').is_hidden()
    page.evaluate("()=>{state.restricted=false;renderModels();}")
