"""Real Chromium: the one Schedule dialog for a To-Do and a waiting task, and the Scheduled group in the Tasks tab."""
# ruff: noqa: F811 -- pytest fixtures imported by name
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from browser_sync import refreshed
from playwright.sync_api import expect
from test_card_listing_browser import cards, database, open_tasks, project_of, server  # noqa: F401
from test_model_picker_browser import browser_context  # noqa: F401

from ai_manager.core import Tasks
from ai_manager.todos import Todos

HOUR = 3600
DESKTOP, PHONE = {'width': 1200, 'height': 900}, {'width': 390, 'height': 844}


@pytest.fixture
def device(browser_context):
    """device(zone, now): a signed-in page whose device has that time zone and whose clock is fixed at `now`.

    The server keeps the real clock, so the fixed time must lie in its future."""
    context, url, _ = browser_context
    opened, errors = [], []

    def open_page(zone, now, viewport):
        other = context.browser.new_context(viewport=viewport, timezone_id=zone, locale='en-GB',
                                            storage_state=context.storage_state(), has_touch=viewport is PHONE)
        opened.append(other)
        page = other.new_page()
        page.set_default_timeout(10000)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.clock.set_fixed_time(datetime.fromtimestamp(now))  # timers keep running
        page.goto(url)
        page.wait_for_function('()=>state.ready&&!!state.history')
        return page

    yield open_page
    for other in opened:
        other.close()
    assert errors == []


def fits(page):
    box = page.locator('#schedule-dialog').bounding_box()
    size = page.viewport_size
    assert box['x'] >= 0 and box['y'] >= 0 and box['x'] + box['width'] <= size['width'] and box['y'] + box['height'] <= size['height']
    assert page.locator('#schedule-dialog').evaluate('n=>n.scrollWidth<=n.clientWidth&&n.scrollHeight<=n.clientHeight')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')


def confirm(page):
    page.locator('#schedule-submit').click()
    expect(page.locator('#schedule-dialog')).to_be_hidden()


@pytest.mark.parametrize('viewport', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_todo_start_in_then_reschedule_start_now_and_cancel(device, browser_context, database, viewport):
    db, root = database, browser_context[2]
    zone = 'Asia/Tbilisi'
    now = datetime.now(ZoneInfo(zone)).replace(hour=15, minute=0, second=30, microsecond=0).timestamp() + 86400
    project = project_of(db, root, f"todo-{viewport['width']}")
    todo, idea = Todos(db).save(project, 'Paint the fence', 'Green'), Todos(db).save(project, 'Maybe', '', kind='idea')
    page = device(zone, now, viewport)
    page.evaluate('id=>selectProject(id)', project)
    page.locator('.tabs [data-view=todo-ideas]').click()
    page.locator(f'[data-todo="{idea["id"]}"]').first.wait_for()
    expect(page.locator('#todo-ideas-list [data-todo-schedule]')).to_have_count(0)
    page.locator('.tabs [data-view=todo]').click()
    row = page.locator('#todo-list article')
    assert row.locator('.task-controls button').all_inner_texts() == ['Start', 'Schedule', 'Edit', 'Move to Ideas']
    row.get_by_role('button', name='Schedule', exact=True).click()
    preview, submit = page.locator('#schedule-preview'), page.locator('#schedule-submit')
    expect(page.locator('#schedule-name')).to_have_text('Paint the fence')
    expect(page.locator('.schedule-area')).to_have_count(2)
    expect(preview).to_have_text('Starts today at 16:01')  # rounded up to the minute: shown = stored
    fits(page)
    page.get_by_role('button', name='3 h', exact=True).click()
    expect(preview).to_have_text('Starts today at 18:01')
    page.locator('#schedule-hours').fill('10')
    page.locator('#schedule-minutes').fill('15')
    expect(preview).to_have_text('Starts tomorrow at 01:16')
    for hours, minutes, text in (('0', '0', 'Choose at least one minute.'), ('1.5', '0', 'Use whole hours and minutes.'),
                                 ('9000', '0', 'Choose a time within the next 366 days.')):
        page.locator('#schedule-hours').fill(hours)
        page.locator('#schedule-minutes').fill(minutes)
        expect(preview).to_have_text(text)
        expect(submit).to_be_disabled()
    page.get_by_role('button', name='1 h', exact=True).click()
    page.clock.set_fixed_time(datetime.fromtimestamp(now + 60))
    expect(preview).to_have_text('Starts today at 16:02')  # it follows the clock while the dialog is open
    confirm(page)
    expect(page.locator('#notice-text')).to_contain_text('To-Do scheduled · Starts today at 16:02')
    expect(row).to_have_count(0)
    expect(page.locator('#todo-extra')).to_contain_text('Scheduled: Paint the fence (today at 16:02)')
    [task] = db.all('SELECT * FROM tasks WHERE project_id=?', (project,))
    assert task['start_at'] == now - 30 + 62 * 60 and task['state'] == 'queued'
    # The Tasks tab: its own group, no active-work badge, and the three controls.
    page.locator('.tabs [data-view=tasks]').click()
    card = page.locator(f'[data-task-id="{task["id"]}"]')
    expect(page.locator('.task-section')).to_have_text(['Scheduled'])
    expect(card.locator('.task-chip')).to_have_text('Scheduled')
    expect(card.locator('.task-start')).to_have_text('Starts today at 16:02 · in 1 h 1 min')
    expect(card.locator('.task-reason')).to_have_text('The project is paused, so this waits until it is active again.')
    assert card.locator('.task-controls button').all_inner_texts() == ['Reschedule', 'Start now', 'Stop', 'History']
    expect(page.locator('#task-count')).to_be_hidden()
    assert page.locator('.tabs [data-view=tasks]').get_attribute('aria-label').startswith('Tasks · 0 ongoing, 0 in line, 1 scheduled')
    assert page.evaluate('parallelAvailable()') is False
    # Reschedule opens the same dialog at the current time.
    card.get_by_role('button', name='Reschedule', exact=True).click()
    expect(page.locator('#schedule-title')).to_have_text('Reschedule')
    expect(page.locator('[name=schedule-mode][value=at]')).to_be_checked()
    assert page.locator('#schedule-time').input_value() == '16:02'
    expect(preview).to_have_text('Starts today at 16:02')
    page.locator('#schedule-time').fill('20:30')
    expect(preview).to_have_text('Starts today at 20:30')
    confirm(page)
    expect(card.locator('.task-start')).to_contain_text('Starts today at 20:30')
    card.get_by_role('button', name='Start now', exact=True).click()
    card.get_by_role('button', name='Hold', exact=True).wait_for()
    expect(page.locator('.task-section')).to_have_text(['Up next'])
    assert Tasks(db).get(task['id'])['start_at'] is None
    # Held: scheduling releases it. Cancelled: the To-Do is back.
    card.get_by_role('button', name='Hold', exact=True).click()
    card.get_by_role('button', name='Release', exact=True).wait_for()
    card.get_by_role('button', name='Schedule', exact=True).click()
    page.get_by_role('button', name='5 h', exact=True).click()
    confirm(page)
    expect(card.locator('.task-chip')).to_have_text('Scheduled')
    card.get_by_role('button', name='Stop', exact=True).click()
    page.locator('#stop-confirm').click()
    expect(card.locator('.task-chip')).to_have_text('Stopped')
    page.locator('#stop-keep').click()
    Todos(db).reconcile()
    page.locator('.tabs [data-view=todo]').click()
    refreshed(page, 'refresh(false)')
    expect(page.locator(f'[data-todo-schedule="{todo["id"]}"]')).to_be_visible()


@pytest.mark.parametrize('zone,viewport', [('Asia/Tbilisi', DESKTOP), ('America/Phoenix', PHONE)], ids=['desktop', 'phone'])
def test_start_at_uses_the_device_zone_and_a_time_past_today_means_tomorrow(device, browser_context, database, zone, viewport):
    db, root = database, browser_context[2]
    project = project_of(db, root, 'at-' + zone.split('/')[1])
    task = Tasks(db).add(project, 'Night work')
    # 15:00 on the last day of a coming month, so tomorrow is in the next one.
    now = (datetime.now(ZoneInfo(zone)) + timedelta(days=65)).replace(day=1, hour=15, minute=0, second=0, microsecond=0) - timedelta(days=1)
    day = lambda offset, hour: (now + timedelta(days=offset)).replace(hour=hour)  # noqa: E731
    page = device(zone, now.timestamp(), viewport)
    open_tasks(page, project)
    card, preview = page.locator(f'[data-task-id="{task["id"]}"]'), page.locator('#schedule-preview')
    assert card.locator('.task-controls button').all_inner_texts() == ['Hold', 'Schedule', 'Stop', 'History']
    card.get_by_role('button', name='Schedule', exact=True).click()
    expect(page.locator('#schedule-zone')).to_contain_text(zone)
    clock, date = page.locator('#schedule-time'), page.locator('#schedule-date')
    assert date.input_value() == day(0, 0).strftime('%Y-%m-%d')
    clock.fill('16:00')
    expect(page.locator('[name=schedule-mode][value=at]')).to_be_checked()
    expect(preview).to_have_text('Starts today at 16:00')
    clock.fill('04:00')  # only a time, already past today
    expect(preview).to_have_text('Starts tomorrow at 04:00')
    assert date.input_value() == day(1, 0).strftime('%Y-%m-%d')
    clock.fill('17:00')
    expect(preview).to_have_text('Starts today at 17:00')
    # The date chosen as well: a past moment is refused, never moved.
    date.fill(day(0, 0).strftime('%Y-%m-%d'))
    clock.fill('04:00')
    expect(preview).to_have_text('That time has already passed. Choose a later one.')
    expect(page.locator('#schedule-submit')).to_be_disabled()
    fits(page)
    date.fill(day(3, 0).strftime('%Y-%m-%d'))
    expect(preview).to_have_text(f"Starts {day(3, 4).strftime('%a')}, {day(3, 4).day} "
                                 f"{page.evaluate('t=>new Date(t).toLocaleDateString(undefined,{month:`short`})', day(3, 4).timestamp() * 1000)}"
                                 f" {day(3, 4).year} at 04:00")
    date.fill('')
    expect(preview).to_have_text('Starts tomorrow at 04:00')
    confirm(page)
    assert Tasks(db).get(task['id'])['start_at'] == day(1, 4).timestamp()
    expect(card.locator('.task-start')).to_have_text('Starts tomorrow at 04:00 · in 13 h')


def test_order_a_task_that_starts_meanwhile_and_a_changed_one(device, browser_context, database):
    db, root = database, browser_context[2]
    project, tasks = project_of(db, root, 'race'), Tasks(db)
    now = datetime.now().timestamp() + 60
    made = {n: tasks.add(project, n, start_at=start)['id'] for n, start in
            (('late', now + 50 * HOUR), ('soon', now + HOUR), ('plain', None))}
    page = device('Europe/Berlin', now, PHONE)
    open_tasks(page, project)
    assert cards(page) == [made['plain'], made['soon'], made['late']]
    expect(page.locator('.task-section')).to_have_text(['Up next', 'Scheduled'])
    expect(page.locator(f'[data-task-id="{made["late"]}"] .task-start')).to_contain_text('in 2 days 2 h')
    expect(page.locator('#task-count')).to_be_hidden()  # paused project: neither starts by itself
    assert page.locator('#task-count').get_attribute('title').startswith('0 ongoing, 0 in line, 1 held or paused, 2 scheduled')
    dialog, error = page.locator('#schedule-dialog'), page.locator('#schedule-error')
    soon = page.locator(f'[data-task-id="{made["soon"]}"]')
    # Changed elsewhere: refused once with the reason, then the owner's second press applies to the new state.
    soon.get_by_role('button', name='Reschedule', exact=True).click()
    db.run('UPDATE tasks SET revision=revision+1 WHERE id=?', (made['soon'],))
    page.get_by_role('button', name='5 h', exact=True).click()
    page.locator('#schedule-submit').click()
    expect(error).to_have_text('This task changed meanwhile. Check it and try again')
    confirm(page)
    assert tasks.get(made['soon'])['start_at'] > now + 4 * HOUR
    # Started while the dialog was open: refused, nothing is interrupted.
    page.locator(f'[data-task-id="{made["plain"]}"]').get_by_role('button', name='Schedule', exact=True).click()
    db.run("UPDATE tasks SET state='running',revision=revision+1 WHERE id=?", (made['plain'],))
    page.locator('#schedule-submit').click()
    expect(error).to_contain_text('already started')
    expect(dialog).to_be_visible()
    page.locator('#schedule-cancel').click()
    expect(dialog).to_be_hidden()
    assert tasks.get(made['plain'])['start_at'] is None
