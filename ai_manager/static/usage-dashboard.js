'use strict';

const byId = id => document.getElementById(id);
const combined = document.body.dataset.scope === 'combined'; // Main; every other installation shows only its own usage.
const dayMs = 86400000;
const dayMinutes = 1440;
const refreshMs = 300000;
const rankingLength = 15; // The rest opens under "Show more".
const machinesKey = 'machines'; // The filter of the "Everything else" bar: every installation that is not an instance.
const dateFormat = new Intl.DateTimeFormat('en', {month: 'short', day: 'numeric', timeZone: 'UTC'});
const fullDate = new Intl.DateTimeFormat('en', {dateStyle: 'medium', timeZone: 'UTC'});
const monthName = new Intl.DateTimeFormat('en', {month: 'short', timeZone: 'UTC'});
const monthFormat = new Intl.DateTimeFormat('en', {month: 'short', year: 'numeric', timeZone: 'UTC'});
const tbilisi = new Intl.DateTimeFormat('en', {
  timeZone: 'Asia/Tbilisi', year: 'numeric', month: 'numeric', day: 'numeric',
  hour: 'numeric', minute: 'numeric', hourCycle: 'h23',
});
const count = new Intl.NumberFormat('en');
const compact = new Intl.NumberFormat('en', {notation: 'compact', maximumFractionDigits: 1});
const dollars = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD', maximumFractionDigits: 0});
const shortDollars = new Intl.NumberFormat('en', {
  style: 'currency', currency: 'USD', notation: 'compact', maximumFractionDigits: 1,
});
const cents = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD'});
const rate = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD', maximumFractionDigits: 6});
const percent = new Intl.NumberFormat('en', {style: 'percent', maximumFractionDigits: 1});
const productNames = {openai: 'OpenAI', anthropic: 'Claude'};
const providerNames = {openai: 'OpenAI', anthropic: 'Anthropic'};
const filters = new Map(); // installation (or machinesKey), model, project or agent -> the chosen key
const tokenFields = ['fresh_input', 'cache_read', 'cache_write', 'output'];
const sumFields = ['tokens', 'best', 'low', 'high', 'unpriced', 'missing_usage', 'unattributed_models'];
const state = {
  measure: 'best', provider: '', dimension: 'project', preset: 'all', cumulative: false, expanded: false,
  rows: [], installations: [],
  // All days, the applied custom range or null, and today by the hour or null. `rows` belong to the one shown.
  base: null, custom: null, hours: null, applying: false,
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function fromKey(key) {
  return Date.parse(String(key).padStart(8, '0').replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3')) / dayMs;
}

// Tbilisi clock times are counted in minutes as if they were UTC, so the browser's zone never matters.
function wallMinute(timestamp) {
  const parts = Object.fromEntries(tbilisi.formatToParts(timestamp * 1000).map(part => [part.type, part.value]));
  return Date.UTC(+parts.year, parts.month - 1, +parts.day, +parts.hour, +parts.minute) / 60000;
}

function calendarDay(timestamp) {
  return Math.floor(wallMinute(timestamp) / dayMinutes);
}

function isoMinute(minute) {
  return new Date(minute * 60000).toISOString().slice(0, 16);
}

function fromIso(text) {
  return Date.parse(text + 'Z') / 60000;
}

function clockText(minute) {
  return isoMinute(minute).slice(11);
}

function dayText(day) {
  return isoMinute(day * dayMinutes).slice(0, 10).split('-').reverse().join('/');
}

function stampText(minute) {
  return dayText(Math.floor(minute / dayMinutes)) + ' ' + clockText(minute);
}

function timeText(timestamp) {
  return stampText(wallMinute(timestamp));
}

function rangeText(range) {
  return `${stampText(range.from)} – ${stampText(range.to)}`;
}

// Any separators are accepted, or none, because a phone's number pad may have no slash or colon.
function parseStamp(text) {
  const match = /^\s*(\d{1,2})\D+(\d{1,2})\D+(\d{4})\D+(\d{1,2})\D+(\d{2})\s*$/.exec(text) ??
    /^\s*(\d{2})(\d{2})(\d{4})(\d{2})(\d{2})\s*$/.exec(text);
  if (!match) return null;
  const [day, month, year, hour, minute] = match.slice(1).map(Number);
  if (year < 1000 || hour > 23 || minute > 59) return null;
  const date = new Date(Date.UTC(year, month - 1, day, hour, minute));
  return date.getUTCMonth() === month - 1 && date.getUTCDate() === day ? date.getTime() / 60000 : null;
}

function dates(start, end, formatter = fullDate) {
  const label = formatter.format(start * dayMs);
  return start === end ? label : label + ' – ' + formatter.format(end * dayMs);
}

function unpack(data) {
  if (data.version !== 2 || !Array.isArray(data.rows) || !Array.isArray(data.columns)) {
    throw new Error('Usage data format is unavailable');
  }
  const installations = new Map(data.installations.filter(item => item.instance_id !== null)
    .map(item => [item.instance_id, item]));
  const days = new Map();
  return data.rows.map(values => {
    const row = Object.fromEntries(data.columns.map((name, index) => [name, values[index]]));
    const installation = installations.get(row.instance_id);
    const price = row.api_equivalent;
    const tokens = tokenFields.reduce((total, key) => total + row[key], 0);
    if (!days.has(row.day)) days.set(row.day, fromKey(row.day));
    return {...row, date: days.get(row.day), tokens, installation: installation.key,
      instance: isInstance(installation), provider: data.models[row.model_id]?.provider ?? '', model: row.model_id, project: projectKey(installation, row.project_id), agent: row.worker_type,
      low: price?.usd_low ?? 0, high: price?.usd_high ?? 0, best: price?.usd_best ?? 0,
      unpriced: Number(tokens > 0 && price?.usd_low == null),
    };
  });
}

// The server decides. Whatever it does not call an instance counts with the machines, so nothing can be left out.
function isInstance(item) {
  return item.group === 'instances';
}

// Projects belong to one installation. Usage without a project is one line, and so are an installation's deleted projects.
function projectKey(installation, id) {
  if (!id) return '';
  const name = installation.projects?.[id];
  return JSON.stringify([installation.key, name ?? `Project ${id}`, name === 'Deleted project' ? 0 : id]);
}

function totals() {
  return Object.fromEntries(sumFields.map(key => [key, 0]));
}

function add(total, row) {
  for (const key of sumFields) total[key] += row[key];
}

function tokenAmount(value) {
  return compact.format(value);
}

function priceText(total) {
  return total.unpriced && !total.best ? 'unknown' : dollars.format(total.best);
}

function amountText(total) {
  return state.measure === 'best' ? priceText(total) : tokenAmount(total.tokens);
}

function exactText(total) {
  return state.measure === 'best' ? priceText(total) : count.format(total.tokens) + ' tokens';
}

// Short enough for a narrow bar.
function barText(total) {
  return state.measure === 'best' && total.best >= 9999.5 ? shortDollars.format(total.best) : amountText(total);
}

function installationName(key) {
  if (key === machinesKey) return 'Everything else';
  return state.installations.find(item => item.key === key)?.name ?? 'Unknown installation';
}

function itemName(dimension, key) {
  switch (dimension) {
    case 'installation': return installationName(key);
    case 'model': return state.base.models[key]?.model ?? (key ? `Model ${key}` : 'Unknown model');
    case 'project': return key ? JSON.parse(key)[1] : 'No project';
    default: return state.base.worker_types[key] ?? 'Unknown';
  }
}

const stateNames = {ok: 'not up to date', pending: 'no data yet', no_data: 'no data yet', cached: 'not up to date',
  offline: 'offline', refused: 'access refused', invalid: 'unreadable', needs_update: 'needs update',
  unreadable: 'unreadable', ambiguous: 'duplicate copy', regressed: 'history changed', retained_gap: 'history incomplete',
  archive_conflict: 'archive conflict', limit: 'not collected', unsupported: 'not collected', storage_full: 'not collected', archived: 'archived'};

// What deserves a word beside an installation's name, or nothing.
function stateText(item) {
  if (item.has_data && item.state === 'ok') return item.needs_update ? 'needs update' : item.stale ? 'not up to date' : '';
  return item.state === 'ok' ? 'no data yet' : stateNames[item.state] ?? 'not up to date';
}

function bucketSize(span) {
  if (span <= 92) return {days: 1, label: 'day'};
  if (span <= 560) return {days: 7, label: 'week'};
  if (span <= 3653) return {months: 1, label: 'month'};
  return {months: 12, label: 'year'};
}

function nextBucket(start, size) {
  if (size.days) return start + size.days;
  const date = new Date(start * dayMs);
  date.setUTCDate(1);
  return date.setUTCMonth(date.getUTCMonth() + size.months) / dayMs;
}

const minuteLabels = {1: 'minute', 5: '5 minutes', 15: '15 minutes', 60: 'hour'};

// The answer the server limited to a range: the custom range, or today by the hour. Otherwise all days are filtered here.
function answered() {
  return state.custom ?? (state.preset === '1' ? state.hours : null);
}

function answerEnd(answer, now) {
  // A range that reaches into the future ends its chart at the present.
  return Math.max(answer.start + 1, Math.min(answer.to, Math.max(now, answer.start) + 1));
}

function emptyChart() {
  const chart = [], answer = answered();
  const step = answer?.data.range.bucket_minutes;
  const stop = answer && answerEnd(answer, wallMinute(answer.data.as_of));
  if (answer && step < dayMinutes && (!answer.rows.length || answer.rows.some(row => row.bucket_minute !== null))) {
    for (let start = answer.start; start < stop;) {
      const next = Math.min((Math.floor(start / step) + 1) * step, stop);
      chart.push({start, end: next, total: totals()});
      start = next;
    }
    return {chart, size: {minutes: step, label: minuteLabels[step]}};
  }
  const first = answer ? Math.floor(answer.start / dayMinutes) : state.start;
  const last = answer ? Math.floor((stop - 1) / dayMinutes) : state.end;
  const size = bucketSize(last - first + 1);
  for (let start = first; start <= last;) {
    const next = Math.min(nextBucket(start, size), last + 1);
    chart.push({start, end: next - 1, total: totals()});
    start = next;
  }
  return {chart, size};
}

// The bucket a row belongs to, or undefined for usage of a day whose time is unknown in a chart of minutes.
function bucketOf(row, chart, size) {
  if (size.minutes) {
    // Adding up needs all of it, so there it counts at the end of its day.
    if (row.bucket_minute === null && !state.cumulative) return undefined;
    const at = row.date * dayMinutes + (row.bucket_minute ?? dayMinutes - 1);
    const index = Math.floor(at / size.minutes) - Math.floor(chart[0].start / size.minutes);
    return chart[Math.min(chart.length - 1, Math.max(0, index))];
  }
  // A binary search keeps long histories bounded by the number of rows and buckets.
  let low = 0, high = chart.length - 1;
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if (row.date <= chart[middle].end) high = middle;
    else low = middle + 1;
  }
  return chart[low];
}

function summarize() {
  const all = totals(), {chart, size} = emptyChart(), answer = answered(), items = new Map();
  const installations = new Map(state.installations.map(item => [item.key, {item, total: totals()}]));
  const rowFilters = [...filters].filter(([key]) => key !== 'installation'), chosen = filters.get('installation');
  let stalePrices = false, untimed = 0, unnamed = 0;
  for (const row of state.rows) {
    if (!answer && (row.date < state.start || row.date > state.end)) continue;
    if (rowFilters.some(([key, value]) => row[key] !== value)) continue;
    const shown = chosen === undefined || (chosen === machinesKey ? !row.instance : row.installation === chosen);
    if (state.provider && row.provider !== state.provider) {
      if (shown && !row.provider) unnamed += row.tokens;
      continue;
    }
    add(installations.get(row.installation).total, row); // The bars keep showing every installation.
    if (!shown) continue;
    add(all, row);
    stalePrices ||= Boolean(row.api_equivalent?.stale);
    if (size.minutes && row.bucket_minute === null) untimed += row.tokens;
    const bucket = bucketOf(row, chart, size);
    if (bucket) add(bucket.total, row);
    if (!row.tokens) continue; // Only time or events, which this page does not show.
    if (!items.has(row[state.dimension])) items.set(row[state.dimension], {key: row[state.dimension], total: totals()});
    add(items.get(row[state.dimension]).total, row);
  }
  if (state.cumulative) {
    for (let index = 1; index < chart.length; index++) add(chart[index].total, chart[index - 1].total);
  }
  return {all, ...barsOf([...installations.values()]), items: [...items.values()], chart, size, untimed, unnamed, stalePrices};
}

// Every installation has one bar. "Everything else" is the sum of the machines, so the instances chart adds up to the total.
function barsOf(installations) {
  // In the order they joined, Main first, so a bar keeps its place. What was never collected comes last.
  installations.sort((a, b) => b.item.own - a.item.own || (a.item.slot ?? 1e16) - (b.item.slot ?? 1e16) ||
    a.item.name.localeCompare(b.item.name, 'en', {numeric: true}));
  const bars = installations.map(({item, total}) => ({key: item.key, item, total}));
  const machines = bars.filter(({item}) => !isInstance(item)), rest = {key: machinesKey, total: totals()};
  for (const {total} of machines) add(rest.total, total);
  return {machines, instances: [...bars.filter(({item}) => isInstance(item)), rest]};
}

// Rows are replaced as a whole. The one with the keyboard focus keeps it.
function replaceRows(container, nodes) {
  const focused = container.contains(document.activeElement) ? document.activeElement.dataset.key : undefined;
  container.replaceChildren(...nodes);
  if (focused === undefined) return;
  const again = [...container.querySelectorAll('button')].find(button => button.dataset.key === focused);
  (again ?? (byId('filter-bar').hidden ? document.querySelector('[data-dimension][aria-pressed="true"]') : byId('reset')))
    .focus({preventScroll: true});
}

function renderFilters({all}) {
  byId('filter-bar').hidden = !filters.size;
  setText('filters', [...filters].map(([key, value]) => itemName(key, value)).join(' · '));
  const chosen = state.installations.find(item => item.key === filters.get('installation')), total = byId('chart-total');
  const empty = chosen ? !chosen.has_data : !state.base.rows.length;
  total.textContent = !empty ? amountText(all) : chosen ? stateText(chosen) : 'no data yet';
  total.classList.toggle('no-data', empty);
}

function renderOptions() {
  for (const [name, value] of [['measure', state.measure], ['provider', state.provider], ['dimension', state.dimension]]) {
    for (const button of document.querySelectorAll(`[data-${name}]`)) {
      button.setAttribute('aria-pressed', button.dataset[name] === value);
    }
  }
  setText('chart-heading', state.measure === 'best' ? 'Price' : 'Tokens');
}

function renderBars(name, bars) {
  const most = Math.max(...bars.map(({total}) => total[state.measure])), names = bars.map(({item}) => item?.name);
  const notes = [];
  replaceRows(byId(name + '-bars'), bars.map(({key, item, total}) => {
    const line = element('li'), button = element('button', undefined, 'bar'), area = element('span', undefined, 'bar-area');
    const known = !item || item.has_data, note = item ? stateText(item) : 'all machines together';
    let label = item?.name ?? installationName(key);
    if (item && names.indexOf(label) !== names.lastIndexOf(label)) label += ' · ' + item.machine;
    if (item?.has_data && note) notes.push(`${label}: ${note}`);
    button.type = 'button';
    button.dataset.key = key;
    button.classList.toggle('rest', !item);
    button.setAttribute('aria-pressed', filters.get('installation') === key);
    button.title = [label, known && exactText(total), note].filter(Boolean).join(', ');
    button.setAttribute('aria-label', button.title);
    if (known) {
      const fill = element('span', undefined, 'bar-fill');
      fill.style.setProperty('--part', most ? total[state.measure] / most : 0);
      fill.hidden = !total[state.measure];
      area.append(element('span', barText(total), 'bar-value'), fill);
    } else {
      area.append(element('span', note, 'bar-state'));
    }
    const caption = element('span', undefined, 'bar-name');
    caption.append(element('span', label));
    button.append(area, caption);
    button.addEventListener('click', () => toggleFilter('installation', key));
    line.append(button);
    return line;
  }));
  setText(name + '-note', notes.join(' · '));
}

function toggleFilter(dimension, key) {
  if (filters.get(dimension) === key) filters.delete(dimension);
  else filters.set(dimension, key);
  render();
}

function renderBreakdown({items}) {
  const {dimension, measure} = state, unknown = item => Number(amountText(item.total) === 'unknown');
  items.sort((a, b) => unknown(a) - unknown(b) || b.total[measure] - a.total[measure] ||
    itemName(dimension, a.key).localeCompare(itemName(dimension, b.key), 'en', {numeric: true}));
  const names = items.map(item => itemName(dimension, item.key)), most = items[0]?.total[measure];
  const shown = state.expanded ? items : items.slice(0, rankingLength);
  replaceRows(byId('rows'), shown.map(({key, total}, index) => {
    const line = element('li'), button = element('button'), name = element('span', names[index], 'name');
    const fill = element('span', undefined, 'row-fill');
    button.type = 'button';
    button.dataset.key = `${dimension}:${key}`;
    button.setAttribute('aria-pressed', filters.get(dimension) === key);
    if (dimension === 'project' && key && names.indexOf(names[index]) !== names.lastIndexOf(names[index])) {
      name.append(' ', element('small', installationName(JSON.parse(key)[0])));
    }
    fill.style.setProperty('--part', most ? total[measure] / most : 0);
    button.append(name, ' ', element('span', amountText(total), 'number'), fill);
    button.addEventListener('click', () => toggleFilter(dimension, key));
    line.append(button);
    return line;
  }));
  const rest = byId('rows-more');
  rest.hidden = items.length <= rankingLength;
  rest.textContent = state.expanded ? 'Show less' : `Show more (${items.length - rankingLength})`;
  rest.setAttribute('aria-expanded', state.expanded);
  byId('empty').hidden = Boolean(items.length);
}

// Charts

function niceCeiling(max) {
  // Whole steps only, because the chart never shows a fraction of a dollar or of a token.
  const interval = Math.max(1, max / 4);
  const power = 10 ** Math.floor(Math.log10(interval));
  return 4 * power * (power > 1 ? [1, 2, 2.5, 5, 10] : [1, 2, 5, 10]).find(step => step * power >= interval);
}

function bucketLabel(bucket) {
  if (state.chartSize.minutes) {
    return `${dateFormat.format(bucket.start * 60000)}, ${clockText(bucket.start)}–${clockText(bucket.end)}`;
  }
  return dates(bucket.start, bucket.end, state.chartSize.months ? monthFormat : dateFormat);
}

// Which buckets get a label below the chart: as many as fit. `lead` stands left of the first bucket and names what all
// labels up to the next `major` one share, such as the month of plain day numbers.
function axisChoices(chart, size) {
  const at = bucket => new Date(bucket.start * (size.minutes ? 60000 : dayMs)), dates = chart.map(at);
  const month = date => monthName.format(date), numbers = chart.map((_, index) => index), choices = [];
  const every = make => { for (let step = 1; step <= chart.length; step++) choices.push(make(step)); };
  const begins = (index, part) => index > 0 && dates[index][part]() !== dates[index - 1][part]();
  if (size.minutes) {
    const label = index => begins(index, 'getUTCDate')
      ? {index, text: dateFormat.format(dates[index]), major: true} : {index, text: clockText(chart[index].start)};
    const lead = dateFormat.format(dates[0]);
    for (const step of [1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720, 1440]) {
      choices.push({lead, labels: numbers.filter(index => chart[index].start % step === 0).map(label)});
    }
    every(step => ({lead, labels: numbers.filter(index => index % step === 0).map(label)}));
  } else if (size.days === 1) {
    every(step => {
      let first = 0;
      return {lead: month(dates[0]), labels: numbers.flatMap(index => {
        const major = begins(index, 'getUTCMonth');
        if (major) first = index;
        if ((index - first) % step) return [];
        return [{index, text: major ? month(dates[index]) : String(dates[index].getUTCDate()), major}];
      })};
    });
  } else if (size.months === 12) {
    every(step => ({labels: numbers.filter(index => index % step === 0)
      .map(index => ({index, text: String(dates[index].getUTCFullYear())}))}));
  } else {
    // Months by name. Where a name could mean two months, January is the year instead.
    const years = chart.at(-1).end - chart[0].start > 366, number = date => date.getUTCFullYear() * 12 + date.getUTCMonth();
    for (const step of [1, 2, 3, 4, 6, 12, 24, 36, 60]) {
      choices.push({lead: years ? String(dates[0].getUTCFullYear()) : '', labels: numbers
        .filter(index => (!index || begins(index, 'getUTCMonth')) && number(dates[index]) % step === 0)
        .map(index => years && index && !dates[index].getUTCMonth()
          ? {index, text: String(dates[index].getUTCFullYear()), major: true}
          : {index, text: month(dates[index]), major: index > 0, quiet: true})});
    }
    if (size.months) { // So many years that only their short form fits.
      choices.push({labels: numbers.filter(index => !dates[index].getUTCMonth())
        .map(index => ({index, text: '’' + String(dates[index].getUTCFullYear()).slice(2)}))});
    }
    if (size.days) { // Weeks by their first day, for a range of only a few months.
      every(step => {
        let named = dates[0].getUTCMonth();
        return {lead: month(dates[0]), labels: numbers.filter(index => index % step === 0).map(index => {
          const date = dates[index], major = date.getUTCMonth() !== named;
          named = date.getUTCMonth();
          return {index, text: (major ? month(date) + ' ' : '') + date.getUTCDate(), major};
        })};
      });
    }
  }
  return choices;
}

// The first choice that fits with at least five labels, or else the one with the most. A major label wins over a
// plain one, and stands out unless it is `quiet`.
function fitAxis(chart, size, width, measure, left, right) {
  let best = {lead: '', labels: []};
  const collide = (a, b) => a.left < b.right + 4 && b.left < a.right + 4;
  for (const {lead = '', labels} of axisChoices(chart, size)) {
    const placed = labels.map(label => {
      const half = measure(label.text) / 2, centre = left + (label.index + 0.5) * (right - left) / chart.length;
      const middle = Math.min(width - half, Math.max(left + half, centre));
      return {...label, left: middle - half, right: middle + half};
    });
    // The last label can be pushed back from the edge onto the one before it. It is then left out.
    const [before, last] = placed.slice(-2);
    if (last && !before.major === !last.major && last.right >= width && collide(before, last)) placed.pop();
    const majors = placed.filter(label => label.major), plain = placed.filter(label => !label.major);
    if ([majors, plain].some(same => same.some((label, index) => index && collide(same[index - 1], label)))) continue;
    const kept = placed.filter(label => label.major || !majors.some(major => collide(label, major)));
    if (kept.length > best.labels.length) best = {lead, labels: kept};
    if (kept.length >= Math.min(5, chart.length)) break;
  }
  return best;
}

function makeChart() {
  const plot = byId('chart-plot'), reading = byId('chart-reading'), ctx = plot.getContext('2d');
  const area = {left: 44, right: 8, top: 10, bottom: 26};
  let active = -1;

  function draw() {
    if (!state.chart || !plot.clientWidth) return;
    const {chart, measure: field} = state, ratio = window.devicePixelRatio || 1;
    const width = plot.clientWidth, height = plot.clientHeight;
    const pixelWidth = Math.round(width * ratio), pixelHeight = Math.round(height * ratio);
    if (plot.width !== pixelWidth) plot.width = pixelWidth;
    if (plot.height !== pixelHeight) plot.height = pixelHeight;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const style = getComputedStyle(document.body), colour = key => style.getPropertyValue('--' + key);
    ctx.font = '11px ' + style.fontFamily;
    ctx.textBaseline = 'middle';

    const max = niceCeiling(Math.max(...chart.map(bucket => bucket.total[field])));
    const values = [0, 1, 2, 3, 4].map(step => (field === 'best' ? dollars : compact).format(max * step / 4));
    area.left = Math.max(40, ...values.map(text => Math.ceil(ctx.measureText(text).width) + 10));
    const {left, top} = area, plotWidth = width - left - area.right, plotHeight = height - top - area.bottom;
    ctx.textAlign = 'right';
    for (const [step, text] of values.entries()) {
      const y = Math.round(top + plotHeight * (1 - step / 4));
      ctx.fillStyle = colour('border');
      ctx.fillRect(left, y, plotWidth, 1);
      ctx.fillStyle = colour('muted');
      ctx.fillText(text, left - 8, y);
    }

    const cell = plotWidth / chart.length, barWidth = Math.min(cell * 0.7, 48);
    for (const [index, bucket] of chart.entries()) {
      const x = left + index * cell, value = bucket.total[field];
      if (index === active) {
        ctx.fillStyle = colour('accent-bg');
        ctx.fillRect(x, top, cell, plotHeight);
      }
      if (!value) continue;
      const barHeight = Math.max(2, plotHeight * value / max), radius = Math.min(3, barWidth / 2, barHeight / 2);
      ctx.fillStyle = colour(index === active ? 'accent' : 'accent-solid');
      ctx.beginPath();
      ctx.roundRect(x + (cell - barWidth) / 2, top + plotHeight - barHeight, barWidth, barHeight, [radius, radius, 0, 0]);
      ctx.fill();
    }

    const text = value => ctx.measureText(value).width;
    const axis = state.axis = fitAxis(chart, state.chartSize, width, text, left, width - area.right);
    ctx.textAlign = 'left';
    for (const label of axis.labels) {
      ctx.fillStyle = colour(label.major && !label.quiet ? 'text' : 'muted');
      ctx.fillText(label.text, label.left, height - 10);
    }
    ctx.textAlign = 'right';
    ctx.fillStyle = colour('text');
    const [first] = axis.labels;
    if (first) ctx.fillText(axis.lead, Math.max(text(axis.lead), first.index ? left - 2 : first.left - 5), height - 10);

    const bucket = chart[active];
    reading.classList.toggle('reading', Boolean(bucket));
    const idle = chart.some(item => item.total.tokens)
      ? `${state.cumulative ? 'Adding up per' : 'Per'} ${state.chartSize.label}` : 'No activity in this period';
    setText('chart-reading', bucket ? `${bucketLabel(bucket)} · ${exactText(bucket.total)}` : idle);
  }

  function read(index) {
    const next = Math.min(state.chart.length - 1, Math.max(-1, index));
    if (next === active) return;
    active = next;
    draw();
  }

  function point(event) {
    const x = event.clientX - plot.getBoundingClientRect().left - area.left;
    const width = plot.clientWidth - area.left - area.right;
    read(x < 0 || x >= width ? -1 : Math.floor(x / width * state.chart.length));
  }

  plot.addEventListener('pointerdown', point);
  plot.addEventListener('pointermove', point);
  // A lifted finger leaves too, just before the tap gives the focus. What it touched stays readable.
  plot.addEventListener('pointerleave', event => {
    if (event.pointerType === 'mouse' && document.activeElement !== plot) read(-1);
  });
  plot.addEventListener('pointercancel', () => read(-1));
  plot.addEventListener('focus', () => { if (active < 0) read(0); });
  plot.addEventListener('blur', () => read(-1));
  plot.addEventListener('keydown', event => {
    const index = {ArrowLeft: Math.max(0, active - 1), ArrowRight: active + 1, Home: 0, End: state.chart.length - 1}[event.key];
    if (index === undefined) return;
    event.preventDefault();
    read(index);
  });
  new ResizeObserver(draw).observe(plot);
  return {draw, update(before) { // The period being read stays, if the new chart still has it.
    const start = before?.[active]?.start;
    active = document.activeElement === plot ? Math.max(0, state.chart.findIndex(bucket => bucket.start === start)) : -1;
    draw();
  }};
}

const timeChart = makeChart();

function renderChart({chart, size}) {
  const before = state.chart;
  Object.assign(state, {chart, chartSize: size});
  timeChart.update(before);
}

function renderRange() {
  const {start, end, minimum, last, custom} = state;
  for (const [id, value] of [['range-start', start], ['range-end', end]]) {
    const input = byId(id);
    input.min = minimum;
    input.max = last;
    input.value = value;
    input.disabled = minimum === last;
    input.setAttribute('aria-valuetext', fullDate.format(value * dayMs));
  }
  const span = last - minimum;
  byId('range-track').classList.toggle('same-day', start === end && span > 0);
  byId('range-track').style.setProperty('--start', span ? `${100 * (start - minimum) / span}%` : '0%');
  byId('range-track').style.setProperty('--end', span ? `${100 * (end - minimum) / span}%` : '100%');
  for (const button of document.querySelectorAll('[data-preset]')) {
    button.setAttribute('aria-pressed', button.dataset.preset === state.preset);
  }
  // Whatever is chosen inside More is named on it, so a closed More never hides why the figures differ.
  setText('more-hint', [state.measure === 'tokens' && 'Tokens', providerNames[state.provider], state.cumulative && 'Cumulative',
    custom ? 'Custom range: ' + rangeText(custom) : !state.preset && dates(start, end)].filter(Boolean).join(' · '));
}

function setText(id, text) {
  // An unchanged live region is left alone so that a refresh does not announce it again.
  if (byId(id).textContent !== text) byId(id).textContent = text;
}

// The installations whose usage is on the page now.
function shownInstallations() {
  const chosen = filters.get('installation');
  return state.installations.filter(item => chosen === undefined || item.key === chosen ||
    (chosen === machinesKey && !isInstance(item)));
}

function wholeDaysNote(range, slots) {
  const reasons = new Map();
  for (const item of range.whole_days) {
    if (!slots.has(item.slot)) continue;
    if (!reasons.has(item.reason)) reasons.set(item.reason, {days: new Set(), slots: new Set()});
    const found = reasons.get(item.reason);
    found.days.add(fromKey(item.first)).add(fromKey(item.last));
    found.slots.add(item.slot);
  }
  const parts = [...reasons].map(([reason, found]) => {
    const names = [...found.slots].map(slot => slots.get(slot)).join(', ');
    const why = {
      older_than_minute_detail: 'older than 30 days',
      daily_only_source: `${names} ${found.slots.size === 1 ? 'needs' : 'need'} an update`,
    }[reason] ?? `no minute detail from ${names} yet`;
    return `${[...found.days].sort((a, b) => a - b).map(dayText).join(' and ')} (${why})`;
  });
  return parts.length ? 'Whole days counted: ' + parts.join(', ') : '';
}

function renderRangeNote({untimed, unnamed}) {
  const notes = [], {custom} = state;
  if (state.applying) {
    notes.push('Loading the custom range…');
  } else if (custom) {
    const {range, unknown_time: unknown} = custom.data;
    const slots = new Map(shownInstallations().map(item => [item.slot, item.name]));
    if (custom.from < custom.start) notes.push(`Statistics begin ${stampText(fromIso(range.statistics_start))}`);
    notes.push(wholeDaysNote(range, slots));
    const missing = unknown.days.filter(item => !item.included && slots.has(item.slot))
      .reduce((total, item) => total + item.tokens, 0);
    // The API reports this usage per installation only, so other row filters cannot narrow it.
    const everything = state.provider || ['model', 'project', 'agent'].some(key => filters.has(key)) ? ' (all models, projects and agents)' : '';
    if (missing) notes.push(`Not included: ${tokenAmount(missing)} tokens with no recorded time${everything}`);
  }
  if (untimed && !state.applying) {
    notes.push(`${tokenAmount(untimed)} tokens without a time are ${state.cumulative ? 'added at the end of their day' : 'not in the chart'}`);
  }
  if (unnamed && !state.applying) notes.push(`${tokenAmount(unnamed)} tokens of an unknown provider count only under All`);
  setText('range-note', notes.filter(Boolean).join(' · '));
}

function render() {
  const view = summarize();
  renderOptions();
  renderFilters(view);
  renderRange();
  renderRangeNote(view);
  renderBars('machines', view.machines);
  renderBars('instances', view.instances);
  renderBreakdown(view);
  renderSources(view);
  renderChart(view);
}

function showRange() {
  if (state.custom) {
    // The slider has whole days only. It shows the days the custom range touches.
    const day = minute => Math.min(state.last, Math.max(state.first, Math.floor(minute / dayMinutes)));
    Object.assign(state, {preset: '', start: day(state.custom.from), end: day(state.custom.to - 1)});
  } else if (state.preset) {
    state.end = state.preset === 'all' ? state.last : state.today;
    state.start = state.preset === 'all' ? state.first : state.today - Number(state.preset) + 1;
  }
  state.rows = (answered() ?? state.base).rows;
  state.minimum = Math.min(state.first, state.start);
}

function leaveCustom() {
  selection++;
  state.applying = false;
  state.custom = null;
  customError('');
  closeWeekly();
}

function setPreset(preset) {
  leaveCustom();
  state.preset = preset;
  showRange();
  render();
  if (preset === '1' && !state.hours) loadHours();
}

function todayRange() {
  return {from: state.today * dayMinutes, to: (state.today + 1) * dayMinutes};
}

// Today is one bar until its hours arrive, and stays one if they cannot be read.
async function loadHours() {
  const range = todayRange(), chosen = selection;
  const data = await fetchUsage(rangeQuery(range, 60)).catch(() => null);
  if (!data || chosen !== selection || range.from !== todayRange().from) return;
  state.hours = answerFor(range, data);
  showRange();
  render();
}


let selection = 0; // Changes with every chosen range, so a slow answer to an earlier choice is dropped.

function customError(message, ...invalid) {
  setText('custom-error', message);
  for (const id of ['custom-from', 'custom-to']) {
    if (invalid.includes(id)) byId(id).setAttribute('aria-invalid', 'true');
    else byId(id).removeAttribute('aria-invalid');
  }
}

function rangeQuery({from, to}, bucket) {
  const query = new URLSearchParams({from: isoMinute(from), to: isoMinute(to)});
  const tomorrow = (calendarDay(Date.now() / 1000) + 1) * dayMinutes;
  const span = Math.min(to, Math.max(tomorrow, from)) - from;
  bucket ??= [1, 5, 15, 60].find(size => span / size <= 100);
  if (bucket) query.set('bucket', bucket);
  return '?' + query;
}

function answerFor({from, to}, data) {
  return {from, to, start: Math.max(from, fromIso(data.range.from)), data, rows: unpack(data)};
}

async function applyCustom(range) {
  const chosen = ++selection;
  customError('');
  state.applying = true;
  render();
  let message;
  try {
    const custom = answerFor(range, await fetchUsage(rangeQuery(range)));
    if (chosen !== selection) return;
    state.custom = custom;
    closeWeekly();
    showRange();
  } catch (error) {
    if (chosen !== selection) return;
    message = error.reason ?? 'The range could not be loaded. Nothing was changed. Try again.';
  }
  state.applying = false;
  render();
  if (message) customError(message);
}

byId('custom').addEventListener('submit', event => {
  event.preventDefault();
  const from = parseStamp(byId('custom-from').value), to = parseStamp(byId('custom-to').value);
  const invalid = [from === null && 'custom-from', to === null && 'custom-to'].filter(Boolean);
  if (invalid.length) {
    customError('Enter a real date and time as DD/MM/YYYY HH:MM, for example 27/12/2026 14:35.', ...invalid);
  } else if (from >= to) {
    customError('From must be earlier than To.', 'custom-from', 'custom-to');
  } else {
    fillCustom({from, to});
    applyCustom({from, to});
  }
});

function fillCustom({from, to}) {
  byId('custom-from').value = stampText(from);
  byId('custom-to').value = stampText(to);
}

let frame;
for (const [id, side] of [['range-start', 'start'], ['range-end', 'end']]) {
  byId(id).addEventListener('input', event => {
    const date = event.target.valueAsNumber;
    leaveCustom();
    state[side] = date;
    if (state.start > state.end) state[side === 'start' ? 'end' : 'start'] = date;
    state.preset = '';
    showRange();
    renderRange();
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(render);
  });
}
for (const button of document.querySelectorAll('[data-preset]')) {
  button.addEventListener('click', () => setPreset(button.dataset.preset));
}
for (const name of ['measure', 'provider', 'dimension']) {
  for (const button of document.querySelectorAll(`[data-${name}]`)) {
    button.addEventListener('click', () => {
      state[name] = button.dataset[name];
      if (name === 'dimension') state.expanded = false;
      render();
    });
  }
}
byId('rows-more').addEventListener('click', () => {
  state.expanded = !state.expanded;
  render();
});
byId('cumulative').addEventListener('click', event => {
  state.cumulative = !state.cumulative;
  event.currentTarget.setAttribute('aria-pressed', state.cumulative);
  render();
});
byId('reset').addEventListener('click', () => {
  filters.clear();
  render();
  byId('chart-plot').focus({preventScroll: true});
});

// Weekly allowance

function closeWeekly() {
  byId('weekly').hidden = true;
  byId('weekly-open').setAttribute('aria-expanded', 'false');
}

function ageText(seconds) {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return 'less than a minute ago';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 2880) return `${Math.floor(minutes / 60)} h ago`;
  return `${Math.floor(minutes / dayMinutes)} days ago`;
}

function weeklyPrice({usd_best: best}) {
  return best === null ? 'Unknown' : dollars.format(best);
}

function weeklyCard(key, item) {
  const {estimate, recorded} = item;
  const card = element('article', undefined, 'weekly-card');
  card.setAttribute('aria-label', productNames[key]);
  card.append(element('h3', productNames[key]));
  const used = element('p', undefined, 'weekly-used');
  if (item.used_percent === null) {
    used.append(element('strong', 'Unknown'));
  } else {
    const prefix = {stale: 'Old reading', last_known: 'Last known reading'}[item.state] ?? 'Reading';
    used.append(element('strong', percent.format(item.used_percent / 100) + ' used'), ' ',
      element('small', `${prefix}, ${ageText(item.age_seconds)}`));
  }
  card.append(used);
  if (item.used_percent !== null) {
    const bar = element('span', undefined, 'weekly-bar'), fill = element('span');
    bar.setAttribute('aria-hidden', 'true');
    fill.style.width = Math.min(100, item.used_percent) + '%';
    bar.append(fill);
    card.append(bar);
  }
  const list = element('dl');
  const field = (label, value, note) => {
    const amount = element('dd', value);
    if (note) amount.append(element('small', note));
    list.append(element('dt', label), amount);
  };
  field('Window start', item.window_start === null ? 'Unknown' : timeText(item.window_start));
  field('Next reset', item.resets_at === null ? 'Unknown' : timeText(item.resets_at));
  field('Tokens since then', recorded ? tokenAmount(recorded.tokens) : 'Unknown',
    recorded ? `${recorded.from === item.window_start ? '' : `from ${timeText(recorded.from)} `}up to ${timeText(recorded.to)}` : undefined);
  field('API value since then', !recorded ? 'Unknown' : recorded.tokens ? weeklyPrice(recorded) : '—');
  const available = estimate.status !== 'unavailable';
  // Main can only pair the percentage with usage it has already collected, so this may be a slightly earlier reading.
  const paired = available && estimate.reading_at !== item.observed_at
    ? `From the ${percent.format(estimate.reading_percent / 100)} reading at ${timeText(estimate.reading_at)}` : undefined;
  field('Estimated full week, tokens', available ? tokenAmount(estimate.tokens) : 'Unavailable', paired);
  field('Estimated full week, API value', available ? weeklyPrice(estimate) : 'Unavailable');
  card.append(list);
  if (estimate.reasons.length) {
    const reasons = element('div', undefined, 'weekly-reasons warning'), points = element('ul');
    reasons.append(element('p', {rough: 'Rough estimate', unavailable: 'No estimate'}[estimate.status] ?? 'Note'), points);
    points.append(...estimate.reasons.map(reason => element('li', reason.text)));
    card.append(reasons);
  }
  return card;
}

async function loadWeekly(quiet) {
  byId('weekly-retry').hidden = true;
  if (!quiet) {
    byId('weekly-providers').replaceChildren();
    setText('weekly-status', 'Loading the weekly readings…');
  }
  try {
    const {providers} = await fetchJson('/api/usage/weekly');
    byId('weekly-providers').replaceChildren(...Object.keys(productNames).map(key => weeklyCard(key, providers[key])));
    setText('weekly-status', '');
  } catch (error) {
    setText('weekly-status', quiet ? 'Could not refresh. Showing earlier readings.'
      : error.reason ?? 'Weekly usage is temporarily unavailable.');
    byId('weekly-retry').hidden = false;
  }
}

byId('weekly-open').addEventListener('click', () => {
  if (!byId('weekly').hidden) return closeWeekly();
  byId('weekly').hidden = false;
  byId('weekly-open').setAttribute('aria-expanded', 'true');
  return loadWeekly();
});
byId('weekly-retry').addEventListener('click', () => {
  byId('weekly-open').focus();
  loadWeekly();
});

// Technical details

function section(title, lines, empty = 'None.') {
  const list = element('ul');
  list.append(...lines.map(line => element('li', line)));
  return [element('h3', title), lines.length ? list : element('p', empty)];
}

function numbered(amount, singular, plural) {
  return `${count.format(amount)} ${amount === 1 ? singular : plural}`;
}

function renderSources({all, stalePrices}) {
  const data = state.base, gaps = [];
  if (all.missing_usage) gaps.push(`${numbered(all.missing_usage, 'usage report is', 'usage reports are')} missing.`);
  if (all.unattributed_models) gaps.push(`${numbered(all.unattributed_models, 'contribution has', 'contributions have')} incomplete model attribution.`);
  const prices = [all.unpriced
    ? `Part of the price is unknown: ${numbered(all.unpriced, 'usage row has', 'usage rows have')} no applicable price. The known amount is shown.`
    : 'Every part has a price.'];
  if (all.high - all.low >= 0.005) {
    prices.push(`Between ${cents.format(all.low)} and ${cents.format(all.high)}, because some details that decide the price are missing. The most likely amount is shown.`);
  }
  if (stalePrices) prices.push('Some prices could not be checked recently. The last verified ones are used.');
  prices.push('Prices are what direct API use would cost, not what subscriptions cost.');
  const nodes = [...section('Gaps in the current selection', gaps), ...section('Price of the current selection', prices)];
  if (combined) {
    const incomplete = new Set(data.sources.filter(source => source.retained_gap).map(source => source.slot));
    nodes.unshift(...section('Sources', state.installations.map(item => {
      const last = item.last_ok ? `last read ${timeText(item.last_ok)}` : '';
      return [item.name, item.machine !== item.name && item.machine, stateText(item) || 'up to date', last,
        incomplete.has(item.slot) && item.state !== 'retained_gap' && 'history incomplete'].filter(Boolean).join(' · ') +
        (item.reason ? `. ${item.reason}` : '');
    })));
    const archive = [];
    if (!data.archive_configured) archive.push('Not configured.');
    else {
      if (data.archive_status === 'conflict') archive.push('Conflict: the published data is shown.');
      else if (data.archive_status) archive.push('Unavailable.');
      if (!data.archive_publish_enabled) archive.push('Publication is off.');
      const published = data.archive_publish_day ? fullDate.format(fromKey(data.archive_publish_day) * dayMs) : 'never';
      archive.push(`Last publication: ${published}. ${numbered(data.pending_documents, 'document is', 'documents are')} waiting.`);
    }
    nodes.push(...section('Archive', archive));
  }
  byId('technical-sources').replaceChildren(...nodes);
}

function modelLabel(info) {
  return info.model ?? `Model ${info.model_id}`;
}

function ratesText(rates) {
  const names = {input: 'input', cache_read: 'cache read', cache_write_short: 'cache write 5 min',
    cache_write_long: 'cache write 1 h', output: 'output'};
  return Object.entries(rates).filter(([, value]) => value !== null)
    .map(([key, value]) => `${names[key] ?? key} ${rate.format(value)}`).join(' · ');
}

function historyEntry(entry) {
  const corrected = entry.kind === 'correction';
  const item = element('li', undefined, corrected ? 'correction' : undefined);
  item.append(element('strong', corrected ? 'Correction' : 'Observed'), ' ', corrected
    ? `for ${timeText(entry.from)} – ${entry.until ? timeText(entry.until) : 'now'}, entered ${timeText(entry.recorded_at)}`
    : timeText(entry.from));
  item.append(element('div', ratesText(entry.rates)));
  if (entry.long_context_rates) {
    const size = entry.long_context_over ? `Prompts over ${count.format(entry.long_context_over)} tokens` : 'Longer prompts';
    item.append(element('div', `${size}: ${ratesText(entry.long_context_rates)}`));
  }
  if (entry.reason) item.append(element('div', 'Reason: ' + entry.reason));
  return item;
}

function assumedNote(info) {
  const first = info.price_history.find(entry => entry.kind === 'observed');
  return first ? `usage before ${timeText(first.from)} takes the price first seen then`
    : 'usage outside its corrections takes the corrected price';
}

function renderPrices() {
  const data = state.base, box = byId('technical-prices');
  const open = new Set([...box.querySelectorAll('details[open]')].map(node => node.dataset.model));
  const focused = box.contains(document.activeElement) ? document.activeElement.parentElement.dataset.model : undefined;
  const models = Object.values(data.models).sort((a, b) => modelLabel(a).localeCompare(modelLabel(b), 'en', {numeric: true}));
  const missing = new Map(data.unpriced_models.map(info => [info.model_id, `${modelLabel(info)}: ${info.reason}`]));
  const assumed = new Set();
  for (const row of data.rows) {
    if (row.api_equivalent?.assumed) assumed.add(row.model_id);
    if (row.model_id && row.unpriced && !missing.has(row.model_id)) {
      missing.set(row.model_id, `${itemName('model', row.model_id)}: no price for one of its token types`);
    }
  }
  const checks = Object.entries(data.pricing).map(([key, check]) => {
    const held = check.held_prices?.length ? ` · ${numbered(check.held_prices.length, 'price is', 'prices are')} held for review` : '';
    const last = check.last_success_at ? timeText(check.last_success_at) : 'never';
    const failed = check.error ? ` · check at ${timeText(check.last_attempt_at)} failed: ${check.error}` : '';
    return `${productNames[key] ?? key}: ${last}${failed}${held}`;
  });
  box.replaceChildren(
    ...section('Missing prices', [...missing.values()]),
    ...section('Assumed prices', models.filter(info => assumed.has(info.model_id))
      .map(info => `${modelLabel(info)}: ${assumedNote(info)}`)),
    ...section('Price sources, last successful check', checks),
    element('h3', 'Price history'),
    element('p', 'USD per million tokens, Tbilisi time.'));
  const priced = models.filter(info => info.price_history.length);
  if (!priced.length) box.append(element('p'));
  for (const info of priced) {
    const history = element('details'), corrections = info.price_history.filter(entry => entry.kind === 'correction').length;
    history.dataset.model = info.model_id;
    history.open = open.has(history.dataset.model);
    const changes = info.price_history.length - corrections;
    const summary = element('summary', `${modelLabel(info)} · ${changes} observed` +
      (corrections ? ` · ${corrections} ${corrections === 1 ? 'correction' : 'corrections'}` : ''));
    const list = element('ul');
    list.append(...info.price_history.map(historyEntry));
    history.append(summary);
    if (info.priced_as) history.append(element('p', `Takes the price of ${info.priced_as}.`));
    history.append(list);
    box.append(history);
    if (history.dataset.model === focused) summary.focus({preventScroll: true});
  }
}

// Loading

async function fetchJson(url) {
  const response = await fetch(url);
  if (response.ok) return response.json();
  const error = new Error('Usage unavailable');
  error.status = response.status;
  if (response.status === 401) error.reason = 'Session expired. Sign in again.';
  if (response.status === 422) {
    const {detail} = await response.json().catch(() => ({}));
    if (typeof detail === 'string') error.reason = detail;
  }
  throw error;
}

function fetchUsage(query = '') {
  return fetchJson(`/api/usage/${combined ? 'combined' : 'local'}${query}`);
}

function setBase(data) {
  const rows = unpack(data), today = calendarDay(data.as_of);
  let first = today, last = today;
  for (const row of rows) {
    first = Math.min(first, row.date);
    last = Math.max(last, row.date);
  }
  if (today !== state.today) state.hours = null;
  Object.assign(state, {base: {...data, rows}, installations: data.installations, today, first, last});
  const chosen = filters.get('installation'); // An installation that is collected for the first time gets a new key.
  if (chosen !== machinesKey && !data.installations.some(item => item.key === chosen)) filters.delete('installation');
}

function loadFailed(error, message) {
  const status = byId('load-status');
  status.hidden = false;
  status.textContent = message;
  byId('retry').hidden = error.status === 401;
  if (error.status !== 401) return;
  const link = element('a', 'Sign in');
  link.href = '/';
  link.target = '_top';
  status.replaceChildren('Session expired. ', link);
}

function loadWorked() {
  byId('load-status').hidden = true;
  byId('retry').hidden = true;
}

let loadedAt = 0, refreshing = false;

async function load() {
  byId('retry').hidden = true;
  byId('load-status').hidden = false;
  byId('load-status').textContent = 'Loading usage…';
  try {
    setBase(await fetchUsage());
    loadedAt = Date.now();
    byId('dashboard').hidden = false;
    setPreset('all');
    renderPrices();
    loadWorked();
  } catch (error) {
    state.base = null;
    byId('dashboard').hidden = true;
    loadFailed(error, 'Usage data is temporarily unavailable.');
  }
}

// Newer figures for whatever is shown. Every choice, and the text in the From and To boxes, stays as it is.
async function refresh() {
  if (!state.base || refreshing || document.hidden) return;
  refreshing = true;
  loadedAt = Date.now();
  const {custom, hours} = state;
  const hourly = !custom && state.preset === '1' && hours;
  try {
    const [data, answer] = await Promise.all([fetchUsage(), custom ? fetchUsage(rangeQuery(custom))
      : hourly && fetchUsage(rangeQuery(hours, 60))]);
    if (custom && state.custom === custom) state.custom = answerFor(custom, answer);
    state.hours = hourly ? answerFor(hours, answer) : null;
    setBase(data);
    showRange();
    render();
    renderPrices();
    loadWorked();
    if (state.preset === '1' && !state.hours) loadHours();
  } catch (error) {
    loadFailed(error, 'Could not refresh. Showing earlier figures.');
  } finally {
    refreshing = false;
  }
  if (!byId('weekly').hidden) await loadWeekly(true);
}

setInterval(refresh, refreshMs);
document.addEventListener('visibilitychange', () => { if (Date.now() - loadedAt >= refreshMs) refresh(); });

// Over the app (usage-page.js) the X uncovers it as it was. Opened by its address, the page goes to the app.
function leave() {
  if (window.parent !== window) window.parent.closeUsagePage();
  else window.location.assign('/');
}
byId('close').addEventListener('click', leave);
document.addEventListener('keydown', event => { if (event.key === 'Escape' && window.parent !== window) leave(); });

for (const part of document.querySelectorAll('.fleet')) part.hidden = !combined;
const opened = wallMinute(Date.now() / 1000);
fillCustom({from: opened, to: opened});
byId('retry').addEventListener('click', () => state.base ? refresh() : load());
load();
fetch('/api/version').then(response => response.ok ? response.json() : null).then(data => {
  if (data?.version) byId('version').textContent = 'Bot Boss ' + data.version + (data.commit ? ` (${data.commit.slice(0, 7)})` : '');
}).catch(() => {});
