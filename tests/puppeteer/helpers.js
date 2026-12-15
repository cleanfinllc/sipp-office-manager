/**
 * helpers.js — Shared utilities for SIPP Puppeteer E2E tests.
 */
const puppeteer = require('puppeteer');
const fs = require('fs');
const path = require('path');

const CONFIG = {
  baseUrl: process.env.SIPP_BASE_URL || 'http://localhost:5050',
  apiKey: process.env.SIPP_API_KEY || 'test-api-key-local',
  headless: process.env.HEADLESS !== 'false',
  timeout: 30000,
  screenshotDir: path.join(__dirname, '..', 'screenshots'),
};

let browser = null;
let page = null;

async function initBrowser() {
  const launchOpts = {
    headless: CONFIG.headless ? 'new' : false,
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-dev-shm-usage',
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      '--window-size=1920,1080',
    ],
    defaultViewport: { width: 1920, height: 1080 },
  };

  // If CHROME_PATH is set explicitly, use it; otherwise puppeteer's bundled Chromium
  if (process.env.CHROME_PATH) {
    launchOpts.executablePath = process.env.CHROME_PATH;
  }

  browser = await puppeteer.launch(launchOpts);
  page = await browser.newPage();
  await page.setExtraHTTPHeaders({ 'X-API-Key': CONFIG.apiKey });
  return { browser, page };
}

async function closeBrowser() {
  if (browser) await browser.close();
}

async function screenshot(name) {
  if (!fs.existsSync(CONFIG.screenshotDir)) {
    fs.mkdirSync(CONFIG.screenshotDir, { recursive: true });
  }
  const file = path.join(CONFIG.screenshotDir, `${name}.png`);
  await page.screenshot({ path: file, fullPage: true });
  return file;
}

async function waitFor(selector, timeout = CONFIG.timeout) {
  await page.waitForSelector(selector, { timeout });
}

// Is the panel for this data-tab value actually on screen?
// switchTab() toggles panels by inline display and marks the nav item .active;
// panel ids are prefixed ("om-console" -> "#tab-om-console").
async function isTabActive(tabKey) {
  return page.evaluate((key) => {
    const panel = document.getElementById(`tab-${key}`) || document.getElementById(key);
    const shown = !!panel && getComputedStyle(panel).display !== 'none';
    const nav = document.querySelector(`.nav-item[data-tab="${key}"]`);
    return shown || !!(nav && nav.classList.contains('active'));
  }, tabKey);
}

async function clickTab(tabName) {
  // Resolve the nav control: exact data-tab value, else matching label text.
  const controls = await page.$$('[data-tab]');
  let target = null;
  for (const el of controls) {
    const info = await el.evaluate(e => ({
      key: e.getAttribute('data-tab'),
      text: (e.textContent || '').trim(),
    }));
    if (info.key === tabName || info.text === tabName || info.text.includes(tabName)) {
      target = { el, key: info.key };
      break;
    }
  }
  if (!target) throw new Error(`Tab "${tabName}" not found`);

  await target.el.click().catch(() => {});
  await sleep(600);

  // A click that lands on a covered/offscreen control silently does nothing,
  // which used to leave every downstream assertion running against the previous
  // panel. Verify the switch, and drive it directly if the click didn't take.
  if (!await isTabActive(target.key)) {
    await page.evaluate((key) => {
      if (typeof switchTab === 'function') switchTab(key);
    }, target.key);
    await sleep(600);
  }
  if (!await isTabActive(target.key)) {
    throw new Error(`Tab "${tabName}" (${target.key}) did not activate`);
  }
  // Panels load their data async after activation.
  await sleep(1200);
}

// Finance sub-tabs use data-fin-sub (not data-tab), so clickTab can't reach
// them. Drive switchFinanceSubTab() directly and verify #fin-sub-content leaves
// its "Loading…" state.
async function clickFinSubTab(sub) {
  const clicked = await page.evaluate((key) => {
    const btn = document.querySelector(`[data-fin-sub="${key}"]`);
    if (!btn) return false;
    if (typeof switchFinanceSubTab === 'function') switchFinanceSubTab(key);
    else btn.click();
    return true;
  }, sub);
  if (!clicked) throw new Error(`Finance sub-tab "${sub}" not found`);
  await sleep(1200);
  const text = await page.$eval('#fin-sub-content', el => el.textContent.trim());
  if (text.includes('Loading…')) {
    throw new Error(`Finance sub-tab "${sub}" still in Loading… state`);
  }
}

async function getInnerText(selector) {
  await waitFor(selector);
  return page.$eval(selector, el => el.textContent.trim());
}

async function isElementVisible(selector) {
  const el = await page.$(selector);
  if (!el) return false;
  const box = await el.boundingBox();
  return box !== null && box.width > 0;
}

async function apiLogin() {
  await page.goto(`${CONFIG.baseUrl}/api/auth/login`, { waitUntil: 'networkidle2' });
  await page.evaluate(async (apiKey) => {
    await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: apiKey }),
    });
  }, CONFIG.apiKey);
}

// ── Sleep helper (replaces removed page.waitForTimeout) ─────────────────────
async function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

// ── Test runner ──────────────────────────────────────────────────────────────
const results = { passed: 0, failed: 0, errors: [], skipped: 0 };

// Thrown by skipTest() — a test that needs data the stack legitimately may not
// have (empty test DB) reports as skipped instead of failed.
class SkippedTest extends Error {}

function skipTest(reason) {
  throw new SkippedTest(reason);
}

async function runTest(name, fn) {
  try {
    await fn();
    results.passed++;
    console.log(`  ✅ ${name}`);
  } catch (err) {
    if (err instanceof SkippedTest) {
      results.skipped++;
      console.log(`  ⏭️  ${name} (skipped — ${err.message})`);
      return;
    }
    results.failed++;
    results.errors.push({ name, error: err.message });
    console.log(`  ❌ ${name}: ${err.message}`);
    try { await screenshot(`fail-${name.replace(/\s+/g, '-').toLowerCase()}`); } catch (_) {}
  }
}

function printResults() {
  const { passed, failed, skipped, errors } = results;
  console.log(`\n${'='.repeat(60)}`);
  console.log(` PUPPETEER RESULTS: ${passed} passed, ${failed} failed, ${skipped} skipped`);
  console.log(`${'='.repeat(60)}`);
  if (errors.length) {
    console.log('\nFailed:');
    errors.forEach(e => console.log(`  • ${e.name}: ${e.error}`));
  }
  return failed === 0;
}

module.exports = {
  CONFIG, initBrowser, closeBrowser, screenshot, waitFor,
  clickTab, clickFinSubTab, isTabActive, getInnerText, isElementVisible, apiLogin,
  sleep, runTest, skipTest, printResults, results,
  get browser() { return browser; },
  get page() { return page; },
};
