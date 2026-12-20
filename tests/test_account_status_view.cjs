const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const source = fs.readFileSync('static/app.js', 'utf8');

function fixture() {
  const requests = [];
  const context = vm.createContext({
    state: {accounts: [], loaded: {accounts: false, queries: false}},
    api: path => new Promise(resolve => requests.push({path, resolve})),
    $: () => null, renderBypassAccounts() {}, clearBg() {}, reportBg() {},
    renderAccountList() {}, Date,
  });
  vm.runInContext(source.slice(source.indexOf('let accountLoadSequence = 0;'),
    source.indexOf('let pendingTokenStatuses = null;')), context);
  return {context, requests};
}

test('badges distinguish confirmed rejection, unknown, and recent historical success', () => {
  const {context: c} = fixture();
  const now = Date.now();
  const badge = (valid, time) => c.accountTokenBadge({token_valid: valid, token_checked_at: time}, now).label;
  assert.equal(badge(false, null), 'TOKEN INVALID');
  assert.equal(badge(null, new Date(now).toISOString()), 'BELUM TERVERIFIKASI');
  assert.equal(badge(true, new Date(now - 1000).toISOString()), 'TERAKHIR VALID');
  for (const timestamp of [null, 'invalid', new Date(now - 300000).toISOString(), new Date(now + 1000).toISOString()]) {
    assert.equal(badge(true, timestamp), 'BELUM TERVERIFIKASI');
  }
});

test('a late account response cannot restore an old positive badge', async () => {
  const {context: c, requests} = fixture();
  const old = c.loadAccounts();
  const fresh = c.loadAccounts();
  requests[1].resolve([{id: 9, token_valid: false}]);
  assert.equal(await fresh, true);
  requests[0].resolve([{id: 9, token_valid: true}]);
  assert.equal(await old, false);
  assert.equal(c.state.accounts[0].token_valid, false);
  assert.deepEqual(requests.map(r => r.path), ['/accounts', '/accounts']);
});

test('failed guild/channel/presence calls refresh stored status without validating again', async () => {
  for (const path of ['/fetch/guilds/9', '/fetch/channels/9/123', '/accounts/9/presence', '/accounts/9/sync-profile']) {
    const requests = [];
    let refreshes = 0;
    const context = vm.createContext({
      API: '/api', state: {token: 'fictional-local-session'},
      fetch: async url => {
        requests.push(url);
        return {status: 400, ok: false, text: async () => JSON.stringify({detail: 'request gagal (401)'})};
      },
      refreshAccountStatusView: async () => { refreshes++; },
      logout: () => assert.fail('upstream failure must not log out Lepost'),
    });
    vm.runInContext(source.slice(source.indexOf('async function api('), source.indexOf('const CONTACT_ICONS')), context);
    await assert.rejects(context.api(path), /request gagal/);
    assert.equal(refreshes, 1);
    assert.deepEqual(requests, ['/api' + path]);
  }
});
