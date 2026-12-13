// node --test tests/test_token_check_consent.cjs: no tokens or network involved.
const fs=require('node:fs');const vm=require('node:vm');
const assert=require('node:assert/strict');const {test}=require('node:test');
const source=fs.readFileSync('static/app.js','utf8');
const handlers=source.slice(source.indexOf('function setupTokenCheck()'),source.indexOf('/* ───────── channel'));
function fixture(failure=false){
 const events={},calls=[],toasts=[];let reset=false,closed=false;
 const elements={'acc-token':{value:'fictional-test-value-not-a-credential',addEventListener:(name,callback)=>events[name]=callback},
 'acc-label':{value:'Fixture'},'acc-proxy':{value:''},'acc-token-status':{style:{},textContent:''}};
 const context=vm.createContext({$:id=>elements[id],api:async(...args)=>{calls.push(args);if(failure)throw Error('Fixture rejection');return {id:1};},
 toast:(...args)=>toasts.push(args),setBusy:()=>{},closeDialog:()=>closed=true,loadAccounts:async()=>{},renderAccountList:()=>{},loadStats:()=>{}});
 vm.runInContext(handlers,context);context.setupTokenCheck();
 return {context,events,calls,elements,toasts,event:{preventDefault(){},submitter:{},target:{reset(){reset=true;}}},reset:()=>reset,closed:()=>closed};
}
test('pasting and editing token does not schedule checks or send requests',()=>{
 const f=fixture();f.events.input();
 assert.match(f.elements['acc-token-status'].textContent,/saat akun disimpan/);
 f.elements['acc-token'].value+='-edit';f.events.input();
 assert.equal(f.calls.length,0);
 // No setTimeout exists in this VM, so any accidental timer would fail too.
});
test('clearing the input clears the notice without a request',()=>{
 const f=fixture();f.events.input();f.elements['acc-token'].value='';f.events.input();
 assert.equal(f.elements['acc-token-status'].textContent,'');assert.equal(f.calls.length,0);
});
test('explicit Save uses the existing authenticated account-add endpoint once',async()=>{
 const f=fixture();await f.context.submitAccount(f.event);
 assert.equal(f.calls.length,1);assert.equal(f.calls[0][0],'/accounts');assert.equal(f.calls[0][1].method,'POST');
 assert(f.reset());assert(f.closed());
});
test('Save failure keeps the form and reports the real error',async()=>{
 const f=fixture(true);await f.context.submitAccount(f.event);
 assert.equal(f.calls.length,1);assert(!f.reset());assert(!f.closed());
 assert.equal(f.toasts[0][0],'Fixture rejection');assert.equal(f.toasts[0][1],true);
});
