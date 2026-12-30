"""Real Chromium: the machine button (tap: every machine and its projects; hold: back); two disposable instances and fakes."""
import contextlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BUTTON, MENU, CLOSE = '#machine-back-button', '#machine-menu', '#machine-menu-close'
SIZES = {'phone': {'width': 390, 'height': 844}, 'desktop': {'width': 1200, 'height': 900}}
# Only Main can reach its peers. Route its real handshake and POST through the disposable local server.
PROGRAM = '''
import os, sys, urllib.error
from urllib.parse import urlsplit
sys.path.insert(0, 'tests')
import httpx
import uvicorn
from fake_codex import FakeServer
from ai_manager import machine_projects, project_messaging, self_update
from ai_manager.config import Settings
from ai_manager.web import create_app
self_update.peers = lambda mine, machines, fetch=None: []
project_messaging.POLL = 1
def read_reply(request, limit, deadline):
    assert os.environ['AI_MANAGER_MACHINE_ROLE'] == 'main', 'A VM tried to call out for the menu'
    url = urlsplit(request.full_url)
    errors = {'adminx': 502, 'oldbox': 404}
    if url.hostname in errors:
        raise urllib.error.HTTPError(request.full_url, errors[url.hostname], '', {}, None)
    if url.hostname == 'lostbox':
        raise ConnectionRefusedError()
    assert url.hostname == 'codebox'
    answer = httpx.request(request.get_method(), f'http://127.0.0.1:{url.port}{url.path}',
                          content=request.data, headers={**dict(request.header_items()),
                          'X-Forwarded-For': os.environ['TEST_ADDRESS']}, timeout=2)
    if answer.status_code >= 300:
        raise urllib.error.HTTPError(request.full_url, answer.status_code, '', {}, None)
    return answer.content
machine_projects.read_reply = read_reply
s = Settings()
app = create_app(s, FakeServer(s))
uvicorn.run(app, host='127.0.0.1', port=s.port, log_level='error')
'''
ADDRESS = {'mainbox': '100.64.0.1', 'codebox': '100.64.0.2'}


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def server(root, name, port, shared, projects, role='vm'):
    for project in projects:
        (root / 'projects' / project).mkdir(parents=True)
    (root / 'bin').mkdir()
    nodes = {n: {'HostName': n, 'DNSName': n + '.tail1.ts.net.', 'TailscaleIPs': [ip], 'Online': False} for n, ip in ADDRESS.items()}
    status = {'Self': nodes.pop(name), 'MagicDNSSuffix': 'tail1.ts.net', 'Peer': nodes}
    fake = root / 'bin' / 'tailscale'
    fake.write_text(f"#!/bin/sh\necho '{json.dumps(status)}'\n")
    fake.chmod(0o755)
    # Added out of alphabetical order; `last` is the most recently used one.
    subprocess.run([sys.executable, '-c', SEED, str(root), *projects], cwd=ROOT, check=True, timeout=60)
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'), 'AI_MANAGER_SECURE_COOKIE': '0', 'AI_MANAGER_RESTRICTED': '0',
           'AI_MANAGER_PROJECT': '', 'AI_MANAGER_MACHINE_ROLE': role, 'PYTHONPATH': str(ROOT), 'TEST_ADDRESS': ADDRESS[name],
           'AI_MANAGER_ALLOWED_HOSTS': f'127.0.0.1,{name}', 'AI_MANAGER_ALLOWED_CLIENTS': '',
           'AI_MANAGER_MACHINES_FILE': str(shared), 'PATH': f"{root / 'bin'}:{os.environ['PATH']}"}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f'http://127.0.0.1:{port}/api/version', timeout=1).status_code == 200:
                    break
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        yield f'http://{name}:{port}'
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


SEED = '''
import sys
from pathlib import Path
from ai_manager.config import Settings
from ai_manager.db import Database
from ai_manager.registry import Registry
root = Path(sys.argv[1])
s = Settings(data_dir=root / 'data', project_roots=(root / 'projects',))
s.prepare()
db = Database(s.db_path)
for i, name in enumerate(sys.argv[2:]):
    p = Registry(db, s.project_roots).add(root / 'projects' / name)
    with db.transaction() as conn:
        conn.execute('UPDATE projects SET created_at=?,last_used_at=? WHERE id=?', (1000 + i, 1000 + i, p['id']))
db.set_setting('machine_projects', {'http://adminx:8787': [{'id': 'c1', 'name': 'Project C', 'order': 0}],
                                    'http://lostbox:8787': [{'id': 'd1', 'name': 'Project D', 'order': 0}]})
'''


@pytest.fixture(scope='module')
def machines(tmp_path_factory):
    root = tmp_path_factory.mktemp('menu')
    ports = {name: free_port() for name in ADDRESS}
    shared = root / 'machines.json'
    shared.write_text(json.dumps({'machines': [
        {'name': 'Coding', 'url': f"http://codebox:{ports['codebox']}"}, {'name': 'AdminX', 'url': 'http://adminx:8787'},
        {'name': 'Old box', 'url': 'http://oldbox:8787'}, {'name': 'Lost', 'url': 'http://lostbox:8787'},
        {'name': 'Main', 'url': f"http://mainbox:{ports['mainbox']}", 'main': True}]}))
    with (server(root / 'a', 'mainbox', ports['mainbox'], shared, ['Zebra', 'Bot Boss', 'SYSadmin'], 'main') as main,
          server(root / 'b', 'codebox', ports['codebox'], shared, ['Project B', 'Project A', 'An unusually long project name that wraps']) as coding,
          sync_playwright() as playwright):
        browser = playwright.chromium.launch(args=['--host-resolver-rules=MAP mainbox 127.0.0.1,MAP codebox 127.0.0.1'])
        yield browser, {'main': (main, root / 'a'), 'coding': (coding, root / 'b')}
        browser.close()


PASSWORD = secrets.token_urlsafe(16)


def sign_in(page, root):
    page.locator('#username').fill('owner')
    page.locator('#password').fill(PASSWORD)
    if page.locator('#setup-token').is_visible():
        page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    ready(page)


def ready(page):
    page.wait_for_function('()=>state.ready&&Array.isArray(state.machines)')


@pytest.fixture(params=SIZES)
def page(request, machines):
    browser, hosts = machines
    context = browser.new_context(viewport=SIZES[request.param], has_touch=request.param == 'phone', is_mobile=request.param == 'phone')
    # These names are plain http here; Tailscale's certificates make the real ones secure, where the browser has this.
    context.add_init_script("crypto.randomUUID??=()=>'00000000-0000-4000-8000-'+String(Math.random()).slice(2,14).padEnd(12,'0')")
    page = context.new_page()
    page.set_default_timeout(15000)
    page.errors = []
    page.on('pageerror', lambda error: page.errors.append(str(error)))
    page.goto(hosts['main'][0])
    sign_in(page, hosts['main'][1])
    yield page
    assert page.errors == []
    context.close()


def middle(page):
    box = page.locator(BUTTON).bounding_box()
    return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2


def press(page, ms, to=None):
    """A real finger on the phone, the mouse on the desktop."""
    x, y = middle(page)
    if page.evaluate('()=>navigator.maxTouchPoints') > 0:
        cdp = page.context.new_cdp_session(page)
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
        if to:
            cdp.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': to[0], 'y': to[1]}]})
        page.wait_for_timeout(ms)
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    else:
        page.mouse.move(x, y)
        page.mouse.down()
        if to:
            page.mouse.move(*to)
        page.wait_for_timeout(ms)
        page.mouse.up()
    page.wait_for_timeout(100)


def is_open(page):
    return page.evaluate("()=>document.getElementById('machine-menu').open")


def shown(page):
    """[(title with its note, [(project, can be opened)])] once every machine has answered."""
    expect(page.locator(MENU)).to_be_visible()
    page.wait_for_function("()=>machineRows?.some(m=>m.name==='Old box'&&m.state==='update')")
    return [(title, [tuple(p) for p in projects]) for title, projects in page.evaluate(
        "()=>[...document.querySelectorAll('.machine-menu-section')].map(s=>[s.querySelector('h3').textContent,"
        "[...s.querySelectorAll('.machine-menu-projects button')].map(b=>[b.textContent,!b.disabled])])")]


MAIN = ('Main', [('Zebra', True), ('Bot Boss', True), ('SYSadmin', True)])
CODING = ('Coding', [('Project B', True), ('Project A', True), ('An unusually long project name that wraps', True)])
REST = [('AdminX· offline', [('Project C', False)]), ('Old box· needs update', []),
        ('Lost· unknown', [('Project D', True)])]
ALL = ('◈ All', True)  # only in the section of the machine the page is on


def menu(here):
    return [(name, [*projects, ALL] if name == here else projects) for name, projects in [MAIN, CODING, *REST]]


def current(page):
    """The one highlighted machine, marked for screen readers without any visible text."""
    expect(page.locator(MENU)).not_to_contain_text('you are here')
    assert page.locator('.machine-menu-section.current h3[aria-current="true"]').count() == 1
    assert page.locator('.machine-menu-section h3[aria-current]').count() == 1
    return page.locator('.machine-menu-section.current .machine-menu-name').text_content()


def shot(page, name):
    if folder := os.getenv('LINKO_MENU_SHOTS'):
        width = page.viewport_size['width']
        page.screenshot(path=Path(folder) / f'{width}-{name}.png')


def test_menu_opening_closing_and_opening_projects(page, machines):
    _, hosts = machines
    main, coding = hosts['main'][0], hosts['coding'][0]
    button = page.locator(BUTTON)
    # Before the first switch: a tap opens the menu, and so does a hold, which has nowhere to go back to.
    expect(button).to_have_accessible_name('All machines and projects')
    press(page, 700)
    expect(page.locator(MENU)).to_be_visible()
    page.keyboard.press('Escape')
    page.wait_for_function('()=>!history.state?.machineMenu')
    press(page, 50)
    assert shown(page) == menu('Main')
    assert current(page) == 'Main'
    shot(page, 'menu')
    box = page.locator(MENU).bounding_box()
    assert (box['x'], box['y'], box['width'], box['height']) == (0, 0, *page.viewport_size.values())
    assert page.evaluate("()=>{const c=document.getElementById('machine-menu-content');return c.scrollWidth<=c.clientWidth}")
    for control in page.locator(f'{MENU} button').all():
        size = control.bounding_box()
        assert size['height'] >= 44, control.inner_text()

    # x, Escape and Back all close it on the same page and give the focus back.
    for close in (lambda: page.locator(CLOSE).click(), lambda: page.keyboard.press('Escape'), lambda: page.evaluate('()=>history.back()')):
        if not is_open(page):
            press(page, 50)
        expect(page.locator(MENU)).to_be_visible()
        close()
        expect(page.locator(MENU)).to_be_hidden()
        expect(button).to_be_focused()
        page.wait_for_function('()=>!history.state?.machineMenu')
        assert page.url == main + '/' and page.evaluate('()=>state.ready')

    # Sliding off, or scrolling, does nothing.
    x, y = middle(page)
    press(page, 700, (x - 120, y + 120))
    assert not is_open(page)

    # A project here opens without a reload, in its Conversation.
    page.evaluate("()=>{window.sameDocument=true;showView('settings')}")
    press(page, 50)
    page.locator(f'{MENU} button', has_text='SYSadmin').click()
    expect(page.locator(MENU)).to_be_hidden()
    page.wait_for_function("()=>state.history&&projectName(state.project)==='SYSadmin'&&state.view==='chat'")
    assert page.evaluate('()=>window.sameDocument') and page.url == main + '/'

    # ◈ All opens the same way and is the highlighted entry while it is selected.
    press(page, 50)
    everything = page.locator('.machine-menu-section.current .machine-menu-projects button', has_text='◈ All')
    expect(everything).not_to_have_attribute('aria-current', 'true')
    everything.click()
    page.wait_for_function("()=>state.history&&state.project===null&&state.view==='chat'")
    expect(page.locator('#current-project')).to_have_text('All')
    press(page, 50)
    expect(everything).to_have_attribute('aria-current', 'true')
    page.locator(f'{MENU} button', has_text='SYSadmin').click()
    page.wait_for_function("()=>state.history&&projectName(state.project)==='SYSadmin'")

    # A project on the other machine, honored after signing in there; the id leaves the address at once.
    press(page, 50)
    shown(page)
    page.locator(f'{MENU} button', has_text='Project A').click()
    page.wait_for_url(coding + '/')
    page.reload()  # still waiting to be signed in
    sign_in(page, hosts['coding'][1])
    page.wait_for_function("()=>projectName(state.project)==='Project A'")
    assert page.evaluate("()=>sessionStorage.getItem('ai-manager-machine-project')") is None

    # There the order is the same and only the highlight moves. A tap never switches, even with a previous machine.
    expect(button).to_have_accessible_name('All machines and projects. Hold to go to Main')
    expect(button).to_have_attribute('title', 'All machines and projects. Hold to go to Main')
    expect(button).to_have_attribute('aria-haspopup', 'dialog')
    press(page, 50)
    assert shown(page) == menu('Coding')
    assert current(page) == 'Coding' and page.url == coding + '/'
    page.keyboard.press('Escape')
    expect(page.locator(MENU)).to_be_hidden()
    page.wait_for_function('()=>!history.state?.machineMenu')
    press(page, 700, (x - 120, y + 120))
    assert page.url == coding + '/' and not is_open(page)

    # A hold goes back, to the project last open there; a phone's own contextmenu during it does not act a second time.
    page.evaluate("async()=>{await openProject(state.portfolio.projects.find(p=>p.name==='Project B').id)}")
    prevented = page.evaluate("""()=>{const b=document.getElementById('machine-back-button'),r=b.getBoundingClientRect();
      const at={bubbles:true,cancelable:true,button:0,isPrimary:true,pointerId:77,clientX:r.x+r.width/2,clientY:r.y+r.height/2};
      b.dispatchEvent(new PointerEvent('pointerdown',at));
      const own=!b.dispatchEvent(new MouseEvent('contextmenu',at));
      b.dispatchEvent(new PointerEvent('pointercancel',at));return own&&!document.getElementById('machine-menu').open}""")
    assert prevented and page.url == coding + '/'
    press(page, 700)
    page.wait_for_url(main + '/')
    ready(page)
    page.wait_for_function("()=>projectName(state.project)==='SYSadmin'")
    assert not is_open(page)
    # Back after the switch is the page itself, not a menu entry; the next hold returns to the project last open there.
    page.go_back()
    page.wait_for_url(coding + '/')
    ready(page)
    assert not is_open(page) and not page.evaluate('()=>!!history.state?.machineMenu')
    press(page, 700)
    page.wait_for_url(main + '/')
    ready(page)
    press(page, 700)
    page.wait_for_url(coding + '/')
    ready(page)
    page.wait_for_function("()=>projectName(state.project)==='Project B'")

    # From the isolated VM a syndicated project also opens on Main.
    press(page, 50)
    assert shown(page) == menu('Coding')
    shot(page, 'isolated-vm-menu')
    page.locator(f'{MENU} button', has_text='Zebra').click()
    page.wait_for_url(main + '/')
    page.wait_for_function("()=>projectName(state.project)==='Zebra'")
    page.go_back()
    page.wait_for_url(coding + '/')
    ready(page)

    # A machine's title switches to it, and Back returns to the page, not to a closed menu.
    press(page, 50)
    page.locator('.machine-menu-name', has_text='Main').click()
    page.wait_for_url(main + '/')
    ready(page)
    page.go_back()
    page.wait_for_url(coding + '/')
    ready(page)
    assert not is_open(page) and not page.evaluate('()=>!!history.state?.machineMenu')


def test_keyboard_right_click_and_an_untrusted_project_id(page, machines):
    _, hosts = machines
    main = hosts['main'][0]
    page.locator(BUTTON).click(button='right')
    expect(page.locator(MENU)).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.locator(BUTTON)).to_be_focused()
    page.wait_for_function('()=>!history.state?.machineMenu')
    page.keyboard.press('Shift+F10')
    expect(page.locator(MENU)).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.locator(MENU)).to_be_hidden()

    ids = page.evaluate('()=>Object.fromEntries(state.portfolio.projects.map(p=>[p.name,p.id]))')
    page.evaluate("async id=>{await openProject(id)}", ids['Zebra'])
    page.evaluate("async id=>{await setProjectVisibility(state.portfolio.projects.find(p=>p.id===id),false)}", ids['Bot Boss'])
    for project in ('f' * 32, '../../x', '%3Cimg%3E', 'a' * 400, '', ids['Bot Boss']):
        page.goto('about:blank')
        page.goto(f'{main}/#from={main}&project={project}')
        page.wait_for_url(main + '/')
        ready(page)
        assert page.evaluate('()=>state.project') == ids['Zebra'], project
        assert page.evaluate("()=>sessionStorage.getItem('ai-manager-machine-project')") is None
    page.goto('about:blank')
    page.goto(f"{main}/#from=x&project={ids['SYSadmin']}")
    ready(page)
    assert page.evaluate('()=>state.project') == ids['SYSadmin']
    # Hidden projects are not in the menu; a list that does not know this machine still shows its projects.
    page.evaluate("()=>{state.machines=state.machines.filter(m=>!m.self);api=async()=>{throw new Error('down')};}")
    page.locator(BUTTON).click(button='right')
    first = page.locator('.machine-menu-section').first
    expect(first).to_contain_text('This machine')
    assert first.locator('.machine-menu-projects button').all_inner_texts() == ['Zebra', 'SYSadmin', '◈ All']
    expect(page.locator('.machine-menu-section').nth(1)).to_contain_text('unknown')
    page.keyboard.press('Escape')
    page.wait_for_function('()=>!history.state?.machineMenu')
    page.reload()
    ready(page)
    page.evaluate("async id=>{await setProjectVisibility(state.portfolio.projects.find(p=>p.id===id),true)}", ids['Bot Boss'])


def test_an_unknown_machine_still_opens_and_an_offline_title_still_switches(page, machines):
    _, hosts = machines
    main = hosts['main'][0]
    # These two are only stand-ins for where the browser ends up.
    for host in ('lostbox', 'adminx'):
        page.context.route(f'http://{host}:8787/**', lambda route: route.fulfill(content_type='text/html', body='there'))
    for target, host, project in (('name', 'lostbox', None), ('project', 'lostbox', 'd1'), ('name', 'adminx', None)):
        press(page, 50)
        assert shown(page) == menu('Main')
        lost = page.locator('.machine-menu-section', has_text='Lost')
        expect(lost).not_to_have_class(re.compile('offline'))
        expect(lost).not_to_contain_text('No projects')
        section = lost if host == 'lostbox' else page.locator('.machine-menu-section', has_text='AdminX')
        section.locator('.machine-menu-name' if target == 'name' else '.machine-menu-projects button').click()
        page.wait_for_url(re.compile(f'http://{host}:8787/#from='))
        assert ('project=d1' in page.url) == (project == 'd1'), page.url
        page.goto(main)
        ready(page)
