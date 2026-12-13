// Run with node tests/test_account_save_ui.cjs. No Discord or browser requests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const source = fs.readFileSync('static/app.js', 'utf8');
const handlers = source.slice(source.indexOf('function setupTokenCheck()'), source.indexOf('/* ───────── channel'));

function fixture(api) {
  const events = {}, calls = [], notices = [];
  let closed = false, resets = 0;
  const elements = {
    'acc-token': {value:'fictional-token-for-ui-test', addEventListener:(name, fn) => events[name] = fn},
    'acc-label': {value:'Test account'},
    'acc-proxy': {value:''},
    'acc-token-status': {style:{}, textContent:''},
  };
  const button = {disabled:false};
  const context = vm.createContext({
    $: id => elements[id],
    api: async (...args) => { calls.push(args); return api(...args); },
    toast: (...args) => notices.push(args),
    setBusy: (btn, busy) => btn.disabled = busy,
    closeDialog: () => closed = true,
    loadAccounts: async () => {}, renderAccountList: () => {}, loadStats: () => {},
  });
  vm.runInContext(handlers, context);
  context.setupTokenCheck();
  const event = {preventDefault(){}, submitter:button, target:{reset(){resets++;}}};
  return {context, elements, events, calls, notices, button, event,
    closed:() => closed, resets:() => resets};
}

test('pasting, editing, and clearing token makes no request or timer', () => {
  const f = fixture(() => {throw Error('Unexpected request');});
  f.events.input();
  assert.match(f.elements['acc-token-status'].textContent, /saat akun disimpan/);
  f.elements['acc-token'].value += '-edited';
  f.events.input();
  f.elements['acc-token'].value = '';
  f.events.input();
  assert.equal(f.elements['acc-token-status'].textContent, '');
  assert.equal(f.calls.length, 0);
  // No setTimeout exists in the VM: an accidental scheduled check would fail.
});

test('Save submits once, blocks repeated submission, and reports valid on success', async () => {
  let complete;
  const f = fixture(() => new Promise(resolve => complete = resolve));
  const pending = f.context.submitAccount(f.event);
  assert.equal(f.button.disabled, true);
  assert.equal(f.elements['acc-token-status'].textContent, 'Mengecek token...');
  await f.context.submitAccount(f.event);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0][0], '/accounts');
  assert.equal(f.calls[0][1].method, 'POST');
  complete({id:1});
  await pending;
  assert.equal(f.button.disabled, false);
  assert.equal(f.closed(), true);
  assert.equal(f.resets(), 1);
  assert.equal(f.notices[0][0], 'Token valid. Akun ditambahkan.');
});

for (const message of ['Token ga valid / udah mati (401)', 'Gagal konek Discord', 'Sudah mencapai limit 5 akun']) {
  test(`Save preserves form and displays actual failure: ${message}`, async () => {
    const f = fixture(async () => {throw Error(message);});
    await f.context.submitAccount(f.event);
    assert.equal(f.calls.length, 1);
    assert.equal(f.elements['acc-token-status'].textContent, message);
    assert.equal(f.elements['acc-token'].value, 'fictional-token-for-ui-test');
    assert.equal(f.closed(), false);
    assert.equal(f.resets(), 0);
    assert.equal(f.button.disabled, false);
    assert.equal(f.notices[0][1], true);
  });
}
