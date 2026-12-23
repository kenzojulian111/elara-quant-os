const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const { JSDOM } = require("jsdom");
const { setImmediate: tick } = require("node:timers/promises");
const { tmpdir } = require("node:os");
const { mkdtempSync, rmSync } = require("node:fs");
const { join } = require("node:path");

const read = path => readFileSync(path, "utf8").replace(/\r\n/g, "\n");
const js = read("../static/js/elara-apex-dashboard.js");
const html = read("../templates/portal.html");
const portal = read("../static/js/elara-portal.js");

test("checked-in browser bundle matches the TypeScript sources", t => {
  const dir = mkdtempSync(join(tmpdir(), "elara-ts-"));
  t.after(() => rmSync(dir, { recursive: true }));
  const bundle = join(dir, "output.js");
  execFileSync(process.execPath, [require.resolve("typescript/bin/tsc"), "-p", "tsconfig.json", "--outFile", bundle]);
  assert.equal(read(bundle), js, "Run npm run build in frontend");
  assert.ok(html.indexOf("elara-apex-dashboard.js") < html.indexOf("elara-portal.js"));
});

function fixture() {
  return {
    mode: "paper", symbol: "TEST/USDT", as_of: "2026-01-01T00:25:00Z", integrity_ok: true,
    health: { trader: "ready", exchange: "simulated", feed: "csv", blocked: false, stale: false },
    account: { initial_cash: 1000, equity: 990, net_pnl: -10, available_cash: 500, fees: 2,
      order_count: 3, drawdown_pct: 1, exposure_pct: 25, realized_pnl: 1, unrealized_pnl: -11 },
    history: Array.from({ length: 26 }, (_, i) => ({ timestamp: new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString(),
      open: 5, close: 4, high: 6, low: 3, volume: 20, equity: 1015 - i, net_pnl: 15 - i })),
    positions: [{ symbol: "TEST/USDT", amount: 2, avg_price: 4, mark_price: 5, unrealized_pnl: 2 }],
    pending_orders: [{ execution_id: "order-a", symbol: "TEST/USDT", side: "buy", amount: 5, price: 2,
      status: "partially_filled", remaining: 3 }],
    strategies: [{ strategy_id: "trend", decisions: 5, fills: 3, realized_pnl: 1, fees: 2 }],
    decisions: [{ trace_id: "trace+A", execution_id: "order-a", symbol: "TEST/USDT", strategy_id: "trend",
      direction: "long", status: "paper_partially_filled", confidence: 0.72, entry_reason: "<b>sample</b>",
      entry_time: "2026-01-01T00:25:00Z" }],
  };
}

function marketFixture(url) {
  const symbol = new URL(url, "https://example.invalid").searchParams.get("crypto_symbol");
  const crypto = [
    { symbol: "AAA/USDT", price: 102, change_pct: 2, trend: [100, 101, 102] },
    { symbol: "BBB/USDT", price: 49, change_pct: -2, trend: [50, 49] },
  ];
  const stock = { symbol: "XYZ", price: 40, change_pct: null, trend: [] };
  return {
    crypto: { ...(crypto.find(q => q.symbol === symbol) || crypto[0]), timeframe: "1h", available_symbols: crypto },
    stock: { ...stock, timeframe: "1h", available_symbols: [stock] },
  };
}

async function page(t) {
  const { window } = new JSDOM(html.replace(/<script[\s\S]*?<\/script>/g, ""), {
    pretendToBeVisual: true, runScripts: "dangerously", url: "https://example.invalid/portal",
  });
  t.after(() => window.close());
  const { document } = window;
  const requests = [];
  const api = { snapshot: fixture(), replay: { trace_id: "trace+A", integrity_ok: true,
    report: { summary: "A partial fill was recorded.", outcome: "approved", regime: "bull", reasons: ["trend"] } } };
  window.sessionStorage.setItem("elara_token_mem", "test-token");
  window.HTMLCanvasElement.prototype.getContext = () => null;
  window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  window.HTMLDialogElement.prototype.close = function () { this.open = false; };
  window.fetch = async (url, opts) => {
    requests.push({ url, opts });
    const data = url === "/api/trading/dashboard" ? api.snapshot : url.endsWith("/replay") ? api.replay :
      url.startsWith("/api/market/realtime?") ? marketFixture(url) :
      url === "/api/me" ? { role: "user", name: "Test Person" } :
      url === "/api/dashboard/user" ? { trading_metrics: { equity: 25, equity_available: true, equity_history: [] } } : null;
    return { ok: !!data, status: data ? 200 : 503, json: async () => data };
  };
  for (const source of [js, portal]) {
    const script = document.createElement("script");
    script.textContent = source;
    document.body.append(script);
  }
  await tick();
  const el = selector => document.querySelector(selector);
  const refresh = async () => { el("#apex-refresh").click(); await tick(); };
  return { api, requests, el, text: selector => el(selector).textContent, refresh, window };
}

test("portal shares one authenticated snapshot and renders broker and audit facts", async t => {
  const { requests, el, text, window } = await page(t);
  const trading = requests.filter(r => r.url.startsWith("/api/trading"));
  assert.equal(trading.length, 1);
  assert.equal(trading[0].opts.headers.Authorization, "Bearer test-token");
  assert.equal(text("#apex-user-name"), "Test Person");
  assert.equal(text("#apex-mode"), "PAPER");
  assert.equal(text("#apex-total-equity"), "990.00");
  assert.equal(text("#stat-equity"), "25.0000");
  assert.equal(text("#apex-kpi-pnl"), "-10.00");
  assert.match(text("#apex-exposure"), /25.00%/);
  assert.match(text("#apex-orders"), /partially_filled/);
  assert.match(text("#apex-positions"), /TEST/);
  assert.match(text("#apex-strategies"), /trend/);
  assert.equal(el("#apex-decision-tbody b"), null);
  assert.match(text("#apex-decision-tbody"), /trace\+A\s+order-a/);
  assert.match(text("#apex-decision-tbody"), /72.00%/);
  assert.equal(text("#apex-exchange"), "simulated");
  assert.equal(text("#apex-decision-tbody td:first-child"), "00:25:00");
  el('[data-bars="24"]').click();
  assert.equal(window.document.querySelectorAll("#apex-market-chart path").length, 48);
  el('[data-series="net_pnl"]').click();
  assert.match(text("#apex-portfolio-chart"), /-10.00/);
  el("#apex-portfolio-chart").dispatchEvent(new window.KeyboardEvent("keydown", {key: "ArrowLeft"}));
  assert.match(text("#apex-portfolio-chart"), /-9.00/);
  el("#apex-decision-tbody button").click();
  await tick();
  assert.equal(requests.at(-1).url, "/api/trading/decisions/trace%2BA/replay");
  assert.equal(text("#apex-replay-summary"), "A partial fill was recorded.");
});

test("terminal shortcuts and commands navigate locally without posting control actions", async t => {
  const { window, el, requests, text } = await page(t);
  const input = el("#quick-command");
  const submit = command => {
    input.value = command;
    input.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    assert.equal(input.value, "");
  };
  window.dispatchEvent(new window.KeyboardEvent("keydown", { ctrlKey: true, key: "k" }));
  assert.equal(window.document.activeElement, input);
  submit(" help ");
  assert.match(text("#cmd-status"), /MON Monitor.*OPS Operations/);
  submit("OPS");
  assert.equal(el("#apex-legacy-workspace").hidden, false);
  assert.equal(el("#apex-operations").getAttribute("aria-expanded"), "true");
  submit("MON");
  assert.equal(el("#apex-legacy-workspace").hidden, true);
  window.dispatchEvent(new window.KeyboardEvent("keydown", { altKey: true, key: "3" }));
  assert.equal(window.document.activeElement, el("#apex-table-search"));
  assert.equal(el('[data-code="LOG"]').getAttribute("aria-pressed"), "true");
  assert.equal(requests.some(r => r.url.startsWith("/api/control")), false);
});

test("chart uses the selected opening price and keeps earlier candles for MA20", async t => {
  const { api, el, window, text, refresh } = await page(t);
  const chart = el("#apex-market-chart");
  assert.equal(text("#apex-price-change"), "-1.00 (-20.00%)");
  assert.equal(chart.querySelectorAll(".volume-bar").length, 26);
  api.snapshot.history[2].open = 4;
  api.snapshot.decisions[0].market_timestamp = "2026-01-01T00:24:00Z";
  await refresh();
  assert.equal(text("#apex-decision-tbody td:first-child"), "00:24:00");
  assert.match(el("#apex-decision-tbody td:first-child span").title, /Recorded 2026-01-01T00:25:00Z/);
  el('[data-bars="24"]').click();
  assert.equal(text("#apex-price-change"), "0.00 (0.00%)");
  assert.equal(chart.querySelectorAll(".volume-bar").length, 24);
  assert.equal(chart.querySelector(".ma-line").getAttribute("points").split(" ").length, 7);
  chart.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Home" }));
  assert.equal(text("#apex-market-chart .ma-value"), "MA20 —");
  chart.dispatchEvent(new window.KeyboardEvent("keydown", { key: "End" }));
  assert.equal(text("#apex-market-chart .ma-value"), "MA20 4.00");
});

test("watchlist shows cached trends and requests the selected symbol with portal auth", async t => {
  const { requests, el, text } = await page(t);
  const rows = el("#apex-watch").rows;
  assert.equal(rows.length, 3);
  assert.equal(rows[0].cells[1].textContent, "102.00");
  assert.equal(rows[0].querySelector(".apex-delta-up").textContent, "+2.00%");
  assert.equal(rows[0].querySelector("polyline").getAttribute("points").split(" ").length, 3);
  assert.equal(rows[1].querySelector(".apex-delta-down").textContent, "-2.00%");
  assert.equal(rows[2].cells[2].textContent, "—");
  assert.equal(rows[2].querySelector("svg"), null);
  assert.match(text("#apex-watch-note"), /1h/);
  rows[1].querySelector("button").click();
  await tick();
  const market = requests.filter(r => r.url.startsWith("/api/market/realtime?"));
  assert.equal(market.length, 2);
  assert.equal(market[1].opts.headers.Authorization, "Bearer test-token");
  assert.equal(new URL(market[1].url, "https://example.invalid").searchParams.get("crypto_symbol"), "BBB/USDT");
  assert.equal(el("#user-crypto-symbol").innerText, "BBB/USDT");
  assert.equal(el("#apex-legacy-workspace").hidden, false);
});

test("audit failure withholds decisions, including after search and refresh", async t => {
  const { api, el, window, refresh, text } = await page(t);
  api.replay.integrity_ok = false;
  el("#apex-latest").click();
  await tick();
  assert.match(text("#apex-replay-summary"), /Unable to verify/);
  assert.doesNotMatch(text("#apex-replay-json"), /approved/);
  const search = el("#apex-table-search");
  search.value = "absent";
  search.dispatchEvent(new window.Event("input"));
  await refresh();
  assert.match(text("#apex-decision-tbody"), /No matching decisions/);
  api.snapshot.integrity_ok = false;
  await refresh();
  search.value = "";
  search.dispatchEvent(new window.Event("input"));
  assert.equal(el("#apex-replay").open, false);
  assert.equal(el("#apex-latest").disabled, true);
  assert.match(text("#apex-freshness"), /integrity failed/);
  assert.match(text("#apex-decision-tbody"), /No verified audit/);
  assert.doesNotMatch(text("#apex-strategies"), /trend/);
});

test("stale heartbeat, live without account and request failure never show mock values", async t => {
  const { api, el, text, refresh } = await page(t);
  api.snapshot.health.stale = true;
  await refresh();
  assert.match(text("#apex-freshness"), /Stale trader/);
  api.snapshot = { ...api.snapshot, mode: "live", account: null, positions: [], pending_orders: [], strategies: [],
    integrity_ok: null, history: [], decisions: [], symbol: null, as_of: null };
  await refresh();
  assert.equal(text("#apex-mode"), "LIVE");
  assert.equal(text("#apex-total-equity"), "—");
  assert.equal(text("#apex-kpi-orders"), "—");
  assert.equal(el("#apex-market-chart svg"), null);
  assert.match(text("#apex-strategies"), /No verified audit/);
  assert.match(text("#apex-outcome"), /No verified audit/);
  assert.equal(el("#apex-portfolio-chart").hasAttribute("aria-valuetext"), false);
  api.snapshot = null;
  await refresh();
  assert.equal(text("#apex-mode"), "UNKNOWN");
  assert.match(text("#apex-freshness"), /unavailable/);
  api.snapshot = fixture();
  await refresh();
  assert.equal(text("#apex-mode"), "PAPER");
});
