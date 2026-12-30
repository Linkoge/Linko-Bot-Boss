"""Check every menu and dialog, including those generated on demand."""
# ruff: noqa: F811

import pytest
from playwright.sync_api import expect
from test_chat_open_start_browser import record_context_usage
from test_model_picker_browser import browser_context, page, server  # noqa: F401

from ai_manager.codex import TurnUsage


def test_context_counts(page, browser_context):
    counter = page.locator('#chat-context')
    expect(counter).to_have_text('Unknown')
    chat = page.evaluate('state.history.conversation.id')
    codex = TurnUsage()
    for total, last in [(56000, 56000), (140001, 84001)]:
        report = codex.record({'total': {'inputTokens': total}, 'last': {'inputTokens': last}})
    assert report['turn']['inputTokens'] == 140001
    for usage, expected in [
        (report, '84k tokens'),
        ({'final': True, 'last': {'inputTokens': 130000}, 'managerLast': {'inputTokens': 7654}}, '7654 tokens'),
        ({'final': True, 'last': {'inputTokens': 130000}}, 'Unknown'),
    ]:
        record_context_usage(browser_context, chat, usage)
        page.evaluate('()=>loadHistory()')
        page.locator('#chat-menu-button').click()
        expect(counter).to_have_text(expected)
        page.keyboard.press('Escape')


@pytest.mark.parametrize('width,height', [(390, 844), (1280, 900)])
def test_chat_counter_in_header(page, browser_context, width, height):
    page.set_viewport_size(dict(width=width, height=height))
    chat = page.evaluate('state.history.conversation.id')
    record_context_usage(browser_context, chat, {'last': {'inputTokens': 30000}})
    page.evaluate('()=>loadHistory()')
    page.locator('#chat-menu-button').click()
    counter = page.locator('#chat-context')
    expect(counter).to_have_text('30k tokens')
    title = page.locator('#chat-menu .window-name')
    assert counter.locator('..').get_attribute('class') == 'window-header'
    a, b = counter.bounding_box(), title.bounding_box()
    assert a['x'] + a['width'] <= b['x']
    assert a['y'] < b['y'] + b['height'] and b['y'] < a['y'] + a['height']
    assert page.locator('#chat-menu').evaluate('n=>n.scrollWidth <= n.clientWidth')
    expect(page.locator('#clear-chat')).to_be_visible()
    expect(page.locator('#usage-button')).to_be_visible()


@pytest.mark.parametrize('width,height', [(390, 844), (1280, 900)])
def test_window_headers(page, width, height):
    page.set_viewport_size(dict(width=width, height=height))
    panels = page.get_by_role('dialog', include_hidden=True).or_(page.get_by_role('menu', include_hidden=True))
    ids = panels.evaluate_all('nodes=>nodes.map(n=>n.id)')
    assert set(ids) == set('''project-menu harness-menu chat-menu import-dialog humanizer-dialog machine-menu connections
        connections-confirm connections-stage wiki-page history-reader editor chat-confirm delete-project-dialog stop-dialog schedule-dialog
        access-confirm onboarding-dialog usage-page usage-dialog model-dialog'''.split())

    def check(panel, root, key):
        expect(panel).to_be_visible()
        title = root.locator('.window-name')
        close = root.locator('.window-header button').filter(has_text='×')
        expect(title).to_have_count(1)
        expect(title).to_be_visible()
        assert title.inner_text().strip(), key
        assert title.evaluate('n=>getComputedStyle(n).fontSize') == '13px', key
        expect(close).to_have_count(1)
        # Both at one moment: a centered dialog moves while its content loads.
        a, b = title.evaluate("""(title,close)=>[title,close].map(n=>{
            const {x,y,width,height}=n.getBoundingClientRect();return {x,y,width,height};})""", close.element_handle())
        assert 0 <= a['x'] < a['x'] + a['width'] <= b['x'] + 1 and b['x'] + b['width'] <= width + 1, key
        assert a['y'] < b['y'] + b['height'] and b['y'] < a['y'] + a['height'], key
        close.click()
        expect(panel).to_be_hidden()

    actions = {
        'project-menu': "$('project-menu-button').click()", 'chat-menu': 'openChatMenu()',
        'harness-menu': 'openHarnessMenu()', 'machine-menu': 'openMachineMenu()',
        'usage-dialog': "$('usage-button').click()", 'model-dialog': "$('model-settings-button').click()",
        'humanizer-dialog': "setupHumanizerSheet(true);$('humanizer-button').click()", 'usage-page': 'openUsagePage()',
        'onboarding-dialog': 'openOnboarding()',
        'access-confirm': "confirmDisableAccess('Office')", 'editor': 'createOfflineProject()',
        'connections': "openMachineMenu();enterConnections('list')",
        'connections-confirm': "history.pushState({machineMenu:true,connections:'delete'},'');connectionsConfirm.showModal()",
        'connections-stage': "history.pushState({machineMenu:true,connections:'choose'},'');connectionsStage.showModal()",
    }
    for key in ids:
        panel = page.locator('#' + key)
        if key in actions:
            page.evaluate('()=>{' + actions[key] + '}')
        else:
            panel.evaluate("""p=>{
                const title=p.querySelector('.window-name');
                if(!title.textContent)title.textContent=({'wiki-page':'Project overview','chat-confirm':'Clear this chat?'})[p.id];
                p.showModal();
            }""")
        if key == 'model-dialog':
            page.wait_for_function('()=>modelDialog.open&&!modelOpening')
        if key == 'chat-menu':
            page.mouse.move(0, 0)
        root = panel.frame_locator('iframe') if key == 'usage-page' else panel
        check(panel, root, key)
        if key == 'machine-menu':
            page.wait_for_function('()=>!history.state?.machineMenu')
        if key.startswith('connections'):
            page.wait_for_function('()=>!history.state?.connections')
            if page.locator('#machine-menu').is_visible():
                page.locator('#machine-menu-close').click()
                page.wait_for_function('()=>!history.state?.machineMenu')
    page.route('**/api/attachments/preview', lambda route: route.fulfill(
        content_type='image/png', body=page.request.get(page.url + 'static/icons/pwa-192.png').body()))
    page.evaluate("openShotViewer([{name:'Preview.png',id:'preview'}],0)")
    shot = page.get_by_role('dialog', name='Screenshot viewer')
    check(shot, shot, 'viewer')
    page.evaluate("document.body.classList.add('office');setOfficeSidebar(true)")
    sidebar = page.get_by_role('complementary', name='Chats')
    check(sidebar, sidebar, 'sidebar')
