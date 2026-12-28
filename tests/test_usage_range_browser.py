"""The usage dashboard's custom range, weekly comparison and price details, on the real accounting at a fixed time."""
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import PROGRAM, serving
from test_usage_dashboard_browser import shows, sign_in
from test_usage_details import HAIKU, OPUS, claude_turn, session, write_log
from test_usage_minutes import add_task, earlier_counter, remote_pull, turn
from test_usage_sync import PROVIDER_DOCS
from test_usage_weekly import account

from ai_manager import usage_sync
from ai_manager.db import Database
from ai_manager.usage_base import epoch
from ai_manager.usage_prices import Price
from ai_manager.usage_recovery import recover

NOW = epoch(202701301200)  # minute detail then begins on 31 December
OPENAI_RESET, CLAUDE_RESET = epoch(202702020900), epoch(202702041800)
MARKUP = '<img src=x onerror=window.injected=1>'
PROGRAM = PROGRAM.replace(
    'uvicorn.run(create_app(s, server, CatalogServer)',
    f"""import functools, json, os, pathlib
from ai_manager import usage_cli, usage_sync
async def idle(*args):
    pass
usage_cli.schedule = idle  # read the seeded fixture only
usage_sync.combined_view = functools.partial(usage_sync.combined_view, now={NOW})
weekly = usage_sync.weekly
def seeded(data_dir, config, views, *, combined):
    views = json.loads((pathlib.Path(data_dir) / 'views.json').read_text())
    return weekly(data_dir, config, views, combined=combined, now={NOW})
usage_sync.weekly = seeded
os.environ['AI_MANAGER_MACHINE_ROLE'] = 'main'
uvicorn.run(create_app(s, server, CatalogServer)""")


def configure(root, sources=(), names=None):
    path = root / 'sources.json'
    path.write_text(json.dumps({'local': {'slot': 1, 'machine': 10}, 'sources': list(sources)}))
    if names:
        (root / 'sources-names.json').write_text(json.dumps(names))
    os.environ[usage_sync.CONFIG_ENV] = str(path)


def seed_ranges(root):
    main, coding, kaxa = root / 'data', root / 'coding', root / 'kaxa'
    db, coding_db, kaxa_db = (Database(path / 'manager.sqlite3') for path in (main, coding, kaxa))
    turn(db, 'old', 202612271000, [(202612271005, 1000)])
    turn(db, 'night', 202701300340, [(202701300350, 1_000_000)])
    turn(db, 'crossing', 202701300950, [(202701300955, 100_000), (202701301005, 400_000)])
    # The first price is seen after the oldest usage, then it changes, then the first one is corrected.
    usage_sync.cycle(main, usage_sync.Config((usage_sync.Source(1, 10),)), fetch=PROVIDER_DOCS.__getitem__,
                     now=epoch(202701291200))
    usage_sync.correct_price(main, 'openai', 'gpt-next', Price([[2_000_000, 100_000, None, None, 8_000_000]], 0),
                             epoch(202701291200), epoch(202701300600), 'Batch price ' + MARKUP, now=epoch(202701291300))
    add_task(coding_db, 'job', 'alpha', 202701301025, [202701301020])
    turn(coding_db, 'claude', 202701301010, [(202701301020, 200_000)], model='claude-opus-5-5', task='job', project='alpha',
         role='agent')
    earlier_counter(coding, [(20270130, 2_100_000)], installation='coding')  # helper usage with only a day
    turn(kaxa_db, 'daily', 202701301100, [(202701301105, 50_000)], model='gpt-future-preview')
    config = usage_sync.Config((usage_sync.Source(1, 10), usage_sync.Source(2, 20, 'coding'),
                                usage_sync.Source(3, 20, 'kaxa')))
    changed = {**PROVIDER_DOCS, 'openai': PROVIDER_DOCS['openai'].replace(b'$2.5 | $9', b'$3 | $12')}
    usage_sync.cycle(main, config, pull=remote_pull(coding, kaxa, now=NOW, daily_only=('kaxa',)),
                     fetch=changed.__getitem__, now=NOW)
    configure(root, [{'slot': 2, 'machine': 20, 'ssh': 'coding'}, {'slot': 3, 'machine': 20, 'ssh': 'kaxa'}],
              {'machines': {'10': 'Main', '20': 'Coding'}, 'installations': {'1': 'Main', '2': 'Coding', '3': 'kaxa'}})


def seed_weekly(root):
    main = root / 'data'
    db = Database(main / 'manager.sqlite3')
    turn(db, 'before', 202701260800, [(202701260859, 9_000_000)])
    turn(db, 'codex', 202701260900, [(202701260900, 100_000_000), (202701281200, 299_999_998)])
    turn(db, 'claude', 202701290900, [(202701290905, 1_200_000)], model='claude-opus-5-5')
    usage_sync.cycle(main, usage_sync.Config((usage_sync.Source(1, 10),)), fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    configure(root)


@contextmanager
def dashboards(browser, root, seed):
    """Yields open(...), which gives a dashboard page at the fixed time in a browser far from Tbilisi."""
    before = os.environ.get(usage_sync.CONFIG_ENV)
    seed(root)
    try:
        with serving(root, PROGRAM) as (url, _):
            context = browser.new_context(
                viewport={'width': 1280, 'height': 970}, timezone_id='America/Los_Angeles', locale='de-DE')
            first = context.new_page()
            sign_in(first, url, root)
            first.close()
            errors = []

            def start(*, timers=False):
                page = context.new_page()
                page.set_default_timeout(10000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                now = datetime.fromtimestamp(NOW, timezone.utc)
                if timers:
                    page.clock.install(time=now)
                else:
                    page.clock.set_fixed_time(now)
                page.goto(url + '/usage')
                expect(page.locator('#dashboard')).to_be_visible()
                return page

            yield start
            assert errors == []
            context.close()
    finally:
        if before is None:
            os.environ.pop(usage_sync.CONFIG_ENV, None)
        else:
            os.environ[usage_sync.CONFIG_ENV] = before


@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as playwright:
        yield playwright.chromium.launch()


@pytest.fixture(scope='module')
def ranges(browser, tmp_path_factory):
    with dashboards(browser, tmp_path_factory.mktemp('usage-range'), seed_ranges) as start:
        yield start


@pytest.fixture
def dashboard(ranges):
    page = ranges()
    yield page
    page.evaluate('localStorage.clear()')
    page.close()


def apply(page, start, end):
    if page.locator('#more').get_attribute('open') is None:
        page.locator('#more > summary').click()
    page.locator('#custom-from').fill(start)
    page.locator('#custom-to').fill(end)
    page.locator('#custom-to').press('Enter')


def fits(page):
    return page.evaluate('document.documentElement.scrollWidth <= innerWidth')


MAIN_ALL = 1001 + 1_000_001 + 400_002  # every report adds one output token
CODING, KAXA = 200_001, 50_001


def test_boxes_start_with_the_current_tbilisi_time_in_any_browser_zone(dashboard):
    assert dashboard.evaluate('new Date().getHours()') == 0  # midnight in the browser, noon in Tbilisi
    dashboard.locator('#more > summary').click()
    for name in ('From', 'To'):
        expect(dashboard.get_by_role('textbox', name=name, exact=True)).to_have_value('30/01/2027 12:00')
    shows(dashboard, MAIN_ALL)
    expect(dashboard.locator('#custom-last')).to_be_hidden()
    # A number pad without separators, and other separators, are understood too.
    for text in ('300120271005', '30.1.2027 10.05', ' 30/01/2027  10:05 '):
        assert dashboard.evaluate('text=>stampText(parseStamp(text))', text) == '30/01/2027 10:05'


def test_minutes_filter_the_whole_page_and_combine_with_row_filters(dashboard):
    apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(dashboard.locator('#dates')).to_have_text('Shown: 30/01/2027 10:00 – 30/01/2027 10:30 · Tbilisi')
    shows(dashboard, 300_001)  # the crossing turn is split at its reports, and the night is out
    note = dashboard.locator('#range-note')
    expect(note).to_have_text('')
    expect(dashboard.locator('[data-preset][aria-pressed="true"]')).to_have_count(0)
    expect(dashboard.locator('#tokens-reading')).to_have_text('Per minute')
    dashboard.locator('#tokens-plot').focus()
    dashboard.keyboard.press('Home')
    for _ in range(5):
        dashboard.keyboard.press('ArrowRight')
    expect(dashboard.locator('#tokens-reading')).to_have_text('Jan 30, 10:05–10:06 · 300,001 tokens')

    # kaxa can only answer with its whole day, which has no place in a chart of minutes but counts when adding up.
    dashboard.get_by_role('button', name='Instances').click()
    shows(dashboard, CODING + KAXA)
    expect(note).to_contain_text('Whole days counted: 30/01/2027 (kaxa needs an update)')
    expect(note).to_contain_text('Not included: 2.1M tokens with no recorded time')
    expect(note).to_contain_text('50K tokens without a time are not in the charts')
    dashboard.get_by_role('button', name='Cumulative').click()
    assert dashboard.evaluate('state.chart.at(-1).total.tokens') == CODING + KAXA
    expect(note).to_contain_text('50K tokens without a time are added at the end of their day')
    dashboard.get_by_role('button', name='Cumulative').click()

    dashboard.locator('#installation-list button', has_text='Coding').click()
    shows(dashboard, CODING)
    expect(note).to_have_text('Not included: 2.1M tokens with no recorded time')
    # A row filter survives another range, and a model without usage in it keeps its name.
    dashboard.locator('#rows').get_by_role('button', name='claude-opus-5-5').click()
    expect(note).to_contain_text('(all models, projects and agents)')
    apply(dashboard, '30/01/2027 03:00', '30/01/2027 04:00')
    expect(dashboard.locator('#filters')).to_have_text('Coding · claude-opus-5-5')
    shows(dashboard, 0)
    dashboard.get_by_role('button', name='Main', exact=False).first.click()
    shows(dashboard, 1_000_001)
    expect(dashboard.locator('[data-group="main"] strong')).to_have_text('$2')  # the corrected price of that minute


def test_old_days_and_time_before_statistics_are_named(dashboard):
    apply(dashboard, '01/12/2026 10:00', '27/12/2026 10:01')
    note = dashboard.locator('#range-note')
    expect(note).to_have_text(
        'Statistics begin 27/12/2026 00:00 · Whole days counted: 27/12/2026 (older than 30 days)')
    shows(dashboard, 1001)
    apply(dashboard, '01/12/2026 10:00', '02/12/2026 10:00')
    shows(dashboard, 0)
    expect(note).to_have_text('Statistics begin 27/12/2026 00:00')
    # Buckets grow with the range, and a range into the future ends its chart now.
    for start, end, label, bars in (('30/01/2027 08:10', '30/01/2027 12:00', 'Per 5 minutes', 46),
                                    ('29/01/2027 13:00', '30/01/2027 12:00', 'Per 15 minutes', 92),
                                    ('28/01/2027 00:00', '30/01/2027 12:00', 'Per hour', 60),
                                    ('30/01/2027 00:00', '01/03/2027 00:00', 'Per 15 minutes', 49),
                                    ('10/01/2027 00:00', '30/01/2027 12:00', 'Per day', 21)):
        apply(dashboard, start, end)
        expect(dashboard.locator('#dates')).to_contain_text(start + ' – ' + end)
        expect(dashboard.locator('#price-reading')).to_have_text(label)
        assert dashboard.evaluate('state.chart.length') == bars


def test_a_mistaken_range_explains_itself_and_changes_nothing(dashboard):
    apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(dashboard.locator('#more-range')).to_contain_text('Custom range')
    before = dashboard.locator('main').inner_text()
    error = dashboard.locator('#custom-error')
    asked = []
    dashboard.on('request', lambda request: asked.append(request.url))
    for start, end in (('30/01/2027 11:00', '30/01/2027 10:30'), ('30/01/2027 10:30', '30/01/2027 10:30')):
        apply(dashboard, start, end)
        expect(error).to_have_text('From must be earlier than To.')
    for text in ('31/02/2027 10:00', '30/01/2027 24:00', '30/01/2027', '01/30/2027 10:00', ''):
        apply(dashboard, text, '30/01/2027 10:30')
        expect(error).to_contain_text('DD/MM/YYYY HH:MM')
        expect(dashboard.locator('#custom-from')).to_have_attribute('aria-invalid', 'true')
        expect(dashboard.locator('#custom-to')).not_to_have_attribute('aria-invalid', 'true')
        expect(dashboard.locator('#custom-from')).to_have_value(text)
    assert dashboard.locator('main').inner_text().replace(error.inner_text() + '\n', '').split() == before.split()
    assert asked == []
    # A server that fails changes nothing either.
    dashboard.route('**/api/usage/combined?*', lambda route: route.fulfill(status=503, json={'detail': 'x'}))
    apply(dashboard, '30/01/2027 09:00', '30/01/2027 10:30')
    expect(error).to_contain_text('Nothing was changed')
    expect(dashboard.locator('#dates')).to_contain_text('30/01/2027 10:00 – 30/01/2027 10:30')


def test_presets_and_the_slider_leave_the_custom_range(dashboard):
    offer = dashboard.locator('#custom-last')
    for leave, pressed in (('Day', 'Day'), ('Week', 'Week'), ('All time', 'All time')):
        apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
        expect(dashboard.locator('#more-range')).to_contain_text('Custom range')
        expect(offer).to_be_hidden()
        dashboard.get_by_role('button', name=leave, exact=True).click()
        expect(dashboard.get_by_role('button', name=pressed, exact=True)).to_have_attribute('aria-pressed', 'true')
        expect(dashboard.locator('#more-range')).to_have_text('')
        expect(dashboard.locator('#range-note')).to_have_text('')
        expect(offer).to_be_visible()
    shows(dashboard, MAIN_ALL)
    apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(dashboard.locator('#more-range')).to_contain_text('Custom range')
    dashboard.get_by_role('slider', name='Start date').press('ArrowLeft')
    expect(dashboard.locator('#dates')).to_have_text('Shown: Jan 29, 2027 – Jan 30, 2027 · Tbilisi')
    shows(dashboard, MAIN_ALL - 1001)
    expect(dashboard.locator('#more-range')).to_have_text('Jan 29, 2027 – Jan 30, 2027')

    # An answer that arrives after another choice is dropped.
    held = []
    dashboard.route('**/api/usage/combined?*', lambda route: held.append(route))
    apply(dashboard, '30/01/2027 03:00', '30/01/2027 04:00')
    expect(dashboard.locator('#range-note')).to_contain_text('Loading')
    dashboard.get_by_role('button', name='Week', exact=True).click()
    with dashboard.expect_response('**/api/usage/combined?*'):
        held[0].continue_()
    expect(dashboard.get_by_role('button', name='Week', exact=True)).to_have_attribute('aria-pressed', 'true')
    expect(dashboard.locator('#more-range')).to_have_text('')


def test_the_last_applied_range_is_offered_after_a_reload(dashboard, tmp_path):
    apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(dashboard.locator('#more-range')).to_contain_text('Custom range')
    apply(dashboard, '30/01/2027 11:00', '30/01/2027 10:30')  # a mistake is not remembered
    dashboard.reload()
    dashboard.locator('#more > summary').click()
    offer = dashboard.get_by_role('button', name='Last range: 30/01/2027 10:00 – 30/01/2027 10:30')
    expect(offer).to_be_visible()
    dashboard.set_viewport_size({'width': 320, 'height': 640})
    assert fits(dashboard)
    dashboard.locator('#more').screenshot(path=tmp_path / 'offer-phone.png')
    expect(dashboard.locator('#custom-from')).to_have_value('30/01/2027 12:00')
    expect(dashboard.get_by_role('button', name='All time', exact=True)).to_have_attribute('aria-pressed', 'true')
    offer.focus()
    dashboard.keyboard.press('Enter')
    shows(dashboard, 300_001)
    expect(dashboard.locator('#custom-from')).to_have_value('30/01/2027 10:00')
    expect(offer).to_be_hidden()
    dashboard.evaluate("localStorage.setItem(lastRangeKey, '{\"from\":\"<b>\"}')")
    dashboard.reload()
    expect(dashboard.locator('#dates')).not_to_be_empty()
    expect(dashboard.locator('#custom-last')).to_be_hidden()


def test_automatic_refresh_keeps_edited_text_and_the_applied_range(ranges):
    page = ranges(timers=True)
    apply(page, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(page.locator('#more-range')).to_contain_text('Custom range')
    page.get_by_role('button', name='Instances').click()
    page.get_by_role('button', name='claude-opus-5-5').click()
    page.get_by_role('button', name='Cumulative').click()
    page.locator('[data-dimension="agent"]').click()
    page.locator('#custom-to').fill('30/01/2027 1')
    with page.expect_response(re.compile(r'/api/usage/combined\?from=2027-01-30T10%3A00&to=2027-01-30T10%3A30')), \
            page.expect_response(lambda response: response.url.endswith('/api/usage/combined')):
        page.clock.fast_forward(5 * 60 * 1000)
    page.wait_for_function('!refreshing')
    expect(page.locator('#custom-to')).to_have_value('30/01/2027 1')
    expect(page.locator('#custom-to')).to_be_focused()
    expect(page.locator('#dates')).to_contain_text('Shown: 30/01/2027 10:00 – 30/01/2027 10:30')
    shows(page, CODING)
    expect(page.locator('#filters')).to_have_text('claude-opus-5-5')
    for chosen in ('[data-group="instances"]', '[data-dimension="agent"]', '#cumulative'):
        expect(page.locator(chosen)).to_have_attribute('aria-pressed', 'true')
    # A failed refresh keeps the figures and says so.
    page.route('**/api/usage/combined*', lambda route: route.fulfill(status=503, json={}))
    page.clock.fast_forward(5 * 60 * 1000)
    expect(page.locator('#load-status')).to_have_text('Could not refresh. Showing earlier figures.')
    expect(page.get_by_role('button', name='Try again')).to_be_visible()
    shows(page, CODING)
    page.unroute('**/api/usage/combined*')
    page.get_by_role('button', name='Week', exact=True).click()
    page.clock.fast_forward(5 * 60 * 1000)
    expect(page.locator('#load-status')).to_be_hidden()
    expect(page.locator('#retry')).to_be_hidden()
    expect(page.get_by_role('button', name='Week', exact=True)).to_have_attribute('aria-pressed', 'true')
    page.evaluate('localStorage.clear()')
    page.close()


def test_price_details_name_gaps_assumptions_checks_and_corrections(dashboard, tmp_path):
    dashboard.locator('#technical > summary').click()
    prices = dashboard.locator('#technical-prices')
    expect(prices).to_contain_text(re.compile(r'Missing prices\s*Model \d+: unknown name'))
    expect(prices).to_contain_text('gpt-next: usage before 29/01/2027 12:00 takes the price first seen then')
    expect(prices).to_contain_text('OpenAI: 30/01/2027 12:00')
    expect(prices).to_contain_text('Claude: 30/01/2027 12:00')
    history = prices.locator('details', has_text='gpt-next')
    history.locator('summary').focus()
    dashboard.keyboard.press('Enter')
    expect(history.locator('summary')).to_have_text('gpt-next · 2 observed · 1 correction')
    entries = history.locator('li')
    expect(entries).to_contain_text([
        'Observed 29/01/2027 12:00', 'Correction for 29/01/2027 12:00 – 30/01/2027 06:00, entered 29/01/2027 13:00',
        'Observed 30/01/2027 12:00'])
    expect(entries.nth(0)).to_contain_text('input $2.50 · cache read $0.125 · output $9.00')
    expect(entries.nth(1)).to_contain_text('Reason: Batch price ' + MARKUP)
    assert dashboard.locator('main img').count() == 0 and dashboard.evaluate('window.injected') is None
    dashboard.evaluate('refresh()')
    expect(history).to_have_attribute('open', '')
    expect(history.locator('summary')).to_be_focused()
    dashboard.screenshot(path=tmp_path / 'prices-desktop.png', full_page=True)
    dashboard.set_viewport_size({'width': 320, 'height': 640})
    assert fits(dashboard)
    dashboard.locator('#technical').screenshot(path=tmp_path / 'prices-phone.png')


def test_the_custom_range_fits_a_narrow_phone(dashboard, tmp_path):
    apply(dashboard, '30/01/2027 10:00', '30/01/2027 10:30')
    expect(dashboard.locator('#more-range')).to_contain_text('Custom range')
    dashboard.screenshot(path=tmp_path / 'range-desktop.png', full_page=True, animations='disabled')
    dashboard.set_viewport_size({'width': 320, 'height': 640})
    assert fits(dashboard)
    for name in ('#custom-from', '#custom-to'):
        assert dashboard.locator(name).evaluate('box=>box.scrollWidth <= box.clientWidth')
    dashboard.locator('#more').screenshot(path=tmp_path / 'range-phone.png')


def test_weekly_comparison_shows_available_rough_and_missing_estimates(browser, tmp_path):
    views = tmp_path / 'data/views.json'
    with dashboards(browser, tmp_path, seed_weekly) as start:
        views.write_text(json.dumps({'codex': account('codex', 25, NOW - 120, OPENAI_RESET, NOW),
                                     'claude': account('claude', 3, NOW - 7200, CLAUDE_RESET, NOW)}))
        page = start()
        page.locator('#more > summary').click()
        button = page.get_by_role('button', name='Since weekly reset')
        expect(button).to_have_attribute('aria-expanded', 'false')
        button.focus()
        page.keyboard.press('Enter')
        expect(button).to_have_attribute('aria-expanded', 'true')
        openai, claude = page.get_by_role('article', name='OpenAI'), page.get_by_role('article', name='Claude')
        for text in ('25% used', 'Reading, 2 min ago', 'Window start26/01/2027 09:00', 'Next reset02/02/2027 09:00',
                     'Tokens since then300M', 'up to 30/01/2027 11:58', 'API value since then$750',
                     'Estimated full week, tokens1.2B', 'Estimated full week, API value$3,000'):
            expect(openai).to_contain_text(text)
        expect(openai).not_to_contain_text('Rough')
        for text in ('3% used', '2 h ago', 'Window start28/01/2027 18:00', 'Tokens since then1.2M', 'tokens40M', 'API value$160',
                     'Rough estimate', 'The used percentage is low, so its rounding matters.'):
            expect(claude).to_contain_text(text)
        expect(page.locator('#weekly')).to_contain_text(
            'Use outside Bot Boss, or a different account on another machine, makes this inaccurate.')
        page.locator('#more').screenshot(path=tmp_path / 'weekly-desktop.png')
        left, right = openai.bounding_box(), claude.bounding_box()
        assert left['y'] == right['y'] and left['x'] + left['width'] <= right['x']
        page.set_viewport_size({'width': 320, 'height': 640})
        assert fits(page)
        assert openai.bounding_box()['x'] == claude.bounding_box()['x']
        page.locator('#weekly').screenshot(path=tmp_path / 'weekly-phone.png')

        # Every other range closes it.
        for choose in (lambda: page.get_by_role('button', name='Week', exact=True).click(),
                       lambda: page.get_by_role('slider', name='Start date').press('ArrowRight'),
                       lambda: apply(page, '29/01/2027 09:00', '30/01/2027 10:00')):
            choose()
            expect(page.locator('#weekly')).to_be_hidden()
            expect(button).to_have_attribute('aria-expanded', 'false')
            button.click()
            expect(openai).to_be_visible()
        expect(page.locator('#more-range')).to_contain_text('Custom range')
        button.click()
        expect(page.locator('#weekly')).to_be_hidden()

        # OpenAI has no reading at all, and Claude's percentage is too low to divide by.
        (tmp_path / 'data/usage/weekly-v1.json').unlink()
        views.write_text(json.dumps({'claude': account('claude', 0, NOW - 60, CLAUDE_RESET, NOW)}))
        button.click()
        expect(openai).to_contain_text('No estimate')
        expect(openai).to_contain_text('There is no weekly reading for this provider.')
        expect(openai).to_contain_text('Estimated full week, tokensUnavailable')
        expect(claude).to_contain_text('0% used')
        expect(claude).to_contain_text('The used percentage is too low to divide by.')
        page.route('**/api/usage/weekly', lambda route: route.fulfill(status=503, json={}))
        button.click()
        button.click()
        expect(page.locator('#weekly-status')).to_have_text('Weekly usage is temporarily unavailable.')
        page.unroute('**/api/usage/weekly')
        page.get_by_role('button', name='Try again').click()
        expect(claude).to_be_visible()


def seed_missing_details(root):
    """Claude usage recorded without prompt sizes and cache lifetimes, whose session logs still hold them."""
    main = root / 'data'
    db, config = Database(main / 'manager.sqlite3'), usage_sync.Config((usage_sync.Source(1, 10),))
    add_task(db, 'job', 'alpha', 202701300930)  # workers are known to run with the 1-hour cache
    usage_sync.cycle(main, config, fetch=PROVIDER_DOCS.__getitem__, now=NOW - 3600)
    for number, (model, start, role, requests) in enumerate([
            (OPUS, 202701291100, 'manager', [(30_000, 9_000_000, 900_000, 1_400_000, 260_000)] * 2),
            (HAIKU, 202701291500, 'agent', [(20_000, 60_000, 10_000, 0, 1_900_000), (40_000, 800_000, 0, 500_000, 2_100_000)]),
            (OPUS, 202701300900, 'agent', [(50_000, 12_000_000, 0, 2_600_000, 410_000)])], 1):
        claude_turn(db, session(number), requests, model=model, start=start, role=role, task='job' if role == 'agent' else None)
        write_log(root / 'claude', session(number), requests, model=model, start=start)
    turn(db, 'codex', 202701300800, [(202701300810, 6_000_000)])
    usage_sync.cycle(main, config, fetch=PROVIDER_DOCS.__getitem__, now=NOW)
    configure(root)


def test_a_price_with_missing_details_is_one_figure_explained_under_technical_details(browser, tmp_path):
    with dashboards(browser, tmp_path, seed_missing_details) as start:
        (tmp_path / 'data/views.json').write_text(json.dumps({'claude': account('claude', 25, NOW - 60, CLAUDE_RESET, NOW)}))
        page = start()
        main, figures = page.locator('[data-group="main"] strong'), page.locator('#technical-sources')
        config = usage_sync.Config((usage_sync.Source(1, 10),))
        figure = usage_sync.combined_view(tmp_path / 'data', config, now=NOW)['api_equivalent']
        assert figure['usd_low'] < figure['usd_best'] < figure['usd_high']
        expect(main).to_have_text(f"${figure['usd_best']:,.0f}")
        page.locator('#more > summary').click()
        page.get_by_role('button', name='Since weekly reset').click()
        expect(page.get_by_role('article', name='Claude')).to_contain_text(re.compile(r'API value since then\$\d+Estimated'))
        text = page.locator('main').inner_text()
        assert '≈' not in text and 'details' not in text.replace('Technical details', '') and not re.search(r'\$[\d,]+\.\d', text)
        page.locator('#technical > summary').click()
        between = f"Between ${figure['usd_low']:,.2f} and ${figure['usd_high']:,.2f}, because some details"
        expect(figures).to_contain_text(between)
        assert recover(tmp_path / 'data', NOW, roots=[tmp_path / 'claude']) == 5
        usage_sync.cycle(tmp_path / 'data', config, fetch=PROVIDER_DOCS.__getitem__, now=NOW)
        page.evaluate('refresh()')
        expect(figures).not_to_contain_text('Between')
