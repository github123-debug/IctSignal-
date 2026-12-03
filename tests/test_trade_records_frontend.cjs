const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const nodes = new Map();
function node(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {
    innerHTML: '', textContent: '', className: '',
    classList: { toggle() {} }, closest() { return this; },
  });
  return nodes.get(selector);
}
const calls = [];
const record = {
  message_id: 7, signal_code: '1203-01', contract: 'BTC_USDT', direction: 'long',
  action: 'open', order_type: 'limit', entry_min: 59000, entry_max: 59400,
  sl: 58500, take_profits: [60000, 61000, 62000], leverage: 100, position_pct: 2,
  recognition_status: 'pending_model', execution_status: 'not_submitted',
  fill_status: 'not_submitted', requested_size: null, filled_size: null,
  raw_text: '<img src=x onerror=alert(1)>',
};
const sandbox = {
  document: { addEventListener() {}, querySelector: node }, console, Intl, Date,
  fetch: async (path) => {
    calls.push(path);
    if (path.includes('/records')) return { ok: true, json: async () => [record] };
    if (path.endsWith('/status')) return { ok: true, json: async () => ({ enabled: false, env: 'demo' }) };
    throw new Error('Disabled trading must not query private account APIs');
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('src/ict_signal/web/app.js', 'utf8'), sandbox);
(async () => {
  await vm.runInContext('loadTrade()', sandbox);
  const html = node('#tradeRecordsBody').innerHTML;
  assert(html.includes('BTC_USDT'));
  assert(html.includes('1203-01'));
  assert(html.includes('59,000') && html.includes('59,400'));
  assert(html.includes('待 Agent 确认') && html.includes('未提交'));
  assert(!html.includes('已成交'));
  assert(html.includes('&lt;img') && !html.includes('<img'));
  assert.equal(calls.length, 2);
  assert.equal(node('#tradeRecordCount').textContent, '1 条');
  console.log('Signal records table render and disabled-trading isolation passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
