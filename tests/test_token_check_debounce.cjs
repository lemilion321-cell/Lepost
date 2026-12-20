const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const block = source.slice(source.indexOf('let _tokenCheckTimer = null;'), source.indexOf('async function submitAccount('));
function fixture() {
  let now = 0, next = 0;
  const timers = new Map(), requests = [];
  function element() {
    return {value: '', hidden: false, textContent: '', style: {}, listeners: {},
      addEventListener(type, callback) { (this.listeners[type] ||= []).push(callback); },
      fire(type) { for (const callback of this.listeners[type] || []) callback({}); }};
  }
  const elements = Object.fromEntries(['acc-token', 'acc-proxy', 'acc-token-status', 'dlg-add-acc', 'form-acc-dlg'].map(id => [id, element()]));
  const context = vm.createContext({$: id => elements[id],
    setTimeout(callback, delay) { const id = ++next; timers.set(id, {at: now + delay, callback}); return id; },
    clearTimeout(id) { timers.delete(id); },
    api(url, options) { return new Promise((resolve, reject) => requests.push({url, body: JSON.parse(options.body), resolve, reject})); }});
  vm.runInContext(block, context);
  context.setupTokenCheck();
  return {elements, requests, context,
    input(value) { elements['acc-token'].value = value; elements['acc-token'].fire('input'); },
    advance(ms) {
      const target = now + ms;
      while (true) {
        const due = [...timers].filter(([, timer]) => timer.at <= target).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        now = due[1].at; timers.delete(due[0]); due[1].callback();
      }
      now = target;
    }, status() { return elements['acc-token-status'].textContent; }};
}
const flush = async () => { await Promise.resolve(); await Promise.resolve(); };
(async () => {
  let f = fixture();
  f.input('short-fictional'); f.advance(1000); assert.equal(f.requests.length, 0);
  f = fixture();
  f.input('fictional-token-for-debounce'); f.advance(799); assert.equal(f.requests.length, 0);
  f.advance(1); assert.equal(f.requests.length, 1); assert.equal(f.requests[0].url, '/accounts/check-token');
  f.requests[0].resolve({valid: true, username: 'fixture'}); await flush(); assert.match(f.status(), /Valid.*fixture/);
  f = fixture();
  f.input('fictional-token-before-edit'); f.advance(600); f.input('fictional-token-after-edit');
  f.advance(799); assert.equal(f.requests.length, 0); f.advance(1); assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0].body.token, 'fictional-token-after-edit');
  f = fixture();
  f.input('fictional-old-request-value'); f.advance(800);
  f.input('fictional-new-request-value'); f.advance(800);
  f.requests[1].resolve({valid: false, message: 'fixture rejected'}); await flush();
  const latest = f.status();
  f.requests[0].resolve({valid: true, username: 'stale'}); await flush(); assert.equal(f.status(), latest);
  f = fixture(); f.input('fictional-unconfirmed-value'); f.advance(800);
  f.requests[0].resolve({valid: null, message: 'fixture unknown'}); await flush();
  assert.equal(f.status(), 'fixture unknown'); assert.equal(f.elements['acc-token-status'].style.color, 'var(--muted)');
  f = fixture(); f.input('fictional-reset-before-send'); f.elements['form-acc-dlg'].fire('reset');
  f.advance(1000); assert.equal(f.requests.length, 0); assert.equal(f.status(), '');
  f = fixture(); f.input('fictional-close-before-send'); f.context.cancelTokenCheck(); f.elements['dlg-add-acc'].hidden = true;
  f.advance(1000); assert.equal(f.requests.length, 0);
  f = fixture(); f.input('fictional-close-after-send'); f.advance(800);
  f.context.cancelTokenCheck(); f.elements['dlg-add-acc'].hidden = true;
  f.requests[0].resolve({valid: true, username: 'late'}); await flush(); assert.equal(f.status(), '');
  f = fixture(); f.input('fictional-network-failure'); f.advance(800);
  f.requests[0].reject(new Error('fixture network failure')); await flush(); assert.match(f.status(), /Pemeriksaan gagal/);
  assert.equal(f.elements['acc-token-status'].style.color, 'var(--muted)');
  console.log('9 token-check regression scenarios passed with mocked API and controlled clock');
})().catch(error => { console.error(error); process.exitCode = 1; });
