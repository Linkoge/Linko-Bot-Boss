"""Real Chromium, two origins: a new launch of the installed app returns to where it was closed, and a hold on the machine
button returns to the project viewed before this one."""
import secrets

from playwright.sync_api import expect, sync_playwright

from test_machine_back_browser import BACK, ready, save, server

# The installed app's window, which is what Chromium reports for `display: standalone`.
INSTALLED = '''{const real=window.matchMedia.bind(window);
window.matchMedia=q=>q==='(display-mode: standalone)'?{matches:true,addEventListener(){}}:real(q);}'''


def login(page, url, root, password):
    page.goto(url)
    page.locator('#username').fill('owner')
    page.locator('#password').fill(password)
    page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    ready(page)


def add_projects(page, root, *names):
    ids = []
    for name in names:
        (root / 'projects' / name).mkdir()
        ids.append(page.evaluate("async path=>(await api('/api/projects',{method:'POST',body:JSON.stringify({path})})).id",
                                 str(root / 'projects' / name)))
    page.evaluate('()=>refresh(false)')
    return ids


def show(page, project):
    page.evaluate('async id=>{await openProject(id)}', project)


def on(page, url, project):
    page.wait_for_url(url + '/')
    ready(page)
    page.wait_for_function('id=>state.project===id', arg=project)


def hold(page, url, project):
    """A real press and release on the control, longer than the hold."""
    box = page.locator(BACK).bounding_box()
    page.mouse.move(box['x'] + 22, box['y'] + 22)
    page.mouse.down()
    page.wait_for_timeout(700)
    page.mouse.up()
    on(page, url, project)


def hint(page, name):
    expect(page.locator(BACK)).to_have_accessible_name('All machines and projects. Hold to go to ' + name)


def launch(context, old, start):
    """Close the app's window and start it again from its own start page."""
    old.close()
    page = context.new_page()
    page.set_default_timeout(15000)
    page.goto(start)
    return page


def switch(page, url, project):
    page.evaluate('([url,id])=>switchMachine(state.machines.find(m=>m.url===url),id)', [url, project])
    on(page, url, project)


def test_relaunch_and_hold_across_projects_and_machines(tmp_path):
    roots = tmp_path / 'a', tmp_path / 'b'
    password = secrets.token_urlsafe(16)
    coding_server = server(roots[1], 'localhost')
    coding = coding_server.__enter__()
    running = True
    try:
        with server(roots[0], '127.0.0.1') as main, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={'width': 390, 'height': 800})
            context.add_init_script(INSTALLED)
            page = context.new_page()
            page.set_default_timeout(15000)
            machines = [('Main', main), ('Coding', coding)]
            ids = {}
            for url, root, names in ((coding, roots[1], ('Cedar', 'Cobalt')), (main, roots[0], ('Maple', 'Moss'))):
                login(page, url, root, password)
                save(page, machines)
                ids.update(zip(names, add_projects(page, root, *names)))

            # Same machine: the hold alternates between the last two, and a tap still only opens the menu.
            show(page, ids['Maple'])
            show(page, ids['Moss'])
            hint(page, 'Maple')
            show(page, ids['Moss'])  # revisiting keeps the other one
            hint(page, 'Maple')
            page.locator(BACK).click()
            expect(page.locator('#machine-menu')).to_be_visible()
            assert page.evaluate('()=>state.project') == ids['Moss']
            page.keyboard.press('Escape')
            page.wait_for_function('()=>!history.state?.machineMenu')
            hold(page, main, ids['Maple'])
            hint(page, 'Moss')
            page.reload()
            on(page, main, ids['Maple'])
            hint(page, 'Moss')
            page = launch(context, page, main + '/')
            on(page, main, ids['Maple'])
            hint(page, 'Moss')

            # Across machines, both ways, through a close and a new launch from Main's start page.
            switch(page, coding, ids['Cedar'])
            hint(page, 'Main')
            page = launch(context, page, main + '/')
            on(page, coding, ids['Cedar'])
            hint(page, 'Main')
            hold(page, main, ids['Maple'])
            hint(page, 'Coding')
            hold(page, coding, ids['Cedar'])
            show(page, ids['Cobalt'])
            hint(page, 'Cedar')
            page = launch(context, page, main + '/')
            on(page, coding, ids['Cobalt'])  # the project last open there, not the one the switch asked for
            hint(page, 'Cedar')
            hold(page, coding, ids['Cedar'])

            # Back returns without a word from the other machine; the hold still knows what was just left.
            switch(page, main, ids['Moss'])
            page.go_back()
            on(page, coding, ids['Cedar'])
            hint(page, 'Main')
            hold(page, main, ids['Moss'])

            # An explicit destination wins over the saved one.
            switch(page, coding, ids['Cobalt'])
            page = launch(context, page, f"{main}/#from={coding}&project={ids['Maple']}")
            page.wait_for_url(main + '/')
            on(page, main, ids['Maple'])

            # A browser tab and the share screen's link stay on the machine they opened.
            switch(page, coding, ids['Cedar'])
            page = launch(context, page, main + '/share')
            page.locator('a[href="/"]').click()
            on(page, main, ids['Maple'])

            # A saved project that is gone is not offered, and the hold opens the menu instead.
            show(page, ids['Moss'])
            hint(page, 'Maple')
            page.evaluate("""async id=>{await api(`/api/projects/${id}/visibility`,{method:'PUT',body:JSON.stringify({visible:false})});
              await refresh(false)}""", ids['Maple'])
            expect(page.locator(BACK)).to_have_accessible_name('All machines and projects')
            page.locator(BACK).click(button='right')
            expect(page.locator('#machine-menu')).to_be_visible()
            page.keyboard.press('Escape')
            page.wait_for_function('()=>!history.state?.machineMenu')

            # A machine that stopped answering: neither the launch nor the hold leaves this one.
            switch(page, coding, ids['Cedar'])
            page = launch(context, page, main + '/share')  # signed in, but no resume from here
            coding_server.__exit__(None, None, None)
            running = False
            page.evaluate("url=>localStorage.setItem('ai-manager-machine-away',url)", coding)
            page = launch(context, page, main + '/')
            on(page, main, ids['Moss'])
            expect(page.locator('#notice-text')).to_contain_text('Coding is unavailable')
            page.evaluate("url=>localStorage.setItem('linko-previous-project',JSON.stringify({url,project:null}))", coding)
            page.evaluate('()=>renderMachineBack()')
            page.locator(BACK).click(button='right')
            expect(page.locator('#machine-menu-problem')).to_have_text('Coding is unavailable.')
            assert page.url == main + '/'
            page.reload()
            on(page, main, ids['Moss'])
            browser.close()
    finally:
        if running:
            coding_server.__exit__(None, None, None)
