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
  message_id: 7, id: 12, signal_code: '1203-01', contract: 'BTC_USDT', direction: 'long',
  action: 'open', order_type: 'limit', entry_min: 59000, entry_max: 59400,
  sl: 58500, take_profits: [60000, 61000, 62000], leverage: 100, position_pct: 2,
  recognition_status: 'pending_model', execution_status: 'not_submitted',
  fill_status: 'not_submitted', requested_size: null, filled_size: null,
  raw_text: '<img src=x onerror=alert(1)>',
};
const sandbox = {
  document: { addEventListener() {}, querySelector: node, querySelectorAll() { return []; } }, window: {}, console, Intl, Date,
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
  assert(html.includes('data-record-id="12"') && html.includes('删除未提交记录'));
  const documentHtml = fs.readFileSync('src/ict_signal/web/index.html', 'utf8');
  for (const tab of ['records', 'log', 'positions']) assert(documentHtml.includes(`data-trade-tab="${tab}"`));
  const headers = documentHtml.match(/<thead><tr><th>时间 \/ 消息<\/th>(.*?)<\/tr><\/thead>/)?.[0] || '';
  assert.equal((headers.match(/<th>/g) || []).length, 10);
  vm.runInContext('appState.tradeRecords = [{ id: 12, execution_status: "error" }]; renderTradeRecords()', sandbox);
  assert(node('#tradeRecordsBody').innerHTML.includes('删除执行失败记录'));
  console.log('Signal records, deletion action, and trade tabs passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
