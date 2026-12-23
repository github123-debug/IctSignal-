// Run with Node and Playwright installed: node --test tests/telegram_messages.test.cjs
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { chromium } = require("playwright");

test("polling, edits and search preserve existing Telegram images", async (t) => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const web = path.resolve(__dirname, "../src/ict_signal/web");
  const rows = [
    { chat_id: -1, message_id: 2, text: "chart", media_type: "photo", media_url: "/photo" },
    { chat_id: -1, message_id: 1, text: "first" },
  ];
  let downloads = 0;
  let retries = 0;
  let connected = false;
  let releasePhoto;
  const delayed = new Promise((resolve) => { releasePhoto = resolve; });
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/") return route.fulfill({ path: path.join(web, "index.html") });
    if (url.pathname.startsWith("/static/")) {
      return route.fulfill({ path: path.join(web, url.pathname.slice(8)) });
    }
    if (url.pathname === "/photo") {
      downloads += 1;
      await delayed;
      return route.fulfill({ path: path.join(web, "favicon.svg") });
    }
    if (url.pathname === "/retry") {
      retries += 1;
      if (!connected) return route.fulfill({ status: 404 });
      return route.fulfill({ path: path.join(web, "favicon.svg") });
    }
    if (url.pathname === "/api/tg/status") return route.fulfill({ json: { connected } });
    return route.fulfill({ json: url.pathname === "/api/tg/messages" ? rows : {} });
  });
  await page.goto("http://dashboard.test/#tg", { waitUntil: "domcontentloaded" });
  await page.waitForSelector("#tgList img");
  const nextCard = page.locator(".tg-message").nth(1);
  const before = await nextCard.boundingBox();
  releasePhoto();
  await page.waitForFunction(() => document.querySelector("#tgList img")?.naturalWidth > 0);
  assert.deepEqual(await nextCard.boundingBox(), before);
  await page.evaluate(() => {
    stopTgPolling();
    window.photo = document.querySelector("#tgList img");
    window.changes = [];
    new MutationObserver((changes) => window.changes.push(...changes.filter(c => c.target.id !== "syncTime")))
      .observe(document.body, { childList: true, subtree: true, attributes: true });
  });

  await page.evaluate(() => loadTg());
  await page.evaluate(() => refreshAll());
  assert.equal(await page.evaluate(() => window.changes.length), 0);
  rows.unshift({ chat_id: -1, message_id: 3, text: "new" });
  rows[2].text = "edited";
  await page.evaluate(() => loadTg());
  assert.deepEqual(await page.locator(".tg-text").allTextContents(), ["new", "chart", "edited"]);
  await page.fill("#tgSearch", "edited");
  assert.deepEqual(await page.locator(".tg-text:visible").allTextContents(), ["edited"]);
  await page.fill("#tgSearch", "");
  assert.equal(await page.evaluate(() => window.photo === document.querySelector("#tgList img")), true);

  rows.unshift({ chat_id: -1, message_id: 4, media_type: "photo", media_url: "/retry" });
  await page.evaluate(() => loadTg());
  await page.waitForSelector("#tgList img[data-retry]");
  connected = true;
  await page.evaluate(() => loadTg());
  await page.waitForFunction(() => document.querySelector("#tgList img")?.naturalWidth > 0);
  assert.equal(retries, 2);
  assert.equal(downloads, 1);

  await page.setViewportSize({width: 390, height: 620});
  await page.evaluate(() => window.scrollTo({ top: 540, behavior: "instant" }));
  const reading = page.getByText("chart", {exact: true});
  const position = await reading.boundingBox();
  rows.unshift({ chat_id: -1, message_id: 5, text: "latest" });
  await page.evaluate(() => loadTg());
  await page.evaluate(() => new Promise(requestAnimationFrame));
  assert.ok(Math.abs((await reading.boundingBox()).y - position.y) <= 1);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});
