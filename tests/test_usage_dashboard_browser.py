"""The usage dashboard on the real accounting of a disposable Main, other machines and registered instances."""
import json
import re
from datetime import datetime, timezone

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import serving
from usage_fleet_fixture import NOW, PROGRAM, figures, seed_fleet

MACHINES = ('Main', 'Coding', 'Atlas', 'AdminX', 'Browser')
INSTANCES = ('kax', 'lol', 'iaa', 'qee', 'ili')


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
    total = page.locator('#chart-total')
    if page.evaluate("state.measure") == 'tokens':
        expect(total).to_have_text(compact(page, tokens))
    else:
        expect(total).to_have_text(re.compile(r'^(\$[\d,]+|unknown|no data yet)$'))


def fits(page):
    """Nothing scrolls sideways and no text is cut off."""
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.evaluate("""()=>[...document.querySelectorAll('button,summary,h2,strong,.name,.number,.bar-value,.bar-name span')].filter(node=>node.checkVisibility()&&(
        node.scrollWidth>node.clientWidth+1&&getComputedStyle(node).display!=='inline'&&node.parentElement.className!=='bar-name'||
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


def option(page, name):
    """Choose something inside More, which may be closed."""
    if page.locator('#more').get_attribute('open') is None:
        page.locator('#more > summary').click()
    page.locator('#more').get_by_role('button', name=name, exact=True).click()


def bar(page, name):
    return page.locator('.bars button').filter(has=page.locator('.bar-name').get_by_text(name, exact=True))


def sums(page):
    """What the page calculates: every chart's bars and the total, in exact dollars and tokens."""
    return page.evaluate("""()=>{const view=summarize(),pair=total=>[total.best,total.tokens],
        bars=list=>Object.fromEntries(list.map(({item,total})=>[item?.name??'Everything else',pair(total)]));
        return {machines:bars(view.machines),instances:bars(view.instances),all:pair(view.all)};}""")


def added(pairs):
    return [sum(part) for part in zip(*pairs)]


def adds_up(page):
    """Every installation is counted once: the machines make up "Everything else", and with the instances the total."""
    found = sums(page)
    assert list(found['instances'])[-1] == 'Everything else'
    assert added(found['machines'].values()) == pytest.approx(found['instances']['Everything else'])
    assert added(found['instances'].values()) == pytest.approx(found['all'])
    return found


def period(page, name):
    return page.get_by_role('group', name='Period').get_by_role('button', name=name, exact=True)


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
        expect(frame.locator('#periods')).to_be_visible()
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


def test_bars_show_every_installation_once_and_add_up_to_everything(dashboard, fleet):
    exact = fleet[2]
    found = adds_up(dashboard)
    assert list(found['machines']) == list(MACHINES) and list(found['instances']) == [*INSTANCES, 'kit', 'Everything else']
    for name in MACHINES:  # Coding hosts all instances, and its bar has only its own Bot Boss
        assert found['machines'][name] == pytest.approx(exact[name])
        expect(bar(dashboard, name)).to_contain_text(f'${exact[name][0]:,.0f}')
    for name in INSTANCES:
        assert found['instances'][name] == pytest.approx(exact[name])
    total, rest = added(exact.values()), added(exact[name] for name in MACHINES)
    assert found['all'] == pytest.approx(total)
    expect(dashboard.locator('#chart-total')).to_have_text(f'${total[0]:,.0f}')
    expect(bar(dashboard, 'Everything else')).to_have_attribute(
        'aria-label', f'Everything else, ${rest[0]:,.0f}, all machines together')
    colour = "node=>getComputedStyle(node.querySelector('.bar-fill')).backgroundColor"
    assert bar(dashboard, 'Everything else').evaluate(colour) != bar(dashboard, 'kax').evaluate(colour)
    # States instead of $0, and a word about figures that may be behind.
    expect(bar(dashboard, 'kit')).to_have_attribute('aria-label', 'kit, no data yet')
    assert '$' not in bar(dashboard, 'kit').inner_text()
    expect(dashboard.locator('#machines-note')).to_have_text('Atlas: offline')
    text = dashboard.locator('main').inner_text()
    assert '≈' not in text and not re.search(r'\$[\d,]*\.\d', text)

    option(dashboard, 'Tokens')
    shows(dashboard, total[1])
    expect(bar(dashboard, 'kax')).to_contain_text(compact(dashboard, exact['kax'][1]))
    parts = []
    for provider in ('OpenAI', 'Anthropic'):
        option(dashboard, provider)
        part = adds_up(dashboard)
        assert 0 < part['all'][1] < total[1]
        expect(dashboard.locator('#chart-total')).to_have_text(compact(dashboard, part['all'][1]))
        parts.append(part['all'])
    # lol has a model that nobody can name. It counts only under All, and the page says so.
    unnamed = total[1] - added(parts)[1]
    assert unnamed > 0
    expect(dashboard.locator('#range-note')).to_contain_text(
        f'{compact(dashboard, unnamed)} tokens of an unknown provider count only under All')
    option(dashboard, 'Dollars')
    for name in ('Week', 'Day'):
        period(dashboard, name).click()
        assert adds_up(dashboard)['all'][0] > 0


def test_one_chart_shows_dollars_or_tokens_for_each_period(dashboard):
    selected = dashboard.locator('[data-preset][aria-pressed="true"]')
    expect(selected).to_have_text('All time')
    expect(dashboard.locator('#chart-heading')).to_have_text('Price')
    reading, plot = dashboard.locator('#chart-reading'), dashboard.locator('#chart-plot')
    for name, bars, label in (('Day', 13, 'hour'), ('Week', 7, 'day'), ('Month', 30, 'day'), ('Year', 53, 'week'),
                              ('All time', 30, 'day')):
        period(dashboard, name).click()
        expect(selected).to_have_text(name)
        expect(reading).to_have_text('Per ' + label)
        assert dashboard.evaluate('state.chart.length') == bars
        total = dashboard.evaluate('(({all})=>[all.best,all.tokens])(summarize())')
        assert total[1] > 0
        assert dashboard.evaluate("['best','tokens'].map(key=>state.chart.reduce((sum,b)=>sum+b.total[key],0))") == pytest.approx(total)
        option(dashboard, 'Cumulative')
        expect(selected).to_have_text(name)  # a separate switch, not another period
        for measure, heading, end in (('Dollars', 'Price', f'${total[0]:,.0f}'), ('Tokens', 'Tokens', f'{total[1]:,} tokens')):
            option(dashboard, measure)
            expect(dashboard.locator('#chart-heading')).to_have_text(heading)
            plot.focus()
            dashboard.keyboard.press('End')
            expect(reading).to_have_text(re.compile(' · ' + re.escape(end) + '$'))
        values = dashboard.evaluate('state.chart.map(b=>b.total.tokens)')
        assert values == sorted(values)
        option(dashboard, 'Cumulative')
        expect(dashboard.locator('#cumulative')).to_have_attribute('aria-pressed', 'false')


def test_the_chart_is_read_by_touch_and_keys(dashboard):
    plot, reading = dashboard.locator('#chart-plot'), dashboard.locator('#chart-reading')
    plot.scroll_into_view_if_needed()
    box = plot.bounding_box()
    dashboard.touchscreen.tap(box['x'] + box['width'] - 12, box['y'] + 60)
    expect(reading).to_have_text(re.compile(r'^Jan 30 · \$\d+$'))
    dashboard.keyboard.press('ArrowLeft')
    expect(reading).to_have_text(re.compile(r'^Jan 29 · \$\d+$'))
    dashboard.keyboard.press('Home')
    expect(reading).to_have_text(re.compile(r'^Jan 1 · \$\d+$'))
    period(dashboard, 'Week').focus()
    expect(reading).to_have_text('Per day')


def axis(page):
    return page.evaluate('[state.axis.lead,...state.axis.labels.map(label=>label.text)]')


@pytest.mark.parametrize('width', [360, 400])
def test_as_many_date_labels_as_fit_and_never_an_ambiguous_one(dashboard, width):
    dashboard.set_viewport_size({'width': width, 'height': 800})
    period(dashboard, 'Month').click()
    assert axis(dashboard) == ['Jan', *map(str, range(1, 31, 2))]
    period(dashboard, 'Week').click()
    assert axis(dashboard) == ['Jan', *map(str, range(24, 31))]
    period(dashboard, 'Year').click()
    found = axis(dashboard)
    assert len(found) >= 6 and set(found[1:]) <= set('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split())
    period(dashboard, 'Day').click()
    expect(dashboard.locator('#chart-reading')).to_have_text('Per hour')
    assert axis(dashboard)[:4] == ['Jan 30', '00:00', '02:00', '04:00']
    # A new month is named where it begins.
    labels = """([days,size,at])=>{const first=Date.parse(at)/dayMs,chart=[];
        for(let start=first;start<first+days;start+=size.days)chart.push({start,end:start+size.days-1});
        const context=document.createElement('canvas').getContext('2d');context.font='11px sans-serif';
        const width=document.getElementById('chart-plot').clientWidth;
        const axis=fitAxis(chart,size,width,text=>context.measureText(text).width,46,width-8);
        return [axis.lead,...axis.labels.map(label=>label.text)];}"""
    found = dashboard.evaluate(labels, [30, {'days': 1}, '2026-12-04'])
    assert found[:5] == ['Dec', '4', '6', '8', '10']
    found = dashboard.evaluate(labels, [30, {'days': 1}, '2026-12-16'])
    assert found[:2] == ['Dec', '16'] and found[found.index('Jan') + 1] in ('3', '4')
    assert dashboard.evaluate(labels, [7, {'days': 1}, '2026-12-29']) == ['Dec', '29', '30', '31', 'Jan', '2', '3', '4']
    found = dashboard.evaluate(labels, [98, {'days': 7}, '2026-12-28'])  # a few months by week
    assert found[0] == 'Dec' and 'Jan 4' in found and len(found) >= 6
    found = dashboard.evaluate(labels, [540, {'days': 7}, '2026-02-02'])  # the same month twice
    assert found[0] == '2026' and '2027' in found
    # Whatever the range: at least five labels when there are that many buckets, and none over another.
    assert dashboard.evaluate("""()=>{const wrong=[],context=document.createElement('canvas').getContext('2d');
        context.font='11px '+getComputedStyle(document.body).fontFamily;
        const plot=document.getElementById('chart-plot').clientWidth,day=Date.parse('2027-01-03')/dayMs;
        const check=(name,chart,size)=>{const {labels}=fitAxis(chart,size,plot,text=>context.measureText(text).width,46,plot-8);
          if(labels.length<Math.min(chart.length,5)||labels.some((l,i)=>i&&l.left<labels[i-1].right)||
            labels.some(l=>l.left<40||l.right>plot))wrong.push([name,chart.length,labels.map(l=>l.text).join(' ')]);};
        for(let count=1;count<=92;count++)check('days',Array.from({length:count},(_,i)=>({start:day+i,end:day+i})),{days:1});
        for(let count=14;count<=80;count++)check('weeks',Array.from({length:count},(_,i)=>({start:day+7*i,end:day+7*i+6})),{days:7});
        for(const size of [1,5,15,60])for(let count=1;count<=100;count++)if(count!==8)
          check('minutes '+size,Array.from({length:count},(_,i)=>({start:day*1440+420+size*i,end:day*1440+420+size*(i+1)})),{minutes:size});
        for(let count=19;count<=120;count+=3){const chart=[];for(let start=day,i=0;i<count;i++){const next=nextBucket(start,{months:1});
          chart.push({start,end:next-1});start=next;}check('months',chart,{months:1});}
        return wrong;}""") == []


def test_a_bar_filters_the_page_and_every_bar_stays(dashboard, fleet):
    exact = fleet[2]
    whole = added(exact.values())
    option(dashboard, 'Tokens')
    before = sums(dashboard)
    coding = bar(dashboard, 'Coding')
    coding.click()
    expect(coding).to_have_attribute('aria-pressed', 'true')
    expect(coding).to_be_focused()
    expect(dashboard.locator('.bars [aria-pressed="true"]')).to_have_count(1)
    expect(dashboard.locator('#filters')).to_have_text('Coding')
    shows(dashboard, exact['Coding'][1])
    expect(dashboard.locator('#rows .name')).to_contain_text(['Machine Pulse', 'Website', 'Deleted project'])
    after = sums(dashboard)
    assert after['machines'] == before['machines'] and after['instances'] == before['instances']
    dashboard.keyboard.press('Enter')  # again clears it
    expect(dashboard.locator('#filter-bar')).to_be_hidden()
    shows(dashboard, whole[1])
    bar(dashboard, 'Everything else').click()
    expect(dashboard.locator('#filters')).to_have_text('Everything else')
    expect(bar(dashboard, 'Everything else')).to_have_attribute('aria-pressed', 'true')
    shows(dashboard, added(exact[name] for name in MACHINES)[1])
    bar(dashboard, 'ili').click()  # straight to another one
    expect(dashboard.locator('#filters')).to_have_text('ili')
    dashboard.locator('#rows').get_by_role('button', name='Library').click()
    expect(dashboard.locator('#filters')).to_have_text('ili · Library')
    dashboard.get_by_role('button', name='Show all', exact=True).click()
    expect(dashboard.locator('#filter-bar')).to_be_hidden()
    shows(dashboard, whole[1])
    bar(dashboard, 'kit').click()
    expect(dashboard.locator('#chart-total')).to_have_text('no data yet')


def test_projects_come_first_and_the_rest_opens_under_show_more(dashboard):
    chosen, names = dashboard.locator('[data-dimension][aria-pressed="true"]'), dashboard.locator('#rows .name')
    expect(chosen).to_have_text('Projects')
    expect(dashboard.locator('[data-dimension]')).to_have_text(['Projects', 'Models', 'Agents'])
    expect(names).to_have_count(15)
    expect(names.first).to_have_text('Linko-Bot-Boss')
    more = dashboard.locator('#rows-more')
    expect(more).to_have_text('Show more (9)')
    more.click()
    expect(names).to_have_count(24)
    found = [' '.join(text.split()) for text in names.all_inner_texts()]
    assert {'Website Main', 'Website Coding', 'Deleted project', 'No project', 'Thesis'} <= set(found)
    assert found.count('Deleted project') == 1  # both deleted ones are one line
    ranked = "summarize().items.map(item=>item.total[state.measure]).sort((a,b)=>b-a).map(value=>amountText({best:value,tokens:value}))"
    for measure in ('Dollars', 'Tokens'):
        option(dashboard, measure)
        assert dashboard.locator('#rows .number').all_inner_texts() == dashboard.evaluate(ranked)
        widths = dashboard.locator('#rows .row-fill').evaluate_all('nodes=>nodes.map(node=>node.getBoundingClientRect().width)')
        assert widths == sorted(widths, reverse=True)
    more.click()
    expect(names).to_have_count(15)

    option(dashboard, 'Dollars')
    dashboard.get_by_role('button', name='Models', exact=True).click()
    expect(dashboard.locator('#rows button').last).to_contain_text('unknown')  # a model without a price is never $0
    expect(more).to_be_hidden()
    dashboard.get_by_role('button', name='Agents', exact=True).click()
    rows = dashboard.locator('#rows button')
    expect(dashboard.locator('#rows')).to_contain_text('Manager')
    dashboard.locator('#rows').get_by_role('button', name='Office').press('Enter')
    expect(dashboard.locator('#filters')).to_have_text('Office')
    expect(rows).to_have_count(1)
    expect(rows).to_be_focused()
    dashboard.keyboard.press('Enter')
    expect(dashboard.locator('#filter-bar')).to_be_hidden()


def test_more_is_first_closed_and_names_every_hidden_choice(dashboard):
    more, technical = dashboard.locator('#more'), dashboard.locator('#technical')
    for part in (more, technical):
        expect(part).not_to_have_attribute('open', '')
    order = dashboard.evaluate("""[...document.querySelectorAll('#dashboard > *')].filter(node=>node.checkVisibility())
        .map(node=>node.id||node.getAttribute('aria-labelledby')||node.getAttribute('aria-label'))""")
    assert order == ['more', 'periods', 'chart-heading', 'machines-heading', 'instances-heading', 'Breakdown', 'technical']
    before = dashboard.locator('main').inner_text()
    assert not re.search('stale|missing|archive|price source|shown:|last range', before, re.I)
    for gone in ('#groups', '[data-group]', '#installations', '#tokens-plot', '#custom-last', '#dates', '#ranking'):
        expect(dashboard.locator(gone)).to_have_count(0)
    summary, hint = more.locator('summary'), dashboard.locator('#more-hint')
    expect(hint).to_have_text('')
    for name, text in (('Tokens', 'Tokens'), ('OpenAI', 'Tokens · OpenAI'), ('Cumulative', 'Tokens · OpenAI · Cumulative')):
        option(dashboard, name)
        summary.click()
        expect(hint).to_have_text(text)
        expect(dashboard.locator('#cumulative')).to_be_hidden()
    for name in ('Dollars', 'All', 'Cumulative'):
        option(dashboard, name)
    dashboard.locator('#custom-from').fill('30/01/2027 08:00')
    dashboard.locator('#custom-to').fill('30/01/2027 12:00')
    dashboard.get_by_role('button', name='Apply').click()
    summary.click()
    expect(summary).to_have_text('More Custom range: 30/01/2027 08:00 – 30/01/2027 12:00')
    adds_up(dashboard)
    period(dashboard, 'All time').click()
    expect(summary).to_have_text('More')
    technical.locator(':scope > summary').click()
    for text in ('Atlas · offline', 'It could not be reached', 'kit · Coding · no data yet', 'Archive', 'Missing prices', 'Assumed prices',
                 'Price history', 'Part of the price is unknown', 'Bot Boss'):
        expect(technical).to_contain_text(text)
    bar(dashboard, 'Coding').click()
    expect(technical).to_contain_text('Every part has a price.')
    expect(technical.locator('#version')).to_contain_text(re.compile(r'\d'))


@pytest.mark.parametrize('width', [320, 360, 1280])
def test_nothing_is_cut_off(dashboard, width):
    dashboard.set_viewport_size({'width': width, 'height': 740})
    for measure in ('Dollars', 'Tokens'):
        option(dashboard, measure)
        for dimension in ('Models', 'Projects', 'Agents'):
            dashboard.get_by_role('button', name=dimension, exact=True).click()
            fits(dashboard)
    dashboard.locator('#more > summary').click()
    bar(dashboard, 'kit').click()
    for part in ('#more', '#technical'):
        dashboard.locator(part + ' > summary').click()
    fits(dashboard)


def test_many_long_names_stay_inside_their_chart(dashboard):
    dashboard.evaluate("""()=>{for(let i=0;i<20;i++)state.installations.push({...state.installations.find(item=>item.name==='kit'),
        key:'extra-'+i,name:'Another instance with a long name '+i});render();}""")
    expect(dashboard.locator('#instances-bars button')).to_have_count(27)
    fits(dashboard)
    assert dashboard.evaluate("""()=>{const card=document.querySelector('[aria-labelledby=instances-heading]').getBoundingClientRect();
        return [...document.querySelectorAll('#instances-bars .bar')].every(bar=>bar.getBoundingClientRect().width>=38&&
          bar.querySelector('.bar-name span').getBoundingClientRect().left>=card.left);}""")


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
    expect(page.locator('#machines-bars .bar-name').first).to_have_text(markup)
    page.locator('#machines-bars button').nth(1).click()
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
        expect(page.locator('#chart-total')).to_have_text(re.compile(r'^\$[\d,]+$'))
        shows(page, exact[1])
        for hidden in ('#machines-bars', '#instances-bars'):
            expect(page.locator(hidden)).to_be_hidden()
        for shown in ('#more', '#periods', '#chart-plot', '#rows'):
            expect(page.locator(shown)).to_be_visible()
        option(page, 'Anthropic')
        assert 0 < page.evaluate('summarize().all.tokens') < exact[1]
        option(page, 'All')
        expect(page.locator('#rows')).to_contain_text('Linko-Bot-Boss')
        page.locator('#rows').get_by_role('button', name='Website').click()
        page.get_by_role('button', name='Show all').click()
        period(page, 'Day').click()
        expect(page.locator('#chart-reading')).to_have_text('Per hour')
        fits(page)
        page.close()
