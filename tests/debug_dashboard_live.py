"""
Closed-loop dashboard debug.

Captures EVERYTHING:
- All console messages (log, info, warn, error)
- All HTTP responses (every URL)
- JS state via page.evaluate (typeof switchTab, etc.)
- DOM state at multiple checkpoints
- Manual loadAgents() trigger to test API path

Run:
  cd /path/to/sipp-office-manager
  python tests/debug_dashboard_live.py
"""
from __future__ import annotations
import sys
import time
from playwright.sync_api import sync_playwright

BASE_URL = "http://localhost:5050"


def _safe(s: str, n: int = 200) -> str:
    return (s or "")[:n].encode("ascii", errors="replace").decode("ascii")


def main():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=False, slow_mo=200)
        ctx = b.new_context()
        page = ctx.new_page()

        all_console: list[str] = []
        all_responses: list[tuple[int, str]] = []
        all_requests: list[str] = []
        page_errors: list[str] = []

        page.on("console", lambda m: all_console.append(f"[{m.type}] {m.text}"))
        page.on("pageerror", lambda e: page_errors.append(f"PAGE ERROR: {e}"))
        page.on("response", lambda r: all_responses.append((r.status, r.url)))
        page.on("request", lambda req: all_requests.append(req.url))

        print("=" * 70)
        print("STEP 1: Navigate to dashboard")
        print("=" * 70)
        page.goto(BASE_URL)
        page.wait_for_load_state("domcontentloaded")
        print(f"  DOM loaded. Console so far: {len(all_console)}")
        print(f"  Requests so far: {len(all_requests)}")

        print("\n" + "=" * 70)
        print("STEP 2: Wait 5s for async fetch() calls in loadAll()")
        print("=" * 70)
        time.sleep(5)

        print("\n" + "=" * 70)
        print("STEP 3: ALL console messages")
        print("=" * 70)
        if not all_console:
            print("  (none)")
        for line in all_console:
            print(f"  {_safe(line, 300)}")

        print("\n" + "=" * 70)
        print("STEP 4: ALL page errors (uncaught JS exceptions)")
        print("=" * 70)
        if not page_errors:
            print("  (none)")
        for line in page_errors:
            print(f"  {_safe(line, 300)}")

        print("\n" + "=" * 70)
        print("STEP 5: ALL HTTP responses")
        print("=" * 70)
        for status, url in all_responses:
            short = url.replace(BASE_URL, "")
            flag = " *FAIL*" if status >= 400 else ""
            print(f"  {status}  {short}{flag}")

        print("\n" + "=" * 70)
        print("STEP 6: ALL requests (was the API even called?)")
        print("=" * 70)
        api_requests = [u for u in all_requests if "/api/" in u]
        print(f"  API requests: {len(api_requests)}")
        for u in api_requests:
            print(f"    {u.replace(BASE_URL, '')}")
        print(f"  Total requests: {len(all_requests)}")
        for u in all_requests[:20]:
            print(f"    {u.replace(BASE_URL, '')}")

        print("\n" + "=" * 70)
        print("STEP 7: JS state in page (typeof checks)")
        print("=" * 70)
        js_state = page.evaluate(
            """() => ({
                switchTab: typeof switchTab,
                loadAll: typeof loadAll,
                loadAgents: typeof loadAgents,
                loadStats: typeof loadStats,
                AGENT_RUN_CONFIGS_JS: typeof AGENT_RUN_CONFIGS_JS,
                STATUS_ICON: typeof STATUS_ICON,
                NO_RUN_AGENTS: typeof NO_RUN_AGENTS,
                fmtLocal: typeof fmtLocal,
                _agentsCache: typeof window._agentsCache,
                agentsCacheLen: window._agentsCache ? Object.keys(window._agentsCache).length : null,
            })"""
        )
        for k, v in js_state.items():
            print(f"  {k}: {v}")

        print("\n" + "=" * 70)
        print("STEP 8: DOM state of #agent-grid")
        print("=" * 70)
        agent_grid = page.evaluate(
            """() => {
                const el = document.getElementById('agent-grid');
                return {
                    exists: !!el,
                    innerHTML: el ? el.innerHTML.substring(0, 500) : null,
                    childCount: el ? el.children.length : 0,
                };
            }"""
        )
        for k, v in agent_grid.items():
            print(f"  {k}: {_safe(str(v), 600)}")

        print("\n" + "=" * 70)
        print("STEP 9: Manually call loadAgents() from page console")
        print("=" * 70)
        manual = page.evaluate(
            """async () => {
                try {
                    if (typeof loadAgents !== 'function') {
                        return {error: 'loadAgents is not a function'};
                    }
                    const t0 = Date.now();
                    await loadAgents();
                    const dt = Date.now() - t0;
                    const grid = document.getElementById('agent-grid');
                    return {
                        ok: true,
                        ms: dt,
                        gridLen: grid ? grid.innerHTML.length : -1,
                        gridChildren: grid ? grid.children.length : -1,
                        cachedKeys: window._agentsCache ? Object.keys(window._agentsCache) : null,
                    };
                } catch(e) {
                    return {error: String(e), stack: e.stack};
                }
            }"""
        )
        for k, v in manual.items():
            print(f"  {k}: {_safe(str(v), 600)}")

        print("\n" + "=" * 70)
        print("STEP 10: Final DOM state of #agent-grid (after manual loadAgents)")
        print("=" * 70)
        final = page.evaluate(
            """() => {
                const el = document.getElementById('agent-grid');
                return {
                    innerHTML: el ? el.innerHTML.substring(0, 1000) : null,
                    children: el ? el.children.length : 0,
                };
            }"""
        )
        for k, v in final.items():
            print(f"  {k}: {_safe(str(v), 1200)}")

        print("\n" + "=" * 70)
        print("STEP 11: Final list of requests (did manual loadAgents trigger fetch?)")
        print("=" * 70)
        api_after = [u for u in all_requests if "/api/" in u]
        print(f"  API requests now: {len(api_after)}")
        for u in api_after:
            print(f"    {u.replace(BASE_URL, '')}")

        # Final summary
        print("\n" + "=" * 70)
        print("FINAL SUMMARY")
        print("=" * 70)
        print(f"  Console messages:     {len(all_console)}")
        print(f"  Page errors:          {len(page_errors)}")
        print(f"  HTTP responses:       {len(all_responses)}")
        print(f"  Total requests:       {len(all_requests)}")
        print(f"  API requests:         {len(api_after)}")
        print(f"  switchTab defined:    {js_state.get('switchTab')}")
        print(f"  loadAll defined:      {js_state.get('loadAll')}")
        print(f"  Manual loadAgents:    {manual.get('ok', manual.get('error', '?'))}")
        print(f"  Final grid children:  {final.get('children')}")

        time.sleep(2)
        ctx.close()
        b.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\n!!! Debug script crashed: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        sys.exit(1)
