// "Earned today" and the merged activity feed on the Overview.
// Loaded after app.js and watchlist.js and reuses their helpers ($, api, el, signedEuros, ...).
let todayData = null;
let todayRefreshing = false;

function clockTime(iso) { return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); }
function shortStamp(iso) { return new Date(iso).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }); }
function firstSentence(text) { return String(text || '').split(/(?<=\.)\s/)[0]; }

function todayTile(label, value, className, notes) {
  const tile = el('div');
  tile.append(el('dt', '', label), el('dd', `tile-value ${className}`.trim(), value));
  notes.filter(Boolean).forEach((note) => tile.append(el('dd', 'tile-note', note)));
  return tile;
}
function moneyTile(label, part, note, missing) {
  if (!part.available || part.change_eur === null) return todayTile(label, 'Not available yet', 'is-text', [missing]);
  const word = gainWord(part.change_eur);
  const percent = resultNumber(part.change_pct);
  return todayTile(label, signedEuros(part.change_eur), gainClass(part.change_eur),
    [percent === null ? word : `${word} · ${signedPercent(percent)}`, note]);
}

function renderToday(data) {
  const { stocks, crypto } = data;
  const total = resultNumber(data.total_eur);
  const hero = $('#today-total');
  const missing = [!stocks.available && 'the stock account', !crypto.available && 'the crypto account'].filter(Boolean);
  const stockReason = stocks.error || 'The stock account has not reported a value.';
  const cryptoReason = 'Crypto account C has not started or has no current price.';
  hero.textContent = total === null ? 'Not available yet' : signedEuros(total);
  hero.className = `hero-figure ${total === null ? 'is-text' : gainClass(total)}`.trim();
  $('#today-verdict').textContent = total === null ? '' : `${gainWord(total)}${missing.length ? ' so far, partial total' : ' today'}`;
  $('#today-partial').hidden = !missing.length;
  $('#today-partial').textContent = total === null ? `Unknown, not zero. ${stockReason} ${cryptoReason}`
    : `Partial total: ${missing.join(' and ')} is missing.`;
  $('#today-asof').textContent = `As of ${clockTime(data.as_of)} on ${resultDate(data.as_of)}`;

  const cryptoTrades = data.trades.filter((trade) => trade.kind === 'crypto').length;
  $('#today-tiles').replaceChildren(
    moneyTile('Stock account', stocks, firstSentence(stocks.basis), stockReason),
    moneyTile('Crypto, aggressive (C)', crypto, 'Simulated account C since midnight in Berlin.', cryptoReason),
    todayTile('Closed trades', String(stocks.closed_trades + cryptoTrades), '', [
      `Stocks ${stocks.closed_trades}: ${signedEuros(stocks.realized_net_eur)} after estimated fees and tax`,
      crypto.available || cryptoTrades ? `Crypto ${cryptoTrades}: ${signedEuros(crypto.realized_eur)} after simulated costs` : 'Crypto: not available yet'])
  );

  const list = $('#today-trades');
  list.replaceChildren(...data.trades.map((trade) => {
    const row = el('li');
    const time = el('time', '', clockTime(trade.at)); time.dateTime = trade.at;
    row.append(time, el('span', '', `${trade.symbol} · ${trade.kind === 'crypto' ? 'crypto' : 'stock'}`),
      el('b', gainClass(trade.net_eur), `${gainWord(trade.net_eur)} ${signedEuros(trade.net_eur)}`));
    return row;
  }));
  if (!data.trades.length) list.append(el('li', 'none', 'No trades closed today.'));
  $('#today-notes').replaceChildren(...[stocks.basis, crypto.basis, ...data.notes].filter(Boolean).map((note) => el('li', '', note)));
  $('#today-notes-box').hidden = false;
}

async function refreshToday() {
  if (todayRefreshing) return;
  todayRefreshing = true;
  const problem = $('#today-error');
  try {
    todayData = await api('/api/today');
    renderToday(todayData);
    problem.hidden = true;
  } catch (error) {
    problem.hidden = false;
    problem.textContent = todayData
      ? `Could not refresh: ${sentence(error.message)} These figures are from ${shortStamp(todayData.as_of)}.`
      : `Reason: ${error.message}`;
    if (!todayData) { $('#today-total').textContent = 'Not available yet'; $('#today-trades').replaceChildren(el('li', 'none', 'Unknown until today’s figures load.')); }
  } finally { todayRefreshing = false; }
}

// One feed for both bots, newest first. Crypto checks that led to no buy arrive once per account and
// market, so those of the same minute are folded into one line.
function feedItems() {
  const items = (watchBoard?.decisions || []).map((item) => ({
    at: item.created_at, source: 'Stocks', symbol: item.symbol === '*' ? '' : item.symbol, reason: item.reason,
    label: `${item.action.replaceAll('_', ' ')}${item.state && item.state !== 'done' ? `, ${item.state}` : ''}`
  }));
  const quiet = new Map();
  (cryptoData?.decisions || []).forEach((item) => {
    if (item.action !== 'skip') {
      items.push({ at: item.at, source: `Crypto ${item.account}`, symbol: item.pair || '', reason: item.reason, label: item.action });
      return;
    }
    const minute = Math.floor(new Date(item.at).getTime() / 60000);
    const group = quiet.get(minute);
    if (group) group.count += 1;
    else {
      const entry = { at: item.at, source: 'Crypto', symbol: item.pair || '', reason: item.reason, label: 'no buy', count: 1 };
      quiet.set(minute, entry);
      items.push(entry);
    }
  });
  return items.sort((a, b) => new Date(b.at) - new Date(a.at)).slice(0, 10);
}
function renderActivityFeed() {
  const feed = $('#activity-feed');
  const items = feedItems();
  if (!items.length) {
    const failed = !watchBoard || !cryptoData;
    feed.replaceChildren(el('li', 'empty-log', failed ? 'Some decisions could not be loaded yet.' : 'No decisions yet. Buys, sales and skips appear here.'));
    return;
  }
  feed.replaceChildren(...items.map((item) => {
    const row = el('li');
    const meta = el('span', 'feed-meta', `${shortStamp(item.at)} · ${item.source} · ${item.label}`);
    const short = item.symbol.split('-')[0];
    const named = !short || item.reason.includes(short);
    const more = item.count > 1 ? ` (and ${item.count - 1} similar ${item.count === 2 ? 'check' : 'checks'})` : '';
    row.append(meta, document.createTextNode(`${named ? '' : `${item.symbol}: `}${item.reason}${more}`));
    return row;
  }));
}

window.addEventListener('DOMContentLoaded', refreshToday);
setInterval(() => { if (!document.hidden) refreshToday(); }, 30000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshToday(); });
