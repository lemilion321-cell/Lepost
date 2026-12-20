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
  f.input('fictional-local-paste'); f.advance(10000);
  assert.equal(f.requests.length, 0);
  assert.match(f.status(), /disimpan lokal/);
  assert.match(f.status(), /belum diverifikasi/);
  assert.equal(f.elements['acc-token-status'].style.color, 'var(--muted)');
  f.input('fictional-edited-paste'); f.advance(10000);
  assert.equal(f.requests.length, 0);
  f.elements['acc-proxy'].value='http://fictional-proxy.invalid:8000';
  f.elements['acc-proxy'].fire('input'); f.advance(10000);
  assert.equal(f.requests.length, 0);
  f.elements['form-acc-dlg'].fire('reset');
  assert.equal(f.status(), '');
  f.input('fictional-close'); f.context.cancelTokenCheck();
  f.elements['dlg-add-acc'].hidden=true; f.advance(10000);
  assert.equal(f.requests.length, 0); assert.equal(f.status(), '');
  console.log('Local-only token input: no API request after paste, edits, proxy changes, reset or close');
})().catch(error => { console.error(error); process.exitCode = 1; });
