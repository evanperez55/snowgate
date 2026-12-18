'use strict';

const $ = selector => document.querySelector(selector);
const labels = {inside: 'In range', miss: 'Outside range', floor: 'Lower bound',
  'not sized': 'Not sized', pending: 'Unverified'};
const filters = ['#pr', '#status', '#search', '#limit'];
const originalScope = $('#scope').cloneNode(true);
const originalBasis = $('#basis').textContent;
let rows = benchmark;
let current = benchmark.find(row => row.pr === 'e');
let method = 'ci';
let visible = [];
const local = () => rows !== benchmark;
const unit = () => local() ? 'change in credits/month' : 'credits/run';
const estimate = row => row[method];

function node(tag, text, cls) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (cls) element.className = cls;
  return element;
}

function number(value) {
  if (value == null) return 'No data';
  if (!local()) return value.toFixed(5);
  return value.toLocaleString('en-US', {maximumSignificantDigits: 6, signDisplay: 'exceptZero'});
}

function prediction(result) {
  if (result.status === 'not sized') return 'Not sized';
  return number(result.point) + (result.status === 'floor' ? ' or higher' : '');
}

function range(result) {
  if (result.low == null) return '—';
  if (result.low === result.high) return number(result.low);
  return `${number(result.low)} to ${number(result.high)}`;
}

// Every series for one model shares a linear scale. Local reports describe a
// signed monthly delta; the benchmark measures absolute credits per run.
function chart(row) {
  const series = local() ? [['Forecast', row.ci]] : [
    ['Before', {point: row.base}], ['CI build', row.ci], ['EXPLAIN', row.explain]
  ];
  series.push(['Actual', {point: row.actual}]);
  const values = series.flatMap(([, s]) => [s.point, s.low, s.high]).filter(Number.isFinite);
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
  const position = value => 100 * (value - min) / (max - min || 1);
  $('#units').textContent = local() ? 'Change in attributed credits per month' : 'Attributed credits per run';
  $('#chart').replaceChildren();
  for (const [label, s] of series) {
    const line = node('div', null, 'line');
    const plot = node('div', null, 'plot');
    plot.setAttribute('aria-hidden', 'true');
    plot.style.setProperty('--zero', `${position(0)}%`);
    if (s.point != null) {
      const bar = node('span', null, s.low == null ? 'bar' : 'bandwidth');
      const left = s.low ?? Math.min(0, s.point);
      const right = s.high ?? Math.max(0, s.point);
      if (s.status !== 'floor') {
        bar.style.left = `${position(left)}%`;
        bar.style.width = `${position(right) - position(left)}%`;
        plot.append(bar);
      }
      const marker = node('span', null, 'marker');
      marker.style.left = `${position(s.point)}%`;
      plot.append(marker);
    }
    if (s === estimate(row)) line.classList.add('chosen');
    if (label === 'Actual') line.classList.add('actual');
    const output = s.status ? prediction(s) : number(s.point);
    line.append(node('span', label), plot, node('b', output));
    $('#chart').append(line);
  }
  const result = estimate(row);
  const text = result.low != null && result.low === result.high ? `Point forecast: ${number(result.point)}.`
    : result.low != null ? `Shaded range: ${range(result)}.`
    : result.status === 'floor' ? 'Lower bound only. No upper limit.' : 'No supported range.';
  $('#interval').textContent = `${text} ${labels[result.status]}.`;
  $('#interval').classList.toggle('miss', result.status === 'miss');
  $('#rules').replaceChildren();
  for (const rule of row.rules || []) {
    const note = node('p');
    note.append(node('strong', `${rule.rule_id} · ${rule.severity} `), rule.message, ' ', rule.fix);
    $('#rules').append(note);
  }
}

function select(row, focus = false) {
  current = row;
  $('#inspector').hidden = !row;
  if (!row) return;
  $('#model').textContent = row.name;
  $('#change').textContent = local() ? row.summary : `PR ${row.pr.toUpperCase()} · ${row.summary}`;
  let finding = row.basis;
  if (!local()) {
    $('#source').href = `https://github.com/neurova-llc/snowgate/blob/v0.1.1/docs/benchmark2-results-${row.pr}.md`;
    if (row.pr === 'e') {
      finding = 'A cross join added ten tags per customer. Same bytes scanned, 6.7× the credits per run. Only the CI range caught it.';
    } else if (row.name === 'top_customers') {
      finding = 'CI read a stale table from another build. The original miss stays in the score. A clean build fixed the input.';
    } else if (row.base == null) {
      finding = 'New model. No previous runs to compare.';
    } else if (row.summary === 'Model removed') {
      finding = 'The model stopped running in this experiment.';
    } else {
      finding = `Before: ${number(row.base)} credits per run. After: ${number(row.actual)}.`;
    }
  }
  $('#finding').textContent = finding;
  $('#previous').disabled = $('#next').disabled = visible.length < 2;
  chart(row);
  for (const [i, tr] of Array.from($('tbody').rows).entries()) {
    tr.querySelector('button').setAttribute('aria-pressed', String(visible[i] === row));
  }
  if (focus) {
    $('#inspector').focus({preventScroll: true});
    $('#inspector').scrollIntoView({block: 'nearest'});
  }
}

function score() {
  const count = value => visible.filter(r => estimate(r).status === value).length;
  const hits = count('inside');
  const checked = hits + count('miss');
  const detail = ['miss', 'floor', 'not sized', 'pending']
    .filter(key => count(key)).map(key => `${count(key)} ${labels[key].toLowerCase()}`);
  const summary = checked ? `${hits} of ${checked} in range` : 'No ranges verified';
  $('#score').replaceChildren(node('strong', summary), node('span', detail.join(' · ')));
}

function render() {
  const term = $('#search').value.trim().toLowerCase();
  const pr = $('#pr').value;
  const status = $('#status').value;
  const limit = $('#limit').valueAsNumber;
  visible = rows.filter(r => r.name.toLowerCase().includes(term) && (!pr || r.pr === pr)
    && (!status || estimate(r).status === status)
    && (!Number.isFinite(limit) || estimate(r).point > limit));
  $('#count').textContent = `${visible.length} of ${rows.length}`;
  $('#empty').hidden = visible.length !== 0;
  $('#download').disabled = !visible.length;
  $('table').hidden = !visible.length;
  score();
  const body = document.createDocumentFragment();
  for (const row of visible) {
    const tr = node('tr');
    const result = estimate(row);
    const model = node('td');
    const button = node('button', row.name);
    button.setAttribute('aria-label', `Inspect ${row.name}${row.pr ? ` in PR ${row.pr.toUpperCase()}` : ''}`);
    model.append(button);
    if (row.rules?.length) model.append(node('small', row.rules.map(f => f.rule_id).join(', ')));
    tr.append(model);
    tr.onclick = () => select(row, true);
    if (!local()) tr.append(node('td', row.pr.toUpperCase(), 'letter'));
    for (const [title, text] of [['Forecast', prediction(result)], ['Range', range(result)],
      ['Actual', number(row.actual)], ['Verdict', labels[result.status]]]) {
      const cell = node('td', text, title === 'Verdict' ? result.status : 'numeric');
      cell.dataset.label = title;
      tr.append(cell);
    }
    body.append(tr);
  }
  $('tbody').replaceChildren(body);
  select(visible.includes(current) ? current : visible[0]);
}

function reset() {
  for (const id of filters) $(id).value = '';
  render();
}

function changeData(next) {
  rows = next;
  current = local() ? rows[0] : benchmark.find(row => row.pr === 'e');
  method = 'ci';
  $('input[value="ci"]').checked = true;
  for (const id of ['#method', '#pr-filter', '#pr-col', '#source']) $(id).hidden = local();
  $('#restore').hidden = !local();
  $('#threshold').firstChild.nodeValue = `Forecast above (${local() ? 'Δ credits/month' : unit()})`;
  if (local()) {
    $('#scope').textContent = 'Local report · Change in credits per month. Files stay in this tab.';
    $('#basis').textContent = 'Monthly changes, not costs per run. Actuals reflect everything that changed between the verification windows. Confirm both files came from the same PR. Lower bounds are not scored as ranges.';
  } else {
    $('#scope').replaceWith(originalScope.cloneNode(true));
    $('#basis').textContent = originalBasis;
  }
  reset();
}

// Read only the subset of the CLI output that this view understands. Never
// insert report strings as HTML or use them in links, selectors or markup.
function importRows(forecast, verify) {
  const bad = new Error('Choose the forecast JSON from Snowgate 0.1.1 and its matching verification, if available.');
  const entries = forecast?.estimates;
  if (!Array.isArray(entries) || entries.length > 2000) throw bad;
  if (entries.length === 0) throw new Error('No changed models in this forecast. Choose another PR.');
  const rules = new Map();
  for (const f of forecast.findings) {
    if (![f.rule_id, f.severity, f.unique_id, f.message, f.fix].every(s => typeof s === 'string')) throw bad;
    if (!rules.has(f.unique_id)) rules.set(f.unique_id, []);
    rules.get(f.unique_id).push(f);
  }
  const verdicts = new Map();
  if (verify !== undefined) {
    if (!Array.isArray(verify?.verdicts) || verify.verdicts.length !== entries.length) throw bad;
    for (const v of verify.verdicts) verdicts.set(v.unique_id, v);
  }
  const ids = new Set();
  return entries.map(e => {
    if (!e || ![e.name, e.unique_id, e.summary, e.basis].every(v => typeof v === 'string')
        || !e.name || !e.unique_id || ids.has(e.unique_id) || typeof e.sized !== 'boolean'
        || typeof e.lower_bound !== 'boolean') throw bad;
    ids.add(e.unique_id);
    const data = e.credits_month;
    const valid = o => o && [o.low, o.point, o.high].every(Number.isFinite) && o.low <= o.high;
    if (e.sized ? !valid(data) : data !== null || e.lower_bound) throw bad;
    const v = verdicts.get(e.unique_id);
    if (verify !== undefined) {
      if (!v || v.name !== e.name || v.summary !== e.summary
          || !['above', 'below', 'inside', 'no data', 'not sized'].includes(v.status)
          || (v.actual_change_credits_month !== null && !Number.isFinite(v.actual_change_credits_month))
          || (e.sized ? !valid(v.forecast_credits_month)
            || ['point', 'low', 'high'].some(k => v.forecast_credits_month[k] !== data[k])
            : v.forecast_credits_month !== null)) throw bad;
    }
    const actual = v?.actual_change_credits_month ?? null;
    let ci = {status: 'not sized'};
    if (e.sized) {
      if (e.lower_bound) ci = {point: data.point, status: 'floor'};
      else {
        const checked = actual != null && ['above', 'below', 'inside'].includes(v.status);
        ci = {point: data.point, low: data.low, high: data.high,
          status: checked ? (v.status === 'inside' ? 'inside' : 'miss') : 'pending'};
      }
    }
    return {name: e.name, summary: e.summary, basis: e.basis, ci, actual, rules: rules.get(e.unique_id)};
  });
}

async function readFile(input) {
  const file = $(input).files[0];
  if (!file) return undefined;
  if (file.size > 5000000) throw new Error('File exceeds 5 MB. Choose a smaller per-PR report.');
  return JSON.parse(await file.text());
}

function toggleFiles(open) {
  $('#files').hidden = !open;
  $('#open').setAttribute('aria-expanded', String(open));
  $('#error').textContent = '';
  if (!open) $('form').reset();
}

$('form').onsubmit = async event => {
  event.preventDefault();
  $('#error').textContent = '';
  $('#files button').disabled = true;
  try {
    const data = importRows(...await Promise.all([readFile('#forecast'), readFile('#verify')]));
    if ($('#files').hidden) return;
    changeData(data);
    toggleFiles(false);
    $('#restore').focus();
  } catch (error) {
    $('#error').textContent = error.constructor === Error ? error.message
      : 'Cannot read that report. Choose a Snowgate JSON file, not a manifest or a Markdown report.';
  } finally {
    $('#files button').disabled = false;
  }
};

function csv(value) {
  if (value == null) return '';
  if (typeof value === 'number') return String(value);
  // Do not let a model name turn into a spreadsheet formula.
  const safe = /^[\s=+\-@]/.test(value) ? "'" + value : value;
  return `"${safe.replaceAll('"', '""')}"`;
}

$('#download').onclick = () => {
  const lines = [['model', 'benchmark_pr', 'method', 'unit', 'forecast', 'low', 'high', 'actual', 'verdict']];
  for (const row of visible) {
    const s = estimate(row);
    lines.push([row.name, row.pr, local() ? 'local' : method, unit(), s.point, s.low, s.high,
      row.actual, labels[s.status]]);
  }
  const text = lines.map(line => line.map(csv).join(',')).join('\r\n');
  const link = node('a');
  link.href = URL.createObjectURL(new Blob([text], {type: 'text/csv;charset=utf-8'}));
  link.download = local() ? 'snowgate-local.csv' : 'snowgate-benchmark.csv';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};

for (const pr of new Set(benchmark.map(row => row.pr))) {
  $('#pr').add(new Option(`PR ${pr.toUpperCase()}`, pr));
}
for (const id of filters) $(id).oninput = render;
for (const [id, direction] of [['#previous', -1], ['#next', 1]]) {
  $(id).onclick = () => select(visible[(visible.indexOf(current) + direction + visible.length) % visible.length]);
}
$('#method').onchange = event => { method = event.target.value; render(); };
$('#reset').onclick = reset;
$('#open').onclick = () => toggleFiles($('#files').hidden);
$('#restore').onclick = () => { toggleFiles(false); changeData(benchmark); $('#open').focus(); };
$('#workspace').hidden = false;
changeData(benchmark);
