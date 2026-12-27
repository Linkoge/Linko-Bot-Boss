'use strict';

const byId = id => document.getElementById(id);
const scope = document.body.dataset.scope;
const dayMs = 86400000;
const dayMinutes = 1440;
const refreshMs = 300000;
const lastRangeKey = 'linko-usage-last-range';
const dateFormat = new Intl.DateTimeFormat('en', {month: 'short', day: 'numeric', timeZone: 'UTC'});
const fullDate = new Intl.DateTimeFormat('en', {dateStyle: 'medium', timeZone: 'UTC'});
const monthFormat = new Intl.DateTimeFormat('en', {month: 'short', year: 'numeric', timeZone: 'UTC'});
const tbilisi = new Intl.DateTimeFormat('en', {
  timeZone: 'Asia/Tbilisi', year: 'numeric', month: 'numeric', day: 'numeric',
  hour: 'numeric', minute: 'numeric', hourCycle: 'h23',
});
const count = new Intl.NumberFormat('en');
const compact = new Intl.NumberFormat('en', {notation: 'compact', maximumFractionDigits: 1});
const usd = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD'});
const rate = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD', maximumFractionDigits: 6});
const percent = new Intl.NumberFormat('en', {style: 'percent', maximumFractionDigits: 1});
const providerNames = {openai: 'OpenAI', anthropic: 'Claude'};
const labels = {model: 'Model', project: 'Project', machine: 'Machine', agent: 'Agent'};
const filters = new Map();
const tokenFields = ['fresh_input', 'cache_read', 'cache_write', 'output'];
const sumFields = [...tokenFields, 'tokens', 'elapsed_ms', 'missing_elapsed', 'missing_usage',
  'unattributed_models', 'completed_jobs', 'repair_attempts', 'low', 'high', 'best', 'priced', 'unpriced'];
const state = {
  metric: 'share', group: 'model', preset: 'all', sort: 'total', direction: -1,
  rows: [], sources: [], chart: [], activeBucket: -1,
  base: null, custom: null, applying: false, // All days, and the applied custom range or null. `data` and `rows` belong to the one shown.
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
  const sources = new Map(data.sources.filter(source => source.instance_id !== null)
    .map(source => [source.instance_id, source]));
  const days = new Map();
  return data.rows.map(values => {
    const row = Object.fromEntries(data.columns.map((name, index) => [name, values[index]]));
    const source = sources.get(row.instance_id);
    const price = row.api_equivalent;
    const tokens = tokenFields.reduce((total, key) => total + row[key], 0);
    if (row.day && !days.has(row.day)) days.set(row.day, fromKey(row.day));
    return {...row, date: days.get(row.day), tokens, machine: source.machine_id, installation: source.slot,
      model: row.model_id, project: row.project_id, agent: row.worker_type,
      low: price?.usd_low ?? 0, high: price?.usd_high ?? 0, best: price?.usd_best ?? 0,
      priced: Number(price?.usd_low != null), unpriced: Number(tokens > 0 && price?.usd_low == null),
    };
  });
}

function totals() {
  return Object.fromEntries(sumFields.map(key => [key, 0]));
}

function add(total, row) {
  for (const key of sumFields) total[key] += row[key];
}

function tokenAmount(value) {
  if (value < 1e6) return count.format(value);
  const millions = value / 1e6;
  return count.format(millions < 100 ? Math.round(millions * 10) / 10 : Math.round(millions)) + 'M';
}

function money(value) {
  return value > 0 && value < 0.01 ? '<$0.01' : usd.format(value);
}

function priceLabel(total) {
  if (!total.priced && (total.unpriced || total.missing_usage)) return 'Unknown';
  return bestPrice(total);
}

function bestPrice(price) {
  return (priceRange(price) ? '≈ ' : '') + money(price.best);
}

// The bounds of an estimate with missing details, or nothing when it is exact to the cent.
function priceRange({low, high}) {
  return money(low) === money(high) ? '' : `range ${money(low)}-${money(high)}, some details missing`;
}

function pricePartial(total) {
  return Boolean(total.unpriced || total.missing_usage);
}

function duration(total) {
  if (!total.elapsed_ms) return total.missing_elapsed ? 'Unknown' : '—';
  const minutes = Math.floor(total.elapsed_ms / 60000);
  if (minutes === 0) return '<1m';
  return minutes >= 60 ? `${count.format(Math.floor(minutes / 60))}h ${minutes % 60}m` : `${minutes}m`;
}

function currentDimension() {
  return state.group === 'machine' && filters.has('machine') ? 'installation' : state.group;
}

function groupName(group, key) {
  switch (group) {
    case 'model': return (state.data.models[key] ?? state.base.models[key])?.model ?? (key ? `Model ${key}` : 'Unattributed model');
    case 'project': return key ? `Project ${key}` : 'Unscoped';
    case 'machine': return state.data.names?.machines[key] ?? `Machine ${key}`;
    case 'installation': return state.data.names?.installations[key] ?? `Installation ${key}`;
    case 'agent': return state.data.worker_types[key] ?? 'Unknown';
  }
}

function sourceStatus(source) {
  if (source.status === 'ok' && !source.stale) return 'Current';
  if (source.status === 'pending') return 'Awaiting first collection';
  if (source.status === 'archived') return 'Archived source';
  return `${source.instance_id === null ? 'No snapshot' : 'Stale snapshot'} · ${source.status === 'ok' ? 'last collection is old' : source.status}`;
}

function bucketSize(span) {
  if (span <= 92) return {days: 1, label: 'Daily'};
  if (span <= 560) return {days: 7, label: 'Weekly'};
  if (span <= 3653) return {months: 1, label: 'Monthly'};
  return {months: 12, label: 'Yearly'};
}

function nextBucket(start, size) {
  if (size.days) return start + size.days;
  const date = new Date(start * dayMs);
  date.setUTCDate(1);
  return date.setUTCMonth(date.getUTCMonth() + size.months) / dayMs;
}

const minuteLabels = {1: 'Per-minute', 5: '5-minute', 15: '15-minute', 60: 'Hourly'};

function customEnd(custom, now) {
  // A range that reaches into the future ends its chart at the present.
  return Math.max(custom.start + 1, Math.min(custom.to, Math.max(now, custom.start) + 1));
}

function emptyChart() {
  const chart = [], {custom} = state;
  const step = custom?.data.range.bucket_minutes;
  const stop = custom && customEnd(custom, wallMinute(custom.data.as_of));
  if (custom && step < dayMinutes && (!custom.rows.length || custom.rows.some(row => row.bucket_minute !== null))) {
    for (let start = custom.start; start < stop;) {
      const next = Math.min((Math.floor(start / step) + 1) * step, stop);
      chart.push({start, end: next, total: totals()});
      start = next;
    }
    return {chart, size: {minutes: step, label: minuteLabels[step]}};
  }
  const first = custom ? Math.floor(custom.start / dayMinutes) : state.start;
  const last = custom ? Math.floor((stop - 1) / dayMinutes) : state.end;
  const size = bucketSize(last - first + 1);
  for (let start = first; start <= last;) {
    const next = Math.min(nextBucket(start, size), last + 1);
    chart.push({start, end: next - 1, total: totals()});
    start = next;
  }
  return {chart, size};
}

function summarize() {
  const all = totals(), groups = new Map(), {chart, size} = emptyChart();
  const selected = [...filters];
  const dimension = currentDimension();
  const sources = state.sources.filter(source =>
    (!filters.has('machine') || filters.get('machine') === source.machine_id) &&
    (!filters.has('installation') || filters.get('installation') === source.slot));
  // Configured sources can be pending and have no rows or instance identity yet.
  if (dimension === 'machine' || dimension === 'installation') {
    for (const source of sources) {
      const key = dimension === 'machine' ? source.machine_id : source.slot;
      if (!groups.has(key)) groups.set(key, {key, total: totals(), sources: []});
      groups.get(key).sources.push(source);
    }
  }
  let undated = false, stalePrices = false, untimed = 0;
  for (const row of state.rows) {
    // The server already limited a custom range, and may have had to answer with whole days.
    if (!state.custom && row.date !== undefined && (row.date < state.start || row.date > state.end)) continue;
    if (selected.some(([key, value]) => row[key] !== value)) continue;
    add(all, row);
    stalePrices ||= Boolean(row.api_equivalent?.stale);
    if (!groups.has(row[dimension])) groups.set(row[dimension], {key: row[dimension], total: totals()});
    add(groups.get(row[dimension]).total, row);
    if (row.date === undefined) {
      undated = true;
    } else if (size.minutes) {
      if (row.bucket_minute === null) {
        untimed += row.tokens;
        continue;
      }
      const at = row.date * dayMinutes + row.bucket_minute;
      const index = Math.floor(at / size.minutes) - Math.floor(chart[0].start / size.minutes);
      add(chart[Math.min(chart.length - 1, Math.max(0, index))].total, row);
    } else {
      // A binary search keeps long histories bounded by the number of rows and buckets.
      let low = 0, high = chart.length - 1;
      while (low < high) {
        const middle = Math.floor((low + high) / 2);
        if (row.date <= chart[middle].end) high = middle;
        else low = middle + 1;
      }
      add(chart[low].total, row);
    }
  }
  return {all, groups: [...groups.values()], chart, size, undated, untimed, stalePrices, sources, dimension};
}

function renderCoverage(view) {
  const {all, undated, sources, stalePrices} = view;
  const data = state.data;
  const issues = [];
  const missingSources = sources.filter(source => source.stale && source.status !== 'archived').length;
  if (missingSources) issues.push(`${missingSources} stale or pending ${missingSources === 1 ? 'source' : 'sources'}`);
  if (all.missing_usage || all.unattributed_models || sources.some(source => source.retained_gap)) {
    issues.push('Historical gaps');
  }
  if (undated) issues.push('Undated activity');
  if (all.unpriced) issues.push('Unknown prices');
  if (stalePrices) issues.push('Stale prices');
  if (data.archive_status === 'conflict') issues.push('Archive conflict');
  else if (data.archive_status === 'unavailable') issues.push('Archive unavailable');
  if (data.archive_configured && data.pending_documents) {
    issues.push(data.archive_publish_enabled ? 'Archive pending' : 'Archive publication off');
  }
  byId('coverage-summary').textContent = issues.join(' · ') || 'Data coverage';
  byId('coverage').classList.toggle('has-issues', Boolean(issues.length));
  byId('coverage').hidden = false;

  const details = byId('coverage-details');
  details.replaceChildren(element('p', 'Earlier activity depends on retained reports. Totals reflect recorded usage.'));
  if (undated) details.append(element('p', 'Undated activity is included in totals for every date range. The chart shows dated activity.'));
  if (all.missing_usage) details.append(element('p', `${count.format(all.missing_usage)} missing usage reports in this view.`));
  if (all.unattributed_models) details.append(element('p', `${count.format(all.unattributed_models)} contributions have incomplete model attribution.`));
  if (all.unpriced) details.append(element('p', `${count.format(all.unpriced)} usage rows lack an applicable historical rate. Partial estimates show the known amount.`));
  if (stalePrices) details.append(element('p', 'Some estimates use the last verified rates.'));
  if (all.missing_elapsed) details.append(element('p', `${count.format(all.missing_elapsed)} run durations are unknown in this view.`));
  if (scope === 'combined') {
    const list = element('ul');
    for (const source of sources) {
      const last = source.last_ok ? ` · last snapshot ${fullDate.format(calendarDay(source.last_ok) * dayMs)}` : '';
      const gap = source.retained_gap ? ' · history incomplete' : '';
      list.append(element('li', `${groupName('installation', source.slot)} · ${groupName('machine', source.machine_id)} · ${sourceStatus(source)}${last}${gap}`));
    }
    details.append(list);
    if (data.archive_configured) {
      const published = data.archive_publish_day ? fullDate.format(fromKey(data.archive_publish_day) * dayMs) : 'never';
      details.append(element('p', `Last archive publication ${published}. ${count.format(data.pending_documents)} staged documents.`));
    } else {
      details.append(element('p', 'Archive is unconfigured.'));
    }
    if (data.archive_status === 'conflict') details.append(element('p', 'The published archive view is shown for conflicting data.'));
  }
}

function groupNote(dimension, item) {
  if (dimension === 'model') {
    if (item.key === 0) return 'Unattributed tokens and activity without a model';
    const provider = state.data.models[item.key]?.provider;
    return {openai: 'OpenAI', anthropic: 'Anthropic'}[provider] ?? 'Name unresolved';
  }
  if (dimension === 'installation') return sourceStatus(item.sources[0]);
  if (dimension === 'machine') {
    const n = item.sources.length;
    return `${n} ${n === 1 ? 'installation' : 'installations'} ›`;
  }
  return undefined;
}

function shareCell(share, className) {
  const cell = element('div', undefined, className);
  const bar = element('span', undefined, 'bar');
  bar.setAttribute('aria-hidden', 'true');
  const fill = element('span');
  fill.style.width = share * 100 + '%';
  bar.append(fill);
  const value = element('span', percent.format(share), 'share-value');
  if (className === 'share-mobile') value.setAttribute('aria-label', `Token share ${value.textContent}`);
  cell.append(bar, value);
  return cell;
}

function selectedRow(dimension, key) {
  if (filters.get(dimension) === key) {
    filters.delete(dimension);
  } else {
    filters.set(dimension, key);
  }
  render();
  if (document.activeElement === document.body) {
    (byId('rows').querySelector('button') ?? byId('group')).focus();
  }
}

function renderRanking({groups, all, dimension, sources}) {
  const rows = byId('rows');
  const focusedKey = document.activeElement?.dataset.groupKey;
  const sortValue = item => state.metric === 'price' && state.sort === 'total' ? item.total.best : item.total.tokens;
  const byName = (a, b) => groupName(dimension, a.key).localeCompare(groupName(dimension, b.key), 'en', {numeric: true});
  groups.sort((a, b) => {
    if (state.sort === 'name') return state.direction * byName(a, b);
    if (state.metric === 'price' && state.sort === 'total' && Boolean(a.total.priced) !== Boolean(b.total.priced)) {
      return a.total.priced ? -1 : 1;
    }
    return state.direction * (sortValue(a) - sortValue(b)) || byName(a, b);
  });

  byId('ranking').classList.toggle('with-time', dimension !== 'model');
  byId('sort-name').textContent = labels[dimension] ?? 'Installation';
  byId('sort-total').textContent = state.metric === 'price' ? 'API estimate' : 'Total tokens';
  for (const sort of ['name', 'share', 'total']) {
    const heading = byId(sort + '-heading');
    if (state.sort === sort) heading.setAttribute('aria-sort', state.direction < 0 ? 'descending' : 'ascending');
    else heading.removeAttribute('aria-sort');
  }

  const fragment = document.createDocumentFragment();
  let restoreFocus;
  for (const {key, total, sources: groupSources} of groups) {
    const row = element('tr');
    const active = filters.get(dimension) === key;
    row.classList.toggle('selected', active);
    const name = element('th');
    name.scope = 'row';
    const button = element('button', groupName(dimension, key), 'row-filter');
    button.type = 'button';
    if (dimension !== 'machine') button.setAttribute('aria-pressed', active);
    else button.setAttribute('aria-label', `${button.textContent}, view installations`);
    button.dataset.groupKey = `${dimension}:${key}`;
    row.addEventListener('click', () => {
      button.focus({preventScroll: true});
      selectedRow(dimension, key);
    });
    if (button.dataset.groupKey === focusedKey) restoreFocus = button;
    name.append(button);
    const note = groupNote(dimension, {key, sources: groupSources});
    if (note) name.append(element('small', note, 'group-note'));
    const share = all.tokens ? total.tokens / all.tokens : 0;
    name.append(shareCell(share, 'share-mobile'));
    const shareColumn = element('td', undefined, 'share-column');
    shareColumn.append(shareCell(share, 'share-detail'));
    const noSnapshot = groupSources?.every(source => source.instance_id === null);
    const rowValue = noSnapshot ? '—' : state.metric === 'price' ? priceLabel(total) : count.format(total.tokens);
    const totalCell = element('td', rowValue, 'numeric');
    const incomplete = pricePartial(total) || groupSources?.some(source => source.stale && source.status !== 'archived');
    if (state.metric === 'price' && total.priced && incomplete) totalCell.append(element('small', 'Partial', 'group-note'));
    const time = duration(total);
    if (dimension !== 'model') {
      const suffix = total.missing_elapsed && total.elapsed_ms ? ' · partial' : '';
      totalCell.append(element('small', `Run time ${time}${suffix}`, 'time-mobile'));
    }
    const timeCell = element('td', time, 'numeric time-column');
    if (total.missing_elapsed && total.elapsed_ms) timeCell.append(element('small', 'Partial', 'group-note'));
    row.append(name, shareColumn, totalCell, timeCell);
    fragment.append(row);
  }
  rows.replaceChildren(fragment);
  restoreFocus?.focus({preventScroll: true});

  const empty = !groups.length;
  byId('ranking').hidden = empty;
  byId('empty').hidden = !empty;
  byId('empty').textContent = 'No recorded activity in this date range.';
  byId('filter-bar').hidden = filters.size === 0;
  byId('filters').textContent = [...filters].map(([key, value]) => groupName(key, value)).join(' / ');

  const detail = byId('details');
  detail.replaceChildren();
  const cached = all.cache_read + all.cache_write;
  const fields = [
    ['Fresh input', count.format(all.fresh_input)], ['Cached', count.format(cached), `${count.format(all.cache_read)} read · ${count.format(all.cache_write)} written`],
    ['Output', count.format(all.output)], ['Completed jobs', count.format(all.completed_jobs)],
    ['Repair attempts', count.format(all.repair_attempts)], ['Run time', duration(all),
      all.missing_elapsed ? `${count.format(all.missing_elapsed)} unknown` : undefined],
  ];
  for (const [label, value, note] of fields) {
    const item = element('div'), amount = element('dd', value);
    if (note) amount.append(element('small', note));
    item.append(element('dt', label), amount);
    detail.append(item);
  }
  const priced = state.metric === 'price';
  const partial = pricePartial(all) || sources.some(source => source.stale && source.status !== 'archived') ||
    state.data.archive_status === 'conflict';
  byId('headline-value').textContent = priced
    ? (partial && !all.priced ? 'Unknown' : priceLabel(all)) : count.format(all.tokens);
  byId('headline-label').textContent = priced
    ? (partial && all.priced ? 'Partial API estimate · USD' : 'Estimated direct API price · USD')
    : 'Recorded tokens';
  byId('headline-range').textContent = priced && all.priced ? priceRange(all) : '';
}

const plot = byId('plot');
const ctx = plot.getContext('2d');
const plotArea = {left: 57, right: 12, top: 12, bottom: 29};

function chartAmount(total) {
  if (state.metric === 'price') return total.priced ? total.best : 0;
  if (state.metric === 'share') return state.totalTokens ? total.tokens / state.totalTokens : 0;
  return total.tokens;
}

function axisValue(value) {
  if (state.metric === 'price') return value >= 1000 ? '$' + compact.format(value) : money(value);
  return state.metric === 'share' ? percent.format(value) : compact.format(value);
}

function niceCeiling(max) {
  if (max <= 0) return state.metric === 'share' ? 1 : state.metric === 'price' ? 0.04 : 4;
  const interval = max / 4;
  const power = 10 ** Math.floor(Math.log10(interval));
  const step = [1, 2, 2.5, 5, 10].find(n => n * power >= interval) * power;
  return state.metric === 'share' ? Math.min(1, step * 4) : step * 4;
}

function bucketLabel(bucket) {
  if (state.chartSize.minutes) {
    return `${dateFormat.format(bucket.start * 60000)}, ${clockText(bucket.start)}–${clockText(bucket.end)}`;
  }
  return dates(bucket.start, bucket.end, state.chartSize.months ? monthFormat : dateFormat);
}

function tickLabel(bucket) {
  if (!state.chartSize.minutes) return (state.chartSize.months ? monthFormat : dateFormat).format(bucket.start * dayMs);
  const {start} = state.chart[0], end = state.chart.at(-1).end - 1;
  const oneDay = Math.floor(start / dayMinutes) === Math.floor(end / dayMinutes);
  return (oneDay ? '' : dateFormat.format(bucket.start * 60000) + ' ') + clockText(bucket.start);
}

function chartReadout(bucket) {
  if (state.metric === 'price') {
    return priceLabel(bucket.total) + (bucket.total.priced && pricePartial(bucket.total) ? ' · partial' : '');
  }
  const value = count.format(bucket.total.tokens) + ' tokens';
  return state.metric === 'share' ? percent.format(chartAmount(bucket.total)) + ' · ' + value : value;
}

function drawChart() {
  if (!state.chart.length || !plot.clientWidth) return;
  const {left, right, top, bottom} = plotArea;
  const width = plot.clientWidth, height = plot.clientHeight;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const pixelRatio = window.devicePixelRatio || 1;
  const pixelWidth = Math.round(width * pixelRatio), pixelHeight = Math.round(height * pixelRatio);
  if (plot.width !== pixelWidth) plot.width = pixelWidth;
  if (plot.height !== pixelHeight) plot.height = pixelHeight;
  ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const max = niceCeiling(Math.max(...state.chart.map(bucket => chartAmount(bucket.total))));
  ctx.font = '11px system-ui, sans-serif';
  ctx.textAlign = 'right';
  ctx.textBaseline = 'middle';
  for (let i = 0; i <= 4; i++) {
    const y = top + plotHeight * (1 - i / 4);
    ctx.fillStyle = '#dce6e1';
    ctx.fillRect(left, Math.round(y), plotWidth, 1);
    ctx.fillStyle = '#546863';
    ctx.fillText(axisValue(max * i / 4), left - 9, y, left - 10);
  }

  const cellWidth = plotWidth / state.chart.length;
  const barWidth = Math.min(cellWidth * 0.68, 54);
  for (const [index, bucket] of state.chart.entries()) {
    const x = left + index * cellWidth;
    const active = index === state.activeBucket;
    if (active) {
      ctx.fillStyle = '#e7f2ed';
      ctx.fillRect(x, top, cellWidth, plotHeight);
    }
    const value = chartAmount(bucket.total);
    const unknown = state.metric === 'price' && pricePartial(bucket.total) && !bucket.total.priced;
    if (!value && !unknown) continue;
    const barHeight = unknown ? 4 : Math.max(2, plotHeight * value / max);
    const barX = x + (cellWidth - barWidth) / 2;
    const barY = top + plotHeight - barHeight;
    ctx.fillStyle = unknown ? '#a06731' : active ? '#115342' : '#28816b';
    const radius = Math.min(3, barWidth / 2, barHeight / 2);
    ctx.beginPath();
    ctx.roundRect(barX, barY, barWidth, barHeight, [radius, radius, 0, 0]);
    ctx.fill();
  }

  const ticks = Math.min(state.chart.length, Math.max(2, Math.floor(plotWidth / 108)));
  for (let i = 0; i < ticks; i++) {
    const index = ticks === 1 ? 0 : Math.round(i * (state.chart.length - 1) / (ticks - 1));
    const label = tickLabel(state.chart[index]);
    const center = left + (index + 0.5) * cellWidth;
    ctx.textAlign = 'center';
    ctx.fillStyle = '#546863';
    const half = ctx.measureText(label).width / 2 + 2;
    ctx.fillText(label, Math.min(width - half, Math.max(left + half, center)), height - 12);
  }

  const bucket = state.chart[state.activeBucket];
  byId('chart-value').textContent = bucket ? `${bucketLabel(bucket)} · ${chartReadout(bucket)}` : '';
}

function renderChart({chart, size, all, untimed}) {
  const reading = state.chart[state.activeBucket]?.start;
  state.chart = chart;
  state.chartSize = size;
  state.totalTokens = all.tokens;
  state.activeBucket = document.activeElement === plot ? Math.max(0, chart.findIndex(bucket => bucket.start === reading)) : -1;
  const hasActivity = chart.some(bucket => bucket.total.tokens || bucket.total.missing_usage);
  const unknownPrice = state.metric === 'price' &&
    chart.some(bucket => pricePartial(bucket.total) && !bucket.total.priced);
  byId('chart-period').textContent = hasActivity
    ? `${size.label} ${state.metric === 'share' ? 'share of recorded tokens' : state.metric === 'price' ? 'API estimates (USD)' : 'recorded tokens'}${unknownPrice ? ' · unknown price markers' : ''}${untimed ? ` · ${tokenAmount(untimed)} tokens without a time are not charted` : ''}`
    : 'No dated token activity in this range';
  drawChart();
}

function renderRange() {
  const {start, end, minimum, last, custom} = state;
  setText('dates', (custom ? 'Custom range · ' + rangeText(custom) : dates(start, end)) + ' · Tbilisi');
  byId('dates').setAttribute('aria-live', custom ? 'polite' : 'off');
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
  const saved = lastRange(), offer = byId('custom-last');
  offer.hidden = !saved || (custom?.from === saved.from && custom.to === saved.to);
  if (saved) offer.textContent = 'Last range: ' + rangeText(saved);
}

function setText(id, text) {
  // An unchanged live region is left alone so that a refresh does not announce it again.
  if (byId(id).textContent !== text) byId(id).textContent = text;
}

function lastRange() {
  try {
    const saved = JSON.parse(localStorage.getItem(lastRangeKey));
    return Number.isSafeInteger(saved?.from) && Number.isSafeInteger(saved.to) && saved.from > 0 && saved.from < saved.to &&
      saved.to < 4e9 ? saved : null;
  } catch {
    return null;
  }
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
    const names = [...found.slots].map(slot => groupName('installation', slot)).join(', ');
    const why = {
      older_than_minute_detail: 'older than 30 days',
      daily_only_source: `${names} ${found.slots.size === 1 ? 'needs' : 'need'} an update`,
    }[reason] ?? `no minute detail from ${names} yet`;
    return `${[...found.days].sort((a, b) => a - b).map(dayText).join(' and ')} (${why})`;
  });
  return parts.length ? 'Whole days counted: ' + parts.join(', ') : '';
}

function renderRangeNote({sources}) {
  const notes = [], {custom} = state;
  if (state.applying) {
    notes.push('Loading the custom range…');
  } else if (custom) {
    const {range, unknown_time: unknown} = custom.data;
    const slots = new Set(sources.map(source => source.slot));
    if (custom.from < custom.start) notes.push(`Statistics begin ${stampText(fromIso(range.statistics_start))}`);
    notes.push(wholeDaysNote(range, slots));
    const missing = unknown.days.filter(item => !item.included && slots.has(item.slot))
      .reduce((total, item) => total + item.tokens, 0);
    // The API reports this usage per installation only, so other row filters cannot narrow it.
    const everything = ['model', 'project', 'agent'].some(key => filters.has(key)) ? ' (all models, projects and agents)' : '';
    if (missing) notes.push(`Not included: ${tokenAmount(missing)} tokens with no recorded time${everything}`);
  }
  setText('range-note', notes.filter(Boolean).join(' · '));
}

function render() {
  const view = summarize();
  renderRange();
  renderRangeNote(view);
  renderCoverage(view);
  renderRanking(view);
  renderChart(view);
}

function showRange() {
  Object.assign(state, state.custom ? {data: state.custom.data, rows: state.custom.rows}
    : {data: state.base, rows: state.baseRows});
  state.sources = state.data.sources;
  if (state.custom) {
    // The slider has whole days only. It shows the days the custom range touches.
    const day = minute => Math.min(state.last, Math.max(state.first, Math.floor(minute / dayMinutes)));
    Object.assign(state, {preset: '', start: day(state.custom.from), end: day(state.custom.to - 1)});
  } else if (state.preset) {
    state.end = state.preset === 'all' ? state.last : state.today;
    state.start = state.preset === 'all' ? state.first : state.today - Number(state.preset) + 1;
  }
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
}

let selection = 0; // Changes with every chosen range, so a slow answer to an earlier choice is dropped.

function customError(message, ...invalid) {
  setText('custom-error', message);
  for (const id of ['custom-from', 'custom-to']) {
    if (invalid.includes(id)) byId(id).setAttribute('aria-invalid', 'true');
    else byId(id).removeAttribute('aria-invalid');
  }
}

function customQuery({from, to}) {
  const query = new URLSearchParams({from: isoMinute(from), to: isoMinute(to)});
  const tomorrow = (calendarDay(Date.now() / 1000) + 1) * dayMinutes;
  const span = Math.min(to, Math.max(tomorrow, from)) - from;
  const bucket = [1, 5, 15, 60].find(size => span / size <= 100);
  if (bucket) query.set('bucket', bucket);
  return '?' + query;
}

function customRange({from, to}, data) {
  return {from, to, start: Math.max(from, fromIso(data.range.from)), data, rows: unpack(data)};
}

async function applyCustom(range) {
  const chosen = ++selection;
  customError('');
  state.applying = true;
  render();
  let message;
  try {
    const custom = customRange(range, await fetchUsage(customQuery(range)));
    if (chosen !== selection) return;
    state.custom = custom;
    closeWeekly();
    try {
      localStorage.setItem(lastRangeKey, JSON.stringify(range));
    } catch { /* The range still applies when this browser keeps nothing. */ }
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
byId('custom-last').addEventListener('click', () => {
  const saved = lastRange();
  if (!saved) return;
  fillCustom(saved);
  byId('custom-apply').focus();
  applyCustom(saved);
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
for (const button of document.querySelectorAll('[data-metric]')) {
  button.addEventListener('click', () => {
    state.metric = button.dataset.metric;
    for (const option of button.parentElement.children) option.setAttribute('aria-pressed', option === button);
    render();
  });
}
for (const button of document.querySelectorAll('[data-sort]')) {
  button.addEventListener('click', () => {
    const sort = button.dataset.sort;
    state.direction = state.sort === sort ? -state.direction : sort === 'name' ? 1 : -1;
    state.sort = sort;
    render();
  });
}
byId('group').addEventListener('change', event => {
  state.group = event.target.value;
  render();
});
byId('reset').addEventListener('click', () => {
  filters.clear();
  render();
  byId('group').focus();
});

function focusBucket(index) {
  const next = Math.min(state.chart.length - 1, Math.max(-1, index));
  if (next === state.activeBucket) return;
  state.activeBucket = next;
  drawChart();
}

plot.addEventListener('pointermove', event => {
  const x = event.clientX - plot.getBoundingClientRect().left - plotArea.left;
  const width = plot.clientWidth - plotArea.left - plotArea.right;
  focusBucket(x < 0 || x >= width ? -1 : Math.floor(x / width * state.chart.length));
});
plot.addEventListener('pointerleave', () => { if (document.activeElement !== plot) focusBucket(-1); });
plot.addEventListener('focus', () => { if (state.activeBucket < 0) focusBucket(0); });
plot.addEventListener('blur', () => focusBucket(-1));
plot.addEventListener('keydown', event => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  event.preventDefault();
  const index = {ArrowLeft: Math.max(0, state.activeBucket - 1), ArrowRight: state.activeBucket + 1,
    Home: 0, End: state.chart.length - 1}[event.key];
  focusBucket(index);
});
new ResizeObserver(drawChart).observe(plot);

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

function weeklyPrice({usd_low: low, usd_high: high, usd_best: best}) {
  return low === null ? {text: 'Unknown', range: ''} : {text: bestPrice({low, high, best}), range: priceRange({low, high})};
}

function weeklyCard(key, item) {
  const {estimate, recorded} = item;
  const card = element('article', undefined, 'weekly-card');
  card.setAttribute('aria-label', providerNames[key]);
  card.append(element('h4', providerNames[key]));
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
    const bar = element('span', undefined, 'bar'), fill = element('span');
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
  const value = recorded?.tokens ? weeklyPrice(recorded) : {text: recorded ? '—' : 'Unknown', range: ''};
  field('API value since then', value.text,
    [value.range, recorded?.assumed && 'Includes assumed prices'].filter(Boolean).join(' · '));
  const available = estimate.status !== 'unavailable';
  // Main can only pair the percentage with usage it has already collected, so this may be a slightly earlier reading.
  const paired = available && estimate.reading_at !== item.observed_at
    ? `From the ${percent.format(estimate.reading_percent / 100)} reading at ${timeText(estimate.reading_at)}` : undefined;
  field('Full week, tokens', available ? 'About ' + tokenAmount(estimate.tokens) : 'Unavailable', paired);
  const week = weeklyPrice(estimate);
  field('Full week, API value', !available ? 'Unavailable'
    : estimate.usd_low === null ? 'Unknown' : week.range ? week.text : 'About ' + week.text, week.range);
  card.append(list);
  if (estimate.reasons.length) {
    const reasons = element('div', undefined, 'weekly-reasons'), points = element('ul');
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
    byId('weekly-providers').replaceChildren(...Object.keys(providerNames).map(key => weeklyCard(key, providers[key])));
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

// Prices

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
  const data = state.base, box = byId('price-details');
  const open = new Set([...box.querySelectorAll('details[open]')].map(node => node.dataset.model));
  const focused = box.contains(document.activeElement) ? document.activeElement.parentElement.dataset.model : undefined;
  const models = Object.values(data.models).sort((a, b) => modelLabel(a).localeCompare(modelLabel(b), 'en', {numeric: true}));
  const missing = new Map(data.unpriced_models.map(info => [info.model_id, `${modelLabel(info)}: ${info.reason}`]));
  const assumed = new Set();
  for (const row of state.baseRows) {
    if (row.api_equivalent?.assumed) assumed.add(row.model_id);
    if (row.model_id && row.unpriced && !missing.has(row.model_id)) {
      missing.set(row.model_id, `${groupName('model', row.model_id)}: no price for one of its token types`);
    }
  }
  const section = (title, lines, empty) => {
    const list = element('ul');
    list.append(...lines.map(line => element('li', line)));
    return [element('h3', title), lines.length ? list : element('p', empty)];
  };
  const checks = Object.entries(data.pricing).map(([key, check]) => {
    const last = check.last_success_at ? timeText(check.last_success_at) : 'never';
    const failed = check.error ? ` · check at ${timeText(check.last_attempt_at)} failed: ${check.error}` : '';
    return `${providerNames[key] ?? key}: ${last}${failed}`;
  });
  box.replaceChildren(element('h2', 'Prices'),
    element('p', 'All recorded usage, USD per million tokens, Tbilisi time.'),
    ...section('Missing prices', [...missing.values()], 'None.'),
    ...section('Assumed prices', models.filter(info => assumed.has(info.model_id))
      .map(info => `${modelLabel(info)}: ${assumedNote(info)}`), 'None.'),
    ...section('Last successful price check', checks, 'None.'),
    element('h3', 'Price history'));
  const priced = models.filter(info => info.price_history.length);
  if (!priced.length) box.append(element('p', 'None.'));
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
  return fetchJson('/api/usage/' + scope + query);
}

function setBase(data) {
  const rows = unpack(data);
  const today = calendarDay(data.as_of);
  let first = today, last = today;
  for (const row of rows) {
    if (row.date === undefined) continue;
    first = Math.min(first, row.date);
    last = Math.max(last, row.date);
  }
  Object.assign(state, {base: data, baseRows: rows, today, first, last});
}

function sessionExpired() {
  const status = byId('load-status');
  status.hidden = false;
  status.replaceChildren('Session expired. ', element('a', 'Sign in'));
  status.lastElementChild.href = '/';
}

let loadedAt = 0, refreshing = false;

async function load() {
  const status = byId('load-status');
  byId('retry').hidden = true;
  status.hidden = false;
  status.textContent = 'Loading usage…';
  try {
    setBase(await fetchUsage());
    loadedAt = Date.now();
    byId('dashboard').hidden = false;
    setPreset('all');
    renderPrices();
    status.hidden = true;
  } catch (error) {
    if (error.status === 401) return sessionExpired();
    byId('dashboard').hidden = true;
    byId('coverage').hidden = true;
    status.textContent = 'Usage data is temporarily unavailable.';
    byId('retry').hidden = false;
  }
}

// Newer figures for whatever is shown. The chosen range, the filters and the From and To boxes stay as they are.
async function refresh() {
  if (!state.base || byId('dashboard').hidden || refreshing || document.hidden) return;
  refreshing = true;
  loadedAt = Date.now();
  const {custom} = state;
  try {
    const [data, answer] = await Promise.all([fetchUsage(), custom && fetchUsage(customQuery(custom))]);
    setBase(data);
    if (custom && state.custom === custom) state.custom = customRange(custom, answer);
    showRange();
    render();
    renderPrices();
    byId('load-status').hidden = true;
  } catch (error) {
    if (error.status === 401) {
      sessionExpired();
    } else {
      byId('load-status').hidden = false;
      byId('load-status').textContent = 'Could not refresh. Showing earlier figures.';
    }
  } finally {
    refreshing = false;
  }
  if (!byId('weekly').hidden) await loadWeekly(true);
}

setInterval(refresh, refreshMs);
document.addEventListener('visibilitychange', () => { if (Date.now() - loadedAt >= refreshMs) refresh(); });

const opened = wallMinute(Date.now() / 1000);
fillCustom({from: opened, to: opened});
byId('scope').textContent = scope === 'combined' ? 'Combined usage · Main' : 'This installation';
byId('retry').addEventListener('click', load);
load();
fetch('/api/version').then(response => response.ok ? response.json() : null).then(data => {
  if (data?.version) byId('version').textContent = 'Bot Boss ' + data.version + (data.commit ? ` (${data.commit.slice(0, 7)})` : '');
}).catch(() => {});
