// node --test tests/test_frontend_boot.cjs
const assert=require('node:assert/strict');const fs=require('node:fs');
const vm=require('node:vm');const {execFileSync}=require('node:child_process');const {test}=require('node:test');
const html=fs.readFileSync('static/index.html','utf8');
const boot=html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
function fixture(token='fixture-session'){
 const attributes=new Set(),listeners={};
 vm.runInNewContext(boot,{
  localStorage:{getItem:key=>key==='token'?token:null},URLSearchParams,location:{search:''},
  document:{documentElement:{setAttribute:key=>attributes.add(key),removeAttribute:key=>attributes.delete(key)}},
  window:{addEventListener:(name,fn)=>listeners[name]=fn},
 });return {attributes,listeners};
}
test('all application scripts parse, including the token input handler',()=>{
 for(const file of ['static/app.js','static/i18n.js'])execFileSync(process.execPath,['--check',file]);
});
test('app parse failure reveals the landing page instead of leaving the login gate hidden',()=>{
 const f=fixture();assert(f.attributes.has('data-lepost-app-entry'));
 f.listeners.error({filename:'https://lepost.example/static/app.js?v=97'});
 assert(!f.attributes.has('data-lepost-app-entry'));
});
test('unrelated errors do not alter the normal app startup gate',()=>{
 const f=fixture();f.listeners.error({filename:'https://example.test/unrelated.js'});
 assert(f.attributes.has('data-lepost-app-entry'));
});
test('logged out visitor keeps the landing page visible',()=>{
 assert(!fixture(null).attributes.has('data-lepost-app-entry'));
});
