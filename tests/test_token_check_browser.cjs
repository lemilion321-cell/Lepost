const {chromium}=require('playwright');
const fs=require('fs'); const path=require('path');const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:'/usr/bin/chromium',headless:true,args:['--no-sandbox']});
 const page=await browser.newPage(); const requests=[], errors=[];
 const marker='fictional-paste-probe-NOT-A-DISCORD-TOKEN';
 page.on('request', r=>requests.push({url:r.url(),method:r.method(),body:r.postData()||'',headers:r.headers()}));
 page.on('pageerror',e=>errors.push(e.message));
 await page.route('**/*',async route=>{
  const u=new URL(route.request().url());
  if(u.hostname!=='lepost.test')return route.abort();
  if(u.pathname.startsWith('/api/')){
   let body=u.pathname==='/api/accounts/check-token'?{valid:true,username:'Fixture'}:[];
   if(u.pathname==='/api/me')body={id:1,username:'Fixture',is_admin:true,has_license:true,expired:false,admin_role:'owner',admin_permissions:[]};
   else if(u.pathname==='/api/stats')body={};
   else if(u.pathname==='/api/queries/auto/start-all'||u.pathname==='/api/queries/bypass/start-all')body={running:false};
   return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
  }
  const file=u.pathname.startsWith('/static/')?path.join(path.resolve(__dirname, '..'),u.pathname):path.resolve(__dirname, '../static/index.html');
  if(!fs.existsSync(file))return route.fulfill({status:404,body:''});
  const ext=path.extname(file);const type={'.js':'text/javascript','.css':'text/css','.html':'text/html','.png':'image/png','.webp':'image/webp'}[ext]||'application/octet-stream';
  return route.fulfill({status:200,contentType:type,body:fs.readFileSync(file)});
 });
 await page.addInitScript(()=>localStorage.setItem('token','fake-lepost-session'));
 await page.goto('http://lepost.test/accounts');
 await page.waitForFunction(()=>typeof openDialog==='function'&&document.querySelector('#main')?.inert===false);
 await page.evaluate(()=>openDialog('dlg-add-acc'));
 await page.fill('#acc-label','Offline probe');
 const before=requests.length;
 await page.locator('#acc-token').evaluate((el,marker)=>{
  const data=new DataTransfer();data.setData('text/plain',marker);
  el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true}));
  el.value=marker;el.dispatchEvent(new InputEvent('input',{inputType:'insertFromPaste',data:marker,bubbles:true}));
  el.dispatchEvent(new Event('change',{bubbles:true}));
 },marker);
 await page.waitForFunction(()=>document.getElementById('acc-token-status').textContent.includes('disimpan lokal'));
 await page.waitForTimeout(950);
 const checks=()=>requests.filter(r=>r.url.endsWith('/api/accounts/check-token'));
 assert.equal(checks().length,0);
 assert.equal(requests.some(r=>r.url.endsWith('/api/accounts')&&r.method==='POST'),false);
 await page.fill('#acc-token','fictional-cancelled-before-debounce');
 await page.evaluate(()=>closeDialog('dlg-add-acc'));
 await page.waitForTimeout(950);
 assert.equal(checks().length,0);
 await page.evaluate(()=>openDialog('dlg-add-acc'));
 await page.fill('#acc-label','Fixture save');
 await page.fill('#acc-token','fictional-save-before-debounce');
 await page.evaluate(()=>document.getElementById('form-acc-dlg').requestSubmit());
 await page.waitForFunction(()=>document.getElementById('dlg-add-acc').hidden);
 await page.waitForTimeout(950);
 assert.equal(checks().length,0);
 assert.equal(requests.filter(r=>r.url.endsWith('/api/accounts')&&r.method==='POST').length,1);
 assert.equal(errors.length,0,errors.join('\n'));
 console.log(JSON.stringify({mockedAPI:true,automaticChecks:0,noAutomaticSave:true,closeCancelsPendingCheck:true,saveCancelsPendingCheck:true,pageErrors:errors}));
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
