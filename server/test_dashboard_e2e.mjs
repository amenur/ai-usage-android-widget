import { spawn } from "node:child_process";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const playwrightPath = process.env.PLAYWRIGHT_MODULE || "playwright";
const { chromium } = require(playwrightPath);

const PORT = 18787;
const BASE_URL = `http://127.0.0.1:${PORT}`;

const server = spawn("python3", ["server.py"], {
  cwd: new URL(".", import.meta.url).pathname,
  env: { ...process.env, AI_USAGE_HOST: "127.0.0.1", AI_USAGE_PORT: String(PORT), AI_USAGE_QUIET: "1" },
  stdio: ["ignore", "pipe", "pipe"],
});

async function waitForHealth() {
  for (let i = 0; i < 40; i++) {
    try {
      const res = await fetch(`${BASE_URL}/api/health`);
      if (res.ok) return;
    } catch {}
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error("Server did not become healthy");
}

async function runViewportChecks(browser, name, viewport) {
  const ctx = await browser.newContext({ viewport });
  const page = await ctx.newPage();
  const consoleErrors = [];
  const pageErrors = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });
  page.on("pageerror", (err) => pageErrors.push(String(err)));

  await page.goto(BASE_URL, { waitUntil: "networkidle" });
  await page.waitForSelector("#providers article.card");

  const metrics = await page.evaluate(() => {
    const overflow = document.documentElement.scrollWidth > window.innerWidth;
    const kpiCost = document.getElementById("kpi-cost")?.textContent?.trim() || "";
    const kpiTokens = document.getElementById("kpi-tokens")?.textContent?.trim() || "";
    const providerCards = Array.from(document.querySelectorAll("#providers article.card")).map((el) => {
      const r = el.getBoundingClientRect();
      return {
        id: el.dataset.provider,
        text: el.textContent,
        bars: el.querySelectorAll(".bar-fill").length,
        width: r.width,
        height: r.height,
      };
    });
    const svg = document.querySelector("svg.daily-chart");
    const svgRect = svg ? svg.getBoundingClientRect() : null;
    const modelRows = document.querySelectorAll("#models-body tr").length;
    return { overflow, kpiCost, kpiTokens, providerCards, svgRect, modelRows };
  });

  assert.equal(consoleErrors.length, 0, `[${name}] console errors: ${consoleErrors.join("; ")}`);
  assert.equal(pageErrors.length, 0, `[${name}] page errors: ${pageErrors.join("; ")}`);
  assert.equal(metrics.overflow, false, `[${name}] horizontal overflow detected`);
  assert.ok(metrics.kpiCost.startsWith("$"), `[${name}] expected USD kpiCost, got: ${metrics.kpiCost}`);
  assert.notEqual(metrics.kpiTokens, "—", `[${name}] kpiTokens should load`);
  assert.equal(metrics.providerCards.length, 4, `[${name}] expected 4 provider cards`);
  for (const card of metrics.providerCards) {
    assert.ok(card.width > 100 && card.height > 60, `[${name}] provider card collapsed: ${JSON.stringify(card)}`);
  }
  const allText = metrics.providerCards.map((c) => c.text).join(" ");
  for (const expected of ["Antigravity", "Claude", "Codex", "OpenCode"]) {
    assert.ok(allText.includes(expected), `[${name}] missing provider ${expected}`);
  }
  const agCard = metrics.providerCards.find((c) => c.id === "antigravity");
  assert.ok(agCard.bars >= 2, `[${name}] Antigravity should render live quota bars from agy usage --json`);
  const clCard = metrics.providerCards.find((c) => c.id === "claude");
  assert.ok(clCard.bars >= 1, `[${name}] Claude should render quota bars`);
  assert.ok(metrics.svgRect && metrics.svgRect.width > 100 && metrics.svgRect.height > 80, `[${name}] chart collapsed`);
  assert.ok(metrics.modelRows >= 1, `[${name}] expected at least 1 model row`);

  // Test interactive range switching
  for (const range of ["today", "30d", "all", "7d"]) {
    const [resp] = await Promise.all([
      page.waitForResponse((r) => r.url().includes(`/api/usage?range=${range}`) && r.status() === 200),
      page.click(`button.pill[data-range="${range}"]`),
    ]);
    assert.equal(resp.status(), 200);
    await page.waitForSelector(`button.pill.active[data-range="${range}"]`, { timeout: 5000 });
  }

  // Test manual refresh
  const [refreshResp] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("force=1") && r.status() === 200),
    page.click("#btn-refresh"),
  ]);
  assert.equal(refreshResp.status(), 200);

  assert.equal(consoleErrors.length, 0, `[${name}] console errors after interactions: ${consoleErrors.join("; ")}`);
  assert.equal(pageErrors.length, 0, `[${name}] page errors after interactions: ${pageErrors.join("; ")}`);
  await ctx.close();
  console.log(`PASS [${name}] (${viewport.width}x${viewport.height}) — cost=${metrics.kpiCost}, tokens=${metrics.kpiTokens}, providers=4, models=${metrics.modelRows}`);
}

let browser;
try {
  await waitForHealth();
  browser = await chromium.launch({ headless: true });
  await runViewportChecks(browser, "mobile", { width: 390, height: 844 });
  await runViewportChecks(browser, "desktop", { width: 1280, height: 800 });
} finally {
  if (browser) await browser.close();
  server.kill("SIGTERM");
}
