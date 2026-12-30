"""Chromium: the app reopens on the project this browser had open, not the most recently used one."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by name
import time

import pytest
from test_model_picker_browser import browser_context, page, server  # noqa: F401
from test_chat_switch_browser import make_project

KEY = 'linko-open-project'


def reopen(context, url, old, script=None):
    """Close the page and open a new one: sessionStorage is empty, localStorage remains."""
    old.close()
    new = context.new_page()
    new.set_default_timeout(10000)
    if script:
        new.add_init_script(script)
    new.goto(url)
    new.wait_for_function('()=>state.ready&&!!state.history')
    return new


def hide(page, project):
    """Hide a project on the server without this page reacting until it next refreshes."""
    page.evaluate("""p=>api(`/api/projects/${p}/visibility`,{method:'PUT',body:JSON.stringify({visible:false})})""", project)


def two_projects(page, browser_context):
    """Two projects, the second used more recently than the first and than All Projects."""
    one, chat = make_project(browser_context, count=1)
    two, _ = make_project(browser_context, count=1)
    chat.db.run('UPDATE projects SET last_used_at=? WHERE id=?', (time.time() + 1000, two))
    page.evaluate('()=>refresh(false)')
    return one, two, chat


@pytest.mark.parametrize('choice', ['project', 'all'])
def test_new_page_reopens_the_open_context(page, browser_context, choice):
    context, url, _ = browser_context
    one, two, _chat = two_projects(page, browser_context)
    page.evaluate('p=>openProject(p)', one)
    wanted = one if choice == 'project' else two
    if choice == 'all':
        page.evaluate('()=>openProject(null)')
    again = reopen(context, url, page)
    assert again.evaluate('state.project') == wanted
    again.reload()
    again.wait_for_function('()=>state.ready&&!!state.history')
    assert again.evaluate('state.project') == wanted
    again.evaluate('()=>{showAuth();return enter();}')
    assert again.evaluate('state.project') == wanted
    again.close()


@pytest.mark.parametrize('stored', ['hidden', 'missing', 'invalid', 'nothing', 'blocked', 'all'])
def test_unusable_memory_falls_back_to_recency(page, browser_context, stored):
    context, url, _ = browser_context
    one, two, _chat = two_projects(page, browser_context)
    page.evaluate('p=>openProject(p)', one)
    script = None
    if stored == 'hidden':
        # Hidden from elsewhere while this browser was closed.
        hide(page, one)
    elif stored == 'blocked':
        script = "for(const n of ['getItem','setItem']){const real=Storage.prototype[n];Storage.prototype[n]=function(...a)" \
                 "{if(this===localStorage)throw new Error('blocked');return real.apply(this,a);};}"
    else:
        page.evaluate('([k,v])=>v===null?localStorage.removeItem(k):localStorage.setItem(k,v)',
                      [KEY, {'missing': 'f' * 32, 'invalid': '{"bad', 'nothing': None, 'all': 'all'}[stored]])
    again = reopen(context, url, page, script)
    assert again.evaluate('state.project') == two
    if stored != 'blocked':
        assert again.evaluate('k=>localStorage.getItem(k)', KEY) == two
    again.close()


def test_each_window_keeps_its_project_and_the_last_selection_wins(page, browser_context):
    context, url, _ = browser_context
    one, two, _chat = two_projects(page, browser_context)
    page.evaluate('p=>openProject(p)', one)
    other = context.new_page()
    other.goto(url)
    other.wait_for_function('()=>state.ready&&!!state.history')
    other.evaluate('p=>openProject(p)', two)
    # The first window's refreshes and its project being hidden must not replace the other window's later choice.
    page.evaluate('()=>refresh()')
    assert page.evaluate('state.project') == one
    hide(page, one)
    page.evaluate('()=>refresh()')
    page.wait_for_function('p=>state.project===p', arg=two)
    assert page.evaluate('k=>localStorage.getItem(k)', KEY) == two
    # Alone, the automatic fallback is what is open, so it is remembered.
    other.close()
    page.evaluate('p=>openProject(p)', two)
    hide(page, two)
    page.evaluate('()=>refresh()')
    page.wait_for_function('p=>state.project!==p', arg=two)
    assert page.evaluate('k=>localStorage.getItem(k)', KEY) == page.evaluate("()=>state.project||'all'")


def test_selection_during_startup_wins(page, browser_context):
    context, url, _ = browser_context
    one, two, _chat = two_projects(page, browser_context)
    page.evaluate('p=>openProject(p)', one)
    held = []
    page.route('**/api/settings', lambda route: held.append(route))
    # Sign in again: the project list is already there to tap while startup is still loading.
    page.evaluate('()=>{showAuth();window.started=enter();}')
    page.evaluate('p=>{void openProject(p);}', two)
    page.wait_for_timeout(100)
    held[0].continue_()
    page.unroute('**/api/settings')
    page.evaluate('()=>started')
    assert page.evaluate('state.project') == two
    assert page.evaluate('k=>localStorage.getItem(k)', KEY) == two


def test_startup_with_no_visible_projects_has_safe_fallback(page, browser_context):
    context, url, _ = browser_context
    make_project(browser_context, count=1)
    page.evaluate('()=>refresh(false)')
    visible = page.evaluate('()=>state.portfolio.projects.filter(p=>p.visible!==false).map(p=>p.id)')
    again = page
    try:
        for project in visible:
            hide(page, project)
        page.evaluate("k=>localStorage.setItem(k,'all')", KEY)
        again = reopen(context, url, page)
        assert again.evaluate('state.project') is None
        assert again.evaluate('state.history.conversation.project_id') is None
        again.locator('#project-menu-button').click()
        assert again.locator('#all-projects').count() == 0
    finally:
        for project in visible:
            again.evaluate("p=>api(`/api/projects/${p}/visibility`,{method:'PUT',body:JSON.stringify({visible:true})})", project)
