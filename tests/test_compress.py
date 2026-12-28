"""Text answers are compressed; streams, downloads, audio and security headers are untouched."""
import asyncio
import gzip
import time

import pytest
from starlette.responses import Response, StreamingResponse
from test_web import client, sign_in  # noqa: F401 -- pytest fixture

from ai_manager.compress import Compress, accepts_gzip


def call(app, path='/', headers=(), until=None):
    """Run one raw ASGI request; `until(messages)` may act on each message at the moment it is sent."""
    messages = []

    async def run():
        first = [{'type': 'http.request', 'body': b'', 'more_body': False}]

        async def receive():
            return first.pop() if first else await asyncio.Event().wait()

        async def send(message):
            messages.append(message)
            if until:
                until(messages)
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET', 'path': path,
                 'raw_path': path.encode(), 'query_string': b'', 'root_path': '', 'scheme': 'http',
                 'server': ('localhost', 80), 'client': ('127.0.0.1', 1),
                 'headers': [(b'host', b'localhost'), *((k.encode(), v.encode()) for k, v in headers)]}
        await asyncio.wait_for(app(scope, receive, send), 20)
    asyncio.run(run())
    start = {k.decode().lower(): v.decode() for k, v in messages[0]['headers']}
    return start, [m.get('body', b'') for m in messages[1:]]


@pytest.mark.parametrize('header,expected', [
    ('gzip', True), ('br, GZIP;q=0.5', True), ('gzip; q=1', True), ('gzip;q=0', False), ('gzip;q=0.000', False),
    ('br', False), ('', False)])
def test_accept_encoding(header, expected):
    assert accepts_gzip(header) is expected


@pytest.mark.smoke
def test_pages_scripts_styles_and_json_are_compressed_with_their_headers(client):  # noqa: F811
    browser, app, settings = client
    page = browser.get('/', headers={'Accept-Encoding': 'gzip'})
    script = page.text.split('/app.js"')[0].rsplit('"', 1)[1] + '/app.js'
    style = page.text.split('/style.css"')[0].rsplit('"', 1)[1] + '/style.css'
    app.state.db.set_setting('global_instructions', 'Be brief. ' * 300)
    denied = browser.get('/api/settings', headers={'Accept-Encoding': 'gzip'})
    assert denied.status_code == 401 and 'content-encoding' not in denied.headers
    sign_in(browser, app, settings)
    for path in ('/', script, style, '/api/settings'):
        packed = browser.get(path, headers={'Accept-Encoding': 'gzip'})
        plain = browser.get(path, headers={'Accept-Encoding': 'identity'})
        assert packed.status_code == plain.status_code == 200
        assert packed.headers['content-encoding'] == 'gzip' and 'content-encoding' not in plain.headers
        assert int(packed.headers['content-length']) < int(plain.headers['content-length']) / 2
        assert packed.content == plain.content
        for answer in (packed, plain):
            assert 'accept-encoding' in answer.headers['vary'].lower()
            assert "frame-ancestors 'none'" in answer.headers['content-security-policy']
            assert answer.headers['x-content-type-options'] == 'nosniff' and answer.headers['x-asset-build']
        assert packed.headers['cache-control'] == plain.headers['cache-control']
    # The small answer that carries the CSRF token stays as it is.
    assert 'content-encoding' not in browser.get('/api/auth-status', headers={'Accept-Encoding': 'gzip'}).headers


def test_event_stream_arrives_live_and_uncompressed(client):  # noqa: F811
    browser, app, settings = client
    sign_in(browser, app, settings)
    db = app.state.db
    db.run("INSERT INTO executions(id,agent_id,status,started_at) VALUES('live','manager','running',?)", (time.time(),))
    db.run("INSERT INTO events(kind,execution_id,payload,created_at) VALUES('text','live',?,?)",
           ('"' + 'x' * 4000 + '"', time.time()))
    finished = []

    def finish(messages):
        # The first event is here while the execution still runs; only then does it end.
        if not finished and any(b'event: text' in m.get('body', b'') for m in messages[1:]):
            finished.append(db.one("SELECT finished_at FROM executions WHERE id='live'")['finished_at'])
            db.run("UPDATE executions SET finished_at=? WHERE id='live'", (time.time(),))
    cookie = '; '.join(f'{k}={v}' for k, v in browser.cookies.items())
    headers, bodies = call(app, '/api/executions/live/events', [('cookie', cookie), ('accept-encoding', 'gzip')], finish)
    assert finished == [None]
    assert headers['content-type'].startswith('text/event-stream') and 'content-encoding' not in headers
    assert b'event: stream.end' in b''.join(bodies)


@pytest.mark.parametrize('kind,extra', [
    ('audio/mpeg', {}), ('application/octet-stream', {}), ('text/event-stream', {}),
    ('application/json', {'Content-Disposition': 'attachment; filename="a.json"'}),
    ('text/html', {'ETag': '"a"'}), ('text/html', {'Content-Encoding': 'br'})])
def test_other_answers_pass_through(kind, extra):
    body = b'a' * 5000
    headers, bodies = call(Compress(Response(body, headers={'Content-Type': kind, **extra})), headers=[('accept-encoding', 'gzip')])
    assert b''.join(bodies) == body and headers['content-length'] == '5000'
    assert headers.get('content-encoding') == extra.get('Content-Encoding')


def test_an_answer_in_pieces_is_not_held_back():
    seen = []

    async def pieces():
        for n in range(3):
            assert len(seen) == (n and n + 1)  # the start and every earlier piece were already sent
            yield b'p' * 2000
    headers, bodies = call(Compress(StreamingResponse(pieces(), media_type='application/json')),
                           headers=[('accept-encoding', 'gzip')], until=lambda messages: seen.append(1))
    assert 'content-encoding' not in headers and b''.join(bodies) == b'p' * 6000


def test_whole_text_is_gzip():
    headers, bodies = call(Compress(Response(b'<p>' * 1000, media_type='text/html')), headers=[('accept-encoding', 'gzip')])
    assert gzip.decompress(b''.join(bodies)) == b'<p>' * 1000 and headers['content-length'] == str(len(b''.join(bodies)))
