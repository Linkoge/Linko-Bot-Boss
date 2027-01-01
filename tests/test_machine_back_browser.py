"""Real Chromium, two origins: the hold back to the machine the owner switched from."""
import contextlib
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

from test_machines_browser import PROGRAM as QUIET

ROOT = Path(__file__).resolve().parents[1]
BACK = '#machine-back-button'
# A hold asks whether the other machine answers; here only local and unresolvable addresses are ever listed.
PROGRAM = QUIET.replace('self_update.peers = lambda mine, machines, fetch=None: []', '')


@contextlib.contextmanager
def server(root, host):
    (root / 'projects').mkdir(parents=True)
    (root / 'bin').mkdir()
    fake = root / 'bin' / 'tailscale'  # no peers: discovery must not find the host's real machines
    fake.write_text('#!/bin/sh\necho \'{"Self": {}, "Peer": {}}\'\n')
    fake.chmod(0o755)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(root / 'data'), 'AI_MANAGER_PORT': str(port),
           'AI_MANAGER_PROJECT_ROOTS': str(root / 'projects'), 'AI_MANAGER_SECURE_COOKIE': '0',
           'AI_MANAGER_RESTRICTED': '0', 'AI_MANAGER_PROJECT': '', 'AI_MANAGER_MACHINE_ROLE': 'main', 'PYTHONPATH': str(ROOT),
           'AI_MANAGER_MACHINES_FILE': str(root / 'machines.json'), 'PATH': f"{root / 'bin'}:{os.environ['PATH']}"}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://{host}:{port}'
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(f'http://127.0.0.1:{port}/api/version', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail('Disposable server did not start')
        yield url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def ready(page):
    page.wait_for_function('()=>state.ready&&Array.isArray(state.machines)')


def login(page, url, root):
    page.goto(url)
    page.locator('#username').fill('owner')
    page.locator('#password').fill(secrets.token_urlsafe(16))
    page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    ready(page)


def save(page, machines):
    page.evaluate('async m=>{if(!await saveMachines(m))throw new Error(state.machineNote)}',
                  [{'name': name, 'url': url} for name, url in machines])


def arrive(page, url):
    page.wait_for_url(url + '/')  # the fragment is gone
    ready(page)


def goes_to(page, name, letters):
    button = page.locator(BACK)
    expect(button).to_be_visible()
    expect(button).to_have_text(letters)
    label = 'All machines and projects. Hold to go to ' + name
    expect(button).to_have_accessible_name(label)
    expect(button).to_have_attribute('title', label)
    expect(button).to_have_attribute('aria-haspopup', 'dialog')


def nothing_to_go_back_to(page):
    button = page.locator(BACK)
    expect(button).to_be_visible()
    expect(button).to_have_accessible_name('All machines and projects')


def visit(page, url, fragment=''):
    page.goto('about:blank')  # a fragment-only change would not load the page again
    page.goto(url + '/' + fragment)
    arrive(page, url)


def test_machine_button_is_as_quiet_as_the_project_label(tmp_path):
    with server(tmp_path, '127.0.0.1') as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 1200, 'height': 900})
        login(page, url, tmp_path)
        look = 'n=>{const s=getComputedStyle(n);return [s.fontSize,s.fontWeight,s.borderColor,s.backgroundColor]}'
        for width in (1200, 390):
            page.set_viewport_size({'width': width, 'height': 800})
            button = page.locator(BACK)
            size, weight, *frame = button.evaluate(look)
            assert [size, weight] == page.locator('#current-project').evaluate(look)[:2] == ['12px', '400']
            assert frame == page.locator('#project-menu-button').evaluate(look)[2:]
            assert button.evaluate('n=>getComputedStyle(n).color') == 'rgb(142, 155, 178)'  # --muted
            box = button.bounding_box()
            assert (box['width'], box['height']) == (44, 44)
        browser.close()


def test_back_button_between_two_machines(tmp_path):
    roots = tmp_path / 'a', tmp_path / 'b'
    # Different host names, so the two session cookies do not overwrite each other.
    with server(roots[0], '127.0.0.1') as main, server(roots[1], 'localhost') as coding, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 1200, 'height': 900})
        page.set_default_timeout(15000)
        machines = [('Main', main), ('Coding', coding)]
        for url, root in ((coding, roots[1]), (main, roots[0])):
            login(page, url, root)
            save(page, machines)
            nothing_to_go_back_to(page)  # before a switch

        # Main -> Coding through the menu.
        page.locator('#project-menu-button').click()
        page.locator('.project-menu-machine button', has_text='Coding').click()
        arrive(page, coding)
        goes_to(page, 'Main', 'M')
        # Coding -> Main with a hold (right click); the button then points back.
        page.locator(BACK).click(button='right')
        arrive(page, main)
        goes_to(page, 'Coding', 'C')
        page.reload()
        ready(page)
        goes_to(page, 'Coding', 'C')

        # Keyboard: just before the menu button in the tab order.
        page.locator('#project-menu-button').focus()
        page.keyboard.press('Shift+Tab')
        expect(page.locator(BACK)).to_be_focused()
        page.keyboard.press('Enter')  # a tap: the menu, on this page
        expect(page.locator('#machine-menu')).to_be_visible()
        assert page.url == main + '/'
        page.keyboard.press('Escape')
        expect(page.locator(BACK)).to_be_focused()
        page.wait_for_function('()=>!history.state?.machineMenu')
        page.keyboard.press('Shift+F10')  # the hold
        arrive(page, coding)
        goes_to(page, 'Main', 'M')

        # The fragment only selects a listed machine; anything else is removed and ignored.
        for fragment in ('#from=https%3A%2F%2Fevil.example', '#from=javascript%3Aalert(1)', '#from=%ZZ', '#from=',
                         f'#from={main}/elsewhere', f'#from={coding}'):
            visit(page, coding, fragment)
            goes_to(page, 'Main', 'M')
            assert page.evaluate("()=>JSON.parse(localStorage.getItem('linko-previous-project')).url") == main
        fresh = browser.new_context().new_page()
        fresh.goto(coding + '/#from=https%3A%2F%2Fevil.example')
        fresh.wait_for_url(coding + '/')  # removed before signing in
        expect(fresh.locator(BACK)).to_be_hidden()  # signed out
        fresh.close()

        # Shared first letters need two.
        save(page, machines + [('Mars', 'http://mars.invalid:8787'), ('Atlas', 'http://atlas.invalid:8787'),
                               ('AdminX', 'http://adminx.invalid:8787')])
        goes_to(page, 'Main', 'Ma')
        for name, letters in (('atlas', 'At'), ('adminx', 'Ad')):
            visit(page, coding, f'#from=http://{name}.invalid:8787')
            goes_to(page, 'Atlas' if name == 'atlas' else 'AdminX', letters)
        visit(page, coding, f'#from={main}')

        # The top row fits a narrow phone.
        page.set_viewport_size({'width': 320, 'height': 640})
        expect(page.locator(BACK)).to_be_visible()
        assert page.evaluate('()=>document.documentElement.scrollWidth') <= 320
        boxes = [page.locator(s).bounding_box() for s in (BACK, '#project-menu-button', '#model-settings-button')]
        assert all(b['width'] == 44 and b['height'] == 44 and b['y'] == boxes[0]['y'] for b in boxes)
        assert boxes[0]['x'] + 44 <= boxes[1]['x'] and boxes[2]['x'] + 44 <= 320

        # A machine that left the list is no longer offered.
        save(page, [('Coding', coding)])
        nothing_to_go_back_to(page)
        page.reload()
        ready(page)
        nothing_to_go_back_to(page)
        browser.close()
