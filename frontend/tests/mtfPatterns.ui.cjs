/* Headless local contract test. Every API response is an explicitly synthetic fixture. */
const { chromium } = require("playwright");
const fs = require("fs");
const assert = require("node:assert/strict");
const fixture = JSON.parse(
  fs.readFileSync(process.env.MTF_PATTERN_FIXTURE, "utf8"),
);
const output = process.env.MTF_PATTERN_UI_OUTPUT || "/tmp/mtf-patterns-ui.json";
const base = process.env.MTF_PATTERN_UI_URL || "http://127.0.0.1:3000";
(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: ["--no-sandbox"],
  });
  const ctx = await browser.newContext({
    viewport: { width: 1600, height: 1100 },
    locale: "pt-BR",
    serviceWorkers: "block",
  });
  await ctx.addInitScript(() =>
    localStorage.setItem("token", "synthetic-local-ui-test"),
  );
  const page = await ctx.newPage();
  const errors = [],
    reads = [];
  let pending = false;
  let expiry = false;
  let seq = 0;
  const jobs = new Map();
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/api/**", async (route) => {
    const req = route.request(),
      url = new URL(req.url()),
      path = url.pathname;
    let value = {};
    let status = 200;
    const send = () =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(value),
      });
    if (path.includes("/pattern-analysis")) {
      reads.push({ path, method: req.method(), at: Date.now() });
      if (path.endsWith("/bootstrap")) value = fixture.study_bootstrap;
      else if (path.endsWith("/requests") && req.method() === "POST") {
        const payload = req.postDataJSON(),
          id = String(++seq);
        jobs.set(id, payload);
        value = { id, status: "PENDING" };
      } else if (path.includes("/requests/")) {
        const id = path.split("/").at(-1),
          payload = jobs.get(id);
        const snapshot = structuredClone(fixture.snapshot);
        snapshot.snapshot_id = id;
        snapshot.identity.symbol = payload.symbol;
        snapshot.identity.timeframe = payload.timeframe;
        snapshot.freshness.valid_until =
          Math.floor(Date.now() / 1000) + (expiry ? 2 : 300);
        const candles = fixture.chart.frames[payload.timeframe].candles;
        snapshot.formations = [
          {
            id: "local-range",
            family: "range",
            state: "CONFIRMED",
            direction: "UP",
            known_at: candles.at(-8).time,
            confirmed_at: candles.at(-6).time,
            valid_until: snapshot.freshness.valid_until,
            coverage: "COMPLETE",
            conditions: { fixture: true },
            missing_conditions: [],
            events: [],
            geometry: {
              lines: [
                {
                  role: "upper",
                  points: [
                    { time: candles.at(-40).time, price: candles.at(-40).high },
                    { time: candles.at(-1).time, price: candles.at(-1).high },
                  ],
                },
              ],
            },
          },
        ];
        if (expiry)
          snapshot.estimate = {
            status: "READY",
            probability: 0.64,
            reasons: [],
            baseline: 0.5,
            effective_n: 20,
            uncertainty: {
              low: 0.54,
              high: 0.73,
              level: 0.9,
              method: "SYNTHETIC_UI_FIXTURE",
            },
          };
        value = pending
          ? { id, status: "RUNNING" }
          : { id, status: "COMPLETE", result: snapshot };
      } else if (path.endsWith("/matches"))
        value = {
          identity: fixture.snapshot.identity,
          current_window: fixture.snapshot.current_window,
          items: fixture.snapshot.similarity.matches.slice(0, 5),
          total: fixture.snapshot.similarity.matches.length,
          next_offset: null,
        };
      else if (path.endsWith("/config/validate")) {
        status = 422;
        value = { detail: "INVALID_TEST_CONFIG" };
      }
      return send();
    }
    if (path === "/api/mtf/bootstrap") value = fixture.bootstrap;
    else if (path === "/api/mtf/watchlist")
      value = {
        items: ["BTC_USDT", "LTC_USDT"].map((symbol) => ({
          symbol,
          current_price: 100,
          mtf: null,
        })),
        limited: false,
      };
    else if (path === "/api/mtf/chart")
      value = { ...fixture.chart, symbol: url.searchParams.get("symbol") };
    else if (path === "/api/mtf/history")
      value = { items: [], next_cursor: null };
    else if (path === "/api/mtf/report") value = { groups: [] };
    else if (path === "/api/mtf/stream-url") {
      status = 503;
      value = { detail: "Local fixture has no stream" };
    }
    return send();
  });
  try {
    await page.goto(base + "/grafico-mtf", { waitUntil: "domcontentloaded" });
    await page
      .locator(".mtf-chart-wrap canvas")
      .first()
      .waitFor({ timeout: 30000 });
    assert.equal(
      reads.length,
      0,
      "Closed research panel must not fetch or schedule",
    );
    const canvas = await page
      .locator(".mtf-chart-wrap canvas")
      .first()
      .elementHandle();
    await page
      .getByRole("button", { name: "Formações gráficas", exact: true })
      .click();
    const panel = page.getByRole("region", {
      name: "Pesquisa de formações gráficas",
    });
    await panel
      .getByText("Não calibrada", { exact: true })
      .waitFor({ timeout: 15000 });
    assert.equal(
      await canvas.evaluate((el) => el.isConnected),
      true,
      "Opening research must not recreate chart",
    );
    assert.equal(
      await panel.locator(".mtf-pattern-probability").innerText(),
      "—",
    );
    await panel
      .getByRole("button", { name: "Ver exemplos históricos" })
      .click();
    await panel.locator("figure").first().waitFor();
    await panel.getByRole("button", { name: "Configurar estudo" }).click();
    await panel.getByLabel("Configuração do estudo JSON").fill("{}");
    assert.equal(
      await panel
        .getByRole("button", { name: "Salvar configuração validada" })
        .isDisabled(),
      true,
    );
    await panel.getByRole("button", { name: "Configurar estudo" }).click();
    await page
      .getByRole("button", { name: "Alternar tema do ambiente MTF" })
      .click();
    await page
      .getByRole("button", { name: "Alternar tema do ambiente MTF" })
      .click();
    await page.locator(".mtf-asset").filter({ hasText: "LTC/USDT" }).click();
    await page.locator(".mtf-asset").filter({ hasText: "BTC/USDT" }).click();
    await panel
      .getByText("Não calibrada", { exact: true })
      .waitFor({ timeout: 15000 });
    assert.equal(
      await page.locator(".mtf-asset.selected strong").innerText(),
      "BTC/USDT",
    );
    expiry = true;
    await panel
      .getByRole("button", { name: "Atualizar pesquisa", exact: true })
      .click();
    await panel.getByText("64%", { exact: true }).waitFor({ timeout: 15000 });
    await panel
      .getByText("Leitura vencida", { exact: true })
      .waitFor({ timeout: 10000 });
    assert.equal(
      await panel.locator(".mtf-pattern-probability").innerText(),
      "—",
    );
    expiry = false;
    pending = true;
    await panel
      .getByRole("button", { name: "Atualizar pesquisa", exact: true })
      .click();
    await panel
      .getByText("Processando pesquisa", { exact: true })
      .waitFor({ timeout: 15000 });
    await page
      .getByRole("button", { name: "Formações gráficas", exact: true })
      .click();
    const stopped = reads.length;
    await page.waitForTimeout(
      (fixture.study_bootstrap.config.processing.poll_seconds + 1) * 1000,
    );
    assert.equal(
      reads.length,
      stopped,
      "Closing panel cancels all research polling",
    );
    pending = false;
    await page
      .getByRole("button", { name: "Formações gráficas", exact: true })
      .click();
    await panel
      .getByText("Não calibrada", { exact: true })
      .waitFor({ timeout: 15000 });
    await panel.scrollIntoViewIfNeeded();
    await page.evaluate(() => {
      const el = document.createElement("div");
      el.textContent =
        "TESTE LOCAL · DADOS SINTÉTICOS · SEM MODELO REAL APROVADO";
      el.style.cssText =
        "position:fixed;top:0;left:0;z-index:99999;background:#713f12;color:#fff;padding:6px;font:12px sans-serif";
      document.body.appendChild(el);
    });
    await page.screenshot({ path: output.replace(/\.json$/, ".png") });
    assert.deepEqual(errors, []);
    const report = {
      status: "PASS",
      provenance: "SYNTHETIC_LOCAL_UI",
      checks: [
        "lazy loading",
        "base chart retained",
        "null uncalibrated probability",
        "historical examples",
        "invalid configuration",
        "theme switch",
        "rapid asset switch",
        "percentage expiry",
        "poll cancellation",
      ],
      errors,
      reads,
    };
    fs.writeFileSync(output, JSON.stringify(report, null, 2));
    console.log(
      JSON.stringify({ status: report.status, checks: report.checks, errors }),
    );
  } catch (e) {
    fs.writeFileSync(
      output,
      JSON.stringify(
        {
          status: "FAIL",
          error: e.message,
          errors,
          body: await page.locator("body").innerText(),
          reads,
        },
        null,
        2,
      ),
    );
    await page.screenshot({ path: output.replace(/\.json$/, ".png") });
    throw e;
  } finally {
    await browser.close();
  }
})();
