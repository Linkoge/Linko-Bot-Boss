"""The owner dashboard reads the real accounting views from a disposable Main."""
import json
from datetime import datetime, timezone

from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import PROGRAM, serving
from test_usage_sync import PROVIDER_DOCS, add_turn, inputs

from ai_manager import usage_base, usage_sync
from ai_manager.db import Database

DAY = 86400
PROGRAM = PROGRAM.replace(
    'uvicorn.run(create_app(s, server, CatalogServer)',
    """from ai_manager import usage_base, usage_cli
import os
usage_base.START_DAY = 20200101  # the fixture's month of history can begin before the real start of statistics
async def idle(*args):
    pass
usage_cli.schedule = idle  # read the staged fixture only, with no live SSH, archive or price refresh
os.environ['AI_MANAGER_MACHINE_ROLE'] = 'main'
uvicorn.run(create_app(s, server, CatalogServer)""",
)


def seed_usage(root, monkeypatch):
    monkeypatch.setattr(usage_base, 'START_DAY', 20200101)
    now = int(datetime.now(timezone.utc).timestamp())
    main, office, visual = [root / name for name in ('data', 'office', 'visual')]
    databases = [Database(path / 'manager.sqlite3') for path in (main, office, visual)]
    main_db, office_db, visual_db = databases
    config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, 'office'),
                                usage_sync.Source(3, 20, 'visual'), usage_sync.Source(4, 30, 'future')))
    usage_sync.cycle(main, usage_sync.Config(config.sources[:1]),
                     fetch=PROVIDER_DOCS.__getitem__, now=now - 21 * DAY)
    for db, category in ((office_db, 'office'), (visual_db, 'visual'), (main_db, 'coding')):
        db.run("INSERT INTO projects(id,name,path,agent_id,created_at,updated_at,status) VALUES(?,?,?,?,1,1,'paused')",
               (category, 'Private name', str(root / category), 'private-worker'))
        db.run("""INSERT INTO tasks(id,project_id,description,created_at,updated_at,harness)
                  VALUES(?,?,?,1,1,?)""", (category, category, 'Private task', json.dumps({'id': category})))
    for offset in range(20, -1, -1):
        stamp = now - offset * DAY
        add_turn(main_db, f'main-{offset}', stamp, amount=210_000 + offset % 3 * 92_000)
        add_turn(office_db, f'office-manager-{offset}', stamp, amount=54_000 + offset % 4 * 89_000,
                 project='office')
        add_turn(office_db, f'office-{offset}', stamp, role='private-worker', model='claude-opus-5-5',
                 amount=240_000 + offset % 6 * 83_000, project='office', task='office')
        if offset % 2 == 0:
            add_turn(visual_db, f'visual-{offset}', stamp, role='secret-visual', amount=390_000,
                     project='visual', task='visual')
    add_turn(main_db, 'historical', now - 27 * DAY, amount=280_000)
    add_turn(visual_db, 'new-model', now, model='gpt-future-preview', amount=550_000)
    with office_db.transaction() as conn:
        conn.execute("""UPDATE events SET created_at=created_at+730
                        WHERE kind='turn/completed' AND execution_id LIKE 'office-manager-%'""")
        conn.execute("""UPDATE events SET created_at=created_at+250
                        WHERE kind='turn/completed' AND execution_id LIKE 'office-%'
                        AND execution_id NOT LIKE 'office-manager-%'""")
        for seq, payload in conn.execute("SELECT seq,payload FROM events WHERE kind='thread/tokenUsage/updated'"):
            report = json.loads(payload)
            report['tokenUsage']['last'].update(cachedInputTokens=170_000, cacheCreationInputTokens=15_000,
                                                outputTokens=32_000)
            conn.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps(report), seq))
        for kind, payload in [('worker.finished', {'status': 'done'}), ('task.round', {'rounds': 2})]:
            conn.execute("""INSERT INTO events(kind,project_id,task_id,payload,created_at)
                            VALUES(?,'office','office',?,?)""", (kind, json.dumps(payload), now))
    add_turn(office_db, 'unpriced-day', now - 25 * DAY, role='private-worker', model='gpt-office-preview', project='office',
             task='office')
    main_db.run("""INSERT INTO executions(id,agent_id,thread_id,turn_id,model,status,started_at)
                   VALUES('gap','manager','gap','turn','gpt-next','completed',?)""", (now - DAY,))

    def pull(alias, checkpoint, days):
        return inputs({'office': office, 'visual': visual}[alias], checkpoint, days, now)

    usage_sync.cycle(main, usage_sync.Config(config.sources[:-1]), pull=pull,
                     fetch=PROVIDER_DOCS.__getitem__, now=now)
    cache = usage_sync.load(main)
    cache['statuses']['3']['last_ok'] = now - usage_sync.STALE - 1
    usage_sync.save(main, cache)
    config_path = root / 'dashboard-sources.json'
    config_path.write_text(json.dumps({
        'local': {'slot': 1, 'machine': 10},
        'sources': [{'slot': source.slot, 'machine': source.machine, 'ssh': source.ssh}
                    for source in config.sources[1:]],
        'archive': {'repo': 'fixture/usage', 'publish': True},
    }))
    monkeypatch.setenv(usage_sync.CONFIG_ENV, str(config_path))


def sign_in(page, url, root):
    page.goto(url)
    page.locator('#username').fill('owner')
    page.locator('#password').fill('disposable-usage-password')
    page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    page.wait_for_function('()=>state.ready&&!!state.history')


def test_combined_usage_drills_into_installations_and_agents(tmp_path, monkeypatch):
    seed_usage(tmp_path, monkeypatch)
    with serving(tmp_path, PROGRAM) as (url, root), sync_playwright() as playwright:
        context = playwright.chromium.launch().new_context(viewport={'width': 1280, 'height': 970})
        page = context.new_page()
        dashboard_errors = []
        assert page.request.get(url + '/usage', max_redirects=0).status == 303
        sign_in(page, url, root)
        page.locator('#usage-button').click()
        expect(page.locator('#usage-dialog').get_by_role('heading', name='Account usage')).to_be_visible()
        expect(page.locator('.usage-provider')).to_have_count(2)
        with page.expect_popup() as popup:
            page.get_by_role('link', name='Usage dashboard').click()
        dashboard = popup.value
        dashboard.on('pageerror', lambda error: dashboard_errors.append(str(error)))
        expect(dashboard.locator('#scope')).to_have_text('Combined usage · Main')
        expect(dashboard.locator('#group')).to_have_value('model')
        expect(dashboard.locator('#rows tr').first).to_contain_text('gpt-next')
        expect(dashboard.locator('#rows tr').first).to_contain_text('%')
        expect(dashboard.locator('#rows')).to_contain_text('Name unresolved')
        expect(dashboard.locator('#coverage-summary')).to_contain_text('2 stale or pending sources')
        expect(dashboard.locator('#coverage-summary')).to_contain_text('Historical gaps')
        expect(dashboard.locator('#coverage-summary')).to_contain_text('Unknown prices')
        expect(dashboard.locator('#coverage-summary')).to_contain_text('Archive pending')
        expect(dashboard.locator('#headline-label')).to_have_text('Recorded tokens')
        expect(dashboard.locator('#version')).to_contain_text('Bot Boss')
        dashboard.screenshot(path=tmp_path / 'usage-models-desktop.png', full_page=True)

        dashboard.get_by_role('button', name='Total tokens', exact=True).click()
        expect(dashboard.locator('#total-heading')).to_have_attribute('aria-sort', 'ascending')
        expect(dashboard.locator('#rows tr').first).to_contain_text('Unattributed model')
        dashboard.get_by_role('button', name='Tokens', exact=True).click()
        expect(dashboard.locator('#chart-period')).to_contain_text('recorded tokens')
        dashboard.get_by_role('button', name='API estimate', exact=True).first.click()
        expect(dashboard.locator('#headline-label')).to_have_text('Partial API estimate · USD')
        dashboard.get_by_role('button', name='Week', exact=True).click()
        expect(dashboard.get_by_role('button', name='Week', exact=True)).to_have_attribute('aria-pressed', 'true')
        dashboard.get_by_role('button', name='Day', exact=True).click()
        expect(dashboard.locator('#range-start')).to_have_value(dashboard.locator('#range-end').input_value())
        dashboard.get_by_role('button', name='Month', exact=True).click()
        assert int(dashboard.locator('#range-end').input_value()) - int(dashboard.locator('#range-start').input_value()) == 29
        dashboard.get_by_role('button', name='Year', exact=True).click()
        start = dashboard.get_by_role('slider', name='Start date')
        before = int(start.input_value())
        track = dashboard.locator('#range-track').bounding_box()
        dashboard.mouse.move(track['x'] + 12, track['y'] + 9)
        dashboard.mouse.down()
        dashboard.mouse.move(track['x'] + track['width'] * 0.3, track['y'] + 9, steps=5)
        dashboard.mouse.up()
        assert int(start.input_value()) > before
        expect(dashboard.get_by_role('button', name='Year', exact=True)).to_have_attribute('aria-pressed', 'false')
        dashboard.locator('#plot').focus()
        dashboard.keyboard.press('End')
        expect(dashboard.locator('#chart-value')).to_contain_text('$')

        dashboard.get_by_role('button', name='All time', exact=True).click()
        dashboard.get_by_role('button', name='Percentage', exact=True).click()
        dashboard.locator('#group').select_option('project')
        expect(dashboard.locator('#rows')).to_contain_text('Unscoped')
        assert 'Private name' not in dashboard.locator('#rows').inner_text()
        dashboard.locator('#group').select_option('machine')
        machine = dashboard.get_by_role('button', name='Machine 20, view installations')
        expect(machine.locator('..')).to_contain_text('2 installations')
        dashboard.get_by_role('button', name='Machine 30, view installations').click()
        expect(dashboard.locator('#rows')).to_contain_text('Awaiting first collection')
        expect(dashboard.get_by_role('button', name='Installation 4', exact=True)).to_be_visible()
        dashboard.get_by_role('button', name='Reset filters').click()
        machine.click()
        expect(dashboard.get_by_role('button', name='Installation 2', exact=True)).to_be_visible()
        expect(dashboard.get_by_role('button', name='Installation 3', exact=True)).to_be_visible()
        dashboard.get_by_role('button', name='Installation 2', exact=True).click()
        dashboard.locator('#group').select_option('agent')
        expect(dashboard.locator('#filters')).to_have_text('Machine 20 / Installation 2')
        expect(dashboard.locator('#rows tr', has_text='Manager')).to_contain_text('4h 16m')
        expect(dashboard.locator('#rows tr', has_text='Manager')).to_contain_text('5,472,000')
        expect(dashboard.locator('#rows tr', has_text='Office')).to_contain_text('1h 28m')
        expect(dashboard.locator('#rows')).not_to_contain_text('Visual')
        expect(dashboard.locator('#details div', has_text='Completed jobs').locator('dd')).to_have_text('1')
        expect(dashboard.locator('#details div', has_text='Repair attempts').locator('dd')).to_have_text('2')
        expect(dashboard.locator('#details')).to_contain_text('630,000 written')
        dashboard.mouse.move(0, 0)
        dashboard.locator('#dashboard').screenshot(path=tmp_path / 'usage-installation-agents.png')

        dashboard.set_viewport_size({'width': 393, 'height': 851})
        dashboard.get_by_role('button', name='API estimate', exact=True).first.click()
        expect(dashboard.locator('#chart-period')).to_contain_text('unknown price markers')
        assert dashboard.evaluate('document.documentElement.scrollWidth === innerWidth')
        expect(dashboard.locator('#rows tr', has_text='Manager')).to_contain_text('Run time 4h 16m')
        dashboard.screenshot(path=tmp_path / 'usage-agents-phone.png', full_page=True)
        dashboard.get_by_role('button', name='Reset filters').click()
        expect(dashboard.locator('#rows')).to_contain_text('Visual')
        expect(dashboard.locator('#details')).to_contain_text('1 unknown')
        dashboard.set_viewport_size({'width': 320, 'height': 640})
        dashboard.get_by_role('button', name='API estimate', exact=True).first.click()
        assert dashboard.evaluate('document.documentElement.scrollWidth === innerWidth')
        assert dashboard_errors == []
        context.close()


def test_owner_names_replace_machine_and_installation_labels(tmp_path, monkeypatch):
    seed_usage(tmp_path, monkeypatch)
    names = tmp_path / 'dashboard-sources-names.json'
    markup = '<img src=x onerror=window.injected=1>'
    names.write_text(json.dumps({'machines': {'10': 'Main', '20': 'Coding'},
                                 'installations': {'1': 'Main', '2': 'Coding', '3': 'kaxa'}}))
    with serving(tmp_path, PROGRAM) as (url, root), sync_playwright() as playwright:
        context = playwright.chromium.launch().new_context(viewport={'width': 1280, 'height': 970})
        page = context.new_page()
        sign_in(page, url, root)
        page.goto(url + '/usage')
        page.locator('#group').select_option('machine')
        expect(page.locator('.row-filter')).to_have_text(['Coding', 'Main', 'Machine 30'])
        page.locator('#coverage summary').click()
        expect(page.locator('#coverage-details li')).to_contain_text(
            ['Main · Main', 'Coding · Coding', 'kaxa · Coding', 'Installation 4 · Machine 30'])
        page.locator('#coverage summary').click()
        page.screenshot(path=tmp_path / 'names-machines-desktop.png', full_page=True)
        page.get_by_role('button', name='Coding, view installations').click()
        expect(page.locator('.row-filter')).to_have_text(['Coding', 'kaxa'])
        page.get_by_role('button', name='kaxa', exact=True).click()
        expect(page.locator('#filters')).to_have_text('Coding / kaxa')
        page.set_viewport_size({'width': 393, 'height': 851})
        page.mouse.move(0, 0)
        page.screenshot(path=tmp_path / 'names-installations-phone.png', full_page=True)
        page.locator('#group').select_option('project')
        expect(page.locator('.row-filter').first).to_contain_text('Project ')

        # A reload picks up an edit. Markup stays text and a long name fits a narrow phone.
        names.write_text(json.dumps({'machines': {'10': markup, '20': 'W' * 90}, 'installations': {'2': 'W' * 90}}))
        page.set_viewport_size({'width': 320, 'height': 640})
        page.reload()
        page.locator('#group').select_option('machine')
        page.locator('#coverage summary').click()
        expect(page.get_by_role('button', name=markup + ', view installations')).to_have_text(markup)
        expect(page.locator('#coverage-details')).to_contain_text(markup)
        page.get_by_role('button', name='W' * 60 + ', view installations').click()
        page.get_by_role('button', name='W' * 60, exact=True).click()
        expect(page.locator('#filters')).to_have_text('W' * 60 + ' / ' + 'W' * 60)
        assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
        assert page.locator('main img').count() == 0 and page.evaluate('window.injected') is None

        names.write_text('{')
        page.reload()
        page.locator('#group').select_option('machine')
        expect(page.get_by_role('button', name='Machine 20, view installations')).to_be_visible()
        context.close()
