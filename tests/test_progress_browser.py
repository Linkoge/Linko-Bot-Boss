"""Real Chromium: the Tasks tab shows what is going on ("Tasks 3" and the Running now lines); the chat composer does not."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json
import os
import time
from pathlib import Path

import pytest
from browser_sync import refreshed
from playwright.sync_api import expect
from test_model_picker_browser import browser_context, page, server  # noqa: F401

IDLE = {'count': 0, 'queued': 0, 'running': [], 'failed': []}


def line(step, title='Fix login page', key='t', minutes=6, **extra):
    return {'key': key, 'kind': 'task', 'title': title, 'step': step, 'since': time.time() - minutes * 60 - 5,
            'task_id': None, 'project_id': None, **extra}


def activity(*running, queued=0, failed=()):
    return {'count': len(running) + queued, 'queued': queued, 'running': list(running), 'failed': list(failed)}


def inject(page, holder):
    """Portfolio responses carry the activity the test sets; everything else is the real server."""
    def handle(route):
        if holder.get('down'):
            return route.abort()
        response = route.fetch()
        body = response.json()
        body['activity'] = holder['activity']
        route.fulfill(response=response, body=json.dumps(body))
    page.route('**/api/portfolio*', handle)


def show(page, holder, value):
    holder['activity'] = value
    refreshed(page)


def boxes(page):
    return [page.locator(s).bounding_box() for s in ('#messages', '#chat-form', '.composer-area')]


def shot(page, name):
    """Owner screenshots, only when asked for."""
    if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
        page.screenshot(path=str(Path(folder) / f'{name}-{page.viewport_size["width"]}.png'))


@pytest.mark.parametrize('width,height', [(1200, 900), (393, 851)])
def test_the_composer_stays_silent_during_and_after_work(page, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    holder = {'activity': IDLE}
    inject(page, holder)
    refreshed(page)
    idle = boxes(page)
    text = page.locator('.composer-area').inner_text()
    failed = line('Failed', 'Host agent', 'host-1', reason='The disk is full')
    for value in (activity(line('Running checks')), activity(line('Working', 'Host agent', 'host-1')),
                  activity(line('Health check', 'Deploy one', 'deploy')), activity(failed=[failed]), IDLE):
        show(page, holder, value)
        assert page.locator('.composer-area').inner_text() == text and boxes(page) == idle
        assert page.locator('#status-label').inner_text() == 'Ready to help'
        assert page.locator('#progress-chip').count() == 0
        for item in value['running'] + value['failed']:
            assert item['step'] not in page.locator('#view-chat').inner_text()
        if value['running']:
            shot(page, 'chat-composer-' + value['running'][0]['key'])


@pytest.mark.parametrize('width,height', [(1200, 900), (393, 851)])
def test_the_tab_reads_as_plain_words_in_every_state(page, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    holder = {'activity': IDLE}
    inject(page, holder)
    refreshed(page)
    tab, number = page.locator('.tabs [data-view=tasks]'), page.locator('#task-count')
    assert tab.evaluate('n=>n.innerText') == 'Tasks' and tab.get_attribute('aria-label') == 'Tasks'
    show(page, holder, activity(line('Working'), queued=2))
    assert tab.evaluate('n=>n.innerText') == 'Tasks 3'
    look = '''node=>{const pick=s=>[s.fontFamily,s.fontSize,s.fontWeight,s.color,s.lineHeight,s.letterSpacing];
      const s=getComputedStyle(node),p=getComputedStyle(node.parentElement);
      const space=document.createRange();space.setStart(node.previousSibling,5);space.setEnd(node.previousSibling,6);
      const probe=document.createElement('span');probe.textContent='a a';node.parentElement.append(probe);
      const range=document.createRange();range.setStart(probe.firstChild,1);range.setEnd(probe.firstChild,2);
      const normal=range.getBoundingClientRect().width,actual=node.getBoundingClientRect().left-space.getBoundingClientRect().left;
      probe.remove();
      return {same:JSON.stringify(pick(s))===JSON.stringify(pick(p)),background:s.backgroundColor,border:s.borderWidth,
        padding:s.padding,margin:s.margin,before:getComputedStyle(node,'::before').content,gap:Math.abs(actual-normal)<0.1,color:s.color};}'''
    plain = {'same': True, 'background': 'rgba(0, 0, 0, 0)', 'border': '0px', 'padding': '0px', 'margin': '0px',
             'before': 'none', 'gap': True}
    colors = []
    page.mouse.move(0, height - 1)
    for state in ('inactive', 'hover', 'active'):
        if state == 'hover':
            tab.hover()
        elif state == 'active':
            tab.click()
        found = number.evaluate(look)
        colors.append(found.pop('color'))
        assert found == plain, state
    assert colors[0] != colors[2]  # the word's own active colour, and the number follows it
    assert number.get_attribute('title') == '1 ongoing, 2 in line · All Projects'
    assert tab.get_attribute('aria-label') == 'Tasks · 1 ongoing, 2 in line · All Projects'
    show(page, holder, IDLE)
    assert tab.evaluate('n=>n.innerText') == 'Tasks' and number.is_hidden()


@pytest.mark.parametrize('width,height', [(1200, 900), (393, 851)])
def test_running_now_lines_update_in_place_and_leave_when_done(page, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    holder = {'activity': IDLE}
    inject(page, holder)
    page.locator('.tabs [data-view=tasks]').click()
    refreshed(page)
    panel, lines = page.locator('#activity'), page.locator('#activity-lines li')
    expect(panel).to_be_hidden()
    expect(page.locator('#task-list')).to_have_text('Nothing running or scheduled.')
    shot(page, 'tasks-nothing')
    show(page, holder, activity(line('Running checks'), line('Working', 'Host agent', 'host-1', 2)))
    expect(panel.locator('h3')).to_have_text('Running now')
    expect(lines).to_have_text(['Fix login page · Running checks · 6 min', 'Host agent · Working · 2 min'])
    expect(page.locator('#task-list')).to_have_text('')  # never "nothing running" under a running line
    page.evaluate("()=>{window.row=$('activity-lines').firstElementChild;}")
    show(page, holder, activity(line('Merging'), line('Possibly stuck', 'Host agent', 'host-1', 130)))
    expect(lines).to_have_text(['Fix login page · Merging · 6 min', 'Host agent · Possibly stuck · 2 h 10 min'])
    assert page.evaluate("()=>row.isConnected&&row===$('activity-lines').firstElementChild")
    failed = line('Failed', 'Host agent', 'host-1', 3, reason='The disk is full')
    show(page, holder, activity(failed=[failed]))
    expect(panel).to_be_hidden()
    expect(page.locator('#activity-failed li')).to_have_text('Host agent · Failed · 3 min agoThe disk is full')
    expect(page.locator('#task-count')).to_be_hidden()
    assert 'host agent failed' in page.locator('.tabs [data-view=tasks]').get_attribute('aria-label')
    shot(page, 'tasks-host-failed')
    show(page, holder, activity(line('x' * 300, 'y' * 300)))
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    show(page, holder, IDLE)
    expect(panel).to_be_hidden()
    expect(page.locator('#activity-failed')).to_be_hidden()
    assert lines.count() == 0


def test_old_activity_is_never_shown_as_live_when_updates_stop(page):
    # The 90-second timer is fired by hand; the page's other timers keep running.
    page.evaluate('''()=>{const real=window.setTimeout;window.stale=[];
      window.setTimeout=(run,ms,...rest)=>{if(ms===ACTIVITY_STALE_MS)stale.push(run);return real(run,ms,...rest);};}''')
    assert page.evaluate('()=>ACTIVITY_STALE_MS') == 90000
    holder = {'activity': activity(line('Merging'), queued=1)}
    inject(page, holder)
    refreshed(page)
    page.locator('.tabs [data-view=tasks]').click()
    expect(page.locator('#task-count')).to_have_text('2')
    holder['down'] = True
    page.wait_for_function('()=>!$("connection-status").hidden')
    armed = page.evaluate('()=>stale.length')
    page.evaluate('()=>refresh().catch(()=>{})')
    assert page.evaluate('()=>stale.length') == armed  # a failed update never counts as a fresh one
    expect(page.locator('#task-count')).to_have_text('2')  # a short outage changes nothing
    page.evaluate('()=>stale.at(-1)()')
    expect(page.locator('#task-count')).to_be_hidden()
    expect(page.locator('#activity')).to_be_hidden()
    expect(page.locator('#activity-stale')).to_be_visible()
    expect(page.locator('#task-list')).to_have_text('')  # nor claimed to be idle
    assert page.locator('.tabs [data-view=tasks]').get_attribute('aria-label') == 'Tasks · not updated'
    holder['down'] = False
    refreshed(page)
    expect(page.locator('#task-count')).to_have_text('2')
    expect(page.locator('#activity-stale')).to_be_hidden()


def test_switching_project_clears_the_previous_projects_activity(page):
    holder = {'activity': activity(line('Running checks'))}
    inject(page, holder)
    refreshed(page)
    expect(page.locator('#task-count')).to_have_text('1')
    holder['activity'] = IDLE
    page.evaluate('()=>selectProject(null)')
    expect(page.locator('#task-count')).to_be_hidden()
    assert page.locator('#activity-lines li').count() == 0


def test_the_number_stays_beside_the_georgian_word(page):
    holder = {'activity': activity(line('Merging'), queued=2)}
    inject(page, holder)
    page.evaluate("()=>{localStorage.setItem('linko-language','ka');setupInstanceUi(true);}")
    try:
        refreshed(page)
        tab = page.locator('.tabs [data-view=tasks]')
        expect(tab).to_have_text('ამოცანები 3')
        tab.click()
        expect(page.locator('#activity h3')).to_have_text('ახლა სრულდება')
        expect(page.locator('#activity-lines li')).to_have_text('Fix login page · ერთიანდება · 6 min')
        show(page, holder, IDLE)
        assert tab.evaluate('n=>n.innerText') == 'ამოცანები'
    finally:
        page.evaluate("()=>localStorage.removeItem('linko-language')")


@pytest.mark.parametrize('width,height', [(1200, 900), (393, 851)])
def test_a_deploy_and_a_host_request_come_from_the_saved_files_and_survive_reload(page, browser_context, width, height):
    _, _, root = browser_context
    page.set_viewport_size({'width': width, 'height': height})
    deploy, requests = root / 'data/deploy', root / 'data/repair/requests'
    for folder in (deploy, requests):
        folder.mkdir(parents=True, exist_ok=True)
    request = {'id': 'browser1', 'project_id': None, 'task_id': None, 'requested_at': time.time() - 190}
    receipt = {'id': 'h1', 'status': 'running', 'attempts': 1, 'provider': 'claude', 'conversation_id': 'gone',
               'instructions': 'apt-get install qemu', 'started_at': time.time() - 125, 'updated_at': time.time()}
    lines = page.locator('#activity-lines li')

    def reopen():
        page.reload()
        page.wait_for_function('()=>state.ready&&!!state.history')
        page.locator('.tabs [data-view=tasks]').click()

    try:
        (deploy / 'request.json').write_text(json.dumps(request))
        (deploy / 'state.json').write_text(json.dumps({'id': 'browser1', 'phase': 'testing', 'at': time.time()}))
        reopen()
        expect(lines).to_have_text('Deploy · Running tests · 3 min')
        expect(page.locator('#task-count')).to_have_text('1')
        shot(page, 'tasks-deploy')
        (deploy / 'state.json').write_text(json.dumps({'id': 'browser1', 'phase': 'verifying', 'at': time.time()}))
        refreshed(page)
        expect(lines).to_have_text('Deploy · Health check · 3 min')
        (deploy / 'request.json').unlink()
        (requests / 'h1.json').write_text(json.dumps(receipt))
        reopen()
        expect(lines).to_have_text('Host agent · Working · 2 min')
        expect(page.locator('#task-count')).to_have_text('1')
        shot(page, 'tasks-host-working')
        (requests / 'h1.json').write_text(json.dumps({**receipt, 'status': 'failed', 'error': 'RESULT: FAILED - no space left'}))
        refreshed(page)
        expect(page.locator('#activity-failed')).to_contain_text('no space left')
        expect(page.locator('#task-count')).to_be_hidden()
        (requests / 'h1.json').write_text(json.dumps({**receipt, 'status': 'succeeded'}))
        refreshed(page)
        expect(page.locator('#activity-failed')).to_be_hidden()
        expect(page.locator('#activity')).to_be_hidden()
    finally:
        for path in (deploy / 'request.json', deploy / 'state.json', requests / 'h1.json'):
            path.unlink(missing_ok=True)
