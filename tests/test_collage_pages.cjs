const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'runtime', 'web', 'collage.html'));
const server = http.createServer((request, response) => {
  if (request.url === '/api/collage-projects') {
    response.writeHead(200, {'Content-Type': 'application/json'});
    return response.end('{"projects":[]}');
  }
  response.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
  response.end(html);
});

const listen = () => new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const close = () => new Promise(resolve => server.close(resolve));

(async () => {
  await listen();
  const executablePath = process.env.PLAYWRIGHT_CHROME
    || [
      'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
      'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    ].find(fs.existsSync);
  const browser = await chromium.launch({headless: true, executablePath});
  try {
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/collage.html`);
    const result = await page.evaluate(async () => {
      const debug = window.__collageDebug;
      const pixel = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAHnOcQAAAAABJRU5ErkJggg==';
      const first = await debug.addDataUrl(pixel, 'Tall page');
      debug.mutate(first, {frameH: 200});
      debug.renderAll();
      debug.addPage();
      const empty = debug.totalHeight();
      const second = await debug.addDataUrl(pixel, 'Short page');
      debug.mutate(second, {frameH: 100});
      debug.renderAll();

      debug.switchPage(0);
      const pages = debug.pages();
      const shortCanvas = document.createElement('canvas');
      await debug.renderPageStillInto(shortCanvas, pages[1], true);
      const tallCanvas = document.createElement('canvas');
      await debug.renderPageStillInto(tallCanvas, pages[0], true);
      return {empty, total: debug.totalHeight(), short: shortCanvas.height, tall: tallCanvas.height};
    });
    assert.deepEqual(result, {empty: 200, total: 100, short: 100, tall: 100});
    console.log('collage shortest-page matching: ok');
  } finally {
    await browser.close();
    await close();
  }
})().catch(async error => {
  console.error(error);
  await close().catch(() => {});
  process.exitCode = 1;
});
