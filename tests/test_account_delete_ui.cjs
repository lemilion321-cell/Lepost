// node --test tests/test_account_delete_ui.cjs (isolated handlers, no network).
const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const {test}=require('node:test');
const source=fs.readFileSync('static/app.js','utf8');
const handler=source.slice(source.indexOf('let accountDeletionPending = false;'),source.indexOf('\nasync function editLabel'));
const queries=[
  {id:10,status:'active',channel_name:'first',bypass_data:[{account_id:7}]},
  {id:11,status:'stopped',query_type:'bypass',channel_name:'shared',bypass_data:[{account_id:7},{account_id:8}]},
  {id:12,status:'active',channel_name:'unrelated',bypass_data:[{account_id:8}]},
];
function fixture({list=queries,accept=true,fail,locale='id-ID'}={}) {
 const calls=[],confirmations=[],notices=[],refresh=[];
 const context=vm.createContext({window:{lepostLocale:()=>locale},state:{accounts:[{id:7,label:'Account <7>'}]},
  api:async(url,options)=>{calls.push([url,options]);if(fail?.(url,options))throw Error('Fixture failure');return url==='/queries'?list:{ok:true};},
  ask:async(...args)=>{confirmations.push(args);return typeof accept==='function'?accept():accept;},
  tokenRetryAt:new Map(),toast:(...args)=>notices.push(args),
  loadAccounts:async()=>refresh.push('accounts'),renderAccountList:()=>{},loadQueries:async()=>refresh.push('queries'),loadStats:()=>{},
 });
 vm.runInContext(handler,context);
 return {context,calls,confirmations,notices,refresh};
}

test('one confirmation stops/deletes related queries, including shared Bypass, then deletes account',async()=>{
 const f=fixture();await f.context.hapusAkun(7);
 assert.equal(f.confirmations.length,1);
 assert.match(f.confirmations[0][1],/2 query/);
 assert.match(f.confirmations[0][1],/seluruh query ikut dihapus/);
 assert.match(f.confirmations[0][1],/Account <7>/);
 assert.deepEqual(f.calls.map(([url,opt])=>[url,opt?.method||'GET']),[
  ['/queries','GET'],['/queries/10','PATCH'],['/queries/10','DELETE'],
  ['/queries/11','PATCH'],['/queries/11','DELETE'],['/accounts/7','DELETE'],
 ]);
 for(const [,options] of f.calls.filter(([,options])=>options?.method==='PATCH')) assert.equal(JSON.parse(options.body).status,'stopped');
 assert.deepEqual(f.refresh,['accounts','queries']);
});

test('cancelling confirmation sends no mutation requests',async()=>{
 const f=fixture({accept:false});await f.context.hapusAkun(7);
 assert.equal(f.calls.length,1);assert.equal(f.notices.length,0);assert.equal(f.refresh.length,0);
});

test('account with no queries uses normal account deletion',async()=>{
 const f=fixture({list:[]});await f.context.hapusAkun(7);
 assert.equal(f.calls.length,2);assert.equal(f.calls[1][0],'/accounts/7');
 assert.doesNotMatch(f.confirmations[0][1],/query aktif/i);
});

test('failure stops the batch, keeps account, reports partial progress and refreshes',async()=>{
 const f=fixture({fail:(url,opt)=>url==='/queries/11'&&opt?.method==='DELETE'});
 await f.context.hapusAkun(7);
 assert(!f.calls.some(([url])=>url==='/accounts/7'));
 assert.match(f.notices[0][0],/1\/2 query/);assert.equal(f.notices[0][1],true);
 assert.deepEqual(f.refresh,['accounts','queries']);
});

test('repeated click cannot open another confirmation or run another batch',async()=>{
 let finish;
 const f=fixture({accept:()=>new Promise(resolve=>finish=resolve)});
 const pending=f.context.hapusAkun(7);
 await Promise.resolve();await f.context.hapusAkun(7);
 assert.equal(f.confirmations.length,1);assert.equal(f.calls.length,1);
 finish(false);await pending;
});

test('English confirmation explains shared query deletion',async()=>{
 const f=fixture({locale:'en-US',accept:false});await f.context.hapusAkun(7);
 assert.match(f.confirmations[0][1],/entire query will be deleted/);
 assert.match(f.confirmations[0][1],/Other accounts will remain/);
});
