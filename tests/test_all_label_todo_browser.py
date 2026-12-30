"""Chromium: the all-projects view reads "All"; the To-Do and Ideas screens carry no explanatory or empty text."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect
from test_chat_switch_browser import make_project
from test_model_picker_browser import browser_context, page, server  # noqa: F401

SHOTS = os.environ.get('ALL_LABEL_SHOTS')
SIZES = {'desktop': (1200, 800), 'phone': (390, 760)}
SCREENS = (('todo', 'To-Do', 'Add To-Do', 'ready'), ('todo-ideas', 'Ideas', 'Add idea', 'idea'))


def shot(page, name):
    if SHOTS:
        page.screenshot(path=str(Path(SHOTS) / f'{name}.png'))


@pytest.mark.parametrize('size', SIZES)
def test_all_label_and_todo_screens_empty_and_filled(page, browser_context, size):
    project, chat = make_project(browser_context, count=1)
    width, height = SIZES[size]
    page.set_viewport_size({'width': width, 'height': height})
    chat.db.run('DELETE FROM todos')
    page.evaluate('()=>refresh(false)')
    page.evaluate('()=>openProject(null)')

    tab = page.locator('#current-project')
    expect(tab).to_have_text('All')
    assert page.evaluate("projectName(null)") == 'All'
    expect(page.locator('#history-scope')).to_have_text('All')
    tab.scroll_into_view_if_needed()
    shot(page, f'{size}-tabs')
    page.locator('#project-menu-button').click()
    entry = page.locator('#project-menu button[data-project=""]')
    expect(entry).to_have_text('◈ All')
    expect(entry).to_have_attribute('aria-label', 'All projects')
    shot(page, f'{size}-menu')
    page.keyboard.press('Escape')

    for view, title, add, _ in SCREENS:
        page.locator(f'.tabs [data-view={view}]').click()
        screen = page.locator(f'#view-{view}')
        expect(screen).to_be_visible()
        page.wait_for_function('v=>$(v+"-list").dataset.signature==="[]"', arg=view)
        assert screen.inner_text().split() == f'{title} {add} Delete selected'.split()
        expect(page.locator(f'#{view}-list > *, #{view}-extra > *')).to_have_count(0)
        assert page.locator(f'#{view}-list').bounding_box()['height'] == 0
        shot(page, f'{size}-{view}-empty')

    for view, _, _, kind in SCREENS:
        page.evaluate("body=>api('/api/todos',{method:'POST',body:JSON.stringify(body)})",
                      {'project_id': project, 'title': f'Sample {kind}', 'details': 'Short details', 'kind': kind})
    page.evaluate('()=>loadTodos()')
    for view, _, _, kind in SCREENS:
        page.locator(f'.tabs [data-view={view}]').click()
        rows = page.locator(f'#{view}-list article')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text(f'Sample {kind}')
        expect(page.locator(f'#view-{view} > p')).to_have_count(0)
        rows.locator('input').check()
        expect(page.locator(f'#{view}-delete')).to_be_enabled()
        shot(page, f'{size}-{view}-filled')
        page.locator(f'#{view}-delete').click()
        expect(rows).to_have_count(0)
        expect(page.locator(f'#{view}-extra summary')).to_have_text('Archive (1)')
        expect(page.locator(f'#{view}-list > *')).to_have_count(0)


def test_all_label_is_georgian_in_the_georgian_interface(page):
    page.evaluate('()=>openProject(null)')
    page.evaluate("()=>{localStorage.setItem(LANGUAGE_KEY,'ka');setupInstanceUi(true);}")
    try:
        expect(page.locator('#current-project')).to_have_text('ყველა')
        page.locator('#machine-back-button').click()
        expect(page.locator('#machine-menu-title')).to_have_text('პროექტები')
        expect(page.locator('#machine-all-projects')).to_have_text('◈ ყველა')
        expect(page.locator('#machine-all-projects')).to_have_attribute('aria-label', 'ყველა პროექტი')
        page.locator('#machine-menu-close').click()
        expect(page.locator('#history-scope')).to_have_text('ყველა')
        page.locator('#project-menu-button').click()
        expect(page.locator('#project-menu button[data-project=""]')).to_have_text('◈ ყველა')
    finally:
        page.evaluate('()=>localStorage.removeItem(LANGUAGE_KEY)')
