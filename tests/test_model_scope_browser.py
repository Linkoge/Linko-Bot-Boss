"""Real Chromium: the "Only for [project]" row at the top of the model settings window, with the show/hide logos.

Disposable server and data; runtime checks come from the model picker fixture."""
# ruff: noqa: F811
import os
from pathlib import Path

import pytest
from test_model_picker_browser import browser_context, choose, open_panel, page, saved, server  # noqa: F401

LONG = 'a-very-long-project-name-that-cannot-possibly-fit-on-one-line'
SIZES = [(320, 640), (360, 740), (393, 852), (1200, 900)]
FOCUSED = '()=>document.activeElement.dataset.choice||document.activeElement.id'


def add_project(page, root, name):
    path = root / 'projects' / name
    path.mkdir(exist_ok=True)
    project = page.evaluate("path=>api('/api/projects',{method:'POST',body:JSON.stringify({path})})", str(path))['id']
    page.evaluate('id=>selectProject(id)', project)
    return project


def settled(page):
    page.wait_for_function('()=>!modelSaving&&!modelOpening')


def evidence(page, name):
    if folder := os.environ.get('LINKO_VISUAL_OUTPUT'):
        page.evaluate('()=>{modelDialog.scrollTop=0;document.activeElement.blur();}')
        page.locator('#model-dialog').screenshot(path=str(Path(folder) / f'scope-{name}.png'))


def one_line(page):
    """"Only for", the project button and both logos share one row inside the window, without overlap."""
    assert page.evaluate('()=>modelDialog.scrollWidth<=modelDialog.clientWidth')
    boxes = [page.locator(s).bounding_box() for s in (
        '#only-for', '[data-choice="repo-lock"]', '[data-choice="show-codex"]', '[data-choice="show-claude"]')]
    middles = [b['y'] + b['height'] / 2 for b in boxes]
    assert max(middles) - min(middles) < 3, boxes
    for left, right in zip(boxes, boxes[1:]):
        assert left['x'] + left['width'] <= right['x'] + .5, boxes
    dialog = page.locator('#model-dialog').bounding_box()
    assert boxes[-1]['x'] + boxes[-1]['width'] <= dialog['x'] + dialog['width']
    assert all(b['width'] >= 40 and b['height'] >= 36 for b in boxes[1:]), boxes
    return boxes


@pytest.mark.parametrize('width,height', SIZES)
def test_only_for_row_replaces_the_switch_block(page, browser_context, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    add_project(page, browser_context[2], LONG)
    open_panel(page)
    settled(page)
    text = page.locator('#model-dialog').inner_text()
    for gone in ('Use for everything', 'Models shown', 'Compaction', 'Admin'):
        assert gone not in text, gone
    assert page.locator('#provider-switch, #provider-parts').count() == 0
    boxes = one_line(page)
    button = page.get_by_role('button', name=f'Separate settings only for {LONG}', exact=True)
    assert button.evaluate('n=>n.scrollWidth>n.clientWidth&&getComputedStyle(n).textOverflow==="ellipsis"')
    assert boxes[1]['y'] < page.locator('#manager-choices').bounding_box()['y']
    assert page.get_by_role('group', name='Show or hide models in this window').is_visible()
    evidence(page, f'long-{width}')


def test_toggle_copies_and_drops_the_project_settings(page, browser_context):
    add_project(page, browser_context[2], 'shop')
    open_panel(page)
    button = page.locator('[data-choice="repo-lock"]')
    assert button.get_attribute('aria-pressed') == 'false' and button.get_attribute('title').startswith('Off:')
    one_line(page)
    assert page.evaluate(FOCUSED) == 'model-close'
    page.keyboard.press('Tab')
    assert page.evaluate(FOCUSED) == 'repo-lock'
    choose(page, 'repo-lock')
    assert button.get_attribute('aria-pressed') == 'true' and 'its own copy' in button.get_attribute('title')
    choose(page, 'repo-lock')
    assert button.get_attribute('aria-pressed') == 'false'
    choose(page, 'favorite-insert-0')
    assert page.locator('[data-choice="favorite-recall-0"]').get_attribute('aria-pressed') == 'true'
    evidence(page, 'short')


def test_logos_only_change_what_is_shown(page, browser_context):
    add_project(page, browser_context[2], 'logos')
    open_panel(page)
    settled(page)
    before = saved(page)
    hide = page.get_by_role('button', name='Show Claude models', exact=True)
    assert hide.get_attribute('title') == 'Claude models are shown; tap to hide. This does not switch providers.'
    choose(page, 'show-claude')
    assert page.locator('#manager-choices .provider-card').count() == 1 and saved(page) == before
    assert hide.get_attribute('title') == 'Claude models are hidden; tap to show. This does not switch providers.'
    choose(page, 'show-claude')
    assert page.locator('#manager-choices .provider-card').count() == 2


def test_manager_provider_change_moves_the_workers(page, browser_context):
    add_project(page, browser_context[2], 'mover')
    open_panel(page)
    choose(page, 'repo-lock')  # its own copy, so the shared settings of the other tests stay
    for model, provider in (('Sonnet', 'claude'), ('Sol', 'codex')):
        choose(page, 'manager-' + model)
        assert page.evaluate('()=>modelPanel.settings.worker.provider') == provider
    choose(page, 'repo-lock')


def test_no_dangling_label_without_a_project_choice(page, browser_context):
    add_project(page, browser_context[2], 'views')
    open_panel(page)
    settled(page)
    label, button = page.locator('#only-for'), page.locator('#repo-lock-container button')
    logos = page.locator('#provider-visibility button')

    def bare():
        return label.is_hidden() and button.count() == 0

    page.evaluate("()=>{modelEnv='Other';modelEnvPanel=null;renderModels();}")  # another instance is selected
    assert bare() and logos.count() == 2 and logos.first.is_visible()
    page.evaluate("()=>{modelEnvPanel=structuredClone(modelPanel);renderModels();}")
    assert bare() and logos.last.is_enabled()
    page.evaluate("()=>{modelEnv='';modelEnvPanel=null;renderModels();}")
    assert label.is_visible() and button.count() == 1
    page.evaluate('()=>{state.staleBuild=true;renderModels();}')
    assert bare() and logos.count() == 0 and page.locator('.model-scope').is_hidden()
    page.evaluate('()=>{state.staleBuild=false;renderModels();}')
    page.locator('#model-close').click()
    page.evaluate("()=>selectProject(null)")  # the All view
    open_panel(page)
    settled(page)
    assert bare() and logos.first.is_visible()
    dialog, last = page.locator('#model-dialog').bounding_box(), logos.last.bounding_box()
    assert dialog['x'] + dialog['width'] - last['x'] - last['width'] < 24  # still right-aligned
    evidence(page, 'all-view')
