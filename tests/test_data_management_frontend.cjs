const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const elements = new Map();
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, {
    value: '', textContent: '', innerHTML: '', disabled: false, className: '',
    classList: { add() {}, remove() {}, toggle() {} },
    showModal() { this.open = true; },
    close() { this.open = false; },
    appendChild(child) { child.parentNode = this; },
    remove() { this.removed = true; },
    querySelector() { return element(`${selector} span`); },
  });
  return elements.get(selector);
}
let destructiveCalls = 0;
const status = {
  trading_enabled: false, auto_trade_enabled: false, scanner_running: false,
  listener_running: true, chat_id: -10077, history_count: 12,
  can_clear: true, can_reset: false, reset_blockers: ['监听器运行中'],
};
const sandbox = {
  document: {
    addEventListener() {}, querySelector: element, querySelectorAll() { return []; },
    createElement() { return { className: '', innerHTML: '', remove() {} }; },
  },
  window: { confirm() { throw new Error('native confirm() must not authorize maintenance'); } },
  console, Intl, Date, setInterval, clearInterval, setTimeout, history: { replaceState() {} },
  location: { hash: '' },
  fetch: async (path, options = {}) => {
    if (path === '/api/maintenance/status') return { ok: true, json: async () => status };
    if (options.method === 'POST') destructiveCalls += 1;
    return { ok: true, json: async () => ({ message: 'ok' }) };
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('src/ict_signal/web/app.js', 'utf8'), sandbox);
(async () => {
  await vm.runInContext('openMaintenanceDialog("clear")', sandbox);
  assert.equal(element('#maintenanceDialog').open, true);
  assert.equal(element('#maintenanceDialogScope').textContent.includes('12'), true);
  element('#maintenancePhrase').value = 'wrong';
  vm.runInContext('updateMaintenanceConfirmation()', sandbox);
  assert.equal(element('#maintenanceExecute').disabled, true);
  await vm.runInContext('executeMaintenance()', sandbox);
  assert.equal(destructiveCalls, 0);

  await vm.runInContext('openMaintenanceDialog("reset")', sandbox);
  assert.equal(element('#maintenanceDialog').open, true);
  assert.equal(element('#resetDatabase').disabled, true);
  element('#maintenancePhrase').value = '重置数据库';
  vm.runInContext('updateMaintenanceConfirmation()', sandbox);
  assert.equal(element('#maintenanceExecute').disabled, true);
  await vm.runInContext('executeMaintenance()', sandbox);
  assert.equal(destructiveCalls, 0);
  console.log('Maintenance typed-confirmation and blocker gates passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
