"""Real Chromium: a host helper card shows its plain line in its own chat, Approve posts the decision, outdated warns; and what
every approval card does: minimize, shrink after the decision, and close."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json
import re
import sqlite3
import time

import pytest
from playwright.sync_api import expect
from test_model_picker_browser import browser_context, page, server  # noqa: F401


def card(conversation, **extra):
    return {'id': 'h1', 'action': 'remove_leaked_overlay', 'args': {'target': '.git'}, 'conversation_id': conversation,
            'description': "Unmount a leftover instance overlay that hides Bot Boss's real .git folder",
            'status': 'pending', 'created_at': 1, 'source': 'manager', **extra}


def inject(page, holder):
    def portfolio(route):
        response = route.fetch()
        body = response.json()
        body['host_actions'], body['host_helper'] = holder['cards'], holder['helper']
        route.fulfill(response=response, body=json.dumps(body))

    def decision(route):
        holder['decisions'].append(json.loads(route.request.post_data))
        holder['cards'] = [{**c, 'status': 'done', 'finished_at': 9e9} for c in holder['cards']]
        route.fulfill(status=200, content_type='application/json', body=json.dumps(holder['cards'][0]))
    page.route('**/api/portfolio*', portfolio)
    page.route('**/api/host-helper/actions/*/decision', decision)


def test_card_approve_and_outdated_notice(page):
    current = page.evaluate('()=>state.history.conversation.id')
    holder = {'cards': [card('elsewhere')], 'helper': {'installed': True, 'outdated': False}, 'decisions': []}
    inject(page, holder)
    page.evaluate('()=>refresh()')
    page.wait_for_function("()=>state.portfolio.host_actions?.length===1")
    assert page.locator('#host-actions .host-action').count() == 0  # another chat's card stays there
    holder['cards'] = [card(current)]
    page.evaluate('()=>refresh()')
    box = page.locator('#host-actions .host-action')
    box.wait_for(state='visible')
    assert "hides Bot Boss's real .git folder" in box.inner_text() and 'Waiting for your approval' in box.inner_text()
    assert 'umount' not in box.inner_text()
    box.get_by_role('button', name='Approve').click()
    page.wait_for_function("()=>document.querySelector('#host-actions .host-action')?.dataset.status==='done'")
    expect(box.locator('.card-state')).to_have_text('Done')
    assert holder['decisions'] == [{'approve': True}]
    assert box.get_by_role('button', name='Approve').count() == 0
    holder['helper'] = {'installed': True, 'outdated': True, 'install_command': 'sudo python3 /x/scripts/host_helper.py install'}
    page.evaluate('()=>refresh()')
    page.wait_for_function("()=>!!document.querySelector('#host-actions .host-helper-outdated')")
    assert 'Host helper outdated' in page.locator('#host-actions .host-helper-outdated').inner_text()
    page.evaluate('()=>{state.restricted=true;renderQuestions();}')
    assert page.locator('#host-actions > *').count() == 0


@pytest.fixture
def saved(browser_context, page):
    """Puts real cards into the disposable application's database."""
    keys, path = [], browser_context[2] / 'data/manager.sqlite3'
    conversation = page.evaluate('()=>state.history.conversation.id')

    def save(kind, card_id, status, **extra):
        row = {'id': card_id, 'conversation_id': conversation, 'description': f'Restart {card_id}', 'status': status,
               'created_at': time.time(), 'source': 'manager', 'action': 'restart_service', 'tool': 'machine_shell',
               'args': {'command': 'exit 3'}, 'op': 'x', 'risk': None, 'categories': [], **extra}
        with sqlite3.connect(path, timeout=20) as conn:
            conn.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (f'{kind}:{card_id}', json.dumps(row)))
        keys.append(f'{kind}:{card_id}')
        page.evaluate('()=>refresh()')
        return page.locator(f'#host-actions .host-action[data-id="{card_id}"]')
    yield save
    with sqlite3.connect(path, timeout=20) as conn:
        conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in keys])


@pytest.mark.parametrize('kind', ['host_action', 'machine_action'])
def test_minimize_reopen_while_pending_and_shrink_after_the_press(page, saved, kind):
    card = saved(kind, 'one', 'pending')
    expect(card.get_by_role('button', name='Approve')).to_be_visible()
    minimize = card.get_by_role('button', name='Minimize card: Restart one')
    minimize.focus()
    page.keyboard.press('Enter')
    line = card.get_by_role('button', name='Open card: Restart one. Waits for your approval')
    expect(line).to_be_focused()
    assert card.bounding_box()['height'] < 50
    expect(card.get_by_role('button', name='Approve')).to_have_count(0)  # approving needs the open card
    expect(card.locator('.card-close')).to_have_count(0)
    page.evaluate('()=>refresh()')
    expect(line).to_be_focused()
    page.keyboard.press('Enter')
    expect(card.get_by_role('button', name='Approve')).to_be_visible()

    waiting = []
    page.route('**/decision', lambda route: waiting.append(route))
    card.get_by_role('button', name='Approve').click()
    expect(card.locator('.card-state')).to_have_text('Applying…')  # at once, before the answer
    page.evaluate('()=>refresh()')
    expect(card.locator('.card-state')).to_have_text('Applying…')
    waiting[0].fulfill(status=500, content_type='application/json', body='{"detail":"no answer"}')
    expect(card.get_by_role('button', name='Approve')).to_be_visible()  # not taken: it waits again, open
    page.unroute('**/decision')
    card.get_by_role('button', name='No', exact=True).click()
    expect(card.locator('.card-state')).to_have_text('Declined')


def test_failures_stay_until_closed_and_closing_survives_polling_and_reload(page, saved):
    now = time.time()
    failed = saved('host_action', 'failed', 'failed', finished_at=now - 3000, error='unit not found')
    page.evaluate('()=>{const now=Date.now;Date.now=()=>now()+86400000;renderHostActions();}')  # a day later
    done = saved('machine_action', 'done', 'done', finished_at=now - 3000)
    expect(done).to_have_count(0)  # successes keep one hour
    expect(failed.locator('.card-state')).to_have_text('Failed')
    failed.locator('.card-open').click()
    expect(failed).to_contain_text('unit not found')
    failed.locator('.card-minimize').click()
    failed.get_by_role('button', name=re.compile('^Remove this card from the chat')).click()
    expect(failed).to_have_count(0)
    page.wait_for_function("()=>refresh().then(()=>!state.portfolio.host_actions.some(c=>c.id==='failed'))")
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    expect(done).to_have_count(1)
    expect(failed).to_have_count(0)
    # a waiting card cannot be hidden, whatever the page asks
    saved('host_action', 'waits', 'pending')
    assert page.evaluate("()=>api('/api/cards/waits/hide',{method:'POST'}).then(()=>'hidden',e=>e.message)") == 'This card is still open'
