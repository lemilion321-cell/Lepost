const {chromium}=require('playwright');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
const root=process.env.LEPOST_UI_ROOT||path.resolve(__dirname,'..');
const fixtureAccounts=Array.from({length:20},(_,i)=>({id:i+1,label:`Fixture ${i+1}`,dc_user:`fixture${i+1}`,discord_username:`fixture${i+1}`,keep_online:0,discord_status:'idle',token_valid:false,token_checked_at:new Date().toISOString()}));
async function prepare(page) {
  await page.route('**/*',async route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=='lepost.test')return route.abort();
    if(u.pathname.startsWith('/api/')){
      let body=[];
      if(u.pathname==='/api/me')body={id:1,username:'Fixture',is_admin:true,has_license:true,expired:false};
      else if(u.pathname==='/api/accounts')body=fixtureAccounts;
      else if(u.pathname==='/api/stats')body={};
      else if(u.pathname.includes('/start-all'))body={running:false};
      return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
    }
    const file=u.pathname.startsWith('/static/')?path.join(root,u.pathname):path.join(root,'static/index.html');
    if(!fs.existsSync(file))return route.fulfill({status:404,body:''});
    return route.fulfill({status:200,contentType:({'.js':'text/javascript','.css':'text/css','.html':'text/html'})[path.extname(file)]||'application/octet-stream',body:fs.readFileSync(file)});
  });
  await page.addInitScript(()=>localStorage.setItem('token','fictional-lepost-session'));
  await page.goto('http://lepost.test/accounts');
  await page.waitForFunction(()=>typeof openStatusDialog==='function'&&document.querySelectorAll('.acc-card').length===20);
}
(async()=>{
  const browser=await chromium.launch({executablePath:'/usr/bin/chromium',headless:true,args:['--no-sandbox']});
  try {
    const page=await browser.newPage({viewport:{width:393,height:852},isMobile:true,hasTouch:true});
    const errors=[]; page.on('pageerror',error=>errors.push(error.message));
    await prepare(page);
    await page.evaluate(()=>{document.getElementById('acc-list').scrollTop=500;openStatusDialog(state.accounts[0]);});
    await page.waitForTimeout(220);
    await page.touchscreen.tap(2,280);
    assert.equal(await page.locator('#dlg-status').isVisible(),true,'mobile backdrop tap must not dismiss dialog');
    const topBefore=(await page.locator('#dlg-status > .dlg').boundingBox()).y;
    await page.setViewportSize({width:393,height:450});
    await page.waitForTimeout(120);
    const topAfter=(await page.locator('#dlg-status > .dlg').boundingBox()).y;
    assert.ok(Math.abs(topAfter-topBefore)<3,`dialog jumped after viewport resize: ${topBefore} -> ${topAfter}`);
    const cdp=await page.context().newCDPSession(page);
    await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x:200,y:345}]});
    for(const y of [310,270,220,170])await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[{x:200,y}]});
    await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
    await page.waitForTimeout(200);
    assert.equal(await page.locator('#dlg-status').isVisible(),true,'swipe must not dismiss dialog');
    assert.ok(await page.locator('#dlg-status > .dlg').evaluate(el=>el.scrollTop)>0,'dialog content must scroll');
    await page.setViewportSize({width:393,height:852});
    await page.locator('#dlg-status .dlg-head button').click();
    assert.equal(await page.locator('#dlg-status').isVisible(),false);
    const beforeRender=await page.locator('#acc-list').evaluate(el=>el.scrollTop);
    await page.evaluate(()=>{state.accounts[0].label='Fixture renamed';renderAccountList(true);});
    assert.equal(await page.locator('#acc-list').evaluate(el=>el.scrollTop),beforeRender,'refresh must retain account scroll');
    await page.evaluate(()=>{
      const list=document.getElementById('acc-list');list.scrollTop=0;
      const button=list.querySelector('[data-act="open-status"]');
      button.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,pointerId:17,pointerType:'touch',button:0}));
      state.accounts[0].label='Fixture refreshed during tap';renderAccountList(true);
      if(!button.isConnected)throw new Error('Refresh removed a pressed account button');
      button.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,pointerId:17,pointerType:'touch',button:0}));
      button.click();
    });
    assert.equal(await page.locator('#dlg-status').isVisible(),true,'pressed action must still open the right dialog');
    await page.waitForTimeout(400);
    await page.locator('#dlg-status .dlg-head button').click();
    assert.equal(await page.locator('#dlg-status').isVisible(),false);
    const desktop=await browser.newPage({viewport:{width:1280,height:900}});
    await prepare(desktop);
    await desktop.evaluate(()=>openStatusDialog(state.accounts[0]));
    await desktop.mouse.move(4,200);await desktop.mouse.down();await desktop.mouse.move(4,350,{steps:4});await desktop.mouse.up();
    assert.equal(await desktop.locator('#dlg-status').isVisible(),true,'desktop backdrop drag must not dismiss dialog');
    await desktop.mouse.click(4,200);
    assert.equal(await desktop.locator('#dlg-status').isVisible(),false,'desktop backdrop tap should dismiss dialog');
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({mobileBackdropSafe:true,nativeTouchScrollSafe:true,stableTopDuringViewportResize:true,accountScrollPreserved:true,pressedButtonSurvivesRefresh:true,explicitCloseWorks:true,desktopDragSafe:true,desktopClickWorks:true,pageErrors:errors}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
