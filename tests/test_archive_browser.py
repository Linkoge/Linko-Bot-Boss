"""Archive controls round trip through the real UI and a disposable database."""
# ruff: noqa: F811 -- pytest fixtures imported by name
from test_chat_open_start_browser import record_context_usage, seed_history
from test_model_picker_browser import browser_context, page, server  # noqa: F401


def test_archive_part_then_all(page, browser_context):
    seed_history(browser_context)
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===30')
    current = page.evaluate('state.history.conversation.id')
    page.get_by_role('button', name='Chat controls', exact=True).click()
    tick = page.locator('#archive-keep-10')
    tick.click()  # only switches the tick
    assert tick.get_attribute('aria-checked') == 'true' and page.locator('#chat-confirm').is_hidden()
    page.wait_for_function('()=>!keepTicks.saving')
    page.get_by_role('menuitem', name='Archive', exact=True).click()
    assert 'latest 10 messages' in page.locator('#chat-confirm-description').inner_text()
    page.locator('#chat-archive-name').fill('Earlier browser messages')
    page.locator('#chat-confirm-submit').click()
    page.wait_for_function('()=>state.history?.messages.length===10')
    assert page.evaluate('state.history.conversation.id') == current
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===10')
    page.get_by_role('button', name='Chat controls', exact=True).click()
    assert tick.get_attribute('aria-checked') == 'true'  # remembered over the reload
    assert page.locator('#compact-keep-10').get_attribute('aria-checked') == 'false'  # a separate tick
    page.get_by_role('menuitem', name='Archive', exact=True).click()  # 10 messages: nothing to archive
    assert page.locator('#chat-notice').inner_text() == 'This chat has 10 messages or fewer, so nothing was archived.'
    assert page.locator('#chat-confirm').is_hidden() and page.evaluate('state.history.messages.length') == 10
    page.get_by_role('button', name='Chat controls', exact=True).click()
    tick.click()
    page.wait_for_function('()=>!keepTicks.saving')
    page.get_by_role('menuitem', name='Archive', exact=True).click()
    assert page.locator('#chat-confirm-title').inner_text() == 'Archive all?'
    page.locator('#chat-confirm-submit').click()
    page.wait_for_function('()=>state.history?.messages.length===0')
    assert page.evaluate('state.history.conversation.id') != current
    context, url, _ = browser_context
    chats = context.request.get(url + '/api/chat-history').json()['conversations']
    assert sorted(c['message_count'] for c in chats if c['archived_at']) == [10, 145]


def test_clearing_and_restoring_a_chat_ask_only_before_the_trash_is_replaced(page, browser_context):
    seed_history(browser_context)
    record_context_usage(browser_context, page.evaluate('state.history.conversation.id'), {'last': {'inputTokens': 12000}})
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===30')
    assert page.locator('#chat-context').text_content() == 'about 12k tokens'

    def press(name):
        page.get_by_role('button', name='Chat controls', exact=True).click()
        page.get_by_role('menuitem', name=name, exact=True).click()

    press('Clear')
    page.wait_for_function('()=>state.history?.messages.length===0')
    assert page.locator('#chat-context').text_content() == 'Unknown'
    press('Restore Trash')
    page.wait_for_function('()=>state.history?.messages.length===30')
    assert page.locator('#chat-confirm').is_hidden()
    page.evaluate("()=>{state.history.trash={conversation_id:'x'};updateChatActions();}")
    for name, title in (('Clear', 'Clear this chat?'), ('Empty Trash', 'Empty Trash?')):
        press(name)
        assert page.locator('#chat-confirm-title').inner_text() == title
        page.locator('#chat-confirm-cancel').click()
    assert page.evaluate('state.history.messages.length') == 30


def test_with_both_ticked_twenty_stay_and_a_short_chat_is_not_compacted(page, browser_context):
    seed_history(browser_context)
    page.reload()
    page.wait_for_function('()=>state.history?.messages.length===30')

    def press(selector):
        if page.locator('#chat-menu').is_hidden():
            page.get_by_role('button', name='Chat controls', exact=True).click()
        page.locator(selector).click()

    press('#archive-keep-10')
    press('#archive-keep-20')
    press('#archive-chat')
    assert 'latest 20 messages' in page.locator('#chat-confirm-description').inner_text()
    page.locator('#chat-confirm-submit').click()
    page.wait_for_function('()=>state.history?.messages.length===20')
    press('#compact-keep-20')
    press('#compact-chat')
    page.wait_for_function("()=>document.querySelector('#compaction-notice-text').textContent"
                           ".includes('20 messages or fewer, so nothing was compacted')")
    assert page.evaluate('state.history.messages.length') == 20
    for selector in ('#archive-keep-10', '#archive-keep-20', '#compact-keep-20'):
        press(selector)  # leave the shared server unticked
    page.wait_for_function('()=>!keepTicks.saving')
