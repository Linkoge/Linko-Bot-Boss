"""Real Chromium on Main: the parallel send button shows only while a task of the current project is running or queued,
sends the flag, and the message and the task show a "parallel" badge."""
from browser_sync import refreshed, resized
from test_model_picker_browser import browser_context, page, server  # noqa: F401

from ai_manager.core import Tasks
from ai_manager.db import Database
from ai_manager.registry import Registry


def test_parallel_send_button_badges_and_flag(page, browser_context):  # noqa: F811
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    path = root / 'projects' / 'parallel-app'
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    # Paused: the live scheduler never dispatches the fixture task, so it stays queued (no fake running rows).
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.project===id&&!!state.history', arg=project)
    page.locator('#message-input').fill('Also add the export')
    page.wait_for_function("()=>!document.getElementById('send').hidden")
    assert page.locator('#send-parallel').count() == 1  # rendered on Main
    assert page.locator('#send-parallel').is_hidden()  # but nothing runs in this project yet
    Tasks(db).add(project, 'Already queued work')
    flagged = Tasks(db).add(project, 'Parallel work', parallel=True)
    refreshed(page, 'refresh(false)')
    page.wait_for_function("()=>!document.getElementById('send-parallel').hidden")
    assert page.locator('#send-parallel').inner_text() == '⇈'
    box, send = page.locator('#send-parallel').bounding_box(), page.locator('#send').bounding_box()
    assert abs(box['y'] - send['y']) <= 1 and box['x'] + box['width'] <= send['x']  # same row, left of Send
    with page.expect_request(lambda request: request.url.endswith('/api/chat') and request.method == 'POST') as sent:
        page.locator('#send-parallel').click()
    assert sent.value.post_data_json['parallel'] is True
    page.wait_for_function("()=>!!document.querySelector('#messages .message.user .parallel-badge')")
    assert db.all("SELECT 1 FROM settings WHERE key LIKE 'execution_parallel:%'")
    page.locator('[data-view=tasks]').click()
    page.wait_for_function("id=>!!document.querySelector(`#task-list [data-task-id='${id}'] .parallel-badge`)",
                           arg=flagged['id'])
    assert page.locator('#task-list .parallel-badge').count() == 1  # only the flagged task
    # Another project with nothing running: the button hides again.
    page.evaluate('()=>selectProject(null)')
    page.wait_for_function('()=>state.project===null&&!!state.history')
    page.locator('[data-view=chat]').click()
    page.locator('#message-input').fill('Global note')
    page.wait_for_function("()=>!document.getElementById('send').hidden")
    assert page.locator('#send-parallel').is_hidden()


def test_parallel_button_shows_with_an_idle_composer_and_follows_the_queue(page, browser_context):  # noqa: F811
    """The owner's report: with a task running or queued, ⇈ stayed hidden until text was typed (it followed the
    composer's active state). It now shows whenever the project has worker work, and the 3 s poll keeps it current."""
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    path = root / 'projects' / 'parallel-idle'
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))  # the live scheduler leaves it queued
    page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.project===id&&!!state.history', arg=project)
    page.evaluate('()=>document.activeElement?.blur()')
    assert page.locator('#send-parallel').is_hidden()
    queued = Tasks(db).add(project, 'Running work')
    # No reload, no typing: the regular poll picks the task up.
    page.wait_for_function("()=>!document.getElementById('send-parallel').hidden", timeout=15000)
    assert page.locator('#message-input').input_value() == ''
    assert not page.evaluate("()=>document.getElementById('chat-form').classList.contains('composer-active')")
    button = page.locator('#send-parallel')
    assert 'parallel' in button.get_attribute('title').lower() and 'up to 3' in button.get_attribute('title')
    box = button.bounding_box()
    form = page.locator('#chat-form').bounding_box()
    assert box['width'] >= 40 and box['y'] + box['height'] <= form['y'] + form['height'] + 1  # inside the composer
    # An empty click sends nothing: it asks for the message and focuses the input.
    sent = []
    page.on('request', lambda r: sent.append(r) if r.url.endswith('/api/chat') and r.method == 'POST' else None)
    button.click()
    page.wait_for_function("()=>document.activeElement===document.getElementById('message-input')")
    assert not sent
    page.locator('#message-input').fill('Run this alongside')
    with page.expect_request(lambda r: r.url.endswith('/api/chat') and r.method == 'POST') as request:
        button.click()
    assert request.value.post_data_json['parallel'] is True
    # The task finishes: the button goes away on the next poll, without a reload.
    db.run("UPDATE tasks SET state='done' WHERE id=?", (queued['id'],))
    page.wait_for_function("()=>document.getElementById('send-parallel').hidden", timeout=15000)


def _boxes(page):
    return {name: page.locator(f'#{name}').bounding_box() for name in ('send', 'microphone', 'attach', 'message-input')}


def test_parallel_button_sits_left_of_send_and_moves_nothing(page, browser_context, tmp_path):  # noqa: F811
    """⇈ appears immediately left of Send on Send's row; Send, the microphone, Attach and the text field keep their
    exact boxes with and without it, on desktop and at 390 px."""
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    path = root / 'projects' / 'parallel-layout'
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))
    page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.project===id&&!!state.history', arg=project)
    page.locator('#message-input').fill('Typed while an agent works')
    page.wait_for_function("()=>!document.getElementById('send').hidden")
    assert page.locator('#send-parallel').is_hidden()
    for width, height in ((1280, 800), (390, 800)):
        resized(page, width, height)
        page.wait_for_function("()=>!document.getElementById('send').hidden")
        before = _boxes(page)
        page.locator('#chat-form').screenshot(path=tmp_path / f'before-{width}.png')
        Tasks(db).add(project, f'Running work {width}')
        page.wait_for_function("()=>!document.getElementById('send-parallel').hidden", timeout=15000)
        after = _boxes(page)
        page.locator('#chat-form').screenshot(path=tmp_path / f'after-{width}.png')
        assert after == before, (width, before, after)
        parallel = page.locator('#send-parallel').bounding_box()
        send = after['send']
        assert parallel['y'] == send['y'] and parallel['height'] == send['height']  # same row
        assert parallel['x'] + parallel['width'] <= send['x']  # left of Send
        assert send['x'] - (parallel['x'] + parallel['width']) <= 8  # immediately beside it
        assert parallel['x'] >= 0
        db.run("DELETE FROM tasks WHERE project_id=?", (project,))
        page.wait_for_function("()=>document.getElementById('send-parallel').hidden", timeout=15000)
        assert _boxes(page) == before


def test_waiting_card_names_partner(page, browser_context):
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    path = root / 'projects' / 'catalog'
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))
    tasks = Tasks(db)
    partner = tasks.add(project, 'Update product search')
    paired = tasks.add(project, 'Add CSV export', parallel=True, parallel_with=[partner['id']])
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.evaluate('id=>selectProject(id)', project)
    page.locator('[data-view=tasks]').click()
    card = page.locator(f"#task-list [data-task-id='{paired['id']}']")
    for width in (393, 1280):
        page.set_viewport_size({'width': width, 'height': 851})
        assert 'Runs beside Update product search' in card.inner_text()
        assert card.bounding_box()['width'] <= width


def test_one_by_one(page, browser_context):
    _, _, root = browser_context
    db = Database(root / 'data/manager.sqlite3')
    path = root / 'projects' / 'Atlas'
    path.mkdir()
    project = Registry(db, (root / 'projects',)).add(path)['id']
    db.run("UPDATE projects SET status='paused' WHERE id=?", (project,))
    tasks = Tasks(db)
    tasks.add(project, 'Review the dashboard layout')
    tasks.add(project, 'Update the export documentation', parallel=True)
    page.reload()
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.evaluate('id=>selectProject(id)', project)
    page.wait_for_function('id=>state.project===id&&!!state.history', arg=project)
    page.locator('[data-view=tasks]').click()
    button = page.locator('#one-by-one')
    button.wait_for()
    assert button.get_attribute('aria-pressed') == 'false'
    for pressed in ('true', 'false'):
        button.click()
        page.locator(f'#one-by-one[aria-pressed="{pressed}"]').wait_for()
        assert (project in db.one_by_one_projects()) == (pressed == 'true')
        assert page.locator('#task-list .parallel-badge').count() == int(pressed == 'false')
        for width in (393, 1280, 320):
            page.set_viewport_size(dict(width=width, height=851))
            assert button.bounding_box()['y'] <= page.locator('#view-tasks h2').bounding_box()['y'] + 5
            assert button.bounding_box()['x'] + button.bounding_box()['width'] <= width
    tasks.set_one_by_one(project, True)
    refreshed(page, 'refresh(false)')
    assert button.get_attribute('aria-pressed') == 'true'
    db.run("UPDATE tasks SET state='done' WHERE project_id=?", (project,))
    refreshed(page, 'refresh(false)')
    assert button.get_attribute('aria-pressed') == 'false'
    assert button.is_disabled()
    page.evaluate('()=>selectProject(null)')
    page.wait_for_function('()=>state.project===null&&!!state.history')
    button.wait_for(state='hidden')
