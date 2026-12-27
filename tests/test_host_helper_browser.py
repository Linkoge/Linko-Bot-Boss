"""Real Chromium: an outdated host helper warns above the chat, and otherwise nothing takes room there."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import json

from playwright.sync_api import expect
from test_model_picker_browser import browser_context, page, server  # noqa: F401


def test_only_an_outdated_helper_shows_a_notice(page):
    helper = {'installed': True, 'outdated': False}

    def portfolio(route):
        response = route.fetch()
        route.fulfill(response=response, body=json.dumps({**response.json(), 'host_helper': helper}))
    page.route('**/api/portfolio*', portfolio)
    box = page.locator('#host-notices')
    page.evaluate('()=>refresh()')
    expect(box.locator('> *')).to_have_count(0)
    assert box.evaluate('b=>b.getBoundingClientRect().height') == 0
    helper |= {'outdated': True, 'install_command': 'sudo python3 /x/scripts/host_helper.py install'}
    page.evaluate('()=>refresh()')
    expect(box.locator('.host-helper-outdated')).to_contain_text('Host helper outdated')
    expect(box.locator('code')).to_have_text('sudo python3 /x/scripts/host_helper.py install')
    page.evaluate('()=>{state.restricted=true;renderQuestions();}')
    expect(box.locator('> *')).to_have_count(0)
