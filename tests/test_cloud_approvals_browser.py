"""Real Chromium with its virtual authenticator: Tailscale and Cloudflare cards, the switch, "Require passkey" and the passkeys as
the owner sees them. The service requires a passkey here unless a test switches that off.

The app and the root service (tests/test_cloud_approvals.py) run in this process with disposable data and fake APIs. The page is
opened at http://localhost, where browsers allow passkeys without https.
"""
import asyncio
import json
import re
import socket
import threading
import time

import pytest
import uvicorn
from fake_cloud import Authenticator
from fake_codex import FakeServer
from playwright.sync_api import expect, sync_playwright
from test_cloud_approvals import box, cloud_install, nothing_installed  # noqa: F401 -- fixtures
from test_cloud_approver import ACL, RECORD, ZONE, approver

from ai_manager import cloud_approvals
from ai_manager.cloud_approvals import Approvals
from ai_manager.config import Settings
from ai_manager.web import create_app

APPROVE = re.compile('^(Approve|Do it)$')  # `Do it` where the service names a drawback, as on every card
SSL = {'zone_id': ZONE, 'setting': 'ssl', 'value': 'full'}
LONG_ACL = ACL.replace('  "acls": [', '  "acls": [\n' + '\n'.join(
    f'    {{"action": "accept", "src": ["alice@example.com"], "dst": ["tag:server:{port}"]}}, // a line that is much too long for a phone screen' for port in range(100, 140)))


class GroupManager(FakeServer):
    """Exercise the installed manager tool through the actual chat job and its owner origin."""

    async def thread(self, cwd, instructions, thread_id=None, model=None, dynamic_tools=None):
        self.threads = getattr(self, 'threads', 0) + (not thread_id)
        return thread_id or f'thread-{self.threads}'

    async def request(self, method, params, timeout=30):
        if method != 'turn/start':
            return await super().request(method, params, timeout)
        thread, prompt = params['threadId'], params['input'][0]['text']
        self.prompts.append(prompt)

        async def ask():
            try:
                if thread not in self.tool_handlers:  # the call about a waiting card has no tools
                    about = json.loads(prompt)
                    raise ValueError(f'It has {len(about["card"]["steps"])} steps.' if '?' in about['owner_message'] else 'LATER')
                if 'Connect Atlas' not in json.loads(prompt)['message']:
                    raise ValueError('Usual answer')
                result = await self.tool_handlers[thread]({
                    'tool': 'manager_action', 'arguments': {'action': 'cloud', 'cloud': {'op': 'group', 'recipe': 'atlas'}}})
                text = 'Group result ' + result['status']
            except Exception as error:
                text = str(error)
            self.queues[thread].put_nowait({'method': 'item/agentMessage/delta', 'params': {'delta': text}})
            self.queues[thread].put_nowait({'method': 'turn/completed', 'params': {'turn': {'id': 'test', 'status': 'completed'}}})

        asyncio.create_task(ask())
        return {'turn': {'id': 'test'}}


class Owner:
    """The signed-in owner's page and the service behind it."""

    def __init__(self, page, service_box, app, url):
        self.page, self.box, self.db, self.url = page, service_box, app.state.db, url
        self.approvals = Approvals(self.db)
        self.cdp = page.context.new_cdp_session(page)
        self.cdp.send('WebAuthn.enable')
        self.device = self.cdp.send('WebAuthn.addVirtualAuthenticator', {'options': {
            'protocol': 'ctap2', 'transport': 'internal', 'hasResidentKey': True, 'hasUserVerification': True, 'isUserVerified': True,
            'automaticPresenceSimulation': True}})['authenticatorId']

    def verified(self, value):
        """False: the owner's fingerprint is not accepted, so the prompt ends without a signature."""
        self.cdp.send('WebAuthn.setUserVerified', {'authenticatorId': self.device, 'isUserVerified': value})

    def propose(self, operation, args, **kwargs):
        conversation = self.page.evaluate('()=>state.history.conversation.id')
        card = self.approvals.propose(operation, args, conversation, **kwargs)
        self.page.evaluate('()=>refresh()')
        return self.card(card['id'])

    def card(self, card_id):
        return self.page.locator(f'#host-actions .host-action[data-id="{card_id}"]')

    def opened(self, card):
        """The same card after a tap on its line."""
        expect(card).to_have_class(re.compile('card-line'))
        card.locator('.card-open').click()
        expect(card.locator('.card-minimize')).to_be_focused()
        return card

    def group(self):
        self.page.evaluate("""()=>api('/api/chat',{method:'POST',body:JSON.stringify({
            project_id:state.project,conversation_id:state.history.conversation.id,content:'Connect Atlas to Tailscale'})})
            .then(()=>loadHistory())""")
        pending = self.page.locator('#host-actions .cloud-action[data-status=pending]')
        expect(pending).to_be_visible(timeout=10000)
        return self.card(pending.get_attribute('data-id'))

    def settings(self):
        self.page.evaluate("()=>showView('settings')")
        expect(self.page.locator('#cloud-panel')).to_be_visible()

    def count_prompts(self):
        """window.prompts: how often the page asked for a passkey."""
        self.page.evaluate("""()=>{const get=navigator.credentials.get.bind(navigator.credentials);window.prompts=0;
            navigator.credentials.get=options=>{window.prompts++;return get(options);};}""")

    def prompts(self):
        return self.page.evaluate('()=>window.prompts')

    def fits(self):
        """Nothing is cut off or pushes the page sideways."""
        return self.page.evaluate('()=>document.documentElement.scrollWidth<=innerWidth')

    def enrol(self, label='phone'):
        """The owner at the terminal in one thread, the web page in this one."""
        out, asked, answer = [], [], threading.Event()

        def ask(text):
            asked.append(text)
            answer.wait(30)
            return 'yes'

        def terminal():
            try:
                approver.enrol(self.box.paths, label, ask=ask, tty=lambda: True, output=out.append, wait=lambda _: time.sleep(0.05),
                               now=lambda: self.box.time)
            except BaseException as exc:
                out.append(repr(exc))
        thread = threading.Thread(target=terminal, daemon=True)
        thread.start()
        button = self.page.get_by_role('button', name='Add passkey')
        expect(button).to_be_enabled()
        button.click()
        shown = self.page.locator('#cloud-passkey-note .cloud-fingerprint')
        expect(shown).to_be_visible()
        fingerprint = shown.inner_text()
        waiting = self.page.locator('#cloud-passkeys').inner_text()
        while not asked and thread.is_alive():
            time.sleep(0.02)
        assert fingerprint in '\n'.join([*out, *asked]), out  # the same one in the terminal
        answer.set()
        thread.join(30)
        assert not thread.is_alive()
        return fingerprint, waiting


@pytest.fixture
def owner(tmp_path, box):  # noqa: F811
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://localhost:{port}'
    # `install` accepts only https; a test page is http on localhost. Nobody is enrolled yet.
    box.paths.config.write_text(json.dumps({**json.loads(box.paths.config.read_text()), 'origin': url, 'rp_id': 'localhost'}))
    box.paths.passkeys.write_text('[]')
    box.server.close()
    box.time = int(time.time())
    box.start()
    box.listen()
    (tmp_path / 'projects/sysadmin').mkdir(parents=True)
    settings = Settings(data_dir=tmp_path / 'webdata', project_roots=(tmp_path / 'projects',), secure_cookie=False)
    app = create_app(settings, GroupManager(settings))
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error'))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_context(viewport={'width': 1280, 'height': 900}).new_page()
            page.set_default_timeout(10000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(url)
            page.locator('#username').fill('owner')
            page.locator('#password').fill('disposable-browser-password')
            page.locator('#setup-token').fill((settings.data_dir / 'setup-token').read_text())
            page.locator('#login-button').click()
            page.wait_for_function('()=>state.ready&&!!state.history')
            page.evaluate("async path=>{const p=await api('/api/projects',{method:'POST',body:JSON.stringify({path})});await refresh();await selectProject(p.id);}",
                          str(tmp_path / 'projects/sysadmin'))
            page.wait_for_function('()=>!!state.project&&!!state.history')
            yield Owner(page, box, app, url)
            assert errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(15)


def test_switch_and_passkey_enrolment(owner):
    page = owner.page
    owner.settings()
    switch, note = page.locator('#cloud-switch'), page.locator('#cloud-passkey-note')
    expect(page.locator('#cloud-problem')).to_contain_text('sudo linko-cloud-approver enrol')  # no passkey yet: the next step
    expect(page.get_by_role('button', name='Add passkey')).to_be_disabled()  # only while the terminal waits
    expect(note).to_contain_text('sudo linko-cloud-approver enrol')
    assert 'phone' in page.locator('#cloud-panel').inner_text()
    project = page.evaluate('()=>state.project')
    expect(switch).not_to_be_checked()
    switch.check()
    page.wait_for_function('()=>!cloudPanel.busy&&cloudPanel.state.enabled')
    assert cloud_approvals.enabled(owner.db, project)
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.evaluate('id=>selectProject(id)', project)
    owner.settings()
    expect(switch).to_be_checked()

    fingerprint, before = owner.enrol('my phone')
    assert 'None yet' in before and fingerprint not in before  # it does not count until the terminal said yes
    expect(page.locator('#cloud-passkeys')).to_contain_text('my phone')
    expect(page.locator('#cloud-passkeys')).to_contain_text(fingerprint)
    expect(page.locator('#cloud-problem')).to_be_hidden()
    assert page.locator('#cloud-panel button').count() == 1  # nothing here removes a passkey
    for width in (320, 393, 1280):
        page.set_viewport_size({'width': width, 'height': 851})
        assert owner.fits(), width
    switch.uncheck()
    page.wait_for_function('()=>!cloudPanel.busy&&!cloudPanel.state.enabled')
    assert not cloud_approvals.enabled(owner.db, project)


def test_approve_cancel_expiry_prepare_again_and_undo(owner):
    page, cloud = owner.page, owner.box.cloud
    owner.settings()
    owner.enrol()
    page.evaluate("()=>showView('chat')")
    ssl = f'/zones/{ZONE}/settings/ssl'

    # a prompt that is cancelled or not confirmed leaves the card waiting
    card = owner.propose('cloudflare_set_zone_setting', SSL, warnings=['The message has <b>markup</b>'])
    expect(card).to_contain_text('Waiting for your approval until')
    expect(card.locator('.card-warning')).to_have_text('The message has <b>markup</b>')  # text, never markup
    expect(card).to_contain_text('Can be undone')
    assert '"strict" to "full"' in card.inner_text() and '+  "ssl": "full"' in card.locator('pre').inner_text()
    owner.verified(False)
    card.get_by_role('button', name=APPROVE).click()
    expect(page.locator('#notice')).to_contain_text('The card still waits')
    expect(card).to_have_attribute('data-status', 'pending')
    assert cloud.writes == []

    # confirmed: made once, then Undo is a card of its own that needs the passkey again
    owner.verified(True)
    card.get_by_role('button', name=APPROVE).click()
    expect(card).to_have_attribute('data-status', 'done')
    assert cloud.store[ssl]['value'] == 'full' and len(cloud.writes) == 1
    expect(card).to_have_class(re.compile('card-line'))  # it shrank by itself
    owner.opened(card).get_by_role('button', name='Undo').click()
    back = page.locator('#host-actions .host-action[data-status=pending]')
    expect(back).to_contain_text('"full" to "strict"')
    assert cloud.store[ssl]['value'] == 'full'
    back.get_by_role('button', name=APPROVE).click()
    expect(page.locator('#host-actions .host-action[data-status=pending]')).to_have_count(0)
    expect(card).to_contain_text('undone later')  # still open, as the owner left it
    assert cloud.store[ssl]['value'] == 'strict' and len(cloud.writes) == 2

    # expired: no Approve, and "Prepare it again" reads the live state into a new card
    record = f'/zones/{ZONE}/dns_records/{RECORD}'
    old = owner.propose('cloudflare_update_dns_record', {'zone_id': ZONE, 'record_id': RECORD, 'content': '192.0.2.77'})
    expect(old).to_have_attribute('data-status', 'pending')
    owner.box.time += 601
    page.evaluate('()=>refresh()')
    expect(old).to_have_attribute('data-status', 'expired')
    assert owner.opened(old).get_by_role('button').all_inner_texts() == ['–', 'Prepare it again']
    cloud.store[record]['content'] = '192.0.2.50'
    old.get_by_role('button', name='Prepare it again').click()
    fresh = page.locator('#host-actions .host-action[data-status=pending]')
    expect(fresh.locator('pre')).to_contain_text('192.0.2.50')
    expect(old.get_by_role('button')).to_have_count(1)  # only the minimize button

    # changed since it was shown: nothing is applied, prepare again; No needs no passkey
    cloud.store[record]['content'] = '192.0.2.51'
    owner.verified(True)
    fresh_id = fresh.get_attribute('data-id')
    fresh.get_by_role('button', name=APPROVE).click()
    expect(owner.card(fresh_id).locator('.card-state')).to_have_text('Not applied')
    expect(owner.opened(owner.card(fresh_id))).to_contain_text('it changed since this card was shown')
    owner.card(fresh_id).get_by_role('button', name='Prepare it again').click()
    last = page.locator('#host-actions .host-action[data-status=pending]')
    expect(last.locator('pre')).to_contain_text('192.0.2.51')
    last_id = last.get_attribute('data-id')
    owner.verified(False)
    last.get_by_role('button', name='No', exact=True).click()
    expect(owner.card(last_id)).to_contain_text('Declined')
    assert len(cloud.writes) == 2

    # an unknown outcome never offers to try again
    owner.verified(True)
    cloud.answer[('DELETE', record)] = approver.cloud.Offline()
    lost = owner.propose('cloudflare_delete_dns_record', {'zone_id': ZONE, 'record_id': RECORD})
    lost.get_by_role('button', name=APPROVE).click()
    expect(lost).to_have_attribute('data-status', 'unknown')
    expect(lost).to_contain_text('Outcome unknown')
    expect(owner.opened(lost).get_by_role('button')).to_have_count(1)  # only the minimize button


def test_long_changes_scroll_inside_the_card_and_foreign_passkeys_do_not_count(owner, tmp_path):
    page = owner.page
    owner.enrol_software = Authenticator(tmp_path, owner.url, 'localhost')
    owner.settings()
    owner.enrol()
    page.evaluate("()=>showView('chat')")
    card = owner.propose('tailscale_set_policy', {'policy': LONG_ACL})
    diff = card.locator('pre')
    for width in (320, 393, 1280):
        page.set_viewport_size({'width': width, 'height': 851})
        expect(card).to_be_visible()
        inner = diff.evaluate('d=>[d.scrollHeight>d.clientHeight,d.scrollWidth<=d.clientWidth,d.clientHeight<innerHeight*0.7,getComputedStyle(d).overflowY]')
        assert inner == [True, True, True, 'auto'] and owner.fits(), width
    assert diff.text_content().count('too long for a phone screen') == 40 and 'scroll to see all of it' in card.inner_text()
    # the page asks for news every few seconds; the place in the diff stays
    diff.evaluate('d=>{d.scrollTop=200}')
    page.evaluate('()=>refresh()')
    assert diff.evaluate('d=>d.scrollTop') == 200
    # a request from the page without a valid signature runs nothing
    card_id = card.get_attribute('data-id')
    forged = owner.enrol_software.get(owner.approvals.cards()[0]['public_key'])
    answers = page.evaluate('''async([id,forged])=>{const out=[];for(const body of [{approve:true},{approve:true,assertion:forged}]){
      try{await api(`/api/admin/actions/${id}/decision`,{method:'POST',body:JSON.stringify(body)});out.push('ran');}catch(error){out.push(error.message);}}return out;}''',
                            [card_id, forged])
    assert 'passkey' in answers[0] and 'Not approved' in answers[1] and owner.box.cloud.writes == []
    expect(card).to_have_attribute('data-status', 'pending')
    # the service stops: said with the next step, nothing can be approved
    page.evaluate("()=>showView('settings')")
    page.locator('#cloud-switch').check()
    page.wait_for_function('()=>!cloudPanel.busy&&cloudPanel.state.enabled')
    owner.box.server.close()
    page.evaluate("()=>{showView('chat');return refresh();}")
    expect(page.locator('#host-actions .cloud-outdated')).to_contain_text('systemctl')
    expect(card.get_by_role('button', name=APPROVE)).to_be_disabled()


def test_group_in_chat_guides_setup_rejects_and_approves_exact_atlas_plan(owner):
    from test_cloud_approvals import atlas_fixture
    page = owner.page
    atlas_fixture(owner.box)
    project = page.evaluate('()=>state.project')
    cloud_approvals.set_enabled(owner.db, project, True)
    page.evaluate('()=>refresh()')
    page.get_by_role('button', name='Open cloud settings').click()
    panel = page.locator('#cloud-panel')
    expect(panel).to_be_visible()  # drawn once the state has been read
    expect(panel.locator('#cloud-guide')).to_contain_text('Compare the entire fingerprint')
    expect(panel.locator('#cloud-add-passkey')).to_be_disabled()
    assert panel.bounding_box()['y'] >= page.locator('.navigation').bounding_box()['height']
    owner.enrol()
    expect(panel.locator('#cloud-problem')).to_be_hidden()
    page.evaluate("()=>showView('chat')")
    for reject in (True, False):
        page.evaluate("""()=>api('/api/chat',{method:'POST',body:JSON.stringify({
            project_id:state.project,conversation_id:state.history.conversation.id,content:'Connect Atlas to Tailscale'})})""")
        pending = page.locator('#host-actions .cloud-action[data-status=pending]')
        expect(pending).to_be_visible(timeout=10000)
        card = owner.card(pending.get_attribute('data-id'))
        expect(card).to_contain_text('Connect Atlas to Tailscale')
        expect(card).to_contain_text('Single use')
        expect(card).to_contain_text('TCP 8787')
        expect(card.locator('ol li')).to_have_count(4)
        for width in (320, 1280):
            page.set_viewport_size({'width': width, 'height': 900})
            assert owner.fits()
        card.locator('summary').click()
        expect(card.locator('pre')).to_contain_text('tcp:8787')
        expect(card.locator('pre')).to_contain_text('tag:atlas')
        page.evaluate('()=>refresh()')
        expect(card.locator('pre')).to_be_visible()
        card.locator('summary').click()
        if reject:
            card.get_by_role('button', name='Reject').click()
            expect(page.get_by_text('Group result declined', exact=True)).to_be_visible(timeout=10000)
            assert owner.box.cloud.writes == []
            continue
        owner.verified(False)
        card.get_by_role('button', name='Approve all').click()
        expect(page.locator('#notice')).to_contain_text('The card still waits')
        assert owner.box.cloud.writes == []
        owner.verified(True)
        card.get_by_role('button', name='Approve all').click()
        expect(card).to_have_attribute('data-status', 'done')
        expect(owner.opened(card)).to_contain_text('Undo step 1')
        expect(page.get_by_text('Group result done', exact=True)).to_be_visible(timeout=10000)
        assert len(owner.box.cloud.auth_keys) == 1


@pytest.mark.parametrize('width', [1280, 393])
def test_by_default_a_press_approves_without_passkey_or_setup(owner, width):
    from test_cloud_approvals import atlas_fixture
    page, cloud = owner.page, owner.box.cloud
    owner.box.require(False)
    page.set_viewport_size({'width': width, 'height': 851})
    atlas_fixture(owner.box)
    cloud_approvals.set_enabled(owner.db, page.evaluate('()=>state.project'), True)
    page.evaluate('()=>refresh()')
    owner.count_prompts()
    owner.settings()
    panel = page.locator('#cloud-panel')
    expect(panel.locator('#cloud-require')).not_to_be_checked()
    for name in ('problem', 'guide', 'passkeys', 'add-passkey', 'passkey-note'):  # nothing asks for a passkey
        expect(panel.locator(f'#cloud-{name}')).to_be_hidden()
    page.evaluate("()=>showView('chat')")
    expect(page.locator('#host-actions .cloud-outdated')).to_have_count(0)

    card = owner.propose('cloudflare_set_zone_setting', SSL)
    assert 'passkey' not in card.inner_text().lower() and owner.fits()
    card.get_by_role('button', name=APPROVE).click()
    expect(card).to_have_attribute('data-status', 'done')
    owner.opened(card).get_by_role('button', name='Undo').click()
    page.locator('#host-actions .host-action[data-status=pending]').get_by_role('button', name=APPROVE).click()
    expect(card).to_contain_text('undone later')
    assert len(cloud.writes) == 2

    # what is pressed is the plan on the card: another one behind the same card is refused
    card = owner.propose('cloudflare_set_zone_setting', SSL)
    page.evaluate('()=>{state.portfolio.admin_actions.at(-1).digest="0".repeat(64);renderHostActions();}')
    card.get_by_role('button', name=APPROVE).click()
    expect(page.locator('#notice')).to_contain_text('not the change that was shown')
    expect(card).to_have_attribute('data-status', 'pending')
    card.get_by_role('button', name='No', exact=True).click()
    expect(card).to_have_attribute('data-status', 'declined')
    assert len(cloud.writes) == 2

    page.evaluate("""()=>api('/api/chat',{method:'POST',body:JSON.stringify({
        project_id:state.project,conversation_id:state.history.conversation.id,content:'Connect Atlas to Tailscale'})})""")
    group = page.locator('#host-actions .cloud-action[data-status=pending]')
    expect(group).to_be_visible(timeout=10000)
    group.get_by_role('button', name='Approve all').click()
    expect(page.get_by_text('Group result done', exact=True)).to_be_visible(timeout=10000)
    assert len(cloud.auth_keys) == 1 and owner.prompts() == 0


@pytest.mark.parametrize('width', [1280, 393])
def test_require_passkey_is_switched_on_after_enrolment_and_off_only_with_the_passkey(owner, width):
    page, box = owner.page, owner.box  # noqa: F811
    box.require(False)
    page.set_viewport_size({'width': width, 'height': 851})
    owner.count_prompts()
    owner.settings()
    switch, problem = page.locator('#cloud-require'), page.locator('#cloud-problem')
    expect(switch).to_be_enabled()
    expect(switch).not_to_be_checked()
    switch.click()  # no passkey yet: it stays off and says what to do first
    expect(problem).to_contain_text('stays off until a passkey is enrolled')
    expect(problem).to_contain_text('sudo linko-cloud-approver enrol')
    expect(page.locator('#cloud-guide')).to_be_visible()
    expect(switch).not_to_be_checked()
    assert approver.passkey_required(box.paths) is False and owner.fits()
    owner.enrol()
    expect(problem).to_be_hidden()
    expect(page.locator('#cloud-passkey-note')).to_contain_text('Switch on Require passkey')
    expect(switch).not_to_be_checked()
    switch.click()
    expect(switch).to_be_checked()
    page.wait_for_function("()=>!cloudPanel.busy&&cloudPanel.state.passkey_setting==='on'")
    assert approver.passkey_required(box.paths) is True and owner.prompts() == 0

    page.evaluate("()=>showView('chat')")
    card = owner.propose('cloudflare_set_zone_setting', SSL)
    card.get_by_role('button', name=APPROVE).click()
    expect(card).to_have_attribute('data-status', 'done')
    assert owner.prompts() == 1 and len(box.cloud.writes) == 1

    owner.settings()
    owner.verified(False)
    switch.click()
    expect(page.locator('#notice')).to_contain_text('A passkey is still required')
    expect(switch).to_be_checked()
    assert approver.passkey_required(box.paths) is True
    owner.verified(True)
    switch.click()
    expect(switch).not_to_be_checked()
    page.wait_for_function("()=>!cloudPanel.busy&&cloudPanel.state.passkey_setting==='off'")
    assert approver.passkey_required(box.paths) is False and owner.prompts() == 3 and owner.fits()
    expect(page.locator('#cloud-passkeys')).to_contain_text('phone')  # still there for the next time

    box.paths.requirement.write_text('damaged')
    page.evaluate('()=>loadCloud()')
    expect(problem).to_contain_text('sudo linko-cloud-approver passkey-off')
    expect(switch).to_be_disabled()


def test_a_question_about_a_waiting_group_is_answered_while_the_group_waits(owner):
    from test_cloud_approvals import atlas_fixture
    page = owner.page
    owner.box.require(False)
    atlas_fixture(owner.box)
    cloud_approvals.set_enabled(owner.db, page.evaluate('()=>state.project'), True)
    page.evaluate('()=>refresh()')
    card = owner.group()
    card.locator('.card-minimize').click()
    expect(card.locator('.card-state')).to_have_text('Waits for your approval')
    for question in ('What is this card about?', 'Then tidy the notes.'):
        page.locator('#message-input').fill(question)
        page.locator('#send').click()
        expect(page.locator('.message.user').last).to_contain_text(question)
    expect(page.locator('.message.assistant').filter(has_text='It has 4 steps.')).to_be_visible()  # by itself, below the question
    expect(page.locator('.message.assistant').last.locator('.badge')).to_have_text('queued')  # the other one keeps its place
    expect(card).to_have_attribute('data-status', 'pending')
    assert owner.box.cloud.writes == [] and len(owner.box.cloud.auth_keys) == 0
    assert owner.db.one("SELECT count(*) AS n FROM executions WHERE finished_at IS NULL")['n'] == 2
    # the job was still open all the time: the same card can be approved and applied, and then the queue goes on
    owner.opened(card).get_by_role('button', name='Approve all').click()
    expect(card).to_have_attribute('data-status', 'done')
    expect(page.get_by_text('Group result done', exact=True)).to_be_visible(timeout=10000)
    expect(page.get_by_text('Usual answer', exact=True)).to_be_visible(timeout=10000)
    assert len(owner.box.cloud.auth_keys) == 1


@pytest.mark.parametrize('width,height', [(1280, 900), (393, 851), (393, 420)])
def test_cards_leave_half_of_the_chat_and_stay_as_the_owner_put_them(owner, width, height):
    page = owner.page
    owner.box.require(False)
    page.set_viewport_size({'width': width, 'height': height})
    first = owner.propose('tailscale_set_policy', {'policy': LONG_ACL})
    second = owner.propose('cloudflare_set_zone_setting', SSL)
    room = """()=>{const h=id=>document.getElementById(id).getBoundingClientRect(),cards=h('host-actions'),messages=h('messages'),
        form=h('chat-form');return {cards:cards.height,messages:messages.height,inside:form.bottom<=innerHeight+1}}"""
    page.wait_for_function('()=>getComputedStyle(document.getElementById("view-chat")).getPropertyValue("--cards-height")')
    found = page.evaluate(room)
    assert 40 < found['cards'] <= found['messages'] + 60 and found['messages'] >= 40 and found['inside'] and owner.fits(), found
    expect(page.locator('#host-actions')).to_have_class('cards-more')
    # every button can be reached by scrolling the area
    approve = first.get_by_role('button', name=APPROVE)
    approve.scroll_into_view_if_needed()
    assert page.evaluate("""b=>{const r=b.getBoundingClientRect(),a=document.getElementById('host-actions').getBoundingClientRect();
        return r.top>=a.top-1&&r.bottom<=a.bottom+1}""", approve.element_handle())
    # polling changes neither the places nor what is open, also when another card changes and all are drawn again
    second.locator('.card-minimize').click()
    first.locator('pre').evaluate('d=>{d.scrollTop=120}')
    page.evaluate("()=>{document.getElementById('host-actions').scrollTop=30}")
    third = owner.propose('cloudflare_update_dns_record', {'zone_id': ZONE, 'record_id': RECORD, 'content': '192.0.2.77'})
    expect(third).to_have_count(1)
    third.locator('.card-minimize').click()
    page.evaluate("()=>{document.getElementById('host-actions').scrollTop=30;return refresh();}")
    assert first.locator('pre').evaluate('d=>d.scrollTop') == 120
    assert page.evaluate("()=>document.getElementById('host-actions').scrollTop") == 30
    expect(second).to_have_class(re.compile('card-line'))
    expect(first.locator('.card-minimize')).to_have_count(1)
