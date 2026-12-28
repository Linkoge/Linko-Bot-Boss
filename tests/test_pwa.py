import hashlib
import re
import shutil
from pathlib import Path

from fake_codex import FakeServer
from fastapi.testclient import TestClient
from test_web import client, sign_in  # noqa: F401, F811

from ai_manager import web
from ai_manager.config import Settings


def test_manifest_assets_and_cache_boundaries(client):  # noqa: F811
    browser, app, settings = client
    html = browser.get('/')
    assert html.headers['cache-control'] == 'no-store'
    assert 'href="/manifest.webmanifest"' in html.text
    manifest_response = browser.get('/manifest.webmanifest')
    assert manifest_response.headers['content-type'].startswith('application/manifest+json')
    assert manifest_response.headers['cache-control'] == 'no-store'
    manifest = manifest_response.json()
    assert manifest['id'] == manifest['start_url'] == manifest['scope'] == '/'
    assert manifest['display'] == 'standalone'
    assert manifest['theme_color'] == manifest['background_color'] == '#10141e'
    assert {icon['purpose'] for icon in manifest['icons']} == {'any', 'maskable'}
    for icon in manifest['icons']:
        response = browser.get(icon['src'])
        assert response.headers['content-type'] == 'image/png'
        assert response.content[:8] == b'\x89PNG\r\n\x1a\n'
        width = int.from_bytes(response.content[16:20], 'big')
        height = int.from_bytes(response.content[20:24], 'big')
        assert icon['sizes'] == f'{width}x{height}'
    assert browser.get('/usage', follow_redirects=False).status_code == 303
    assert browser.get('/api/portfolio').status_code == 401
    sign_in(browser, app, settings)
    dashboard = browser.get('/usage')
    assert dashboard.headers['cache-control'] == 'no-store'
    # Every script and stylesheet we ship is loaded exactly once, through a versioned address. Only the app's own style is
    # on both pages, because the dashboard takes its look from it; both then load the same address.
    app_urls, dashboard_urls = (re.findall(r'(?:src|href)="(/static/assets/[^\"]+)"', page.text) for page in (html, dashboard))
    shared = [url for url in app_urls if url in dashboard_urls]
    assert [url.split('/', 4)[4] for url in shared] == ['style.css']
    dashboard_urls.remove(shared[0])
    urls = app_urls + dashboard_urls
    static = Path(web.__file__).parent / 'static'
    shipped = [path.relative_to(static).as_posix() for path in static.rglob('*') if path.suffix in {'.js', '.css'}]
    assert sorted(url.split('/', 4)[4] for url in urls) == sorted(shipped)
    for url in urls:
        response = browser.get(url)
        _, _, _, digest, name = url.split('/', 4)
        assert hashlib.sha256(response.content).hexdigest() == digest
        assert response.content == browser.get('/static/' + name).content
        assert response.headers['cache-control'] == 'public, max-age=31536000, immutable'
        assert browser.get('/static/' + name).headers['cache-control'] == 'no-store'
        assert browser.get(url.replace(digest, '0' * 64)).status_code == 404
    assert browser.get('/static/index.html').headers['cache-control'] == 'no-store'
    assert browser.get('/api/auth-status').headers['cache-control'] == 'no-store'
    assert browser.get('/static/assets/' + '0' * 64 + '/../web.py').status_code == 404


def test_next_release_has_new_url_and_existing_process_pins_bytes(tmp_path, monkeypatch):
    static = Path(web.__file__).parent / 'static'
    shutil.copytree(static, tmp_path / 'static')
    monkeypatch.setattr(web, '__file__', str(tmp_path / 'web.py'))
    projects = tmp_path / 'projects'
    projects.mkdir()
    settings = Settings(data_dir=tmp_path / 'data', project_roots=(projects,), secure_cookie=False)
    app = web.create_app(settings, FakeServer(settings))
    with TestClient(app, base_url='http://localhost') as browser:
        old_html = browser.get('/').text
        old_url = re.search(r'src="([^"]+/app.js)"', old_html)[1]
        old_build = re.search(r'<meta name="asset-build" content="([0-9a-f]{16})">', old_html)[1]
        # Every response names the running build so a page loaded earlier can tell its scripts are older.
        assert browser.get('/api/auth-status').headers['x-asset-build'] == old_build
        old_content = browser.get(old_url).content
        path = tmp_path / 'static/app.js'
        path.write_bytes(old_content + b'\n// next release fixture\n')
        assert browser.get(old_url).content == old_content
    next_app = web.create_app(settings, FakeServer(settings))
    with TestClient(next_app, base_url='http://localhost') as browser:
        new_html = browser.get('/').text
        new_url = re.search(r'src="([^"]+/app.js)"', new_html)[1]
        assert new_url != old_url
        new_build = re.search(r'<meta name="asset-build" content="([0-9a-f]{16})">', new_html)[1]
        assert new_build != old_build
        assert browser.get('/api/auth-status').headers['x-asset-build'] == new_build
        assert browser.get(new_url).content == path.read_bytes()
        assert browser.get(old_url).status_code == 404
        assert browser.get('/').headers['cache-control'] == 'no-store'
