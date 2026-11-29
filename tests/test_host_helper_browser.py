"""Real Chromium: a host helper card shows its plain line in its own chat, Approve posts the decision, outdated warns."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json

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
    assert holder['decisions'] == [{'approve': True}]
    assert box.get_by_role('button', name='Approve').count() == 0
    holder['helper'] = {'installed': True, 'outdated': True, 'install_command': 'sudo python3 /x/scripts/host_helper.py install'}
    page.evaluate('()=>refresh()')
    page.wait_for_function("()=>!!document.querySelector('#host-actions .host-helper-outdated')")
    assert 'Host helper outdated' in page.locator('#host-actions .host-helper-outdated').inner_text()
    page.evaluate('()=>{state.restricted=true;renderQuestions();}')
    assert page.locator('#host-actions > *').count() == 0
