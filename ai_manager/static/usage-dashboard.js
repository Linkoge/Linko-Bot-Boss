'use strict';

const byId = id => document.getElementById(id);
const scope = document.body.dataset.scope;
const dayMs = 86400000;
const dateFormat = new Intl.DateTimeFormat('en', {month: 'short', day: 'numeric', timeZone: 'UTC'});
const fullDate = new Intl.DateTimeFormat('en', {dateStyle: 'medium', timeZone: 'UTC'});
const monthFormat = new Intl.DateTimeFormat('en', {month: 'short', year: 'numeric', timeZone: 'UTC'});
const tbilisi = new Intl.DateTimeFormat('en', {
  timeZone: 'Asia/Tbilisi', year: 'numeric', month: 'numeric', day: 'numeric',
});
const count = new Intl.NumberFormat('en');
const compact = new Intl.NumberFormat('en', {notation: 'compact', maximumFractionDigits: 1});
const usd = new Intl.NumberFormat('en', {style: 'currency', currency: 'USD'});
const percent = new Intl.NumberFormat('en', {style: 'percent', maximumFractionDigits: 1});
const labels = {model: 'Model', project: 'Project', machine: 'Machine', agent: 'Agent'};
const filters = new Map();
const tokenFields = ['fresh_input', 'cache_read', 'cache_write', 'output'];
const sumFields = [...tokenFields, 'tokens', 'elapsed_ms', 'missing_elapsed', 'missing_usage',
  'unattributed_models', 'completed_jobs', 'repair_attempts', 'low', 'high', 'priced', 'unpriced'];
const state = {
  metric: 'share', group: 'model', preset: 'all', sort: 'total', direction: -1,
  rows: [], sources: [], chart: [], activeBucket: -1,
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

function calendarDay(timestamp) {
  const parts = Object.fromEntries(tbilisi.formatToParts(timestamp * 1000).map(part => [part.type, part.value]));
  return Date.UTC(+parts.year, parts.month - 1, +parts.day) / dayMs;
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
      low: price?.usd_low ?? 0, high: price?.usd_high ?? 0,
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

function money(value) {
  return value > 0 && value < 0.01 ? '<$0.01' : usd.format(value);
}

function priceLabel(total) {
  if (!total.priced && (total.unpriced || total.missing_usage)) return 'Unknown';
  const low = money(total.low), high = money(total.high);
  return low === high ? low : low + '–' + high;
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
    case 'model': return state.data.models[key]?.model ?? (key ? `Model ${key}` : 'Unattributed model');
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

function summarize() {
  const all = totals(), groups = new Map(), chart = [];
  const selected = [...filters];
  const dimension = currentDimension();
  const size = bucketSize(state.end - state.start + 1);
  for (let start = state.start; start <= state.end;) {
    const next = Math.min(nextBucket(start, size), state.end + 1);
    chart.push({start, end: next - 1, total: totals()});
    start = next;
  }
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
  let undated = false, stalePrices = false;
  for (const row of state.rows) {
    if (row.date !== undefined && (row.date < state.start || row.date > state.end)) continue;
    if (selected.some(([key, value]) => row[key] !== value)) continue;
    add(all, row);
    stalePrices ||= Boolean(row.api_equivalent?.stale);
    if (!groups.has(row[dimension])) groups.set(row[dimension], {key: row[dimension], total: totals()});
    add(groups.get(row[dimension]).total, row);
    if (row.date === undefined) {
      undated = true;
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
  return {all, groups: [...groups.values()], chart, size, undated, stalePrices, sources, dimension};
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
  const sortValue = item => state.metric === 'price' && state.sort === 'total' ? item.total.high : item.total.tokens;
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
}

const plot = byId('plot');
const ctx = plot.getContext('2d');
const plotArea = {left: 57, right: 12, top: 12, bottom: 29};

function chartAmount(total) {
  if (state.metric === 'price') return total.priced ? total.high : 0;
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
  return dates(bucket.start, bucket.end, state.chartSize.months ? monthFormat : dateFormat);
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
    const formatter = state.chartSize.months ? monthFormat : dateFormat;
    const label = formatter.format(state.chart[index].start * dayMs);
    const center = left + (index + 0.5) * cellWidth;
    ctx.textAlign = 'center';
    ctx.fillStyle = '#546863';
    const half = ctx.measureText(label).width / 2 + 2;
    ctx.fillText(label, Math.min(width - half, Math.max(left + half, center)), height - 12);
  }

  const bucket = state.chart[state.activeBucket];
  byId('chart-value').textContent = bucket ? `${bucketLabel(bucket)} · ${chartReadout(bucket)}` : '';
}

function renderChart({chart, size, all}) {
  state.chart = chart;
  state.chartSize = size;
  state.totalTokens = all.tokens;
  state.activeBucket = document.activeElement === plot ? 0 : -1;
  const hasActivity = chart.some(bucket => bucket.total.tokens || bucket.total.missing_usage);
  const unknownPrice = state.metric === 'price' &&
    chart.some(bucket => pricePartial(bucket.total) && !bucket.total.priced);
  byId('chart-period').textContent = hasActivity
    ? `${size.label} ${state.metric === 'share' ? 'share of recorded tokens' : state.metric === 'price' ? 'API estimates (USD)' : 'recorded tokens'}${unknownPrice ? ' · unknown price markers' : ''}`
    : 'No dated token activity in this range';
  drawChart();
}

function renderRange() {
  const {start, end, minimum, last} = state;
  byId('dates').textContent = dates(start, end) + ' · Tbilisi';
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
}

function render() {
  const view = summarize();
  renderRange();
  renderCoverage(view);
  renderRanking(view);
  renderChart(view);
}

function setPreset(preset) {
  state.preset = preset;
  state.end = preset === 'all' ? state.last : state.today;
  state.start = preset === 'all' ? state.first : state.today - Number(preset) + 1;
  state.minimum = Math.min(state.first, state.start);
  render();
}

let frame;
for (const [id, side] of [['range-start', 'start'], ['range-end', 'end']]) {
  byId(id).addEventListener('input', event => {
    const date = event.target.valueAsNumber;
    state[side] = date;
    if (state.start > state.end) state[side === 'start' ? 'end' : 'start'] = date;
    state.preset = '';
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

async function load() {
  const status = byId('load-status');
  byId('retry').hidden = true;
  status.hidden = false;
  status.textContent = 'Loading usage…';
  try {
    const response = await fetch('/api/usage/' + scope);
    if (response.status === 401) {
      status.replaceChildren('Session expired. ', element('a', 'Sign in'));
      status.lastElementChild.href = '/';
      return;
    }
    if (!response.ok) throw new Error('Usage unavailable');
    const data = await response.json();
    const rows = unpack(data);
    const today = calendarDay(data.as_of);
    let first = today, last = today;
    for (const row of rows) {
      if (row.date === undefined) continue;
      first = Math.min(first, row.date);
      last = Math.max(last, row.date);
    }
    Object.assign(state, {data, rows, sources: data.sources, today, first, last});
    byId('dashboard').hidden = false;
    setPreset('all');
    status.hidden = true;
  } catch {
    byId('dashboard').hidden = true;
    byId('coverage').hidden = true;
    status.textContent = 'Usage data is temporarily unavailable.';
    byId('retry').hidden = false;
  }
}

byId('scope').textContent = scope === 'combined' ? 'Combined usage · Main' : 'This installation';
byId('retry').addEventListener('click', load);
load();
fetch('/api/version').then(response => response.ok ? response.json() : null).then(data => {
  if (data?.version) byId('version').textContent = 'Bot Boss ' + data.version + (data.commit ? ` (${data.commit.slice(0, 7)})` : '');
}).catch(() => {});
