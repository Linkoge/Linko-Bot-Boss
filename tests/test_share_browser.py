"""Chromium multipart navigation exercises the real service worker and inbox API with disposable origins."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import serving

from ai_manager.db import Database

PASSWORD = 'disposable-share-browser-password'
PROGRAM = '''
import os
import sys
sys.path.insert(0, 'tests')
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import uvicorn
from fake_codex import FakeServer
from ai_manager.config import Settings
from ai_manager.web import create_app

os.environ.update(AI_MANAGER_RESTRICTED="0", AI_MANAGER_PROJECT="", AI_MANAGER_PWA_NAME="", AI_MANAGER_PWA_SHORT_NAME="",
                  AI_MANAGER_PWA_ICON_DIR="")
settings = Settings()
for name in ("Workshop", "Other project"):
    (settings.project_roots[0] / name).mkdir()
app = create_app(settings, FakeServer(settings))
for name in ("Workshop", "Other project"):
    app.state.registry.add(settings.project_roots[0] / name)
uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='error')
'''


@pytest.fixture
def phone(tmp_path):
    with serving(tmp_path, PROGRAM) as (url, root), sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={'width': 390, 'height': 760}, is_mobile=True, has_touch=True)
        page = context.new_page()
        page.set_default_timeout(10_000)
        open_app(page, url)
        devtools = context.new_cdp_session(page)
        assert devtools.send('Page.getAppManifest')['errors'] == []
        assert devtools.send('Page.getInstallabilityErrors')['installabilityErrors'] == []
        db = Database(root / 'data/manager.sqlite3')
        project = db.one("SELECT id FROM projects WHERE name='Workshop'")['id']
        page.evaluate('(project) => localStorage.setItem("linko-open-project", project)', project)
        yield page, url, db, project
        browser.close()


def open_app(page, url):
    page.goto(url)
    page.evaluate("""() => {
        const worker = navigator.serviceWorker;
        if (worker.controller) return;
        return new Promise((resolve, reject) => {
            worker.addEventListener('controllerchange', resolve, {once: true});
            setTimeout(() => reject(new Error('No share worker')), 8000);
        });
    }""")


def setup(page, url, root):
    credentials = {'username': 'owner', 'password': PASSWORD}
    response = page.request.post(url + '/api/setup', data={**credentials, 'token': (root / 'data/setup-token').read_text()})
    assert response.ok, response.text()


def sign_in(page):
    page.get_by_label('Username').fill('owner')
    page.get_by_label('Password').fill(PASSWORD)
    page.get_by_role('button', name='Sign in').click()


def post_share(page, files):
    # Form submission follows the same POST navigation and redirect as the OS share target.
    page.evaluate("""() => {
        const form = document.createElement('form');
        form.id = 'android-share-fixture';
        form.method = 'POST';
        form.enctype = 'multipart/form-data';
        form.action = '/share-target';
        const input = document.createElement('input');
        input.type = 'file';
        input.name = 'files';
        input.multiple = true;
        form.append(input);
        document.body.append(form);
    }""")
    form = page.locator('#android-share-fixture')
    form.locator('input').set_input_files(files)
    with page.expect_navigation():
        form.evaluate('form => form.submit()')


def file(name, mime, content):
    return {'name': name, 'mimeType': mime, 'buffer': content}


def capture(page, name):
    assert page.evaluate('document.documentElement.scrollWidth === window.innerWidth')
    if folder := os.environ.get('LINKO_SHARE_SHOTS'):
        page.locator('main').screenshot(path=Path(folder) / (name + '.png'))


def test_multipart_share_preserves_originals_and_resumes_after_lost_response_and_login(phone, tmp_path):
    page, url, db, project = phone
    setup(page, url, tmp_path)
    files = [
        file('IMG_0042.heic', 'image/heic', b'\x00photo\xff'),
        file('Trail video.mp4', 'video/mp4', bytes(range(256)) * 10_000),
        file('<img src=x>.html', 'text/html', b'<script>throw Error("external")</script>'),
    ]
    post_share(page, files)
    expect(page.get_by_role('status')).to_have_text('Sign in to this instance to continue your share.')
    page.reload()
    sign_in(page)
    expect(page.locator('#destination')).to_have_text('Workshop')
    expect(page.locator('#files li')).to_have_count(3)
    expect(page.locator('#files img')).to_have_count(0)
    expect(page.locator('#files')).to_contain_text('<img src=x>.html')
    assert db.one('SELECT COUNT(*) AS n FROM share_batches')['n'] == 0
    capture(page, 'share-ready')

    offsets = []
    def lose_response(route):
        offset = int(parse_qs(urlsplit(route.request.url).query)['offset'][0])
        offsets.append(offset)
        response = route.fetch()
        assert response.ok, response.text()
        if len(offsets) == 3:
            route.abort()
        else:
            route.fulfill(response=response)

    pattern = '**/api/share-inbox/batches/*/files/*?*'
    page.route(pattern, lose_response)
    page.get_by_role('button', name='Upload files').click()
    expect(page.get_by_role('status')).to_contain_text('Connection interrupted')
    assert offsets == [0, 0, 1_048_576]
    capture(page, 'share-paused')
    page.unroute(pattern, lose_response)

    # Change the remembered project and expire the session. The share remains pinned to its original chat.
    other_project = db.one("SELECT id FROM projects WHERE name='Other project'")['id']
    page.evaluate('(project) => localStorage.setItem("linko-open-project", project)', other_project)
    db.run('UPDATE sessions SET expires_at=0')
    page.get_by_role('button', name='Retry upload').click()
    expect(page.get_by_role('status')).to_contain_text('Sign in')
    page.reload()
    sign_in(page)
    expect(page.locator('#destination')).to_have_text('Workshop')

    def watch_resume(route):
        offsets.append(int(parse_qs(urlsplit(route.request.url).query)['offset'][0]))
        route.continue_()

    page.route(pattern, watch_resume)
    page.get_by_role('button', name='Resume upload').click()
    expect(page.get_by_role('status')).to_contain_text('Upload complete')
    assert offsets == [0, 0, 1_048_576, 2_097_152, 0]
    capture(page, 'share-complete')
    batch = db.one('SELECT id,conversation_id,project_id FROM share_batches')
    assert batch['project_id'] == project
    base = f"{url}/api/share-inbox/batches/{batch['id']}"
    params = {'conversation_id': batch['conversation_id'], 'project_id': project}
    receipt = page.request.get(base, params=params).json()
    assert receipt['status'] == 'received'
    for item, original in zip(receipt['files'], files, strict=True):
        assert item['name'] == original['name']
        response = page.request.get(f"{base}/files/{item['id']}", params=params)
        assert response.ok and response.body() == original['buffer']
    assert page.request.get(base, params={**params, 'project_id': other_project}).status == 404
    assert db.one('SELECT COUNT(*) AS n FROM messages')['n'] == 0
    assert db.one('SELECT COUNT(*) AS n FROM tasks')['n'] == 0
    page.reload()
    expect(page.get_by_role('status')).to_contain_text('Upload complete')
    assert page.evaluate("() => shareStore.files(new URLSearchParams(location.search).get('batch'))") is None


def test_share_isolation_and_invalid_intake(phone, tmp_path):
    page, first, db, project = phone
    empty = file('empty.txt', 'text/plain', b'')
    post_share(page, [empty])
    expect(page.get_by_role('status')).to_contain_text('nonempty files')
    setup(page, first, tmp_path)
    post_share(page, [file('notes.txt', 'text/plain', b'private share')])
    expect(page.get_by_role('status')).to_contain_text('Sign in')
    sign_in(page)
    expect(page.locator('#files')).to_contain_text('notes.txt')
    share_path = page.url.removeprefix(first)
    other = tmp_path / 'other'
    other.mkdir()
    with serving(other, PROGRAM) as (second, root):
        second = second.replace('127.0.0.1', 'localhost')
        setup(page, second, root)
        page.goto(second + share_path)
        expect(page.get_by_role('status')).to_contain_text('no longer on this phone')
        open_app(page, second)
        post_share(page, [file('other.pdf', 'application/pdf', b'other origin')])
        sign_in(page)
        expect(page.locator('#destination')).to_have_text('All Projects')
        expect(page.locator('#files li')).to_have_count(1)
        expect(page.locator('#files')).to_contain_text('other.pdf')
        page.get_by_role('button', name='Upload files').click()
        expect(page.get_by_role('status')).to_contain_text('Upload complete')
        other_db = Database(root / 'data/manager.sqlite3')
        assert other_db.one('SELECT COUNT(*) AS n FROM share_batches')['n'] == 1

    # Simulate archiving the original conversation while the files are staged.
    conversation = db.one("SELECT id FROM conversations WHERE context=?", (project,))['id']
    db.run("UPDATE conversations SET context=? WHERE id=?", ('archive:' + conversation, conversation))
    new_chat = page.request.get(first + '/api/history', params={'project_id': project})
    assert new_chat.ok and new_chat.json()['conversation']['id'] != conversation
    page.goto(first + share_path)
    expect(page.locator('#files')).to_contain_text('notes.txt')
    page.get_by_role('button', name='Upload files').click()
    expect(page.get_by_role('status')).to_contain_text('batch or chat is unavailable')
    assert db.one('SELECT COUNT(*) AS n FROM share_batches')['n'] == 0
