const {chromium} = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');

(async () => {
  const browser = await chromium.launch({executablePath: '/usr/bin/chromium', headless: true, args: ['--no-sandbox']});
  try {
    const page = await browser.newPage({viewport: {width: 393, height: 852}, isMobile: true, hasTouch: true});
    const errors = [], requests = [];
    let releaseGuilds;
    const accounts = [1, 2].map(id => ({id, label: `Fixture ${id}`, discord_username: `fixture${id}`,
      token_valid: false, token_checked_at: new Date().toISOString(), keep_online: 0}));
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
      const u = new URL(route.request().url());
      if (u.hostname !== 'lepost.test') return route.abort();
      if (u.pathname.startsWith('/api/')) {
        requests.push({path: u.pathname, method: route.request().method()});
        let body = [], status = 200;
        if (u.pathname === '/api/me') body = {id: 1, username: 'Fixture', is_admin: true, has_license: true, expired: false};
        else if (u.pathname === '/api/accounts') body = accounts;
        else if (u.pathname === '/api/stats') body = {};
        else if (u.pathname.includes('/start-all')) body = {running: false};
        else if (u.pathname === '/api/fetch/guilds/1') {
          status = 400; body = {detail: 'Gagal ambil server: AUTH_UNCONFIRMED'};
        } else if (u.pathname === '/api/fetch/guilds/2') {
          await new Promise(resolve => { releaseGuilds = resolve; });
          body = [{id: '12345', name: 'Fictional server'}];
        } else if (u.pathname === '/api/accounts/1' && route.request().method() === 'PATCH') {
          accounts[0].token_valid = true;
          accounts[0].token_checked_at = new Date().toISOString();
          body = {id: 1};
        }
        return route.fulfill({status, contentType: 'application/json', body: JSON.stringify(body)});
      }
      const file = u.pathname.startsWith('/static/') ? path.join(root, u.pathname) : path.join(root, 'static/index.html');
      if (!fs.existsSync(file)) return route.fulfill({status: 404, body: ''});
      return route.fulfill({status: 200, contentType: ({'.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html'})[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file)});
    });
    await page.addInitScript(() => localStorage.setItem('token', 'fictional-lepost-session'));
    await page.goto('http://lepost.test/accounts');
    await page.waitForFunction(() => state.accounts.length === 2);
    await page.evaluate(() => openPost());
    await page.waitForFunction(() => document.querySelector('#dlg-post .dialog-feedback')?.textContent.includes('AUTH_UNCONFIRMED'));
    await page.evaluate(() => {
      const unrelated = document.createElement('p');
      unrelated.id = 'unrelated-err'; unrelated.textContent = 'Keep unrelated warning';
      document.body.append(unrelated);
    });
    await page.locator('#post-account-trigger').click();
    await page.locator('#post-account-options [data-value="2"]').click();
    await page.waitForFunction(() => {
      const message = document.querySelector('#dlg-post .dialog-feedback');
      return message.hidden && message.textContent === '';
    });
    for (let attempt = 0; !releaseGuilds && attempt < 300; attempt++) await page.waitForTimeout(10);
    assert.equal(typeof releaseGuilds, 'function');
    releaseGuilds(); releaseGuilds = null;
    await page.waitForFunction(() => document.querySelector('#post-guild').textContent.includes('Fictional server'));
    assert.equal(await page.locator('#dlg-post .dialog-feedback').isVisible(), false);
    assert.equal(await page.locator('#unrelated-err').innerText(), 'Keep unrelated warning');
    await page.locator('#post-account-trigger').click();
    await page.locator('#post-account-options [data-value="1"]').click();
    await page.waitForFunction(() => {
      const message = document.querySelector('#dlg-post .dialog-feedback');
      return !message.hidden && message.textContent.includes('AUTH_UNCONFIRMED');
    });
    await page.evaluate(() => closeDialog('dlg-post'));

    await page.evaluate(() => {
      state.queries = [{id: 23, query_type: 'auto', bypass_data: [{account_id: 2}],
        content: 'Unchanged fixture message', delay_min: 5, channel_id: '45678'}];
      void editQ(23);
    });
    await page.waitForFunction(() => !document.getElementById('dlg-post').hidden &&
      document.getElementById('dlg-post-title').textContent === 'Edit Post' &&
      [...document.querySelectorAll('#dlg-post .dialog-feedback')].every(error => error.hidden && error.textContent === ''));
    for (let attempt = 0; !releaseGuilds && attempt < 300; attempt++) await page.waitForTimeout(10);
    assert.equal(typeof releaseGuilds, 'function');
    releaseGuilds(); releaseGuilds = null;
    await page.waitForFunction(() => document.querySelector('#post-guild').textContent.includes('Fictional server'));
    assert.equal(await page.locator('#post-content').inputValue(), 'Unchanged fixture message');
    await page.evaluate(() => closeDialog('dlg-post'));

    for (const [dialog, form] of [['dlg-add-acc', 'form-acc-dlg'], ['dlg-edit-token', 'form-edit-token']]) {
      await page.evaluate(id => {
        const root = document.getElementById(id);
        for (const className of ['dialog-feedback', 'err-box', 'alert-error']) {
          const error = document.createElement('p'); error.className = className;
          error.textContent = 'stale warning'; root.querySelector('.dlg, .dialog').append(error);
        }
        if (id === 'dlg-add-acc') document.getElementById('acc-token-status').textContent = 'stale token status';
        openDialog(id);
      }, dialog);
      const assertClean = async () => assert.equal(await page.locator(`#${dialog}`).evaluate(root =>
        [...root.querySelectorAll('.dialog-feedback, .err-box, .alert-error, #acc-token-status')]
          .every(error => error.hidden && error.textContent === '')), true);
      await assertClean();
      await page.evaluate(() => toast('New visible error', true));
      assert.equal(await page.locator(`#${dialog} .dialog-feedback`).first().isVisible(), true);
      await page.evaluate(id => document.getElementById(id).reset(), form);
      await assertClean();
      await page.evaluate(() => toast('Another visible error', true));
      await page.evaluate(id => closeDialog(id), dialog);
      await assertClean();
    }

    await page.evaluate(() => openEditToken(1, 'Fixture 1'));
    await page.fill('#edit-token-input', 'fictional-replacement-token');
    await page.locator('#form-edit-token button[type=submit]').click();
    await page.waitForFunction(() => document.getElementById('dlg-edit-token').hidden &&
      document.querySelector('#acc-list').textContent.includes('TERAKHIR VALID'));
    assert.equal(requests.filter(r => r.path === '/api/accounts/1' && r.method === 'PATCH').length, 1);
    assert.equal(requests.some(r => /check-token|\/validate$/.test(r.path)), false);
    assert.deepEqual(errors, []);
    console.log('Mobile modal error reset, scoped account switching, and saved-token badge refresh passed.');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
