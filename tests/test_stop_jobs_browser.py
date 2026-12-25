"""Real Chromium: Stop in the chat menu and on the Tasks tab. One dialog, one endpoint, and only the server's word for "Stopped".

The jobs are fakes: portfolio responses carry the lines a test sets and /api/stop is answered here. The card tests at the end
use the real server with a queued task."""
# ruff: noqa: F811 -- pytest fixtures imported by name
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from browser_sync import refreshed
from playwright.sync_api import expect
from test_card_listing_browser import database, open_tasks, project_of, run, server  # noqa: F401
from test_model_picker_browser import browser_context, page  # noqa: F401
from test_restricted_browser import PROGRAM, ROOT

from ai_manager.core import Tasks

SIZES = pytest.mark.parametrize('size', [(1200, 900), (390, 844)], ids=['desktop', 'phone'])
WARNING = 'Stopping in the middle of this step may leave the machine broken or unreachable.'


def job(kind='task', job_id='t1', title='Fix the login page', state='running', step='Editing files', minutes=4, **extra):
    since = None if state == 'waiting' else time.time() - minutes * 60 - 5
    return {'kind': kind, 'id': job_id, 'project_id': None, 'title': title, 'state': state, 'step': step, 'since': since,
            'elapsed': None, 'protected': False, 'stop_anyway': False, 'remains': [], 'confirmation': None, **extra}


class Fake:
    """The server's side of the jobs: `jobs` is what /api/portfolio lists, `answer` what /api/stop returns."""

    def __init__(self, page, jobs=()):
        self.jobs, self.answer, self.posts, self.refusal = list(jobs), {}, [], None
        page.route('**/api/portfolio*', self.portfolio)
        page.route('**/api/stop', self.stop)

    def portfolio(self, route):
        response = route.fetch()
        body = response.json()
        body['stoppable'] = self.jobs
        lines = [{'key': {'task': j['id'], 'host': 'host-' + j['id'], 'deploy': 'deploy'}[j['kind']], 'kind': j['kind'], 'title': j['title'],
                  'step': 'Working', 'since': j['since'], 'task_id': j['id'] if j['kind'] == 'task' else None, 'deploy_id': j['id'],
                  'project_id': None} for j in self.jobs if j['state'] not in {'waiting', 'could_not_stop'}]
        body['activity'] = {'count': len(lines), 'queued': 0, 'running': lines, 'failed': []}
        body['tasks'] = [{'id': j['id'], 'project_id': 'p', 'title': j['title'], 'description': j['title'], 'revision': 1, 'rounds': 0,
                          'repair_limit': 5, 'status': 'queued' if j['state'] == 'waiting' else 'running', 'waiting': '', 'next': True,
                          'phase_label': 'Working', 'created_at': time.time() - 900, 'blocker': '', 'parallel': 0, 'start_at': None,
                          'execution': None if j['state'] == 'waiting' else {'id': 'e', 'started_at': j['since'], 'output': 'Reading the form…', 'error': ''}}
                         for j in self.jobs if j['kind'] == 'task' and j['state'] != 'could_not_stop']
        route.fulfill(response=response, body=json.dumps(body))

    def stop(self, route):
        self.posts.append(route.request.post_data_json)
        if self.refusal:
            return route.fulfill(status=409, json={'detail': self.refusal})
        sent = self.posts[-1]
        route.fulfill(json={'kind': sent['kind'], 'id': sent['id'], 'step': '', 'protected': False, 'stop_anyway': False,
                            'remains': [], **self.answer})

    def set(self, page, *jobs, **answer):
        self.jobs, self.answer = list(jobs), answer or self.answer
        refreshed(page, 'refresh(false)')


def start(page, size, *jobs):
    page.set_viewport_size({'width': size[0], 'height': size[1]})
    page.evaluate('()=>sessionStorage.clear()')
    fake = Fake(page, jobs)
    refreshed(page, 'refresh(false)')
    return fake


def press_menu(page):
    page.locator('#chat-menu-button').click()
    page.locator('#stop-job').click()


def fits(page):
    dialog, size = page.locator('#stop-dialog'), page.viewport_size
    box = dialog.bounding_box()
    assert box['x'] >= 0 and box['y'] >= 0 and box['x'] + box['width'] <= size['width'] and box['y'] + box['height'] <= size['height']
    assert dialog.evaluate('n=>n.scrollWidth<=n.clientWidth&&n.scrollHeight<=n.clientHeight')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')


def buttons(page):
    return page.locator('#stop-dialog .dialog-actions button:visible').all_inner_texts()


def shot(page, name, selector='#stop-dialog'):
    """Owner screenshots, only when asked for."""
    if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
        page.locator(selector).screenshot(path=str(Path(folder) / f'{name}-{page.viewport_size["width"]}.png'))


@SIZES
def test_the_menu_item_and_the_confirmation_of_one_job(page, size):
    fake = start(page, size)
    page.locator('#chat-menu-button').click()
    item = page.locator('#stop-job')
    expect(item).to_be_disabled()
    look = 'n=>{const s=getComputedStyle(n);return [s.fontSize,s.color,s.backgroundColor,s.minHeight,s.padding,s.opacity];}'
    assert item.evaluate(look) == page.locator('#add-to-wiki').evaluate(look)
    assert page.evaluate("()=>document.querySelector('.chat-compact-controls').nextElementSibling.id") == 'stop-job'
    # The manager is busy and its reply is on the way: Stop does not depend on it.
    page.evaluate("()=>{state.execution='busy';updateChatActions();}")
    fake.set(page, job())
    expect(item).to_be_enabled()
    shot(page, 'menu', '#chat-menu')
    page.locator('#chat-menu-button').click()
    page.evaluate('()=>{state.execution=null;updateChatActions();}')
    for leave in ('Escape', 'Enter'):  # Keep running has the focus
        press_menu(page)
        expect(page.locator('#stop-title')).to_have_text('Stop this job?')
        expect(page.locator('#stop-name')).to_have_text('Fix the login page')
        expect(page.locator('#stop-now')).to_have_text('Running now: Editing files (4 min)')
        expect(page.locator('#stop-note')).to_have_text('Finished changes stay in place.')
        assert buttons(page) == ['Keep running', 'Stop'] and page.evaluate("document.activeElement.id") == 'stop-keep'
        fits(page)
        page.keyboard.press(leave)
        expect(page.locator('#stop-dialog')).to_be_hidden()
        page.wait_for_function("()=>document.activeElement.id==='chat-menu-button'")
    press_menu(page)
    shot(page, 'confirm-normal')
    fake.set(page, job(step='Running a command'))
    expect(page.locator('#stop-step')).to_have_text('Running a command')  # live while the dialog is open
    fake.set(page)
    expect(page.locator('#stop-title')).to_have_text('No longer running')
    assert buttons(page) == ['Close'] and fake.posts == []


@SIZES
def test_several_jobs_are_listed_to_pick_one(page, size):
    waiting = job(job_id='t2', title='Write the summer newsletter', state='waiting', step='Queued')
    fake = start(page, size, job(), waiting, job('host', 'h1', 'Update the backup server', step='Reading files', minutes=12),
                 job('deploy', 'd1', 'Deploy Website', 'stopping_after_step', 'Deploying', 2, protected=True))
    press_menu(page)
    rows = page.locator('#stop-list button')
    expect(page.locator('#stop-title')).to_have_text('Stop which job?')
    expect(rows.locator('strong')).to_have_text(['Fix the login page', 'Write the summer newsletter', 'Update the backup server', 'Deploy Website'])
    expect(rows.locator('span')).to_have_text(['Editing files · 4 min', 'Queued', 'Reading files · 12 min', 'Stopping after this step: Deploying · 2 min'])
    assert buttons(page) == ['Close'] and page.evaluate("document.activeElement.closest('#stop-list')!==null")
    fits(page)
    shot(page, 'list')
    rows.nth(1).click()
    expect(page.locator('#stop-list')).to_be_hidden()
    expect(page.locator('#stop-now')).to_be_hidden()
    expect(page.locator('#stop-status')).to_have_text('It is waiting and will not start.')
    shot(page, 'confirm-waiting')
    fake.answer = {'state': 'stopped'}
    fake.jobs.remove(waiting)
    page.locator('#stop-confirm').click()
    expect(page.locator('#stop-title')).to_have_text('Stopped')
    assert fake.posts == [{'kind': 'task', 'id': 't2'}]
    page.keyboard.press('Escape')
    press_menu(page)
    expect(rows.locator('span').last).to_have_text('Stopped')


@SIZES
def test_stopping_becomes_stopped_only_when_the_server_says_so(page, size):
    fake = start(page, size, job())
    fake.answer = {'state': 'stopping'}
    page.locator('.tabs [data-view=tasks]').click()
    card, line = page.locator('[data-task-id=t1]'), page.locator('#activity-lines li')
    assert card.locator('.task-controls button').all_inner_texts() == ['Stop', 'History']
    shot(page, 'card', '[data-task-id=t1]')
    card.get_by_role('button', name='Stop', exact=True).click()
    page.evaluate("()=>{const b=$('stop-confirm');b.click();b.click();b.click();}")
    expect(page.locator('#stop-status')).to_have_text('Stopping…')
    fake.set(page, job(state='stopping'))
    assert fake.posts == [{'kind': 'task', 'id': 't1'}]  # three presses, one request
    assert buttons(page) == ['Close']
    page.locator('#stop-keep').click()
    page.wait_for_function("()=>document.activeElement.dataset.stopTask==='t1'")  # the rebuilt card's button
    expect(card.locator('.task-phase')).to_have_text('Stopping…')
    expect(line).to_have_text('Fix the login page · Stopping… · 4 min')
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.locator('.tabs [data-view=tasks]').click()
    expect(card.locator('.task-phase')).to_have_text('Stopping…')
    # It left the list, but the server still says stopping: never shown as stopped.
    fake.set(page)
    page.wait_for_function('()=>!stops.tracked.get("task:t1").sending')
    expect(card.locator('.task-phase')).to_have_text('Stopping…')
    fake.set(page, state='stopped')
    expect(card.locator('.task-chip')).to_have_text('Stopped')
    expect(line).to_have_text('Fix the login page · Stopped · 4 min')
    assert card.locator('.task-controls button').all_inner_texts() == ['History']
    expect(page.locator('#stop-job')).to_be_disabled()
    shot(page, 'card-stopped', '[data-task-id=t1]')
    page.evaluate('()=>{stops.tracked.get("task:t1").settledAt-=60001;}')
    refreshed(page, 'refresh(false)')
    expect(card).to_have_count(0)
    # Continued by the owner: an ordinary job again.
    fake.set(page, job())
    expect(card.locator('.task-phase')).to_have_text('Working')


@SIZES
def test_a_protected_step_finishes_first_and_stop_anyway_waits_for_the_offer(page, size):
    host = dict(kind='host', job_id='h1', title='Update the backup server', step='Installing packages', minutes=14, protected=True)
    fake = start(page, size, job(**host))
    press_menu(page)
    expect(page.locator('#stop-status')).to_have_text('This step must not be interrupted. It will finish first, then the job stops.')
    fits(page)
    shot(page, 'confirm-protected')
    held = {**host, 'state': 'stopping_after_step'}
    fake.jobs, fake.answer = [job(**held)], {'state': 'stopping_after_step', 'step': 'Installing packages', 'protected': True}
    page.locator('#stop-confirm').click()
    status = page.locator('#stop-status')
    expect(status).to_have_text('Stopping after this step: Installing packages')
    assert buttons(page) == ['Close']
    expect(page.locator('#stop-warning')).to_be_hidden()
    shot(page, 'stopping-after-step')
    fake.set(page, job(**held, stop_anyway=True))
    expect(page.locator('#stop-warning')).to_have_text(WARNING)
    assert buttons(page) == ['Close', 'Stop anyway']
    page.locator('#stop-anyway').click()
    expect(page.locator('#stop-title')).to_have_text('Stop anyway?')
    red = page.locator('#stop-warning').evaluate('n=>getComputedStyle(n).color')
    assert red == 'rgb(255, 107, 107)' and page.evaluate('document.activeElement.id') == 'stop-keep'
    fits(page)
    shot(page, 'stop-anyway')
    page.locator('#stop-keep').click()  # Keep waiting
    expect(page.locator('#stop-title')).to_have_text('Stopping this job')
    assert len(fake.posts) == 1
    page.locator('#stop-anyway').click()
    fake.jobs, fake.answer = [], {'state': 'stopped'}
    page.locator('#stop-anyway').click()
    expect(page.locator('#stop-title')).to_have_text('Stopped')
    assert fake.posts[1:] == [{'kind': 'host', 'id': 'h1', 'anyway': True}]
    shot(page, 'stopped')


@SIZES
def test_a_deploy_never_offers_stop_anyway(page, size):
    start(page, size, job('deploy', 'd1', 'Deploy Website', 'stopping_after_step', 'Deploying', 30, protected=True, stop_anyway=True))
    press_menu(page)
    expect(page.locator('#stop-status')).to_have_text('Stopping after this step: Deploying')
    expect(page.locator('#stop-warning')).to_be_hidden()
    assert buttons(page) == ['Close']


@SIZES
def test_what_could_not_be_stopped_or_finished_first_is_said_plainly(page, size):
    fake = start(page, size, job())
    left = {'state': 'could_not_stop', 'remains': ['2 worker processes']}
    press_menu(page)
    fake.jobs, fake.answer = [job(step='Could not be ended', **left)], left
    page.locator('#stop-confirm').click()
    reason = 'Still running: 2 worker processes. It is checked again every minute.'
    expect(page.locator('#stop-title')).to_have_text('Could not be stopped')
    expect(page.locator('#stop-note')).to_have_text(reason)
    page.locator('#stop-keep').click()
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.locator('.tabs [data-view=tasks]').click()
    expect(page.locator('#activity-lines li')).to_contain_text('Fix the login page · Could not be stopped')
    expect(page.locator('#activity-lines li small')).to_have_text(reason)
    fake.set(page, job(job_id='t3', title='Rename the menu'))
    fake.answer = {'state': 'finished'}
    page.locator('[data-task-id=t3] [data-stop-task]').click()
    fake.jobs = []
    page.locator('#stop-confirm').click()
    expect(page.locator('#stop-title')).to_have_text('This job finished first')
    expect(page.locator('[data-task-id=t3] .task-chip')).to_have_text('Finished before the stop')


@SIZES
def test_a_long_chat_request_waits_for_the_press(page, size):
    asked = job(confirmation={'id': 'c1', 'expires_at': time.time() + 600})
    fake = start(page, size, asked)
    dialog = page.locator('#stop-dialog')
    expect(dialog).to_be_visible()
    expect(page.locator('#stop-chat-asked')).to_have_text('You asked for this in the chat.')
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    expect(dialog).to_be_visible()  # not answered yet
    page.locator('#stop-keep').click()
    fake.set(page, asked)
    expect(dialog).to_be_hidden()  # offered once
    assert fake.posts == []
    press_menu(page)
    fake.refusal = 'This confirmation has expired. Press Stop, or ask again'
    fake.jobs = [job()]
    page.locator('#stop-confirm').click()
    expect(page.locator('#stop-error')).to_have_text(fake.refusal)
    assert fake.posts == [{'kind': 'task', 'id': 't1', 'confirmation': 'c1'}]
    fake.refusal, fake.answer, fake.jobs = None, {'state': 'stopped'}, []
    page.locator('#stop-confirm').click()
    expect(page.locator('#stop-title')).to_have_text('Stopped')
    expect(page.locator('#stop-error')).to_have_text('')
    assert fake.posts[1:] == [{'kind': 'task', 'id': 't1'}]


@SIZES
def test_an_older_launcher_shows_its_reason_instead_of_a_button(page, size):
    reason = 'The installed host repair launcher is an older version that cannot stop a running admin job. Update it on the host: sudo python3 update'
    fake = start(page, size, job('host', 'h1', 'Update the backup server', cannot_stop=reason))
    press_menu(page)
    expect(page.locator('#stop-title')).to_have_text('This job cannot be stopped now')
    expect(page.locator('#stop-note')).to_have_text(reason)
    assert buttons(page) == ['Close'] and fake.posts == []
    fits(page)


@SIZES
def test_a_cards_stop_uses_the_real_endpoint(page, browser_context, database, size):
    page.set_viewport_size({'width': size[0], 'height': size[1]})
    project = project_of(database, browser_context[2], f'stop-{size[0]}')
    task = Tasks(database).add(project, 'Paint the fence')
    running = Tasks(database).add(project, 'Mow the lawn', parallel=True)
    run(database, running, 'Mowing')
    calls = []
    page.on('request', lambda r: calls.append((r.method, r.url.split('/api/')[-1])) if r.method != 'GET' else None)
    open_tasks(page, project)
    card = page.locator(f'[data-task-id="{task["id"]}"]')
    card.get_by_role('button', name='Stop', exact=True).click()
    expect(page.locator('#stop-status')).to_have_text('It is waiting and will not start.')
    page.locator('#stop-confirm').click()
    expect(page.locator('#stop-title')).to_have_text('Stopped')
    page.locator('#stop-keep').click()
    expect(card.locator('.task-chip')).to_have_text('Stopped')
    assert calls == [('POST', 'stop')] and Tasks(database).get(task['id'])['blocker'] == 'Cancelled by owner'
    press_menu(page)
    expect(page.locator('#stop-name')).to_have_text('Mow the lawn')
    page.keyboard.press('Escape')
    # Another project has nothing to stop.
    page.evaluate('id=>selectProject(id)', project_of(database, browser_context[2], f'stop-other-{size[0]}'))
    page.wait_for_function('()=>Array.isArray(state.portfolio.stoppable)')
    page.locator('#chat-menu-button').click()
    expect(page.locator('#stop-job')).to_be_disabled()


@SIZES
def test_a_restricted_instance_asks_in_its_language_and_shows_no_admin_jobs(browser_context, tmp_path, size):
    (tmp_path / 'work').mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'AI_MANAGER_DATA': str(tmp_path / 'data'), 'AI_MANAGER_PORT': str(port), 'AI_MANAGER_RESTRICTED': '1',
           'AI_MANAGER_PROJECT': str(tmp_path / 'work'), 'AI_MANAGER_SECURE_COOKIE': '0', 'PYTHONPATH': str(ROOT)}
    process = subprocess.Popen([sys.executable, '-c', PROGRAM], env=env, cwd=ROOT)
    url = f'http://127.0.0.1:{port}'
    try:
        for _ in range(200):
            try:
                if httpx.get(url + '/api/auth-status', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        context = browser_context[0].browser.new_context(viewport={'width': size[0], 'height': size[1]})
        page = context.new_page()
        page.set_default_timeout(10000)
        page.goto(url)
        page.evaluate("()=>localStorage.setItem('linko-language','ka')")
        page.locator('#username').fill('owner')
        page.locator('#password').fill(secrets.token_urlsafe(16))
        page.locator('#setup-token').fill((tmp_path / 'data/setup-token').read_text())
        page.locator('#login-button').click()
        page.wait_for_function('()=>state.ready&&!!state.history&&!!state.project')
        assert page.evaluate('()=>state.portfolio.stoppable') == []
        for kind in ('host', 'deploy'):
            sent = "kind=>api('/api/stop',{method:'POST',body:JSON.stringify({kind,id:'x'})}).then(()=>200,e=>e.status)"
            assert page.evaluate(sent, kind) == 403
        page.evaluate("()=>applyLanguage()")
        fake = Fake(page)
        fake.set(page, job(confirmation={'id': 'c1', 'expires_at': time.time() + 600}))
        expect(page.locator('#stop-title')).to_have_text('შეჩერდეს ეს სამუშაო?')
        expect(page.locator('#stop-now')).to_have_text('ახლა სრულდება: იცვლება ფაილები (4 წთ)')
        fits(page)
        english = page.locator('#stop-dialog').evaluate("n=>[...n.querySelectorAll('h2,p,button')].filter(x=>x.checkVisibility()&&x.id!=='stop-name').map(x=>x.innerText)")
        assert not any(c.isascii() and c.isalpha() for text in english for c in text), english
        fake.jobs, fake.answer = [], {'state': 'stopped'}
        page.locator('#stop-confirm').click()
        expect(page.locator('#stop-title')).to_have_text('შეჩერდა')
        context.close()
    finally:
        process.terminate()
        process.wait(timeout=20)
