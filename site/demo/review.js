'use strict';

const $ = selector => document.querySelector(selector);
const all = shop.outcomes.length - 1;
const modes = document.querySelectorAll('input[name="mode"]');
const orders = shop.models.findIndex(model => model.name === 'fct_orders');
let kept, selected, budget;
const included = i => Boolean(kept & (1 << i));
const rulesFor = model => budget ? model.pricedRules : model.manifestRules;

function loadReview(hash) {
  const params = new URLSearchParams(hash.slice(1));
  const mask = Number(params.get('keep'));
  kept = params.get('keep') && Number.isInteger(mask) && mask >= 0 && mask <= all ? mask : all;
  selected = shop.models.findIndex(model => model.name === params.get('model'));
  if (selected < 0) selected = orders;
  budget = params.get('mode') !== 'rules';
  render();
}

function node(tag, text, cls) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (cls) element.className = cls;
  return element;
}

const items = shop.models.map((model, i) => {
  const row = node('li');
  const label = node('label');
  const check = document.createElement('input');
  check.type = 'checkbox';
  check.setAttribute('aria-label', `Include ${model.name}`);
  check.onchange = () => {
    selected = i;
    kept ^= 1 << i;
    render();
  };
  label.append(check);
  const inspect = node('button');
  const name = node('b', model.name);
  const amount = node('span');
  inspect.append(name, amount);
  inspect.onclick = () => {
    selected = i;
    render();
    $('#inspector').focus({preventScroll:true});
    $('#inspector').scrollIntoView({block:'nearest'});
  };
  row.append(label, inspect);
  $('#edits').append(row);
  return {check, inspect, amount};
});

function inspect() {
  const model = shop.models[selected];
  const keptHere = included(selected);
  $('#model').textContent = model.name + '.sql';
  $('#toggle').textContent = keptHere ? 'Revert edit' : 'Restore edit';
  $('#state').textContent = `${keptHere ? 'Included' : 'Reverted · Original proposal'} · ${model.summary}`;
  $('#diff').replaceChildren(...model.diff.map(line => node('span',
    `${line[0]} ${line.slice(1)}`, line.startsWith('+') ? 'add' : 'remove')));
  const notes = rulesFor(model).map(rule => {
    const note = node('p');
    note.append(node('b', `${rule.id} · ${rule.severity}`, rule.severity), ' ', rule.message);
    return note;
  });
  if (!notes.length) notes.push(node('p', 'No rule triggered for this edit.'));
  $('#findings').replaceChildren(...notes);
  $('#reason').textContent = budget ? model.basis : 'Not sized. The two manifests describe the change, but provide no cost history.';
}

function render() {
  const result = shop.outcomes[kept];
  const active = shop.models.filter((_, i) => included(i));
  const high = active.flatMap(rulesFor).filter(r => r.severity === 'high').length;
  const failed = budget ? result.failed : result.rulesFailed;
  $('#estimate').textContent = !kept ? 'No changes' : budget ? `${result.point}/month` : 'Not sized';
  $('#gate').textContent = !kept ? 'Nothing to check' : failed ? 'Check failed' : 'Check passed';
  $('#gate').className = !kept ? '' : failed ? 'fail' : 'pass';
  $('#range').textContent = !kept ? 'Restore an edit to review it.' : budget
    ? `Range: ${result.low} to ${result.high} · Limit: $${shop.limit}/month on the point estimate`
    : `${high} high-severity ${high === 1 ? 'finding' : 'findings'} · Block on any high-severity finding`;
  $('#hint').textContent = !kept ? 'Reset the PR to bring all six changes back.'
    : !budget ? 'This check uses only the two manifests. Switch to Budget to add synthetic pricing data.'
    : failed ? `Uncheck a change to see its effect. This example assumes $${shop.price} per credit.`
    : high ? 'Under budget. Inspect dim_customers: with warehouse sizes supplied, SG004 still flags a high-severity change.'
    : 'Under budget. Check that the remaining edits still deliver what your team needs.';
  for (const radio of modes) radio.checked = radio.value === (budget ? 'budget' : 'rules');
  $('#count').textContent = `(${active.length} of ${shop.models.length})`;
  items.forEach(({check, inspect, amount}, i) => {
    const model = shop.models[i];
    check.checked = included(i);
    inspect.setAttribute('aria-pressed', String(i === selected));
    const rules = rulesFor(model);
    amount.textContent = !included(i) ? 'Reverted' : budget ? model.amount : rules[0]?.id || 'No rule';
    amount.className = !included(i) ? 'muted' : budget && model.amount.startsWith('-') ? 'pass' : '';
  });
  $('#link').hidden = true;
  $('#share').textContent = 'Copy review link';
  inspect();
}

for (const radio of modes) radio.onchange = () => {
  budget = radio.value === 'budget';
  render();
};
$('#toggle').onclick = () => {
  kept ^= 1 << selected;
  render();
};
$('#reset').onclick = () => loadReview('');
window.onhashchange = () => {
  if (location.hash.startsWith('#keep=')) loadReview(location.hash);
};
$('#share').onclick = async () => {
  const url = new URL(location.href);
  url.hash = new URLSearchParams({keep: kept, model: shop.models[selected].name, mode: budget ? 'budget' : 'rules'});
  try {
    await navigator.clipboard.writeText(url.href);
    $('#share').textContent = 'Link copied';
  } catch {
    $('#link').value = url.href;
    $('#link').hidden = false;
    $('#link').select();
  }
};
$('#copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText($('#command').textContent);
    $('#copy').textContent = 'Copied';
  } catch {
    window.getSelection().selectAllChildren($('#command'));
    $('#copy').textContent = 'Selected';
  }
  setTimeout(() => { $('#copy').textContent = 'Copy commands'; }, 2000);
};
loadReview(location.hash);
$('#review').hidden = false;
$('#copy').hidden = false;
