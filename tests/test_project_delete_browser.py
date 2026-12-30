"""Chromium: the Delete project… dialog on desktop and mobile, against a disposable app, folders and local bare origin."""
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from test_core import git

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''
import sys
sys.path.insert(0, 'tests')
import uvicorn
from fake_codex import FakeServer
from ai_manager import local_only
from ai_manager.config import Settings
from ai_manager.web import create_app
local_only.github_remote = lambda url: url.endswith('/origin.git')
s = Settings()
app = create_app(s, FakeServer(s))
app.state.project_deletion.pipeline.backups.tick = lambda: None
app.state.project_deletion.pipeline.sync.tick = lambda: None
uvicorn.run(app, host='127.0.0.1', port=s.port, log_level='error')
'''


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp('delete-project')
    projects = root / 'projects'
    projects.mkdir()
    git(root, 'init', '--bare', '-q', '-b', 'main', str(root / 'origin.git'))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(projects), 'AI_MANAGER_SECURE_COOKIE': '0', 'AI_MANAGER_MACHINE_ROLE': '',
           'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '', 'PYTHONPATH': str(ROOT)}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                pytest.fail('Disposable server did not start')
            time.sleep(0.1)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context()
            login = context.new_page()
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


@pytest.fixture(params=[(1200, 900), (390, 780)], ids=['desktop', 'mobile'])
def view(server, request):
    """A signed-in page on Settings, with a fresh project that has local-only work selected."""
    context, url, root = server
    name = 'shop-' + request.node.callspec.id.split('-')[0] + '-' + secrets.token_hex(3)
    folder = root / 'projects' / name
    folder.mkdir()
    git(folder, 'init', '-q', '-b', 'main')
    (folder / '.gitignore').write_text('.env\nWiki/\n')
    git(folder, 'add', '-A')
    git(folder, 'commit', '-qm', 'first')
    git(folder, 'remote', 'add', 'origin', str(root / 'origin.git'))
    git(folder, 'push', '-q', '-f', 'origin', 'main')
    git(folder, 'commit', '--allow-empty', '-qm', 'not pushed')
    (folder / '.env').write_text('x')
    (folder / 'Wiki').mkdir()
    (folder / 'Wiki' / 'note.md').write_text('x')
    for number in range(12):
        (folder / f'draft-with-a-rather-long-file-name-{number:02}.txt').write_text('x')
    phone = request.param[0] < 600
    if phone:  # a real touch screen, signed in like the desktop
        context = context.browser.new_context(storage_state=context.storage_state(), has_touch=True, is_mobile=True,
                                              viewport={'width': 390, 'height': 780})
    page = context.new_page()
    page.set_viewport_size({'width': request.param[0], 'height': request.param[1]})
    page.set_default_timeout(10000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function('()=>state.ready&&!!state.history&&!pollRunning')
    page.evaluate("""async path=>{
      pollUpdates=async()=>{};clearTimeout(pollTimer);while(pollRunning)await new Promise(r=>setTimeout(r,20));clearTimeout(pollTimer);
      const p=await api('/api/projects',{method:'POST',body:JSON.stringify({path})});
      await refresh(false);await selectProject(p.id);showView('settings');}""", str(folder))
    yield page, folder, root / 'origin.git'
    assert errors == []
    page.close()
    if phone:
        context.close()


def open_dialog(page):
    page.locator('#delete-project').click()
    expect(page.locator('#delete-project-dialog')).to_be_visible()
    page.wait_for_function('()=>deleteProject.target?.checked')


def test_dialog_warns_and_deletes_without_typing(view):
    page, folder, origin = view
    before = git(origin, 'for-each-ref')
    open_dialog(page)
    dialog, submit = (page.locator('#delete-project-' + part) for part in ('dialog', 'submit'))
    expect(dialog.locator('input')).to_have_count(0)
    expect(page.locator('#delete-project-cancel')).to_be_focused()  # a stray Enter only closes the dialog
    expect(page.locator('#delete-project-inside')).to_be_hidden()
    expect(page.locator('#delete-project-path')).to_have_text(str(folder))
    expect(dialog).to_contain_text('GitHub is not changed')
    check = page.locator('#delete-project-check')
    for text in ('1 commit not on GitHub', '12 untracked files or folders', 'and 7 more', '.env', 'Wiki/'):
        expect(check).to_contain_text(text)
    # The dialog fits the screen and never scrolls sideways.
    box, size = dialog.bounding_box(), page.viewport_size
    assert box['x'] >= 0 and box['x'] + box['width'] <= size['width'] and box['y'] >= 0
    assert box['y'] + box['height'] <= size['height']
    assert page.evaluate("()=>{const d=$('delete-project-dialog');return d.scrollWidth<=d.clientWidth}")
    expect(submit).to_be_enabled()
    submit.click()
    expect(dialog).not_to_be_visible()
    expect(page.locator('#notice-text')).to_contain_text('was deleted from this computer. GitHub was not changed.')
    page.wait_for_function('()=>state.project===null')
    assert page.evaluate('()=>state.view') == 'settings'  # an internal reselection keeps the view
    assert not folder.exists() and git(origin, 'for-each-ref') == before
    assert page.evaluate('name=>state.portfolio.projects.some(p=>p.name===name)', folder.name) is False


def test_cancel_escape_and_no_selection_do_nothing(view):
    page, folder, _ = view
    writes = []
    page.on('request', lambda request: writes.append(request.url) if request.method != 'GET' else None)
    for dismiss in ('click', 'escape'):
        open_dialog(page)
        if dismiss == 'click':
            page.locator('#delete-project-cancel').click()
        else:
            page.keyboard.press('Escape')
        expect(page.locator('#delete-project-dialog')).not_to_be_visible()
    page.evaluate("async()=>{await selectProject(null);showView('settings')}")
    page.locator('#delete-project').click()
    expect(page.locator('#notice-text')).to_have_text('Select a project first.')
    expect(page.locator('#delete-project-dialog')).not_to_be_visible()
    assert writes == [] and (folder / '.env').exists()


def test_refusal_failed_check_and_failed_deletion_are_shown(view):
    page, folder, _ = view
    page.route('**/delete-check', lambda route: route.fulfill(json={
        'name': folder.name, 'path': str(folder), 'exists': True, 'items': [], 'problems': [], 'complete': True,
        'blocked': 'A worker is running in this project. Wait until it finishes or cancel it first.'}))
    open_dialog(page)
    expect(page.locator('#delete-project-blocked')).to_contain_text('A worker is running')
    expect(page.locator('#delete-project-submit')).to_be_disabled()
    page.locator('#delete-project-cancel').click()
    page.unroute('**/delete-check')
    # A check that fails is never shown as safe.
    page.route('**/delete-check', lambda route: route.fulfill(status=500, json={'detail': 'Check broke'}))
    open_dialog(page)
    expect(page.locator('#delete-project-check')).to_contain_text('could not be completed')
    expect(page.locator('#delete-project-check')).to_contain_text('Check broke')
    page.route('**/delete', lambda route: route.fulfill(status=409, json={'detail': 'The project was only partly deleted.'}))
    expect(page.locator('#delete-project-recheck')).to_be_visible()
    page.locator('#delete-project-submit').click()
    expect(page.locator('#delete-project-error')).to_have_text('The project was only partly deleted.')
    expect(page.locator('#delete-project-submit')).to_be_enabled()  # it can be tried again
    page.locator('#delete-project-cancel').click()
    assert folder.is_dir()


BUSY = 'A worker is running in this project. Wait until it finishes or cancel it first.'


def check_body(folder, blocked=None):
    items = [{'title': f'{number} things only here', 'count': 7, 'examples': ['one', 'two', 'three']} for number in range(6)]
    return {'name': folder.name, 'path': str(folder), 'exists': True, 'items': items, 'problems': [], 'complete': True,
            'blocked': blocked}


def assert_on_screen(page, selector):
    assert page.evaluate('''selector=>{const node=document.querySelector(selector),r=node.getBoundingClientRect();
      const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
      return r.height>0&&r.top>=0&&r.bottom<=innerHeight&&node.contains(hit)}''', selector), selector


def wait_for_requests(page, held, count):
    deadline = time.monotonic() + 5
    while len(held) < count and time.monotonic() < deadline:
        page.wait_for_timeout(10)
    assert len(held) == count


@pytest.mark.parametrize('short', [False, True], ids=['full-height', 'short'])
def test_checking_blocked_and_rechecked(view, short):
    page, folder, _ = view
    if short:
        page.set_viewport_size({'width': page.viewport_size['width'], 'height': 420})
    held = []
    page.route('**/delete-check', lambda route: held.append(route))
    page.locator('#delete-project').click()
    wait_for_requests(page, held, 1)
    submit = page.locator('#delete-project-submit')
    checking, blocked, again = (page.locator('#delete-project-' + part) for part in ('checking', 'blocked', 'recheck'))
    expect(checking).to_contain_text('Still checking')
    expect(submit).to_be_disabled()
    expect(again).to_be_hidden()

    held[0].fulfill(json=check_body(folder, BUSY))
    expect(blocked).to_have_text(BUSY)
    expect(checking).to_be_hidden()
    # The long list scrolls on its own: the reason and buttons stay on screen.
    for part in ('blocked', 'recheck', 'submit', 'cancel'):
        assert_on_screen(page, '#delete-project-' + part)
    expect(submit).to_be_disabled()
    assert folder.is_dir() and len(held) == 1  # no polling

    again.click()
    wait_for_requests(page, held, 2)
    expect(again).to_be_disabled()
    expect(checking).to_be_visible()
    held[1].fulfill(json=check_body(folder, BUSY))
    expect(again).to_be_enabled()
    again.click()
    wait_for_requests(page, held, 3)
    held[2].fulfill(json={**check_body(folder), 'problems': ['GitHub could not be reached'], 'complete': False})
    expect(blocked).to_be_hidden()
    expect(again).to_be_hidden()
    expect(submit).to_be_enabled()  # local-only work and an incomplete check only warn

    deleting = []
    page.route('**/delete', lambda route: deleting.append(route))
    submit.click()
    wait_for_requests(page, deleting, 1)
    expect(submit).to_be_disabled()
    expect(page.locator('#delete-project-cancel')).to_be_disabled()
    deleting[0].fulfill(status=409, json={'detail': 'Nothing was deleted.'})
    expect(submit).to_be_enabled()
    expect(page.locator('#delete-project-error')).to_have_text('Nothing was deleted.')
    assert_on_screen(page, '#delete-project-error')


def test_projects_inside_the_folder_are_named_and_deleted_too(view):
    page, folder, _ = view
    outer = page.evaluate('()=>state.project')
    inner = []
    for name in ('tools', 'website'):
        (folder / name).mkdir()
        (folder / name / 'notes.txt').write_text('x')
        inner.append(page.evaluate("path=>api('/api/projects',{method:'POST',body:JSON.stringify({path})}).then(p=>p.id)",
                                   str(folder / name)))
    page.evaluate('()=>refresh(false)')
    open_dialog(page)
    named = page.locator('#delete-project-inside')
    expect(named).to_contain_text('Also deletes these projects inside this folder:')
    expect(named.locator('li')).to_have_count(2)
    expect(named.locator('li').first).to_contain_text(str(folder / 'tools'))
    assert_on_screen(page, '#delete-project-inside')
    expect(page.locator('#delete-project-check')).to_contain_text('In website:')
    assert page.evaluate("()=>{const d=$('delete-project-dialog');return d.scrollWidth<=d.clientWidth}")
    page.locator('#delete-project-submit').click()
    expect(page.locator('#notice-text')).to_contain_text('and 2 projects inside it were deleted')
    page.wait_for_function('()=>state.project===null')
    assert not folder.exists()
    page.evaluate('()=>refresh(false)')
    assert not page.evaluate('ids=>state.portfolio.projects.some(p=>ids.includes(p.id))', [outer, *inner])


def test_project_menu_button_opens_the_same_dialog(view):
    page, folder, _ = view
    page.locator('#project-menu-button').click()
    group = page.locator('#project-menu').get_by_role('group', name='Project actions', exact=True)
    button = group.locator('button').last
    expect(button).to_have_text('Delete project…')
    expect(button).to_have_class('danger')
    assert group.locator('button').all_inner_texts()[-2] == 'Create offline project'
    expect(button).to_have_css('background-color', 'rgb(65, 43, 48)')  # the menu may redraw once the machines load
    button.click()
    expect(page.locator('#project-menu')).to_be_hidden()
    expect(page.locator('#delete-project-dialog')).to_be_visible()
    expect(page.locator('#delete-project-title')).to_have_text('Delete ' + folder.name)
    page.wait_for_function('()=>deleteProject.target?.checked')
    expect(page.locator('#delete-project-submit')).to_be_enabled()
    page.locator('#delete-project-cancel').click()
    # All Projects has no folder to delete.
    page.evaluate('async()=>{await selectProject(null)}')
    page.locator('#project-menu-button').click()
    expect(page.locator('#project-menu [data-project="offline-create"]')).to_have_count(1)
    expect(page.locator('#project-menu [data-project="delete"]')).to_have_count(0)
