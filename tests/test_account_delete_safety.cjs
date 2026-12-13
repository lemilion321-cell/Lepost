// node --test tests/test_account_delete_safety.cjs
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const {test}=require('node:test');
const source=fs.readFileSync('static/app.js','utf8');
const handler=source.slice(source.indexOf('async function hapusAkun(id)'),source.indexOf('\nasync function editLabel'));
function fixture(accept,error){
 const calls=[],notices=[];
 const context=vm.createContext({state:{accounts:[{id:7,label:'Fixture'}]},
 ask:async()=>accept,tokenRetryAt:new Map(),api:async(path,options)=>{calls.push([path,options.method]);if(error)throw Error(error);return {ok:true};},
 loadAccounts:async()=>{},renderAccountList:()=>{},loadStats:()=>{},toast:(...args)=>notices.push(args)});
 vm.runInContext(handler,context);return {context,calls,notices};
}
test('deleting account sends only account DELETE, never query PATCH or DELETE',async()=>{
 const f=fixture(true);await f.context.hapusAkun(7);
 assert.deepEqual(f.calls,[['/accounts/7','DELETE']]);
});
test('account-in-use refusal never falls back to deleting its queries',async()=>{
 const f=fixture(true,'Akun masih dipakai di Query #10.');await f.context.hapusAkun(7);
 assert.deepEqual(f.calls,[['/accounts/7','DELETE']]);
 assert.match(f.notices[0][0],/masih dipakai/);assert.equal(f.notices[0][1],true);
});
test('cancelling account deletion sends no request',async()=>{
 const f=fixture(false);await f.context.hapusAkun(7);assert.equal(f.calls.length,0);
});
