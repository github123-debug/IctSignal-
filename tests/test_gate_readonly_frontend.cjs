const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map();
const node = (selector) => {
  if (!nodes.has(selector)) nodes.set(selector, {
    innerHTML: '', textContent: '', disabled: false,
    classList: { toggle() {} }, closest() { return this; },
  });
  return nodes.get(selector);
};
let invalidKey = false;
const sandbox = {
  console, Intl, Date,
  document: { addEventListener() {}, querySelector: node, querySelectorAll() { return []; } },
  fetch: async (path) => {
    let result;
    if (path.includes('/records')) result = [];
    else if (path.endsWith('/status')) result = { enabled: false, read_only: true, env: 'demo', key_configured: true, account_read_enabled: true };
    else if (path.endsWith('/account')) {
      if (invalidKey) return { ok: false, status: 502, json: async () => ({ detail: 'INVALID_KEY: 请检查模拟盘/真实盘 Key' }) };
      result = { total: '1000', available: '800', unrealised_pnl: '10', position_margin: '190', order_margin: '10' };
    } else if (path.endsWith('/auto')) result = { enabled: false, open_trades: [] };
    else result = [];
    return { ok: true, json: async () => result };
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('src/ict_signal/web/app.js', 'utf8'), sandbox);
(async () => {
  await vm.runInContext('loadTrade()', sandbox);
  assert(node('#tradeEnvBanner').textContent.includes('账户只读'));
  assert(node('#tradeAccountStrip').innerHTML.includes('800'));
  assert(node('#tradeAccountStrip').innerHTML.includes('USDT'));
  assert.equal(node('#tradeNewOrder').disabled, true);
  invalidKey = true;
  await vm.runInContext('loadTrade()', sandbox);
  assert.equal(node('#tradeAccountStrip').innerHTML, '');
  assert(node('#tradeAccountError').textContent.includes('INVALID_KEY'));
  console.log('Readonly balances display; invalid credentials clear stale balances and show error');
})().catch((error) => { console.error(error); process.exitCode = 1; });
