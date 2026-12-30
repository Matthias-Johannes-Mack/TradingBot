// Crypto view, EUR 20 challenge and the crypto summary on the Overview.
// Loaded last; reuses helpers from app.js, watchlist.js and today.js.
const CRYPTO_STATES = { off: 'Off', running: 'Running', stale: 'Running, prices are out of date', attention: 'Needs attention' };
const ENTRY_LEVELS = { A: -2, B: -2, C: -1.25, D: -1.25 };
const COST_LABELS = { 0: 'No costs (theory only)', 1: 'Normal costs', 2: 'Double costs' };
const SVG = 'http://www.w3.org/2000/svg';
let cryptoData = null;
let cryptoRequest = 0;
let cryptoRefreshing = false;
let backtestTimer = null;
let chartKey = '';
let chartPoints = [];
let chartIndex = null;

function deNumber(value, digits = 2) { return new Intl.NumberFormat('de-DE', { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value); }
function signedPercent(value, digits = 2) {
  return `${new Intl.NumberFormat('de-DE', { minimumFractionDigits: digits, maximumFractionDigits: digits, signDisplay: 'exceptZero' }).format(value)} %`;
}
function percentText(value) { const number = resultNumber(value); return number === null ? '—' : `${deNumber(number, 1)} %`; }
function priceText(value) { const number = Number(value); return number < 10 ? `${deNumber(number, 4)} €` : euros(number); }
function dueText(iso) { return new Date(iso).getTime() <= Date.now() ? 'due now' : untilText(iso); }
function svgNode(tag, attributes, text) {
  const node = document.createElementNS(SVG, tag);
  Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
  if (text !== undefined) node.textContent = text;
  return node;
}
function signedNode(tag, value) { return el(tag, gainClass(value), signedEuros(value)); }

// --- State and switch ---
function renderCryptoState(data) {
  const state = CRYPTO_STATES[data.status] || data.status;
  const switchBox = $('#crypto-switch');
  switchBox.className = `crypto-switch is-${data.status}`;
  $('#crypto-state').textContent = state;
  $('#crypto-message').textContent = data.message || '';
  $('#crypto-times').textContent = [`Last check ${ago(data.last_checked_at)}`,
    data.enabled && data.next_decision_at ? `next decision ${localTime(data.next_decision_at)} (${dueText(data.next_decision_at)})` : ''].filter(Boolean).join(' · ');
  const button = $('#crypto-toggle');
  button.disabled = false;
  button.textContent = data.enabled ? 'Pause' : 'Start';
  button.className = data.enabled ? 'outline' : 'primary small';

  const summary = $('#crypto-summary');
  const head = el('div', `crypto-switch is-${data.status}`);
  const text = el('div');
  const line = el('div', 'ap-state');
  line.append(el('i'), el('span', '', state));
  text.append(line, el('p', 'ap-message', data.message || ''));
  head.append(text);
  const rows = data.accounts.filter((account) => account.id !== 'D').map((account) => {
    const row = brokerLine(`${account.id} · ${account.name}`, '');
    const today = resultNumber(account.today_pnl_eur);
    row.lastChild.append(document.createTextNode(`${euros(account.equity_eur)} · today `),
      today === null ? document.createTextNode('unknown') : signedNode('span', today));
    return row;
  });
  summary.replaceChildren(head, ...rows);
}

// --- Accounts ---
function accountFacts(account) {
  const facts = [
    ['Closed trades', `${account.closed_trades} (${account.wins} won, ${account.losses} lost)`],
    ['Win rate', percentText(account.win_rate_pct)],
    ['Largest drop from a peak', percentText(account.max_drawdown_pct)],
    ['Fees paid', euros(account.fees_eur)],
    ['Cash', euros(account.cash_eur)]
  ];
  return facts.map(([label, value]) => brokerLine(label, value));
}
function accountActivity(account) {
  const box = el('div', 'account-positions');
  if (account.paused_until && new Date(account.paused_until).getTime() > Date.now()) {
    box.append(el('p', 'broker-warning', `Loss pause: no new buys until ${shortStamp(account.paused_until)} (${untilText(account.paused_until)}).`));
  }
  const list = el('ul');
  account.positions.forEach((position) => {
    const row = el('li');
    row.append(el('strong', '', position.pair), document.createTextNode(` bought at ${priceText(position.entry_price)}, now ${euros(position.value_eur)} (`),
      signedNode('span', position.unrealized_eur), document.createTextNode(`). Sells ${localTime(position.exit_due_at)}, ${dueText(position.exit_due_at)}.`));
    list.append(row);
  });
  account.pending.forEach((order) => list.append(el('li', '', `${order.pair}: ${order.side} pending since ${localTime(order.submitted_at)}.`)));
  if (!list.children.length) list.append(el('li', 'empty-log', 'No open position.'));
  box.append(list);
  return box;
}
function figure(label, value, className = '', note = '') {
  const box = el('div');
  box.append(el('dt', '', label), el('dd', `tile-value ${className}`.trim(), value));
  if (note) box.append(el('dd', 'tile-note', note));
  return box;
}
function accountFigures(account) {
  const list = el('dl', 'account-figures');
  const today = resultNumber(account.today_pnl_eur);
  list.append(
    figure('Value now', euros(account.equity_eur), '', `Started with ${euros(account.start_eur)}`),
    figure('Return', signedPercent(Number(account.return_pct)), gainClass(account.return_pct), `${gainWord(account.total_pnl_eur)} ${signedEuros(account.total_pnl_eur)}`),
    today === null ? figure('Today', 'Unknown', 'is-text', 'No opening value yet')
      : figure('Today', signedEuros(today), gainClass(today), gainWord(today)));
  return list;
}
function goalLine(account) {
  const goal = account.goal;
  if (!goal) return null;
  const plain = (value, digits) => new Intl.NumberFormat('de-DE', { maximumSignificantDigits: digits }).format(Number(value));
  const target = new Intl.NumberFormat('de-DE', { style: 'currency', currency: 'EUR', maximumFractionDigits: 0 }).format(goal.target_eur);
  return el('p', 'goal-line', `Goal ${target}: ${plain(goal.progress_pct, 2)} % reached. The balance still has to grow ${plain(goal.multiple_needed, 5)}-fold.`);
}
function renderChallenge(account) {
  document.querySelectorAll('[data-challenge]').forEach((box) => {
    if (!account) { box.replaceChildren(el('p', 'ap-hint', 'The challenge account is not available yet.')); return; }
    const parts = [accountFigures(account), goalLine(account), accountActivity(account)].filter(Boolean);
    if (box.dataset.challenge === 'full') {
      const facts = el('div', 'account-facts');
      facts.append(...accountFacts(account));
      parts.push(facts, el('p', 'ap-hint', account.rule));
    }
    box.replaceChildren(...parts);
  });
}
function renderAccounts(accounts) {
  $('#crypto-accounts').replaceChildren(...accounts.filter((account) => account.id !== 'D').map((account) => {
    const card = el('section', `card panel account-card role-${account.role}`);
    card.setAttribute('aria-label', `Account ${account.id}, ${account.name}`);
    const head = el('div', 'card-title');
    const title = el('h2');
    title.append(seriesKey(account.id), document.createTextNode(`${account.id} · ${account.name}`));
    head.append(title, el('span', account.role === 'control' ? 'badge muted' : 'badge', account.role));
    card.append(head, el('p', 'ap-hint', account.rule), accountFigures(account), ...accountFacts(account), accountActivity(account));
    return card;
  }));
}

// --- Markets ---
function renderMarkets(markets) {
  $('#crypto-markets').replaceChildren(...markets.map((market) => {
    const tile = el('article', `market-tile${market.stale ? ' is-stale' : ''}`);
    const head = el('div', 'market-head');
    head.append(el('h3', '', market.pair), el('span', market.stale || market.price === null ? 'badge warn' : 'badge', market.price === null ? 'No price' : market.stale ? 'Stale' : 'Current'));
    const users = Array.isArray(market.accounts) ? market.accounts : [];
    const levels = [...new Set(users.map((id) => ENTRY_LEVELS[id]).filter(Boolean))].sort((a, b) => b - a);
    const z = resultNumber(market.zscore);
    const volume = resultNumber(market.volume_ratio);
    tile.append(head, el('p', 'market-price', market.price === null ? '—' : priceText(market.price)));
    const track = el('div', 'z-track');
    track.setAttribute('aria-hidden', 'true');
    const place = (value) => `${(Math.max(-4, Math.min(4, value)) + 4) / 8 * 100}%`;
    levels.forEach((level) => { const mark = el('i'); mark.style.left = place(level); track.append(mark); });
    if (z !== null) { const dot = el('b'); dot.style.left = place(z); track.append(dot); }
    const reached = levels.filter((level) => z !== null && z <= level);
    const names = (level) => users.filter((id) => ENTRY_LEVELS[id] === level).join(', ');
    tile.append(el('p', 'market-z', `z-score ${z === null ? 'not available' : deNumber(z)}`), track,
      el('p', 'tile-note', levels.map((level) => `Entry ${names(level)}: ${deNumber(level)}${reached.includes(level) ? ' (reached)' : ''}`).join(' · ')),
      el('p', 'tile-note', volume === null ? 'Volume not available' : `Volume ${deNumber(volume)}× its 20-candle average`));
    const times = [market.candle_end ? `Candle to ${shortStamp(market.candle_end)}` : '', market.price_at ? `price ${ago(market.price_at)}` : ''].filter(Boolean).join(' · ');
    if (times) tile.append(el('p', 'tile-note', times));
    if (market.note) tile.append(el('p', 'tile-note market-note', market.note));
    return tile;
  }));
}

// --- Chart: return in percent, because D starts with EUR 20 and the others with EUR 1,000 ---
function seriesKey(id) { return el('i', `series-key key-${id}`); }
function returnSeries(accounts) {
  return accounts.map((account) => ({
    id: account.id, name: account.name,
    points: account.series.map((point) => ({ at: new Date(point.at).getTime(), equity: Number(point.equity_eur), value: (Number(point.equity_eur) / Number(account.start_eur) - 1) * 100 }))
      .filter((point) => Number.isFinite(point.at) && Number.isFinite(point.value)).sort((a, b) => a.at - b.at)
  }));
}
function niceStep(range) {
  const rough = range / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  return [1, 2, 5, 10].map((factor) => factor * power).find((step) => step >= rough);
}
function renderCryptoChart(force = false) {
  const area = $('#crypto-chart');
  const width = area.parentElement.querySelector('.crypto-legend').clientWidth; // Same width, but never hidden while empty.
  if (!cryptoData || !width) return; // Hidden tab: drawn again on viewshown.
  const series = returnSeries(cryptoData.accounts);
  const key = JSON.stringify([width, series]);
  if (key === chartKey && !force) return;
  chartKey = key;
  chartIndex = null;
  const times = [...new Set(series.flatMap((item) => item.points.map((point) => point.at)))].sort((a, b) => a - b);
  const empty = times.length < 2;
  $('#crypto-chart-empty').hidden = !empty;
  area.hidden = empty;
  $('#crypto-chart-details').hidden = empty;
  $('#crypto-legend').replaceChildren(...series.map((item) => {
    const entry = el('span');
    entry.append(seriesKey(item.id), document.createTextNode(`${item.id} · ${item.name} `), el('b', '', item.points.length ? signedPercent(item.points.at(-1).value) : '—'));
    return entry;
  }));
  if (empty) { chartKey = ''; return; }
  chartPoints = times.map((at) => ({ at, values: series.map((item) => item.points.findLast((point) => point.at <= at) || null) }));

  const height = 280, left = 58, right = width - 48, top = 14, bottom = height - 30;
  const all = series.flatMap((item) => item.points.map((point) => point.value));
  let low = Math.min(0, ...all), high = Math.max(0, ...all);
  if (high - low < 0.1) { low -= 0.05; high += 0.05; }
  const step = niceStep(high - low);
  low = Math.floor(low / step + 1e-9) * step; high = Math.ceil(high / step - 1e-9) * step;
  const digits = Math.max(0, -Math.floor(Math.log10(step)));
  const x = (at) => left + (at - times[0]) / (times.at(-1) - times[0]) * (right - left);
  const y = (value) => bottom - (value - low) / (high - low) * (bottom - top);
  const svg = svgNode('svg', { viewBox: `0 0 ${width} ${height}`, width, height, 'aria-hidden': 'true' });
  for (let index = 0; index <= Math.round((high - low) / step); index += 1) {
    const value = low + index * step;
    const zero = Math.abs(value) < step / 2;
    svg.append(svgNode('line', { x1: left, x2: right, y1: y(value), y2: y(value), class: zero ? 'chart-zero' : 'chart-grid' }),
      svgNode('text', { x: left - 8, y: y(value) + 4, 'text-anchor': 'end' }, signedPercent(zero ? 0 : value, digits)));
  }
  const shortSpan = times.at(-1) - times[0] < 2 * 86400000;
  [0, 0.5, 1].forEach((share) => {
    const at = times[0] + share * (times.at(-1) - times[0]);
    const text = new Date(at).toLocaleString([], shortSpan ? { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' } : { day: 'numeric', month: 'short' });
    svg.append(svgNode('text', { x: x(at), y: height - 8, 'text-anchor': ['start', 'middle', 'end'][share * 2] }, text));
  });
  series.forEach((item) => {
    if (!item.points.length) return;
    svg.append(svgNode('path', { class: `chart-line line-${item.id}`, d: item.points.map((point, index) => `${index ? 'L' : 'M'}${x(point.at).toFixed(1)},${y(point.value).toFixed(1)}`).join(' ') }),
      svgNode('circle', { class: `chart-dot dot-${item.id}`, cx: x(item.points.at(-1).at), cy: y(item.points.at(-1).value), r: 4 }));
  });
  // Letters at the line ends; lines that end together share one label.
  const groups = [];
  series.filter((item) => item.points.length).map((item) => ({ id: item.id, y: y(item.points.at(-1).value) })).sort((a, b) => a.y - b.y).forEach((end) => {
    const last = groups.at(-1);
    if (last && end.y - last.bottom < 14) { last.ids.push(end.id); last.bottom = end.y; } else groups.push({ ids: [end.id], top: end.y, bottom: end.y });
  });
  groups.forEach((group) => svg.append(svgNode('text', { x: right + 8, y: (group.top + group.bottom) / 2 + 4, class: 'chart-end' }, group.ids.join(''))));
  const guide = svgNode('line', { y1: top, y2: bottom, class: 'chart-guide', visibility: 'hidden' });
  svg.append(guide);
  const tip = el('div', 'chart-tip');
  tip.hidden = true;
  area.replaceChildren(svg, tip);

  area.showPoint = (index, speak) => {
    chartIndex = index;
    guide.setAttribute('visibility', index === null ? 'hidden' : 'visible');
    tip.hidden = index === null;
    if (index === null) return;
    const point = chartPoints[index];
    const at = x(point.at);
    guide.setAttribute('x1', at); guide.setAttribute('x2', at);
    tip.replaceChildren(el('span', 'tip-time', shortStamp(point.at)), ...series.map((item, order) => {
      const row = el('span', 'tip-row');
      const value = point.values[order];
      row.append(seriesKey(item.id), el('b', '', value ? signedPercent(value.value) : '—'), el('span', '', `${item.id} · ${value ? euros(value.equity) : 'no value'}`));
      return row;
    }));
    tip.style.left = `${Math.max(0, Math.min(width - tip.offsetWidth, at > width / 2 ? at - tip.offsetWidth - 12 : at + 12))}px`;
    if (speak) $('#crypto-chart-live').textContent = `${shortStamp(point.at)}: ${series.map((item, order) => `${item.id} ${point.values[order] ? signedPercent(point.values[order].value) : 'no value'}`).join(', ')}`;
  };
  area.nearestPoint = (clientX) => {
    const target = times[0] + (clientX - svg.getBoundingClientRect().left - left) / (right - left) * (times.at(-1) - times[0]);
    return times.reduce((best, at, index) => (Math.abs(at - target) < Math.abs(times[best] - target) ? index : best), 0);
  };
  $('#crypto-chart-rows').replaceChildren(...chartPoints.toReversed().map((point) => {
    const row = el('tr');
    const head = el('th', '', shortStamp(point.at)); head.scope = 'row';
    row.append(head, ...['A', 'B', 'C', 'D'].map((id) => {
      const value = point.values[series.findIndex((item) => item.id === id)];
      return el('td', '', value ? `${signedPercent(value.value)} (${euros(value.equity)})` : '—');
    }));
    return row;
  }));
}
$('#crypto-chart').addEventListener('pointermove', (event) => { const area = event.currentTarget; if (area.showPoint) area.showPoint(area.nearestPoint(event.clientX), false); });
$('#crypto-chart').addEventListener('pointerleave', (event) => event.currentTarget.showPoint?.(null));
$('#crypto-chart').addEventListener('blur', (event) => event.currentTarget.showPoint?.(null));
$('#crypto-chart').addEventListener('keydown', (event) => {
  const last = chartPoints.length - 1;
  const from = chartIndex ?? last;
  const next = { ArrowLeft: from - 1, ArrowRight: from + 1, Home: 0, End: last }[event.key];
  if (event.key === 'Escape') event.currentTarget.showPoint?.(null);
  if (next === undefined || last < 0) return;
  event.preventDefault();
  event.currentTarget.showPoint(Math.max(0, Math.min(last, next)), true);
});

// --- Decision log ---
function renderCryptoLog(decisions) {
  $('#crypto-log').replaceChildren(...decisions.map((item) => {
    const row = el('li', `d-${item.action}`);
    const time = el('time', '', shortStamp(item.at)); time.dateTime = item.at;
    const text = el('span');
    text.append(el('span', 'd-state', item.action), document.createTextNode(item.reason));
    row.append(time, el('strong', '', `${item.account}${item.pair ? ` · ${item.pair}` : ''}`), text);
    return row;
  }));
  if (!decisions.length) $('#crypto-log').append(el('li', 'empty-log', 'No decisions yet. Buys, sales, skips and pauses appear here with their reason.'));
}

function renderCrypto(data) {
  cryptoData = data;
  renderCryptoState(data);
  renderChallenge(data.accounts.find((account) => account.id === 'D'));
  renderAccounts(data.accounts);
  renderMarkets(data.markets);
  renderCryptoChart();
  renderCryptoLog(data.decisions);
  renderActivityFeed();
}
function cryptoProblem(message) { $('#crypto-error').textContent = message; $('#crypto-error').hidden = !message; }

async function refreshCrypto() {
  if (cryptoRefreshing) return;
  cryptoRefreshing = true;
  const request = cryptoRequest;
  try {
    const data = await api('/api/crypto');
    if (request !== cryptoRequest) return; // Start or Pause was pressed meanwhile; its answer is newer.
    cryptoProblem('');
    renderCrypto(data);
  } catch (error) {
    cryptoProblem(`Crypto could not refresh: ${sentence(error.message)}${cryptoData ? ' The figures shown are from the previous check.' : ''}`);
    if (!cryptoData) {
      $('#crypto-state').textContent = 'State unknown';
      $('#crypto-summary').replaceChildren(el('p', 'broker-warning', `Crypto is not available: ${error.message}`));
      renderChallenge(null);
      renderActivityFeed();
    } else if (!$('#crypto-summary .broker-warning')) {
      $('#crypto-summary').prepend(el('p', 'broker-warning', `Could not refresh: ${sentence(error.message)} Figures are from the previous check.`));
    }
  } finally { cryptoRefreshing = false; }
}
$('#crypto-toggle').addEventListener('click', async () => {
  const button = $('#crypto-toggle');
  const action = cryptoData.enabled ? 'pause' : 'start';
  cryptoRequest += 1;
  button.disabled = true;
  button.textContent = 'Working…';
  try {
    const data = await api(`/api/crypto/${action}`, { method: 'POST' });
    cryptoProblem('');
    renderCrypto(data);
  } catch (error) {
    renderCryptoState(cryptoData);
    cryptoProblem(`${action === 'pause' ? 'Not paused' : 'Not started'}: ${error.message}`);
  }
});

// --- Backtest ---
function dayRange(period) { return `${resultDate(period.start)} – ${resultDate(period.end)}`; }
function backtestTable(period) {
  const wrap = el('div', 'table-wrap');
  const table = el('table', 'data-table');
  const title = { development: 'Development period', holdout: 'Holdout period (fairer test)' }[period.name] || period.name;
  table.append(el('caption', '', `${title} · ${dayRange(period)}`));
  const head = el('tr');
  ['Account', 'Net', 'Return', 'Trades', 'Won', 'Max. drop', 'Fees'].forEach((label) => { const cell = el('th', '', label); cell.scope = 'col'; head.append(cell); });
  const thead = el('thead'); thead.append(head);
  const body = el('tbody');
  period.accounts.forEach((account) => {
    const row = el('tr');
    const name = el('th', '', `${account.id}${account.id === 'D' ? ' (€20)' : ''}`); name.scope = 'row';
    const change = resultNumber(account.return_pct);
    row.append(name, signedNode('td', account.net_eur), el('td', change === null ? '' : gainClass(change), change === null ? '—' : signedPercent(change)),
      el('td', '', String(account.closed_trades)), el('td', '', percentText(account.win_rate_pct)), el('td', '', percentText(account.max_drawdown_pct)), el('td', '', euros(account.fees_eur)));
    body.append(row);
  });
  table.append(thead, body);
  wrap.append(table);
  return wrap;
}
function verdictCard(item) {
  const card = el('article', 'verdict');
  const tone = { supported: 'badge', 'not supported': 'badge bad', inconclusive: 'badge warn' }[item.verdict] || 'badge muted';
  const head = el('div', 'market-head');
  head.append(el('h3', '', item.name), el('span', tone, item.verdict));
  const low = resultNumber(item.low), high = resultNumber(item.high);
  card.append(head, el('p', '', `Average difference ${signedEuros(item.mean_eur_per_day)} per day, ${low === null || high === null ? 'no interval available' : `interval ${signedEuros(low)} to ${signedEuros(high)}`}, ${item.matched_days} matched days.`),
    el('p', 'tile-note', item.reason));
  return card;
}
function renderBacktest(data) {
  const running = data.state === 'running';
  const button = $('#backtest-run');
  button.disabled = running;
  button.textContent = running ? 'Running…' : 'Run backtest';
  $('#backtest-days').disabled = running;
  const result = data.result;
  $('#backtest-status').textContent = {
    none: data.message || 'No backtest yet.', running: data.message || 'Running. This can take a few minutes.',
    error: `The backtest failed: ${data.message || 'no reason given'}${result ? ' An earlier result is shown below.' : ''}`,
    done: result ? `Finished ${shortStamp(result.generated_at)} · ${dayRange(result)}` : data.message || ''
  }[data.state] ?? data.message ?? '';
  $('#backtest-status').classList.toggle('loss', data.state === 'error');
  const box = $('#backtest-result');
  box.classList.toggle('is-old', running);
  if (!result) { box.replaceChildren(); return; }
  const opened = new Set([...box.querySelectorAll('details')].filter((item) => item.open).map((item) => item.dataset.cost));
  const first = !box.children.length;
  const verdicts = el('div', 'verdicts');
  verdicts.append(...result.comparisons.map(verdictCard));
  box.replaceChildren(el('p', 'broker-warning', result.approximation), verdicts, ...result.scenarios.map((scenario) => {
    const cost = String(scenario.cost_multiplier);
    const details = el('details', 'backtest-scenario');
    details.dataset.cost = cost;
    details.open = first ? cost === '1' : opened.has(cost);
    const tables = el('div', 'backtest-tables');
    tables.append(...scenario.periods.map(backtestTable));
    details.append(el('summary', '', COST_LABELS[cost] || `Costs × ${cost}`), tables);
    return details;
  }));
}
async function refreshBacktest() {
  clearTimeout(backtestTimer);
  let again = false;
  try {
    if (document.hidden) again = true;
    else { const data = await api('/api/crypto/backtest'); renderBacktest(data); again = data.state === 'running'; }
  } catch (error) {
    again = $('#backtest-run').disabled;
    $('#backtest-status').textContent = `The backtest state could not be read: ${error.message}`;
  }
  if (again) backtestTimer = setTimeout(refreshBacktest, 2500);
}
$('#backtest-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('#backtest-run').disabled = true;
  try { await api('/api/crypto/backtest', { method: 'POST', body: JSON.stringify({ days: Number($('#backtest-days').value) }) }); }
  catch (error) {
    $('#backtest-run').disabled = false;
    await refreshBacktest(); // Shows the running one after a 409.
    if (!$('#backtest-run').disabled) $('#backtest-status').textContent = `Not started: ${error.message}`;
    return;
  }
  refreshBacktest();
});

window.addEventListener('viewshown', (event) => { if (event.detail === 'crypto') renderCryptoChart(); });
window.addEventListener('resize', () => renderCryptoChart());
window.addEventListener('DOMContentLoaded', () => { refreshCrypto(); refreshBacktest(); });
setInterval(() => { if (!document.hidden) refreshCrypto(); }, 30000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshCrypto(); });
