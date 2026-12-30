"""Chromium project-menu and shared-editor regressions against a disposable app with a mocked GitHub transport."""
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''
import sys
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from test_github_projects import FakeGitHub, PAT, COMPANY_PAT, existing_project
from ai_manager.config import Settings
from ai_manager.web import create_app
s = Settings()
github = FakeGitHub()
app = create_app(s, FakeServer(s), github_fetch=github)
app.state.github_projects.pipeline.backups.tick = lambda: None
app.state.github_projects.pipeline.sync.tick = lambda: None
app.state.github_projects.store.write(PAT)
app.state.github_projects.stores['company'].write(COMPANY_PAT)
app.state.github_projects.save_company_org('acme')
existing_project(app, s)
github.repos['alpha'] = {'name': 'alpha', 'private': True}
uvicorn.run(app, host='127.0.0.1', port=s.port, log_level='error')
'''


@pytest.fixture(scope='module')
def browser_app(tmp_path_factory):
    root = tmp_path_factory.mktemp('github-editor')
    (root / 'projects').mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'), 'AI_MANAGER_SECURE_COOKIE': '0',
           'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '', 'PYTHONPATH': str(ROOT), 'AI_MANAGER_MACHINE_ROLE': '',
           'AI_MANAGER_GITHUB_TOKEN_FILE': str(root / 'config' / 'github-token')}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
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
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={'width': 1200, 'height': 900})
            login = context.new_page()
            login.set_default_timeout(10000)
            login.goto(url)
            login.locator('#username').fill('owner')
            login.locator('#password').fill(secrets.token_urlsafe(16))
            login.locator('#setup-token').fill((root / 'data/setup-token').read_text())
            login.locator('#login-button').click()
            login.wait_for_function('()=>state.ready&&!!state.history')
            login.close()
            yield context, url, root
            browser.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.fixture
def page(browser_app):
    context, url, _ = browser_app
    page = context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function('()=>state.ready&&!!state.history&&!pollRunning')
    # Stop polling for good: a poll that started after the wait above would re-arm its timer and re-render the menus
    # mid-test (the project menu detaches under the test). Replace it, then let any in-flight poll finish.
    page.evaluate("async()=>{pollUpdates=async()=>{};clearTimeout(pollTimer);while(pollRunning)await new Promise(r=>setTimeout(r,20));clearTimeout(pollTimer);await selectProject(state.portfolio.projects.find(p=>p.name==='alpha').id)}")
    # Opening the project menu the first time fetches the machine list, the version and the machines' versions, and each
    # re-renders the open menu when it arrives, which detaches elements mid-test; load them now so no test races that.
    page.evaluate("async()=>{const r=await api('/api/machines');state.machines=r.machines;machinesLoaded=true;await loadVersion();await loadMachineVersions(true);}")
    # Count calls directly, so unrelated background reads cannot conceal a cancellation refresh.
    page.evaluate("""()=>{
      window.editorChecks={submit:0,invalid:0,refresh:0,select:0};
      $('editor-form').addEventListener('submit',()=>editorChecks.submit++);
      $('editor-form').addEventListener('invalid',()=>editorChecks.invalid++,true);
      const originalRefresh=refresh,originalSelect=selectProject;
      refresh=(...args)=>{editorChecks.refresh++;return originalRefresh(...args)};
      selectProject=(...args)=>{editorChecks.select++;return originalSelect(...args)};
    }""")
    yield page
    assert errors == []
    page.close()


def menu_action(page, name):
    page.locator('#project-menu-button').click()
    page.locator(f'#project-menu [data-project="{name}"]').click()


def writes(page):
    requests = []
    page.on('request', lambda request: requests.append(request) if request.method not in ('GET', 'HEAD') else None)
    return requests


def assert_draft_closed(page, requests):
    expect(page.locator('#editor')).not_to_be_visible()
    assert requests == []
    assert page.evaluate('()=>editorChecks') == {'submit': 0, 'invalid': 0, 'refresh': 0, 'select': 0}


@pytest.mark.parametrize('operation', ['github-create', 'github-rename'])
@pytest.mark.parametrize('value', ['', 'unsubmitted'])
@pytest.mark.parametrize('dismiss', ['cancel', 'escape'])
def test_github_cancel_and_escape_close_empty_or_populated_required_fields(page, operation, value, dismiss):
    requests = writes(page)
    selected = page.evaluate('()=>state.project')
    menu_action(page, operation)
    field = page.locator('#editor-fields input[name=name]')
    assert field.get_attribute('required') is not None
    field.fill(value)
    if operation == 'github-create':
        page.locator('#editor-fields select[name=tier]').select_option('company')
    if dismiss == 'cancel':
        page.locator('#editor-cancel').click()
    else:
        field.press('Escape')
    assert_draft_closed(page, requests)
    assert page.evaluate('()=>state.project') == selected
    # Reopening needs no reload and gets fresh values, not the abandoned draft.
    menu_action(page, operation)
    expect(field).to_have_value('' if operation == 'github-create' else 'alpha')
    if operation == 'github-create':
        expect(page.locator('select[name=tier]')).to_have_value('personal')
    page.locator('#editor-cancel').click()
    assert_draft_closed(page, requests)


@pytest.mark.parametrize('operation', ['display-name', 'project-settings', 'todo'])
@pytest.mark.parametrize('value', ['', 'Abandoned draft'])
def test_other_shared_editors_cancel_without_writes_validation_or_refresh(page, operation, value):
    requests = writes(page)
    if operation == 'display-name':
        menu_action(page, 'rename')
    elif operation == 'todo':
        page.locator('[data-view=todo]').click()
        page.locator('#todo-add').click()
    else:
        page.locator('[data-view=settings]').click()
        page.locator('#' + operation).click()
    page.locator('#editor-fields input').first.fill(value)
    page.locator('#editor-cancel').click()
    assert_draft_closed(page, requests)


@pytest.mark.parametrize('tier', ['personal', 'company'])
def test_create_fixed_destinations_and_public_confirmation(page, browser_app, tier):
    requests = writes(page)
    name = 'created-' + uuid.uuid4().hex[:8]
    menu_action(page, 'github-create')
    destination = page.locator('#editor-fields select[name=tier]')
    expect(destination).to_have_value('personal')
    assert destination.locator('option').all_inner_texts() == ['Personal · private', 'Company · acme · public']
    confirmation = page.locator('input[name=public_confirmed]')
    expect(confirmation).not_to_be_visible()
    page.locator('#editor-fields input[name=name]').fill(name)
    if tier == 'company':
        destination.select_option('company')
        expect(confirmation).to_be_visible()
        expect(confirmation.locator('..')).to_contain_text('will be public')
        page.locator('#editor .primary').click()
        expect(page.locator('#editor')).to_be_visible()
        assert requests == []  # Native required validation refuses unchecked public creation.
        confirmation.check()
    page.locator('#editor .primary').click()
    expect(page.locator('#editor')).not_to_be_visible()
    assert [(r.method, r.post_data_json) for r in requests] == [
        ('POST', {'name': name, 'tier': tier, 'public_confirmed': tier == 'company'})]
    assert page.evaluate('()=>state.portfolio.projects.find(p=>p.id===state.project).name') == name
    assert (browser_app[2] / 'projects' / name / '.git').is_dir()
    page.locator('#project-menu-button').click()
    expect(page.locator('#project-menu .github-tier')).to_have_text(tier.title())
    expect(page.locator('#project-menu')).to_contain_text(('octo' if tier == 'personal' else 'acme') + '/' + name)
    assert page.locator('#current-project .github-tier').count() == 0
    page.locator('#project-menu-button').click()
    page.locator('[data-view=settings]').click()
    expect(page.locator('#github-project-repository .github-tier')).to_have_text(tier.title())


def test_shared_editor_display_name_save_and_todo_save_still_work(page):
    requests = writes(page)
    menu_action(page, 'rename')
    page.locator('input[name=display_name]').fill('Project label')
    page.locator('#editor .primary').click()
    expect(page.locator('#editor')).not_to_be_visible()
    project = page.evaluate('()=>state.portfolio.projects.find(p=>p.id===state.project)')
    assert project['display_name'] == 'Project label' and project['name'] == 'alpha'
    assert len(requests) == 1 and requests[0].method == 'PATCH'
    assert requests[0].post_data_json['display_name'] == 'Project label'
    assert page.evaluate('()=>editorChecks.refresh>0&&editorChecks.select===1')
    before = page.evaluate('()=>({...editorChecks})')
    page.locator('[data-view=todo]').click()
    page.locator('#todo-add').click()
    assert page.locator('#editor [name=kind]').count() == 0  # the tab decides the kind
    page.locator('input[name=title]').fill('Saved To-Do')
    page.locator('#editor .primary').click()
    expect(page.locator('#editor')).not_to_be_visible()
    expect(page.locator('#todo-list')).to_contain_text('Saved To-Do')
    after = page.evaluate('()=>editorChecks')
    assert (after['refresh'], after['select']) == (before['refresh'], before['select'])
    assert len(requests) == 2 and requests[1].post_data_json['title'] == 'Saved To-Do'
    assert requests[1].post_data_json['kind'] == 'ready'


@pytest.mark.parametrize('remote', [
    'git@github.com:octo/alpha.git',
    'ssh://git@github.com/octo/alpha.git',
    'https://github.com/octo/alpha.git',
])
def test_project_name_editor_shows_both_copyable_github_forms(page, remote):
    page.evaluate("remote=>{const p=state.portfolio.projects.find(p=>p.id===state.project);p.repository=remote;renameProject()}", remote)
    rows = page.locator('.project-repository-row')
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text('SSH')
    expect(rows.nth(0)).to_contain_text('git@github.com:octo/alpha.git')
    expect(rows.nth(1)).to_contain_text('HTTPS')
    expect(rows.nth(1)).to_contain_text('https://github.com/octo/alpha.git')
    copied = page.evaluate("""async()=>{
      Object.defineProperty(navigator,'clipboard',{configurable:true,value:undefined});
      let value='';document.execCommand=command=>{value=document.activeElement.value;return command==='copy'};
      await document.querySelector('.project-repository-copy').onclick();
      return {value,label:document.querySelector('.project-repository-copy').textContent};
    }""")
    assert copied == {'value': 'git@github.com:octo/alpha.git', 'label': 'Copied'}


def test_project_name_editor_shows_one_copyable_non_github_remote(page):
    remote = '/srv/git/alpha'
    page.evaluate("remote=>{const p=state.portfolio.projects.find(p=>p.id===state.project);p.repository=remote;renameProject()}", remote)
    rows = page.locator('.project-repository-row')
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text(remote)
    expect(rows.first.locator('button')).to_have_attribute('aria-label', 'Copy Repository repository link')


def test_successful_write_closes_even_if_the_following_refresh_fails(page, browser_app):
    requests = writes(page)
    name = 'refresh-' + uuid.uuid4().hex[:8]
    menu_action(page, 'github-create')
    page.locator('input[name=name]').fill(name)
    page.route('**/api/portfolio?*', lambda route: route.fulfill(status=503, json={'detail': 'Refresh unavailable'}))
    page.locator('#editor .primary').click()
    expect(page.locator('#editor')).not_to_be_visible()
    expect(page.locator('#notice')).to_contain_text('Saved, but project refresh failed: Refresh unavailable')
    assert len(requests) == 1 and requests[0].post_data_json == {'name': name, 'tier': 'personal', 'public_confirmed': False}
    assert (browser_app[2] / 'projects' / name / '.git').is_dir()


@pytest.mark.parametrize('operation', ['github-create', 'github-rename'])
@pytest.mark.parametrize('outcome', ['success', 'failure'])
def test_dispatched_save_cannot_be_cancelled_and_failure_restores_cancel(page, operation, outcome):
    # Use a new project for rename so every test leaves the shared alpha fixture intact.
    name = 'flight-' + uuid.uuid4().hex[:8]
    if operation == 'github-rename':
        project = page.evaluate("async name=>(await api('/api/github/projects',{method:'POST',body:JSON.stringify({name})})).project", name)
        page.evaluate('id=>selectProject(id)', project['id'])
    requests = writes(page)
    held = []
    pattern = '**/api/github/projects' + (f'/{project["id"]}/rename' if operation == 'github-rename' else '')
    page.route(pattern, lambda route: held.append(route))
    menu_action(page, operation)
    page.locator('input[name=name]').fill(name + '-saved')
    page.locator('#editor .primary').click()
    deadline = time.monotonic() + 5
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(10)
    assert len(held) == 1
    # For success, the server has already performed the mutation while its response is held back.
    response = held[0].fetch(timeout=10000) if outcome == 'success' else None
    expect(page.locator('#editor-cancel')).to_be_disabled()
    expect(page.locator('#editor .primary')).to_be_disabled()
    page.locator('input[name=name]').press('Escape')
    page.locator('#editor-cancel').dispatch_event('click')
    page.evaluate("()=>{$('editor-form').requestSubmit();editor('Other editor',[],()=>{})}")
    expect(page.locator('#editor')).to_be_visible()
    expect(page.locator('#editor-title')).to_have_text('Create project' if operation == 'github-create' else 'Rename project')
    assert len(requests) == 1
    if operation == 'github-rename':
        assert requests[0].post_data_json == {'name': name + '-saved'}
    if outcome == 'success':
        assert response.status == 200
        held[0].fulfill(response=response)
        expect(page.locator('#editor')).not_to_be_visible()
        assert page.evaluate('()=>state.portfolio.projects.find(p=>p.id===state.project).name') == name + '-saved'
    else:
        held[0].fulfill(status=409, json={'detail': 'Save refused; nothing changed'})
        expect(page.locator('#editor-error')).to_have_text('Save refused; nothing changed')
        expect(page.locator('#editor-cancel')).to_be_enabled()
        expect(page.locator('#editor .primary')).to_be_enabled()
        page.locator('#editor-cancel').click()
        expect(page.locator('#editor')).not_to_be_visible()
    assert len(requests) == 1


@pytest.mark.parametrize('width', [1200, 390])
@pytest.mark.parametrize('project_selected', [True, False])
def test_settings_menu_entry_opens_the_existing_github_token_forms(page, browser_app, project_selected, width):
    page.set_viewport_size({'width': width, 'height': 900})
    if not project_selected:
        page.evaluate('()=>selectProject(null)')
    requests = writes(page)
    menu_action(page, 'github-settings')
    expect(page.locator('#project-menu')).not_to_be_visible()
    expect(page.locator('#view-settings')).to_be_visible()
    expect(page.locator('#github-panel')).to_be_visible()
    expect(page.locator('#github-token')).to_be_focused()
    assert page.locator('#github-token-form').count() == 1
    expect(page.locator('#github-company-token')).to_be_visible()
    expect(page.locator('#github-company-org')).to_have_value('acme')
    expect(page.locator('#github-panel h2')).to_have_text('GitHub Settings')
    for selector in ['#github-panel', '#github-token', '#github-company-token']:
        assert page.locator(selector).evaluate('e=>getComputedStyle(e).display') != 'none'
    assert page.locator('input[type=password]').filter(visible=True).count() == 2
    assert page.locator('.project-row [data-project=github-settings], .project-row input[type=password]').count() == 0
    page.screenshot(path=str(browser_app[2] / f'github-settings-{width}.png'), full_page=True)
    page.locator('[data-view=chat]').click()
    page.locator('[data-view=settings]').click()
    expect(page.locator('#github-token-form')).to_be_visible()
    assert requests == []


def test_org_setting_is_saved_shown_after_reload_and_used_for_company(page):
    # Opening GitHub settings reloads the status and then overwrites the field; a late reply would erase the typed
    # value before it is saved, so fill only once that reply has arrived.
    with page.expect_response(lambda r: r.url.endswith('/api/github') and r.request.method == 'GET'):
        menu_action(page, 'github-settings')
    page.wait_for_function("()=>!!state.githubStatus&&$('github-company-org').value===state.githubStatus.company_org")
    field = page.locator('#github-company-org')
    expect(field).to_have_value('acme')
    field.fill('Example-Co')
    page.locator('#github-org-form button').click()
    expect(page.locator('#github-org-status')).to_have_text('Company organization saved.')
    page.reload()
    page.wait_for_function('()=>state.ready')
    page.locator('[data-view=settings]').click()
    expect(field).to_have_value('Example-Co')
    menu_action(page, 'github-create')
    expect(page.locator('select[name=tier] option[value=company]')).to_have_text('Company · Example-Co · public')
    page.locator('#editor-cancel').click()
    page.evaluate("()=>api('/api/github/organization',{method:'PUT',body:JSON.stringify({company_org:'acme'})})")


def test_company_disabled_without_saved_org_and_hint_points_to_settings(page):
    page.evaluate("()=>api('/api/github/organization',{method:'PUT',body:JSON.stringify({company_org:''})})")
    menu_action(page, 'github-create')
    expect(page.locator('select[name=tier] option[value=company]')).to_have_attribute('disabled', '')
    expect(page.locator('#editor-fields')).to_contain_text('GitHub settings')
    expect(page.locator('select[name=tier]')).to_have_value('personal')
    page.locator('#editor-cancel').click()
    page.evaluate("()=>api('/api/github/organization',{method:'PUT',body:JSON.stringify({company_org:'acme'})})")


@pytest.mark.parametrize('width,height', [(1200, 800), (390, 800), (320, 420), (590, 320)])
def test_project_menu_scrolls_with_a_sticky_close_header_and_settings_at_the_end(page, browser_app, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    expect(page.locator('#github-panel')).not_to_be_visible()
    page.evaluate("""()=>{state.portfolio.projects.push(...Array.from({length:30},(_,i)=>({
      ...state.portfolio.projects[0],id:'menu-'+i,name:'000-'+i,display_name:null,visible:true
    })));}""")
    page.locator('#project-menu-button').click()
    entry = page.locator('[data-project=github-settings]')
    expect(entry).to_have_text('Settings')
    menu = page.locator('#project-menu')
    assert menu.evaluate('e=>e.scrollHeight>e.clientHeight')
    bounds = menu.bounding_box()
    assert bounds['x'] >= 0 and bounds['y'] >= 0
    assert bounds['x'] + bounds['width'] <= width
    assert bounds['y'] + bounds['height'] <= height
    if width <= 600:
        assert bounds == {'x': 0, 'y': 0, 'width': width, 'height': height}
    page.screenshot(path=str(browser_app[2] / f'github-menu-{width}-top.png'))
    entry.scroll_into_view_if_needed()
    expect(entry).to_be_in_viewport()
    expect(page.locator('[data-project=github-create]')).to_be_in_viewport()
    close = page.get_by_role('button', name='Close project menu')
    expect(close).to_be_in_viewport()
    page.screenshot(path=str(browser_app[2] / f'github-menu-{width}-bottom.png'))
    close.click()
    expect(menu).not_to_be_visible()
    expect(page.locator('#project-menu-button')).to_be_focused()
    page.locator('#project-menu-button').click()
    assert menu.evaluate('e=>e.scrollTop') == 0
    entry.click()
    for selector in ['#github-panel', '#github-token', '#github-company-token']:
        expect(page.locator(selector)).to_be_visible()
        assert page.locator(selector).evaluate('e=>getComputedStyle(e).display') != 'none'
    assert not page.evaluate("()=>document.body.classList.contains('restricted')")


@pytest.mark.parametrize('tier,form_id,input_id,status_id', [
    ('personal', 'github-token-form', 'github-token', 'github-status'),
    ('company', 'github-company-token-form', 'github-company-token', 'github-company-status'),
])
def test_each_token_form_saves_validates_replaces_and_removes_without_echo(page, tier, form_id, input_id, status_id):
    menu_action(page, 'github-settings')
    form, field, status = page.locator('#' + form_id), page.locator('#' + input_id), page.locator('#' + status_id)
    assert field.get_attribute('type') == 'password'
    assert field.get_attribute('autocomplete') == 'off'
    response_texts = []
    page.on('response', lambda response: response_texts.append(response.text()) if '/api/github' in response.url else None)
    form.locator('[data-token-action=remove]').click()
    expect(status).to_contain_text('Validation: missing')
    expect(form.locator('[data-token-action=save]')).to_be_enabled()
    for operation in ['validate', 'replace', 'remove']:
        expect(form.locator(f'[data-token-action={operation}]')).to_be_disabled()
    first, second = secrets.token_hex(20), secrets.token_hex(20)
    for operation, value in [('save', first), ('replace', second)]:
        field.fill(value)
        form.locator(f'[data-token-action={operation}]').click()
        expect(status).to_contain_text('Connected as octo. Validation: valid')
        expect(field).to_have_value('')
        expect(form.locator('[data-token-action=save]')).to_be_disabled()
        expect(form.locator('[data-token-action=replace]')).to_be_enabled()
    form.locator('[data-token-action=validate]').click()
    expect(status).to_contain_text('Validation: valid')
    expect(form.locator('[data-token-action=validate]')).to_be_enabled()
    page.reload()
    page.wait_for_function('()=>state.ready')
    menu_action(page, 'github-settings')
    expect(status).to_contain_text('Connected as octo. Validation: valid')
    expect(field).to_have_value('')
    stored = page.evaluate('()=>JSON.stringify([Object.entries(localStorage),Object.entries(sessionStorage)])')
    assert first not in stored and second not in stored
    assert all(first not in text and second not in text for text in response_texts)
    form.locator('[data-token-action=remove]').click()
    expect(status).to_contain_text('Validation: missing')
    # Restore a disposable fixture credential for other workflow tests.
    field.fill(secrets.token_hex(20))
    form.locator('[data-token-action=save]').click()
    expect(status).to_contain_text('Validation: valid')


@pytest.mark.parametrize('missing', ['company', 'personal', 'both'])
def test_create_options_require_their_own_tokens_and_link_to_settings(page, missing):
    tiers = ['personal', 'company'] if missing == 'both' else [missing]
    for tier in tiers:
        page.evaluate("tier=>api(`/api/github/tokens/${tier}/remove`,{method:'POST'})", tier)
    page.evaluate('()=>loadGithubStatus()')
    if 'personal' in tiers:
        page.locator('#project-menu-button').click()
        assert page.locator('[data-project=github-rename]').count() == 0
        expect(page.locator('#project-menu')).not_to_contain_text('open GitHub settings')
        page.locator('#project-menu-button').click()
    menu_action(page, 'github-create')
    for tier in tiers:
        expect(page.locator(f'select[name=tier] option[value={tier}]')).to_have_attribute('disabled', '')
    if missing == 'both':
        expect(page.locator('#editor .primary')).to_be_disabled()
    page.get_by_role('button', name='Open GitHub settings', exact=True).click()
    expect(page.locator('#editor')).not_to_be_visible()
    expect(page.locator('#github-panel')).to_be_visible()
    for tier in tiers:
        page.evaluate("args=>api(`/api/github/tokens/${args.tier}`,{method:'PUT',body:JSON.stringify({token:args.value})})", {'tier': tier, 'value': secrets.token_hex(20)})


@pytest.mark.parametrize('width', [1200, 390])
def test_project_menu_labels_groups_repository_and_project_order(page, browser_app, width):
    page.set_viewport_size({'width': width, 'height': 800})
    page.evaluate("""()=>{
      state.portfolio.global_last_used_at=Number.MAX_SAFE_INTEGER;
      for(const project of state.portfolio.projects)project.last_used_at=0;
      state.portfolio.projects.push(...[
        {id:'menu-z',name:'Zulu',visible:true,last_used_at:100},
        {id:'menu-a',name:'Aardvark',visible:true,last_used_at:200},
        {id:'menu-stashed',name:'Stashed',visible:false,last_used_at:300}
      ]);
      renderProjects();
    }""")
    page.locator('#machine-back-button').click()
    tabs = page.locator('#machine-menu .current .machine-menu-projects button').evaluate_all(
        '(buttons)=>buttons.map(b=>b.dataset.project)')
    assert '' not in tabs and tabs.index('menu-a') < tabs.index('menu-z')
    assert 'menu-stashed' not in tabs
    page.locator('#machine-menu-close').click()
    page.screenshot(path=str(browser_app[2] / f'project-overview-{width}.png'))
    page.locator('#project-menu-button').click()
    menu = page.locator('#project-menu')
    # Delete project… alone carries an ellipsis: it opens a confirmation rather than acting at once.
    assert all('…' not in label and '...' not in label
               for label in menu.locator('button:not([data-project=delete]), summary').all_inner_texts())
    actions = menu.get_by_role('group', name='Project actions', exact=True)
    assert actions.locator('button').all_inner_texts() == ['Change display name', 'Pull updates now', 'Push to GitHub now', 'Rename project', 'Create project', 'Import from GitHub', 'Create offline project', 'Delete project…']
    assert actions.locator('[data-project=rename] + p').inner_text() == page.evaluate(
        '()=>state.portfolio.projects.find(p=>p.id===state.project).repository')
    assert menu.get_by_role('button', name='GitHub settings', exact=True).count() == 0
    settings = menu.get_by_role('group', name='Settings', exact=True)
    assert settings.locator('button').all_inner_texts() == ['Settings']
    assert actions.evaluate('e=>e.nextElementSibling.getAttribute("aria-label")') == 'Settings'
    projects = menu.get_by_role('group', name='Projects and stashed projects')
    ids = projects.locator('button').evaluate_all('(buttons)=>buttons.map(b=>b.dataset.project)')
    assert ids[0] == 'menu-a' and ids[-1] == 'menu-z'
    assert '' not in ids
    assert projects.locator('input').count() == len(tabs) + 1  # includes the stashed project
    expect(menu.locator('[data-project=github-rename]')).to_be_enabled()
    menu.locator('summary').click()
    expect(menu.locator('[data-visibility=menu-stashed]')).not_to_be_checked()
    assert menu.locator('input').first.evaluate('e=>e.getBoundingClientRect().width') == 16
    page.screenshot(path=str(browser_app[2] / f'project-menu-{width}.png'))
    # Keyboard navigation and focus survive a background render, including the fixed header.
    menu.locator('[data-project=github-settings]').focus()
    page.keyboard.press('Tab')
    expect(page.locator('#project-menu-close')).to_be_focused()
    page.evaluate('()=>renderProjectMenu()')
    expect(page.locator('#project-menu-close')).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(menu.locator('[data-project=github-settings]')).to_be_focused()
    page.keyboard.press('Escape')
    expect(menu).not_to_be_visible()
    expect(page.locator('#project-menu-button')).to_be_focused()


@pytest.mark.parametrize('width', [1200, 390])
def test_menu_stash_restore_keeps_project_draft(page, width):
    page.set_viewport_size({'width': width, 'height': 800})
    project = page.evaluate('()=>state.project')
    page.locator('#message-input').fill('Retained draft')
    fallback = page.evaluate("p=>state.portfolio.projects.filter(x=>x.id!==p&&x.visible!==false).sort((a,b)=>contextRecency(b)-contextRecency(a)||compareContexts(a,b))[0]?.id||null", project)
    page.locator('#project-menu-button').click()
    page.locator(f'[data-visibility="{project}"]').uncheck()
    page.wait_for_function('id=>state.project===id&&state.history?.conversation.project_id===id', arg=fallback)
    expect(page.locator('#all-projects')).to_have_count(0)
    expect(page.locator('#project-menu')).to_be_visible()
    summary = page.locator('#project-menu summary')
    if not summary.evaluate('e=>e.parentElement.open'):
        summary.click()
    page.locator(f'[data-visibility="{project}"]').check()
    page.wait_for_function('(id)=>state.portfolio.projects.find(p=>p.id===id).visible', arg=project)
    assert page.evaluate('()=>state.project') == fallback
    page.locator(f'#project-menu [data-project="{project}"]').click()
    expect(page.locator('#message-input')).to_have_value('Retained draft')
    page.locator('#machine-back-button').click()
    expect(page.locator('#machine-all-projects')).to_have_count(0)


def test_pull_updates_button_calls_project_route_and_shows_result(page):
    selected = page.evaluate('()=>state.project')
    calls = []
    def result(route):
        calls.append(route.request.url)
        route.fulfill(json={'state': 'synced', 'reason': 'Up to date with GitHub.'})
    page.route('**/api/projects/*/pull', result)
    menu_action(page, 'github-pull')
    expect(page.locator('#notice-text')).to_have_text('Up to date with GitHub.')
    assert len(calls) == 1 and calls[0].endswith(f'/api/projects/{selected}/pull')


def open_menu(page):
    page.locator('#project-menu-button').click()
    return page.locator('#project-menu [data-project="github-push"]')


def test_push_now_button_pushes_at_once_and_renders_success_in_menu(page):
    calls = []

    def fulfil(route):
        calls.append(route.request.method)
        route.fulfill(json={'state': 'synced', 'commit': 'abcdef1234567890', 'reason': 'pushed-before-verification',
                            'unverified': True})
    page.route('**/api/projects/*/push', fulfil)
    button = open_menu(page)
    expect(button).to_have_text('Push to GitHub now')
    button.click()
    expect(page.locator('#project-menu .push-result')).to_contain_text('Pushed abcdef1')
    assert calls == ['POST']


def test_push_now_button_renders_parsed_rejection_reason(page):
    page.route('**/api/projects/*/push', lambda route: route.fulfill(json={
        'state': 'needs-attention', 'reason': 'github-push-protection',
        'message': 'GitHub push protection blocked a GitHub token in src/a.py:7', 'excerpt': ['GH013 rule violation']}))
    open_menu(page).click()
    result = page.locator('#project-menu .push-result')
    expect(result).to_contain_text('src/a.py:7')
    expect(result).to_have_class(re.compile('warning'))


def test_push_now_button_hidden_for_offline_projects(page):
    page.evaluate("()=>{const p=state.portfolio.projects.find(p=>p.id===state.project);p.github_tier='offline';}")
    page.locator('#project-menu-button').click()
    expect(page.locator('#project-menu [data-project="github-push"]')).to_have_count(0)


def test_stashed_section_opened_by_click_survives_a_render_before_its_toggle_event(page):
    """`toggle` fires asynchronously after the click; a background render in between must not close it again."""
    project = page.evaluate('()=>state.project')
    page.locator('#project-menu-button').click()
    page.locator(f'[data-visibility="{project}"]').uncheck()
    page.wait_for_function('(id)=>!state.portfolio.projects.find(p=>p.id===id).visible&&!visibilityPending.size',
                           arg=project)
    page.wait_for_function("()=>document.querySelector('#project-menu details summary')")
    if page.evaluate("()=>document.querySelector('#project-menu details').open"):
        page.locator('#project-menu summary').click()  # start closed
        page.wait_for_function('()=>!stashedProjectsOpen')
    opened = page.evaluate("""()=>{document.querySelector('#project-menu details summary').click();renderProjectMenu();
      return document.querySelector('#project-menu details').open}""")
    assert opened
    expect(page.locator(f'[data-visibility="{project}"]')).to_be_visible()
    page.locator(f'[data-visibility="{project}"]').check()
    page.wait_for_function('(id)=>state.portfolio.projects.find(p=>p.id===id).visible', arg=project)


STUBBED_REPOS = {'configured': True, 'repos': [{'full_name': 'octo/alpha-app', 'private': True},
                                               {'full_name': 'octo/beta-site', 'private': False}]}


@pytest.mark.parametrize('size', [{'width': 1200, 'height': 900}, {'width': 390, 'height': 800}])
def test_import_sheet_filters_and_imports_through_a_stubbed_backend(page, size):
    page.set_viewport_size(size)
    imports = []

    def repos(route):
        route.fulfill(json=STUBBED_REPOS)

    def imported(route):
        imports.append(route.request.post_data_json)
        route.fulfill(json={'project': {'id': page.evaluate('()=>state.project')}, 'path': '/p/beta-site',
                            'cloned': True, 'message': 'Imported to /p/beta-site'})
    page.route('**/api/github/repos', repos)
    page.route('**/api/github/import', imported)
    page.locator('#project-menu-button').click()
    entries = page.locator('#project-menu [data-project]').all_inner_texts()
    assert entries.index('Import from GitHub') == entries.index('Create project') + 1
    page.locator('#project-menu [data-project="github-import"]').click()
    expect(page.locator('#import-dialog')).to_be_visible()
    rows = page.locator('#import-list .import-repo')
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text('private')
    page.locator('#import-search').fill('BETA')
    expect(rows).to_have_count(1)
    page.locator('#import-search').fill('zzz')
    expect(page.locator('#import-list')).to_contain_text('No repository matches')
    page.locator('#import-search').fill('beta')
    rows.first.get_by_role('button', name='Import').click()
    expect(page.locator('#import-status')).to_have_text('Imported to /p/beta-site')
    assert imports == [{'url': 'https://github.com/octo/beta-site'}]
    page.locator('#import-url').fill('git@github.com:octo/other.git')
    page.locator('#import-url-button').click()
    expect(page.locator('#import-status')).to_have_text('Imported to /p/beta-site')
    assert imports[-1] == {'url': 'git@github.com:octo/other.git'}
    assert page.evaluate('()=>document.documentElement.scrollWidth<=innerWidth')
    page.locator('#import-x').click()
    expect(page.locator('#import-dialog')).not_to_be_visible()


def test_import_sheet_without_a_token_points_to_settings_and_shows_errors(page):
    page.route('**/api/github/repos', lambda route: route.fulfill(json={'configured': False, 'repos': []}))
    page.route('**/api/github/import', lambda route: route.fulfill(status=409, json={'detail': 'Repository not found'}))
    menu_action(page, 'github-import')
    expect(page.locator('#import-list')).to_contain_text('Settings → GitHub')
    page.locator('#import-url').fill('https://github.com/octo/nope')
    page.locator('#import-url-button').click()
    expect(page.locator('#import-status')).to_have_text('Repository not found')
    page.locator('#import-x').click()


def test_open_project_menu_keeps_text_selection_across_background_refreshes(page):
    page.locator('#project-menu-button').click()
    entry = page.locator('#project-menu button[data-project]').first
    expect(entry).to_be_visible()
    page.evaluate("""()=>{const b=document.querySelector('#project-menu button[data-project]:not([data-project=""])');
      window.menuNode=b;const r=document.createRange();r.selectNodeContents(b);const s=getSelection();s.removeAllRanges();s.addRange(r);
      window.menuSel=s.toString();}""")
    page.evaluate("""async()=>{renderProjects();await api('/api/machines').then(r=>{state.machines=r.machines;});versionRefreshViews();
      await loadVersion();await loadMachineVersions(true);await new Promise(r=>setTimeout(r,100));}""")
    kept = page.evaluate("()=>({same:document.body.contains(window.menuNode),text:getSelection().toString()===window.menuSel&&!!window.menuSel})")
    assert kept == {'same': True, 'text': True}
    # A real change is deferred while selected and appears once the selection clears.
    page.evaluate("()=>{state.portfolio.projects[0].display_name='Changed while selected';renderProjects();}")
    assert page.evaluate("()=>document.body.contains(window.menuNode)")
    page.evaluate("()=>getSelection().removeAllRanges()")
    expect(page.locator('#project-menu')).to_contain_text('Changed while selected')


def test_open_project_menu_rerenders_changed_data_and_skips_identical_refresh(page):
    page.locator('#project-menu-button').click()
    expect(page.locator('#project-menu button[data-project]').first).to_be_visible()
    page.evaluate("()=>{window.menuNode=document.querySelector('#project-menu button[data-project]:not([data-project=\"\"])');}")
    page.evaluate("()=>{renderProjects();versionRefreshViews();}")
    assert page.evaluate("()=>document.body.contains(window.menuNode)")
    page.evaluate("()=>{state.portfolio.projects[0].display_name='Fresh name';renderProjects();}")
    expect(page.locator('#project-menu')).to_contain_text('Fresh name')
    assert not page.evaluate("()=>document.body.contains(window.menuNode)")


def expect_view(page, view):
    expect(page.locator(f'#view-{view}')).to_be_visible()
    assert page.evaluate('()=>state.view') == view


def new_project(page):
    name = 'tap-' + uuid.uuid4().hex[:8]
    return page.evaluate('''async name=>{const r=await api('/api/projects/offline',{method:'POST',body:JSON.stringify({name})});
      await refresh(false);return r.project.id}''', name)


@pytest.mark.parametrize('width', [1200, 390])
def test_tapping_any_project_shows_the_conversation(page, width):
    page.set_viewport_size({'width': width, 'height': 844})
    alpha, other = page.evaluate('()=>state.project'), new_project(page)
    page.locator('#message-input').fill('A draft for alpha')
    for source, view in [('tabs', 'todo'), ('menu', 'todo-ideas'), ('tabs', 'tasks'), ('tabs', 'settings'), ('menu', 'memory')]:
        for target in (other, other, alpha, alpha, other, alpha):  # switching and selecting the current project
            page.evaluate('view=>showView(view)', view)
            expect_view(page, view)
            if source == 'menu':
                page.locator('#project-menu-button').click()
                page.locator(f'#project-menu button[data-project="{target or ""}"]').click()
            else:
                page.locator('#machine-back-button').click()
                page.locator(f'#machine-menu .current button[data-project="{target or ""}"]').click()
            expect_view(page, 'chat')
            page.wait_for_function('id=>state.project===id&&state.history?.conversation.project_id===id', arg=target)
        expect(page.locator('#message-input')).to_have_value('A draft for alpha')


def test_internal_reselection_and_refreshes_keep_the_view(page):
    other = new_project(page)
    page.evaluate("async()=>{showView('settings');await selectProject(state.project);await refresh(false);"
                  "document.dispatchEvent(new Event('visibilitychange'))}")
    expect_view(page, 'settings')
    page.locator('#project-settings').click()  # saving reselects the project
    page.locator('#editor .primary').click()
    expect(page.locator('#editor')).not_to_be_visible()
    assert page.evaluate('()=>editorChecks.select') >= 2
    expect_view(page, 'settings')
    # Stashing the selected project chooses another visible project without leaving the view.
    page.evaluate('id=>selectProject(id)', other)
    fallback = page.evaluate("p=>state.portfolio.projects.filter(x=>x.id!==p&&x.visible!==false).sort((a,b)=>contextRecency(b)-contextRecency(a)||compareContexts(a,b))[0]?.id||null", other)
    page.locator('#project-menu-button').click()
    page.locator(f'#project-menu [data-visibility="{other}"]').click()
    page.wait_for_function('id=>state.project===id', arg=fallback)
    expect_view(page, 'settings')


@pytest.mark.parametrize('operation', ['github-create', 'offline-create', 'github-import'])
def test_created_and_imported_projects_open_their_conversation(page, operation):
    other = new_project(page)
    page.locator('#message-input').fill('Stays with alpha')
    alpha = page.evaluate('()=>state.project')
    page.evaluate("()=>showView('settings')")
    if operation == 'github-import':
        page.route('**/api/github/repos', lambda route: route.fulfill(json=STUBBED_REPOS))
        page.route('**/api/github/import', lambda route: route.fulfill(
            json={'project': {'id': other}, 'path': '/p/x', 'cloned': True, 'message': 'Imported'}))
        menu_action(page, operation)
        page.locator('#import-list .import-repo button').first.click()
        expect(page.locator('#import-status')).to_have_text('Imported')
        page.locator('#import-x').click()
    else:
        menu_action(page, operation)
        page.locator('#editor-fields input[name=name]').fill('new-' + uuid.uuid4().hex[:8])
        page.locator('#editor .primary').click()
        expect(page.locator('#editor')).not_to_be_visible()
    expect_view(page, 'chat')
    page.wait_for_function('id=>state.project!==id&&state.history?.conversation.project_id===state.project', arg=alpha)
    expect(page.locator('#message-input')).to_have_value('')  # the other project's draft does not follow
    page.locator('#machine-back-button').click()
    page.locator(f'#machine-menu .current button[data-project="{alpha}"]').click()
    expect(page.locator('#message-input')).to_have_value('Stays with alpha')
