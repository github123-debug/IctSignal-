// Run with Node and Playwright installed. All requests use fake responses.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { chromium } = require("playwright");

test("dashboard filters and reclassifies messages; sync failure preserves local history", async (t) => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(6000);
  const web = path.resolve(__dirname, "../src/ict_signal/web");
  const errors = [], writes = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: { async writeText(text) { window.lastCopied = text; } },
    });
  });
  const rows = [
    { id: 5, message_id: 105, raw_text: "tp1了 <script>", message_type: "reply", reply_to_message_id: 13,
      inbox_id: 8, inbox_status: "failed", record_status: "failed", reason: "HTTP 502", recognition_source: "fallback_llm",
      llm_attempts: 4, llm_elapsed_ms: 8050, recognition_status: "error", execution_status: "failed" },
    { id: 6, message_id: 106, message_type: "edit", raw_text: "全平", recognition_source: "rule", inbox_status: "expired",
      record_status: "expired", reason: "需人工核对持仓", recognition_status: "identified", execution_status: "expired" },
  ];
  await page.route("**/*", (route) => {
    const req = route.request();
    const { pathname: url, searchParams: params } = new URL(req.url());
    if (url === "/") return route.fulfill({ path: path.join(web, "index.html") });
    if (url.startsWith("/static/")) return route.fulfill({ path: path.join(web, url.slice(8)) });
    if (req.method() !== "GET") writes.push(url);
    if (url === "/api/trade/records/page") {
      const items = rows.filter((row) => (!params.get("status") || row.record_status === params.get("status"))
        && row.raw_text.includes(params.get("search") || ""));
      const alerts = [{ message: "#401 已过期，需人工核对持仓", created_ms: 1700000000000 }];
      return route.fulfill({ json: { items, total: items.length, page_size: 20, page: 1, alerts } });
    }
    if (url === "/api/trade/records/5/recognize") {
      const result = { status: "identified", reason: "仅更新记录" };
      rows[0].reclassification = { at_ms: 1700000000000, result, intent: { action: "take_profit_step" }, metadata: { source: "rule" } };
      return route.fulfill({ json: result });
    }
    if (url === "/api/trade/history/sync") return route.fulfill({ json: { status: "failed", error: "Gate timeout" } });
    if (url === "/api/trade/history") {
      const channel = params.get("channel_only") === "true";
      const summary = {
        statistics_scope: channel ? "channel" : "all", fees: "-0.2", net_pnl: "4.8",
        incomplete_count: 1, sync: { covered_from: 1699000000, covered_to: 1700000000,
          synced_at: "2023-11-14T20:00:00Z", complete: false, error: "Gate timeout" },
        signals: [{ message_id: 108, status: "missed", contract: "BTC_USDT" }],
        by_symbol: [{ contract: "BTC_USDT", trades: 4, verified_trades: 3, win_rate_pct: "66.67", max_win: "12" }],
        daily: [{ date: "2023-11-14", net_pnl: "4.8" }],
        unattributed_funding: "-0.25", unattributed_funding_count: 1,
        unattributed_funding_rows: [{ amount: "-0.25", currency: "USDT", contract: "BTC_USDT", event_ts: 1700000000 }],
      };
      const items = [{ trade_id: "t1", contract: "BTC_USDT", event_ts: 1700000000, action: "close", status: "fee_pending" }];
      return route.fulfill({ json: { items, total: 1, page: 1, page_size: 20, summary } });
    }
    return route.fulfill({ json: url === "/api/tg/messages" ? [] : {} });
  });
  await page.goto("http://dashboard.test/#trade");
  const records = page.locator("#tradeRecordsBody");
  await records.getByText("回复", { exact: false }).waitFor();
  assert.match(await records.innerText(), /备用 LLM/);
  assert.match(await records.innerText(), /4 次 · 8050 ms/);
  assert.match(await page.innerText("#tradeRecordsNotice"), /需人工核对持仓/);
  await page.fill("#tradeRecordsSearch", "tp1");
  await page.waitForFunction(() => document.querySelectorAll("#tradeRecordsBody tr").length === 1);
  await page.selectOption("#tradeRecordsStatus", "expired");
  await page.waitForSelector("#tradeRecordsEmpty");
  assert.match(await page.innerText("#tradeRecordsNotice"), /#401 已过期，需人工核对持仓/);
  await page.selectOption("#tradeRecordsStatus", "failed");
  await records.locator("summary").click();
  assert.equal(await records.locator("pre").textContent(), rows[0].raw_text);
  await records.getByRole("button", { name: "复制原文" }).click();
  assert.equal(await page.evaluate(() => window.lastCopied), rows[0].raw_text);
  await records.getByRole("button", { name: "重新识别" }).click();
  await page.getByText("重新识别完成，未执行交易").waitFor();
  await records.locator(".manual-recognition").waitFor();
  assert.match(await records.innerText(), /HTTP 502/);
  assert.match(await records.innerText(), /本地规则 · take_profit_step/);
  assert.equal(await records.locator("pre").isVisible(), true);
  await page.click("#tradeTabHistory");
  await page.getByText("踏空", { exact: true }).waitFor();
  assert.match(await page.innerText("#tradeHistoryAggregates"), /66.67%/);
  assert.match(await page.innerText("#tradeHistoryUnassigned"), /-0.25 USDT/);
  await page.selectOption("#tradeHistoryScope", "true");
  await page.locator("#tradeHistoryStatus").filter({ hasText: "仅频道跟单" }).waitFor();
  await page.click("#tradeHistorySync");
  await page.waitForFunction(() => !document.querySelector("#tradeHistorySync").disabled);
  assert.match(await page.innerText("#tradeHistoryStatus"), /数据不完整.*Gate timeout/);
  assert.match(await page.innerText("#tradeHistoryBody"), /BTC_USDT/);
  page.once("dialog", (dialog) => dialog.accept());
  await page.click("#tradeHistoryClear");
  await page.waitForFunction(() => !document.querySelector("#tradeHistoryClear").disabled);
  assert.deepEqual(writes, ["/api/trade/records/5/recognize", "/api/trade/history/sync", "/api/trade/history/clear"]);
  await page.setViewportSize({ width: 390, height: 750 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.click("#tradeTabRecords");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert.deepEqual(errors, []);
});
