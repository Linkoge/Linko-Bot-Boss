"""Real Chromium: the ONE Autonomy select (Ask / Finish request / Full) with its compact options, and the tiny
Settings > Autopilot panel. Not set up: Full is disabled "(not set up)" with "Full needs setup · Set up", whose link opens
the panel with its one copyable command. Main: Full disabled "(VM only)", limits are numbers only. Set up on a VM
(role vm, config lock + a fake sudo that succeeds): Full with jobs/day and tokens/day ("no limit" allowed) and Machine
access right under it, the harness icon green; leaving Full stops Autopilot. An instance shows none of it."""
import os

import pytest
from test_office_chats_browser import served, sign_in


def machine_env(tmp_path, set_up):
    """A fake `sudo` first on PATH makes the OS lock deterministic; set_up adds the config lock too."""
    fake = tmp_path / 'fakebin'
    fake.mkdir()
    sudo = fake / 'sudo'
    sudo.write_text(f'#!/bin/sh\nexit {0 if set_up else 1}\n')
    sudo.chmod(0o755)
    return {'PATH': f"{fake}:{os.environ.get('PATH', '')}", 'AI_MANAGER_ENV_FILE': str(tmp_path / 'linko.env'),
           'AI_MANAGER_AUTOPILOT': 'full' if set_up else '', 'AI_MANAGER_MACHINE_ROLE': ''}


def open_menu(page):
    page.locator('#harness-button').click()
    page.wait_for_function("()=>!$('harness-menu').hidden&&harnessMenu.data&&!$('autonomy-options').hidden")


def choose(page, level):
    page.locator('#harness-autonomy').select_option(level)
    page.wait_for_function("(level)=>harnessMenu.data.autonomy===level&&!harnessMenu.saving", arg=level)


def set_limit(page, field, value):
    page.locator(f'#autonomy-{field}').fill(value)
    page.locator(f'#autonomy-{field}').press('Enter')
    page.wait_for_function("()=>/^(Saved|Not saved)/.test($('harness-status').textContent)")
    return page.locator('#harness-status').inner_text()


@pytest.mark.parametrize('mode', ['not-set-up', 'main', 'set-up', 'instance'])
def test_one_autonomy_select_with_compact_options(tmp_path, mode):
    office = mode == 'instance'
    env = machine_env(tmp_path, mode in ('set-up', 'main'))
    env['AI_MANAGER_MACHINE_ROLE'] = {'main': 'main', 'set-up': 'vm'}.get(mode, '')
    with served(tmp_path, office=office, extra_env=env) as (browser, url):
        context = browser.new_context(viewport={'width': 1200, 'height': 900},
                                      permissions=['clipboard-read', 'clipboard-write'])
        page = context.new_page()
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sign_in(page, url, tmp_path)
        assert page.locator('#autopilot-badge').count() == 0 and page.locator('#autopilot-toggle').count() == 0
        if office:
            assert not page.locator('#harness-button').is_visible()
            assert page.evaluate("()=>$('autonomy-options').hidden")
            page.locator('#office-settings').click()
            page.wait_for_function("()=>!$('view-settings').hidden")
            assert not page.locator('#autopilot-panel').is_visible()
            assert not errors
            return
        open_menu(page)
        full = page.locator('#harness-autonomy option[value=full]')
        if mode != 'set-up':
            assert full.is_disabled()
            assert full.inner_text() == ('Full (VM only)' if mode == 'main' else 'Full (not set up)')
            assert page.locator('#harness-autonomy').input_value() == 'finish_request'
            assert page.locator('#autonomy-tokens').is_hidden()
            assert page.locator('#harness-button').get_attribute('data-autopilot') == 'off'
            assert set_limit(page, 'jobs', 'no limit').startswith('Not saved')  # Main safety: numbers only
            assert set_limit(page, 'jobs', '4') == 'Saved.'
            page.wait_for_function("()=>harnessMenu.data.machine.limits.finish_request.jobs===4")
        if mode == 'main':
            assert page.locator('#autopilot-setup-hint').is_hidden()
            assert not errors
            return
        if mode == 'not-set-up':
            assert page.locator('#autopilot-setup-hint').inner_text() == 'Full needs setup · Set up'
            page.locator('#autopilot-setup-link').click()
            page.wait_for_function("()=>!$('view-settings').hidden&&autopilot.data!==null")
            assert page.locator('#harness-menu').is_hidden()
            assert page.locator('#autopilot-state').inner_text() == 'Set up: no · off'
            command = page.locator('#autopilot-setup-command').inner_text()
            assert command.startswith('sudo bash /') and '/scripts/autopilot_setup.sh --user ' in command
            page.locator('#autopilot-panel [data-copy=autopilot-setup-command]').click()
            page.wait_for_function("()=>document.querySelector('[data-copy=autopilot-setup-command]').textContent==='Copied'")
            assert page.evaluate("()=>navigator.clipboard.readText()") == command
            assert page.locator('#autopilot-details').get_attribute('href') == '/api/autopilot/docs'
            assert 'No goals yet' in page.locator('#autopilot-goals').inner_text()
            assert not errors
            return
        # Set up on a VM: Full is on by default (Autopilot's switch), its fields right under the select.
        assert full.is_enabled() and page.locator('#harness-autonomy').input_value() == 'full'
        assert page.locator('#harness-button').get_attribute('data-autopilot') == 'on'
        assert page.evaluate("()=>[getComputedStyle($('harness-button')).color,getComputedStyle($('harness-button'),'::after').content]") == ['rgb(95, 211, 160)', 'none']
        assert page.locator('#autonomy-jobs').input_value() == '20'
        assert page.locator('#autonomy-tokens').input_value() == '2000000'
        assert page.locator('#autonomy-grant').inner_text() == 'Full control'  # Machine access: Full's sub-option
        select, options = (page.locator(f'#{name}').bounding_box() for name in ('harness-autonomy', 'autonomy-options'))
        assert 0 <= options['y'] - (select['y'] + select['height']) < 60  # right under it (after the description)
        assert options['height'] < 100  # compact: one row of limits and the Machine access row
        assert set_limit(page, 'tokens', 'no limit') == 'Saved.'
        page.wait_for_function("()=>harnessMenu.data.machine.limits.full.tokens===null")
        assert page.locator('#autonomy-tokens').input_value() == 'no limit'
        choose(page, 'finish_request')  # leaving Full stops Autopilot and Machine access on this machine
        assert page.locator('#autonomy-tokens').is_hidden() and page.locator('#autonomy-row').is_hidden()
        assert page.locator('#autonomy-jobs').input_value() == '10'
        page.wait_for_function("()=>$('harness-button').dataset.autopilot==='off'")
        page.reload()
        page.wait_for_function('()=>state.ready&&!!state.history')
        open_menu(page)
        assert page.locator('#harness-autonomy').input_value() == 'finish_request'  # saved on this machine
        choose(page, 'full')
        # choosing Full turns its Machine access sub-option on with it
        page.wait_for_function("()=>$('harness-button').dataset.autopilot==='on'&&$('autonomy-toggle').checked")
        assert page.locator('#autonomy-tokens').input_value() == 'no limit'
        page.keyboard.press('Escape')
        page.locator('.tabs [data-view=settings]').click()
        page.wait_for_function("()=>autopilot.data!==null&&$('autopilot-state').textContent!==''")
        assert page.locator('#autopilot-state').inner_text() == 'Set up: yes · on'
        assert page.locator('#autopilot-setup').is_hidden()
        assert not errors


def test_machine_access_on_main_stays_the_read_only_switch(tmp_path):
    """On Main the Machine access row stays what it was: read-only, its own switch, the icon green while on."""
    env = machine_env(tmp_path, False)
    with served(tmp_path, office=False, extra_env=env) as (browser, url):
        page = browser.new_context(viewport={'width': 1200, 'height': 900}).new_page()
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sign_in(page, url, tmp_path)
        open_menu(page)
        row, toggle = page.locator('#autonomy-row'), page.locator('#autonomy-toggle')
        assert row.is_visible() and page.locator('#autonomy-grant').inner_text() == 'Read-only on Main'
        assert not toggle.is_checked() and page.locator('#harness-button').get_attribute('data-autopilot') == 'off'
        toggle.click()
        page.wait_for_function("()=>state.autonomy&&state.autonomy.on===true&&!$('autonomy-toggle').disabled")
        assert toggle.is_checked() and page.locator('#harness-button').get_attribute('data-autopilot') == 'on'
        assert page.evaluate("()=>getComputedStyle($('harness-button')).color") == 'rgb(95, 211, 160)'
        page.reload()
        page.wait_for_function('()=>state.ready&&!!state.history')
        open_menu(page)
        page.wait_for_function("()=>$('autonomy-toggle').checked===true")  # saved on this machine
        toggle.click()
        page.wait_for_function("()=>state.autonomy.on===false&&$('harness-button').dataset.autopilot==='off'")
        assert not errors
