// Run with Node and Playwright installed: node tests/download-ui.cjs
// All requests are intercepted. No Nomad server or provider credentials needed.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '../app/static');
const release = { name: 'A.very.long.title.'.repeat(8), info_hash: 'fixture',
    cached: true, lite_direct_candidate: true, lite_compatible: true };
const files = Array.from({length: 18}, (_, i) => ({
    id: i + 1, path: 'Episode' + i + '.mp4', season: 1, episode: i + 1, video: true
}));
const responses = {
    '/auth/check': { authenticated: true, user: {} },
    '/auth/media-ticket': { ticket: 'fixture' },
    '/debrid/universal/search': { titles: ['movie', 'series'].map(type => ({
        title: 'Sample', type, release_set: { releases: [release], heavy_count: 8 }
    })) },
    '/debrid/universal/manifest': { files, torrent_id: 'fixture' },
    '/debrid/magnet': { links: ['fixture'], files: [files[0]] },
    '/debrid/unrestrict': { url: '/fixture.mp4' },
};

async function check(browser, width, height) {
    const page = await browser.newPage({ viewport: {width, height}, serviceWorkers: 'block' });
    page.setDefaultTimeout(5000);
    let starts = 0;
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.hostname !== 'nomad.test') return route.abort();
        const p = url.pathname;
        if (p === '/api/playback/stream-keep/start') {
            starts++;
            return route.fulfill({ status: 503, json: { detail: 'Test failure' } });
        }
        if (p.startsWith('/api/')) return route.fulfill({json: responses[p.slice(4)] || {}});
        if (p.startsWith('/vendor/')) return route.fulfill({body: '', contentType: p.endsWith('.css') ? 'text/css' : 'text/javascript'});
        if (p === '/' || /^\/(js|css)\/[\w.-]+$/.test(p)) {
            return route.fulfill({path: path.join(root, p === '/' ? 'index.html' : p)});
        }
        return route.fulfill({status: 404, body: ''});
    });
    await page.addInitScript(() => localStorage.setItem('nomad_auth_token', 'test'));
    await page.goto('http://nomad.test/');
    await page.click('#tabbar [data-tab=downloads]');
    await page.click('[data-dl=find]');
    await page.fill('#debrid-query', 'Sample');
    await page.press('#debrid-query', 'Enter');
    const keep = page.locator('[data-universal-keep="0"]');
    await keep.focus();
    await keep.press('Enter');
    await page.waitForFunction(() => document.querySelector('#stream-keep-status')?.textContent.includes('Test failure'));
    assert.equal(starts, 1);
    assert.ok(await page.locator('.sheet-close').evaluate(el => document.activeElement === el));
    assert.ok((await page.locator('#sheet').boundingBox()).width <= Math.min(680, width));
    await page.keyboard.press('Escape');
    assert.ok(await keep.evaluate(el => document.activeElement === el));
    await page.click('[data-universal-download="1"]');
    const last = page.locator('[data-file-id="18"]');
    await last.scrollIntoViewIfNeeded();
    const box = await last.boundingBox();
    const footer = await page.locator('.episode-footer').boundingBox();
    assert.ok(box.y + box.height <= footer.y + 1 && footer.y + footer.height <= height + 1);
    await last.check();
    await page.click('.sheet-close');
    assert.equal(await page.locator('#sheet').isVisible(), false);
    assert.deepEqual(errors, []);
    await page.close();
    console.log('Passed', width, height);
}

(async () => {
    const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || undefined });
    try {
        for (const size of [[320,568], [375,667], [390,844], [430,932], [932,430], [1920,1080]]) {
            await check(browser, ...size);
        }
    } finally {
        await browser.close();
    }
})().catch(err => { console.error(err); process.exitCode = 1; });
