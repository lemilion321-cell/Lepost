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
// Automatic validation stays disabled, even when inputs, reset, or close occur.
const f = fixture();
f.input('fictional-token-pasted-once');
f.advance(1000);
assert.equal(f.requests.length, 0);
f.input('fictional-token-edited-again');
f.elements['acc-proxy'].value = 'http://fictional.invalid:8000';
f.elements['acc-proxy'].fire('input');
f.advance(10000);
assert.equal(f.requests.length, 0);
f.elements['acc-token-status'].textContent = 'old fixture status';
f.elements['form-acc-dlg'].fire('reset');
assert.equal(f.status(), '');
f.context.cancelTokenCheck();
f.elements['dlg-add-acc'].hidden = true;
f.advance(1000);
assert.equal(f.requests.length, 0);
console.log('Token/proxy input sends no automatic validation; reset and close remain safe.');
