const {chromium} = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');

(async () => {
  const browser = await chromium.launch({executablePath: '/usr/bin/chromium', headless: true, args: ['--no-sandbox']});
  try {
    for (const rejectedStatus of [false, null]) {
      const page = await browser.newPage({viewport: {width: 393, height: 852}, isMobile: true, hasTouch: true});
      const requests = [], errors = [];
      const account = {id: 9, label: 'Fixture', discord_username: 'fictional', token_valid: true,
        token_checked_at: new Date(Date.now() - 86400000).toISOString(), keep_online: 0};
      page.on('pageerror', error => errors.push(error.message));
      await page.route('**/*', async route => {
        const u = new URL(route.request().url());
        if (u.hostname !== 'lepost.test') return route.abort();
        if (u.pathname.startsWith('/api/')) {
          requests.push(u.pathname);
          let body = [], status = 200;
          if (u.pathname === '/api/accounts') body = [account];
          else if (u.pathname === '/api/me') body = {id: 1, username: 'Fixture', is_admin: true, has_license: true, expired: false};
          else if (u.pathname === '/api/stats') body = {};
          else if (u.pathname.includes('/start-all')) body = {running: false};
          else if (u.pathname === '/api/fetch/guilds/9') {
            account.token_valid = rejectedStatus;
            account.token_checked_at = new Date().toISOString();
            body = {detail: 'Gagal ambil server: request gagal (401)'};
            status = 400;
          }
          return route.fulfill({status, contentType: 'application/json', body: JSON.stringify(body)});
        }
        const file = u.pathname.startsWith('/static/') ? path.join(root, u.pathname) : path.join(root, 'static/index.html');
        if (!fs.existsSync(file)) return route.fulfill({status: 404, body: ''});
        return route.fulfill({status: 200, contentType: ({'.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html'})[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file)});
      });
      await page.addInitScript(() => localStorage.setItem('token', 'fictional-lepost-session'));
      await page.goto('http://lepost.test/accounts');
      await page.waitForFunction(() => document.querySelector('#acc-list')?.textContent.includes('TERAKHIR VALID'));
      await page.reload();
      await page.waitForFunction(() => document.querySelector('#acc-list')?.textContent.includes('TERAKHIR VALID'));
      await page.evaluate(() => loadGuilds(9, 'post'));
      const expected = rejectedStatus === false ? 'TOKEN INVALID' : 'BELUM TERVERIFIKASI';
      await page.waitForFunction(label => document.querySelector('#acc-list')?.textContent.includes(label), expected);
      assert.equal(await page.locator('#acc-list').innerText().then(text => text.includes('TERAKHIR VALID')), false);
      assert.equal(requests.filter(p => p === '/api/fetch/guilds/9').length, 1);
      assert.equal(requests.some(p => /check-token|\/validate$/.test(p)), false);
      assert.deepEqual(errors, []);
      await page.close();
    }
    console.log('Mobile stale-success badge regressions passed; no extra validation requests.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
