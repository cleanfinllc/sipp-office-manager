/**
 * test-geo-clustering.js — Puppeteer E2E tests for the Inverter Matrix Geo Cluster toggle.
 *
 * Tests:
 *  1. Dashboard loads and Inverter Matrix tab is accessible
 *  2. "Geo Clusters" toggle button is visible
 *  3. Clicking toggle switches to geo cluster view
 *  4. Cluster cards are rendered with expected data
 *  5. Toggling back returns to state view
 */

const {
  initBrowser, closeBrowser, screenshot, waitFor,
  clickTab, isElementVisible, apiLogin, sleep, runTest, printResults,
  CONFIG,
} = require('./helpers');

async function main() {
  const { browser, page } = await initBrowser();

  try {
    // Capture page JS errors for debugging
    const pageErrors = [];
    page.on('pageerror', err => {
      pageErrors.push(`pageerror: ${err.message}\nStack: ${err.stack || 'no stack'}`);
    });
    page.on('console', msg => {
      if (msg.type() === 'error') pageErrors.push(`console.error: ${msg.text()}`);
    });

    // ── Login ──
    await runTest('login to dashboard', async () => {
      await apiLogin();
      await page.goto(CONFIG.baseUrl, { waitUntil: 'networkidle2' });
      await waitFor('body');
    });

    // ── Navigate to Inverter Matrix tab ──
    await runTest('navigate to Inverter Matrix tab', async () => {
      await clickTab('Inverter Matrix');
      await sleep(1000);
      await screenshot('geo-01-inverter-matrix-tab');
    });

    // ── Verify toggle button exists ──
    await runTest('geo clusters toggle button exists in DOM', async () => {
      // Scroll the Inverter Matrix section into view first
      await page.evaluate(() => {
        const btn = document.querySelector('#inv-view-toggle');
        if (btn) btn.scrollIntoView({ block: 'center' });
      });
      await sleep(500);

      const btn = await page.$('#inv-view-toggle');
      if (!btn) throw new Error('Toggle button #inv-view-toggle not found');
      const text = await btn.evaluate(el => el.textContent.trim());
      if (!text.includes('Geo Clusters')) {
        throw new Error(`Expected button text to include "Geo Clusters", got "${text}"`);
      }
      await screenshot('geo-01b-toggle-button');
    });

    // ── Click toggle to switch to geo cluster view ──
    await runTest('click toggle switches to geo cluster view', async () => {
      // Remove splash overlay if still present
      await page.evaluate(() => {
        const splash = document.getElementById('splash');
        if (splash) splash.remove();
      });
      // Print page JS errors for debugging
      if (pageErrors.length > 0) {
        console.log('PAGE JS ERRORS:', pageErrors.slice(0, 10).join('\n'));
      }
      // Get detailed syntax error info
      const syntaxErrors = pageErrors.filter(e => e.includes('Invalid or unexpected token') || e.includes('SyntaxError'));
      if (syntaxErrors.length > 0) {
        console.log('SYNTAX ERRORS:', syntaxErrors);
      }
      // Check if toggleInverterView exists in global scope
      const fnCheck = await page.evaluate(() => typeof window.toggleInverterView);
      console.log('toggleInverterView type:', fnCheck);
      // Call the compiled onclick handler directly (not eval, not window.fn)
      await page.$eval('#inv-view-toggle', el => el.onclick());
      await sleep(2500); // wait for fetch + render
      await screenshot('geo-02-cluster-view');

      // Verify button text changed to "State View"
      const btnText = await page.$eval('#inv-view-toggle', el => el.textContent.trim());
      if (!btnText.includes('State View')) {
        throw new Error(`Expected button to show "State View" after toggle, got "${btnText}"`);
      }
    });

    // ── Verify cluster cards rendered ──
    await runTest('cluster cards are rendered', async () => {
      // The loadGeoClusterView function creates elements inside #inv-states
      const cards = await page.$$('#inv-states .cluster-card, #inv-states [data-cluster-id]');
      if (cards.length === 0) {
        // Check if any cluster content was rendered at all
        const content = await page.$eval('#inv-states', el => el.innerHTML);
        if (content.includes('No geo cluster data')) {
          throw new Error('Dashboard shows "No geo cluster data" — check /api/geo-clusters response');
        }
        if (content.includes('Loading geo clusters')) {
          throw new Error('Cluster view still loading after 2s timeout');
        }
        // Even without .cluster-card class, check for any rendered cluster info
        if (!content.includes('Cluster') && !content.includes('Isolated')) {
          throw new Error('No cluster cards or cluster-related content found in #inv-states');
        }
      }
    });

    // ── Verify /api/geo-clusters endpoint returns data ──
    await runTest('/api/geo-clusters API returns valid data', async () => {
      const resp = await page.evaluate(async () => {
        const r = await fetch('/api/geo-clusters');
        return { status: r.status, data: await r.json() };
      });
      if (resp.status !== 200) {
        throw new Error(`/api/geo-clusters returned status ${resp.status}`);
      }
      const data = resp.data;
      if (!data.clusters || !Array.isArray(data.clusters)) {
        throw new Error('Response missing "clusters" array');
      }
      if (data.clusters.length === 0) {
        throw new Error('No clusters returned from API');
      }
      // Verify cluster structure
      const first = data.clusters[0];
      const required = ['cluster_id', 'label', 'site_count', 'sites'];
      for (const field of required) {
        if (!(field in first)) {
          throw new Error(`Cluster missing required field "${field}"`);
        }
      }
    });

    // ── Toggle back to state view ──
    await runTest('toggle back to state view', async () => {
      await page.$eval('#inv-view-toggle', el => el.onclick());
      await sleep(1500);
      await screenshot('geo-03-back-to-state-view');

      const btnText = await page.$eval('#inv-view-toggle', el => el.textContent.trim());
      if (!btnText.includes('Geo Clusters')) {
        throw new Error(`Expected button to show "Geo Clusters" after toggling back, got "${btnText}"`);
      }
    });

  } finally {
    await closeBrowser();
  }

  const ok = printResults();
  process.exit(ok ? 0 : 1);
}

main().catch(err => {
  console.error('Fatal:', err);
  process.exit(1);
});