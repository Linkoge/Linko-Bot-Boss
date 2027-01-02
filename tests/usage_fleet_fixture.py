"""A disposable Main with other machines and registered instances, seeded with a month of usage at a fixed time."""
import json
import sqlite3
from contextlib import closing

from test_model_picker_browser import PROGRAM as APP
from test_usage_fleet import ATLAS, CODING, World, project
from test_usage_minutes import turn

from ai_manager import usage_sync
from ai_manager.usage_base import epoch

NOW = epoch(202701301200)
ADMINX, BROWSER = 'https://adminx.tail1.ts.net:8787', 'https://browser.tail1.ts.net:8787'
SMALL = ('Bread recipes', 'Budget', 'Garden planner', 'Home network', 'Photo archive', 'Reading list', 'Speech notes',
         'Travel plans', 'Weather station', 'Workshop')
MAIN_URL = 'https://mainpc.tail1.ts.net:8787'
PROGRAM = APP.replace(
    'uvicorn.run(create_app(s, server, CatalogServer)',
    f"""import functools, os
from ai_manager import usage_cli, usage_sync
async def idle(*args, **options):
    pass
usage_cli.schedule = idle  # read the seeded fixture only
usage_sync.combined_view = functools.partial(usage_sync.combined_view, now={NOW})
usage_sync.local_view = functools.partial(usage_sync.local_view, now={NOW})
os.environ['AI_MANAGER_MACHINE_ROLE'] = 'main'
uvicorn.run(create_app(s, server, CatalogServer)""")


class Fleet(World):
    """Main's data directory is the one the disposable server reads."""

    def path(self, name):
        return self.root / ('data' if name == 'main' else name)


def month(db, name, amount, *, step=1, **more):
    """One turn on every `step`th day of January back from today, at a changing hour and size."""
    for day in range(30, 0, -step):
        at = 202701000000 + day * 10000 + (8 + len(name) % 4 if day == 30 else 8 + day * 5 % 14) * 100
        turn(db, f'{name}-{day}', at, [(at + 5, amount * (3 + day * 7 % 9)), (at + 20, amount * (5 + day * 7 % 9))], **more)


def worker(db, ident, harness, project_id):
    db.run("""INSERT INTO tasks(id,project_id,description,state,created_at,updated_at,harness)
              VALUES(?,?,'Private task','done',1,1,?)""",
           (ident, project_id, json.dumps({'id': harness})))


def seed_fleet(root, monkeypatch, listed):
    """Main, Coding, AdminX, Browser, Atlas (offline by now), and on Coding ili, kax, lol, iaa, qee and kit, which never started."""
    fleet = Fleet(root, monkeypatch, listed)
    fleet.now, opus, haiku = NOW, 'claude-opus-5-5', 'claude-haiku-5-5'
    main, coding, atlas, ili, kax, lol, iaa, qee = (
        fleet.database(name) for name in ('main', 'coding', 'atlas', 'ili', 'kax', 'lol', 'iaa', 'qee'))
    adminx, browser = fleet.database('adminx'), fleet.database('browser')
    fleet.register('coding', 'kax', 'lol', 'iaa', 'qee', 'kit', 'ili')
    for db, found in ((main, ('Linko-Bot-Boss', 'Website', *SMALL)), (adminx, ('Backups',)), (browser, ('Price watch',)),
                      (coding, ('Website', 'Machine Pulse')), (atlas, ('Map tiles',)),
                      (ili, ('Library',)), (kax, ('Invoices', 'Translations')), (lol, ('Game notes',)), (iaa, ('Thesis',))):
        for name in found:
            project(db, name, name)
            for harness in ('coding', 'office', 'visual'):
                worker(db, f'{name}-{harness}', harness, name)
    month(main, 'manager', 310_000)
    month(main, 'boss', 420_000, model=opus, project='Linko-Bot-Boss', task='Linko-Bot-Boss-coding', role='agent')
    month(main, 'site', 120_000, step=3, model=opus, project='Website', task='Website-visual', role='agent')
    for number, name in enumerate(SMALL, 1):
        month(main, name, 9_000 * number, step=5, project=name, role='agent')
    month(adminx, 'backups', 110_000, step=3, project='Backups', task='Backups-coding', role='agent')
    month(browser, 'prices', 80_000, step=2, model=haiku, project='Price watch', task='Price watch-office', role='agent')
    month(coding, 'site', 210_000, step=2, project='Website', task='Website-coding', role='agent')
    month(coding, 'pulse', 380_000, step=2, model=opus, project='Machine Pulse', task='Machine Pulse-coding', role='agent')
    for name in ('removed-1', 'removed-2'):
        project(coding, name, name)
    month(coding, 'gone', 40_000, step=9, project='removed-1', role='agent')
    month(coding, 'gone too', 30_000, step=9, project='removed-2', role='agent')
    with closing(sqlite3.connect(fleet.path('coding') / 'manager.sqlite3')) as conn, conn:
        conn.execute("DELETE FROM projects WHERE name LIKE 'removed-%'")  # deleted by the owner; the usage remains
    month(atlas, 'tiles', 90_000, step=4, project='Map tiles', task='Map tiles-coding', role='agent')
    month(ili, 'library', 150_000, step=3, model=opus, project='Library', task='Library-office', role='agent')
    month(kax, 'invoices', 160_000, step=2, model=opus, project='Invoices', task='Invoices-office', role='agent')
    month(kax, 'translations', 70_000, step=3, project='Translations', task='Translations-office', role='agent')
    month(lol, 'notes', 60_000, step=4, project='Game notes', task='Game notes-coding', role='agent')
    month(lol, 'future', 20_000, step=6, model='gpt-future-preview')
    month(iaa, 'thesis', 45_000, step=5, model=haiku, project='Thesis', task='Thesis-office', role='agent')
    month(qee, 'chat', 8_000, step=11)
    fleet.machines.update({CODING: 'coding', ATLAS: 'atlas', ADMINX: 'adminx', BROWSER: 'browser'})
    fleet.list_machines(('Main', MAIN_URL), ('Coding', CODING), ('Atlas', ATLAS), ('AdminX', ADMINX),
                        ('Browser', BROWSER))
    fleet.now = NOW - 900
    fleet.cycle()
    fleet.broken = {ATLAS: 'offline'}
    fleet.now = NOW
    fleet.cycle()
    configuration = root / 'sources.json'
    configuration.write_text(json.dumps({'local': {'slot': 1, 'machine': 1}, 'sources': []}))
    monkeypatch.setenv(usage_sync.CONFIG_ENV, str(configuration))
    return fleet


def figures(view):
    """{installation name: [exact dollars, tokens]} of an answer, reduced independently of the page."""
    names = {item['instance_id']: item['name'] for item in view['installations'] if item['has_data']}
    column = {name: index for index, name in enumerate(view['columns'])}
    found = {name: [0.0, 0] for name in names.values()}
    for row in view['rows']:
        entry = found[names[row[column['instance_id']]]]
        entry[0] += (row[column['api_equivalent']] or {}).get('usd_best') or 0
        entry[1] += sum(row[column[tier]] for tier in ('fresh_input', 'cache_read', 'cache_write', 'output'))
    return found

