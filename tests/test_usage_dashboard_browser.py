"""The usage dashboard on the real accounting of a disposable Main, other machines and registered instances."""
import json
import re
from datetime import datetime, timezone

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import serving
from usage_fleet_fixture import NOW, PROGRAM, figures, seed_fleet

MAIN_GROUP = ('Main', 'Coding', 'Atlas', 'ili')
INSTANCES = ('kax', 'lol', 'iaa', 'qee')


def sign_in(page, url, root):
    page.goto(url)
    page.locator('#username').fill('owner')
    page.locator('#password').fill('disposable-usage-password')
    page.locator('#setup-token').fill((root / 'data/setup-token').read_text())
    page.locator('#login-button').click()
    page.wait_for_function('()=>state.ready&&!!state.history')


def compact(page, value):
    return page.evaluate("n=>new Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:1}).format(n)", value)


def shows(page, tokens):
    """The selection holds exactly these tokens, and the page shows them in short."""
    page.wait_for_function('n=>summarize().all.tokens===n', arg=tokens)
    expect(page.locator('#tokens-total')).to_have_text(compact(page, tokens))


def fits(page):
    """Nothing scrolls sideways and no text is cut off."""
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.evaluate("""()=>[...document.querySelectorAll('button,summary,h2,strong,td,th,.name')].filter(node=>
        node.checkVisibility()&&(node.scrollWidth>node.clientWidth+1&&getComputedStyle(node).display!=='inline'||
        node.getBoundingClientRect().right>innerWidth||node.getBoundingClientRect().left<0)).map(node=>node.outerHTML)""") == []


@pytest.fixture(scope='module')
def fleet(tmp_path_factory):
    """(browser context, url, exact figures per installation) of a signed-in owner."""
    root = tmp_path_factory.mktemp('usage-fleet')
    with pytest.MonkeyPatch.context() as patch:
        listed = root / 'machines.json'
        patch.setenv('AI_MANAGER_MACHINES_FILE', str(listed))
        view, _ = seed_fleet(root, patch, listed).view()
        with serving(root, PROGRAM) as (url, _), sync_playwright() as playwright:
            context = playwright.chromium.launch().new_context(viewport={'width': 360, 'height': 740}, has_touch=True)
            page = context.new_page()
            sign_in(page, url, root)
            page.close()
            yield context, url, figures(view)


@pytest.fixture
def new_page(fleet):
    context, url, _ = fleet
    page = context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.clock.set_fixed_time(datetime.fromtimestamp(NOW, timezone.utc))
    yield page, url
    page.close()
    assert errors == []


@pytest.fixture
def dashboard(new_page):
    page, url = new_page
    page.goto(url + '/usage')
    expect(page.locator('#dashboard')).to_be_visible()
    return page


def group(page, name):
    return page.locator('#groups').get_by_role('button', name=name)


def period(page, name):
    return page.get_by_role('group', name='Period').get_by_role('button', name=name, exact=True)


def lines(page):
    """[(name, price, tokens)] of the installation list."""
    return [tuple(line) for line in page.locator('#installation-list button').evaluate_all(
        "nodes=>nodes.map(node=>[...node.children].map(part=>part.firstChild.textContent))")]


def test_the_dashboard_opens_over_the_app_and_x_and_back_return_to_the_same_place(new_page):
    page, url = new_page
    page.goto(url)
    page.wait_for_function('()=>state.ready&&!!state.history')
    page.locator('.tabs button', has_text='Tasks').click()
    expect(page.locator('#view-tasks')).to_be_visible()
    page.evaluate("window.sameDocument=true;document.getElementById('message-input').value='unsent'")
    tabs = len(page.context.pages)
    frame, link = page.frame_locator('#usage-page iframe'), page.get_by_role('link', name='Usage dashboard')
    page.locator('#usage-button').click()

    def closed():
        expect(page.locator('#usage-page')).to_be_hidden()
        expect(page.locator('iframe')).to_have_count(0)
        page.wait_for_function('()=>!history.state?.usagePage')
        assert page.evaluate("window.sameDocument && document.getElementById('message-input').value") == 'unsent'
        expect(page.locator('#view-tasks')).to_be_visible()
        expect(link).to_be_focused()

    for leave in (lambda: frame.get_by_role('button', name='Close usage dashboard').click(), page.go_back,
                  lambda: page.keyboard.press('Escape')):
        link.click()
        expect(frame.locator('#groups')).to_be_visible()
        assert len(page.context.pages) == tabs and page.url == url + '/'
        box = page.locator('#usage-page iframe').bounding_box()
        assert (box['x'], box['y'], box['width'], box['height']) == (0, 0, 360, 740)
        leave()
        closed()
    page.route('**/usage', lambda route: route.abort())
    link.click()
    expect(page.locator('#notice')).to_contain_text('could not be opened')
    expect(page.locator('#usage-page')).to_be_hidden()


def test_x_leads_to_the_app_when_the_page_was_opened_by_its_address(dashboard, fleet):
    assert dashboard.get_by_role('heading', level=1).inner_text() == 'Usage dashboard'
    assert dashboard.evaluate("getComputedStyle(document.body).backgroundColor") == 'rgb(16, 20, 30)'
    assert dashboard.locator('meta[name="theme-color"]').get_attribute('content') == '#10141e'
    dashboard.get_by_role('button', name='Close usage dashboard').click()
    dashboard.wait_for_url(fleet[1] + '/')


def test_groups_switch_the_whole_page_and_ili_counts_in_main_only(dashboard, fleet):
    exact = fleet[2]
    sums = {name: [sum(exact[item][part] for item in items) for part in (0, 1)]
            for name, items in (('Main', MAIN_GROUP), ('Instances', INSTANCES))}
    main, instances = group(dashboard, 'Main'), group(dashboard, 'Instances')
    assert main.bounding_box()['y'] == instances.bounding_box()['y']
    for name, tile in (('Main', main), ('Instances', instances)):
        expect(tile.locator('strong')).to_have_text(f'${sums[name][0]:,.0f}')
    expect(main).to_have_attribute('aria-pressed', 'true')
    shows(dashboard, sums['Main'][1])
    found = lines(dashboard)
    assert found[0][0] == 'Main' and {line[0] for line in found} == set(MAIN_GROUP)
    assert {line[0]: line[1] for line in found} == {name: f'${exact[name][0]:,.0f}' for name in MAIN_GROUP}
    expect(dashboard.locator('#installation-list button', has_text='Atlas')).to_contain_text('offline')

    instances.click()
    expect(instances).to_have_attribute('aria-pressed', 'true')
    shows(dashboard, sums['Instances'][1])
    found = lines(dashboard)
    assert [line[0] for line in found] == ['kax', 'lol', 'iaa', 'qee', 'kit'] and found[-1] == ('kit', 'no data yet')
    assert all(line[2] == compact(dashboard, exact[line[0]][1]) for line in found[:-1])
    rows = dashboard.locator('#rows tr')
    expect(rows.first).to_contain_text('claude-opus-5-5')
    expect(rows.last).to_contain_text('unknown')  # a model without a price is never $0
    # Neither the sum of both nor anything but whole dollars is on the page.
    text = dashboard.locator('main').inner_text()
    assert f"${sums['Main'][0] + sums['Instances'][0]:,.0f}" not in text
    assert '≈' not in text and not re.search(r'\$[\d,]*\.\d', text)


def test_each_period_and_cumulative_apply_to_both_charts(dashboard):
    toggle = dashboard.get_by_role('button', name='Cumulative')
    selected = dashboard.locator('[data-preset][aria-pressed="true"]')
    expect(selected).to_have_text('All time')
    for name, bars, label in (('Day', 13, 'hour'), ('Week', 7, 'day'), ('Month', 30, 'day'), ('Year', 53, 'week'),
                              ('All time', 30, 'day')):
        period(dashboard, name).click()
        expect(selected).to_have_text(name)
        for chart in ('price', 'tokens'):
            expect(dashboard.locator(f'#{chart}-reading')).to_have_text('Per ' + label)
        assert dashboard.evaluate('state.chart.length') == bars
        total = dashboard.evaluate('(({all})=>[all.best,all.tokens])(summarize())')
        assert total[1] > 0
        assert dashboard.evaluate("['best','tokens'].map(key=>state.chart.reduce((sum,b)=>sum+b.total[key],0))") == pytest.approx(total)
        toggle.click()
        expect(toggle).to_have_attribute('aria-pressed', 'true')
        expect(selected).to_have_text(name)  # a separate switch, not another period
        price = dashboard.locator('[data-group="main"] strong').inner_text()
        for chart, end in (('price', price), ('tokens', f'{total[1]:,} tokens')):
            dashboard.locator(f'#{chart}-plot').focus()
            dashboard.keyboard.press('End')
            expect(dashboard.locator(f'#{chart}-reading')).to_have_text(re.compile(' · ' + re.escape(end) + '$'))
        values = dashboard.evaluate('state.chart.map(b=>b.total.tokens)')
        assert values == sorted(values)
        toggle.click()
        expect(toggle).to_have_attribute('aria-pressed', 'false')


def test_charts_are_read_by_touch_and_keys(dashboard):
    plot, reading = dashboard.locator('#price-plot'), dashboard.locator('#price-reading')
    box = plot.bounding_box()
    dashboard.touchscreen.tap(box['x'] + box['width'] - 12, box['y'] + 60)
    expect(reading).to_have_text(re.compile(r'^Jan 30 · \$\d+$'))
    expect(dashboard.locator('#tokens-reading')).to_have_text('Per day')
    dashboard.keyboard.press('ArrowLeft')
    expect(reading).to_have_text(re.compile(r'^Jan 29 · \$\d+$'))
    dashboard.keyboard.press('Home')
    expect(reading).to_have_text(re.compile(r'^Jan 1 · \$\d+$'))
    period(dashboard, 'Week').focus()
    expect(reading).to_have_text('Per day')


def test_an_installation_filters_the_page_and_the_whole_group_comes_back(dashboard, fleet):
    exact = fleet[2]
    whole = sum(exact[name][1] for name in MAIN_GROUP)
    button = dashboard.locator('#installation-list button', has_text='Coding')
    button.click()
    expect(button).to_have_attribute('aria-pressed', 'true')
    expect(dashboard.locator('#filters')).to_have_text('Coding')
    expect(dashboard.locator('#price-total')).to_have_text(f"${exact['Coding'][0]:,.0f}")
    shows(dashboard, exact['Coding'][1])
    dashboard.get_by_role('button', name='Projects', exact=True).click()
    expect(dashboard.locator('#rows .name')).to_contain_text(['Machine Pulse', 'Website', 'Deleted project'])
    dashboard.locator('#rows').get_by_role('button', name='Website').click()
    expect(dashboard.locator('#filters')).to_have_text('Coding · Website')
    dashboard.locator('#installation-list button', has_text='ili').click()  # straight to another one
    expect(dashboard.locator('#filters')).to_have_text('ili · Website')
    dashboard.get_by_role('button', name='Show all of Main').click()
    expect(dashboard.locator('#filter-bar')).to_be_hidden()
    shows(dashboard, whole)

    group(dashboard, 'Instances').click()
    dashboard.locator('#installation-list button', has_text='kit').click()
    for value in ('#price-total', '#tokens-total'):
        expect(dashboard.locator(value)).to_have_text('no data yet')
    dashboard.get_by_role('button', name='Show all instances').click()
    expect(dashboard.locator('#price-total')).to_be_hidden()


def test_the_breakdown_names_sorts_and_filters(dashboard):
    dashboard.get_by_role('button', name='Projects', exact=True).click()
    names = dashboard.locator('#rows .name')
    expect(names.first).to_have_text('Linko-Bot-Boss')
    found = [' '.join(text.split()) for text in names.all_inner_texts()]
    assert sorted(found) == sorted(['Linko-Bot-Boss', 'Website Main', 'Website Coding', 'Machine Pulse', 'Deleted project',
                                    'Library', 'Map tiles', 'No project'])  # both deleted ones are one line
    sort = dashboard.locator('[data-sort="name"]')
    sort.click()
    expect(names.first).to_have_text('Deleted project')
    expect(sort.locator('..')).to_have_attribute('aria-sort', 'ascending')
    sort.click()
    expect(names.first).to_contain_text('Website')
    dashboard.locator('[data-sort="tokens"]').click()
    expect(names.first).to_have_text('Linko-Bot-Boss')
    dashboard.get_by_role('button', name='Agents', exact=True).click()
    rows = dashboard.locator('#rows tr')
    expect(rows).to_contain_text(['Manager'])
    dashboard.locator('#rows').get_by_role('button', name='Office').press('Enter')
    expect(dashboard.locator('#filters')).to_have_text('Office')
    expect(rows).to_have_count(1)
    expect(dashboard.locator('#rows button')).to_be_focused()
    dashboard.keyboard.press('Enter')
    expect(dashboard.locator('#filter-bar')).to_be_hidden()


def test_more_and_technical_details_are_closed_at_first_and_work(dashboard):
    more, technical = dashboard.locator('#more'), dashboard.locator('#technical')
    for part in (more, technical):
        expect(part).not_to_have_attribute('open', '')
    before = dashboard.locator('main').inner_text()
    assert not re.search('stale|missing|archive|price source', before, re.I)
    more.locator('summary').click()
    dashboard.locator('#custom-from').fill('30/01/2027 08:00')
    dashboard.locator('#custom-to').fill('30/01/2027 12:00')
    dashboard.get_by_role('button', name='Apply').click()
    more.locator('summary').click()
    expect(more.locator('summary')).to_have_text('More Custom range: 30/01/2027 08:00 – 30/01/2027 12:00')
    expect(dashboard.locator('#custom')).to_be_hidden()
    period(dashboard, 'All time').click()
    expect(more.locator('summary')).to_have_text('More')
    technical.locator(':scope > summary').click()
    for text in ('Atlas · offline', 'It could not be reached', 'kit · Coding · no data yet', 'Archive', 'Missing prices', 'Assumed prices',
                 'Price history', 'Every part has a price.', 'Bot Boss'):
        expect(technical).to_contain_text(text)
    group(dashboard, 'Instances').click()
    expect(technical).to_contain_text('Part of the price is unknown')
    expect(technical.locator('#version')).to_contain_text(re.compile(r'\d'))


@pytest.mark.parametrize('width', [320, 360, 1280])
def test_nothing_is_cut_off(dashboard, width):
    dashboard.set_viewport_size({'width': width, 'height': 740})
    if width >= 360:  # one centred row
        first, last = period(dashboard, 'Day').bounding_box(), dashboard.locator('#cumulative').bounding_box()
        assert abs(first['y'] + first['height'] / 2 - last['y'] - last['height'] / 2) < 1
        assert abs(first['x'] - (width - last['x'] - last['width'])) < 8
    for name in ('Main', 'Instances'):
        group(dashboard, name).click()
        for dimension in ('Models', 'Projects', 'Agents'):
            dashboard.get_by_role('button', name=dimension, exact=True).click()
            fits(dashboard)
    dashboard.locator('#installation-list button', has_text='kit').click()
    for part in ('#more', '#technical'):
        dashboard.locator(part + ' > summary').click()
    fits(dashboard)


def test_a_failed_load_offers_another_try_and_names_stay_text(new_page):
    page, url = new_page
    markup = '<img src=x onerror=window.injected=1>'
    page.route('**/api/usage/combined', lambda route: route.fulfill(status=503, json={}))
    page.goto(url + '/usage')
    expect(page.locator('#load-status')).to_have_text('Usage data is temporarily unavailable.')
    expect(page.locator('#dashboard')).to_be_hidden()
    page.unroute('**/api/usage/combined')

    def renamed(route):
        answer = route.fetch()
        data = answer.json()
        for item, name in zip(data['installations'], [markup, 'W' * 60]):
            item.update(name=name, projects={key: name for key in item['projects']})
        route.fulfill(response=answer, body=json.dumps(data))
    page.route('**/api/usage/combined', renamed)
    page.get_by_role('button', name='Try again').click()
    expect(page.locator('#dashboard')).to_be_visible()
    page.get_by_role('button', name='Projects', exact=True).click()
    expect(page.locator('#installation-list .name').first).to_have_text(markup)
    page.locator('#installation-list button').nth(1).click()
    page.locator('#technical > summary').click()
    fits(page)
    assert page.locator('main img').count() == 0 and page.evaluate('window.injected') is None


def test_an_installation_that_shows_only_itself_has_one_price(fleet, tmp_path, monkeypatch):
    listed = tmp_path / 'machines.json'
    monkeypatch.setenv('AI_MANAGER_MACHINES_FILE', str(listed))
    exact = figures(seed_fleet(tmp_path, monkeypatch, listed).view()[0])['Main']
    with serving(tmp_path, PROGRAM.replace("'AI_MANAGER_MACHINE_ROLE'] = 'main'", "'AI_MANAGER_MACHINE_ROLE'] = ''")) as (url, root):
        page = fleet[0].browser.new_page(viewport={'width': 360, 'height': 740})
        page.clock.set_fixed_time(datetime.fromtimestamp(NOW, timezone.utc))
        sign_in(page, url, root)
        page.goto(url + '/usage')
        expect(page.locator('#own-price strong')).to_have_text(re.compile(r'^\$[\d,]+$'))
        shows(page, exact[1])
        for hidden in ('#groups', '#installations'):
            expect(page.locator(hidden)).to_be_hidden()
        page.get_by_role('button', name='Projects', exact=True).click()
        expect(page.locator('#rows')).to_contain_text('Linko-Bot-Boss')
        page.locator('#rows').get_by_role('button', name='Website').click()
        page.get_by_role('button', name='Show all').click()
        period(page, 'Day').click()
        expect(page.locator('#price-reading')).to_have_text('Per hour')
        fits(page)
        page.close()
