"""Part B — the top-bar ↻ Refresh must refresh what is ON SCREEN.

Invoice #231 was `filed` in the database, the operator pressed the blue
↻ Refresh, and the row stayed on screen. Cloud Run logs showed the page polling
`/api/stats` every 30 s and no request to `/api/ap/invoices`: the button called
`loadAll()`, which reloads the header widgets and nothing of the page's data.

The dashboard has no JS unit harness, so the wiring is pinned at the source.
"""
from __future__ import annotations

import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[2]
        / "dashboard" / "templates" / "dashboard.html").read_text()


def test_the_top_bar_button_reaches_the_view_reload():
    assert 'onclick="refreshFromButton(this)"' in HTML
    assert "function reloadActiveView(" in HTML


def test_refresh_from_button_does_both_reloads():
    block = HTML[HTML.index("async function refreshFromButton"):]
    block = block[:block.index("\n}")]
    assert "await loadAll(btn, reloadActiveView)" in block, (
        "the header widgets reload, and loadAll awaits the view reload before "
        "showing ✓ Refreshed (plan Part B item 6)")
    load_all = HTML[HTML.index("async function loadAll(btn, reloadView)"):]
    load_all = load_all[:load_all.index("\n}")]
    assert load_all.index("await reloadView()") < load_all.index("✓ Refreshed"), (
        "the tick must come after the view reload resolves")


def test_the_button_no_longer_calls_load_all_alone():
    assert 'onclick="loadAll(this)"' not in HTML, (
        "loadAll alone reloads only the header widgets — that is the bug the "
        "operator hit when a filed row stayed on screen"
    )


def test_the_30s_poll_does_not_reload_the_view():
    """The poll must stay header-only. A page reload every 30 s would flash the
    table, lose in-progress edits, and walk Google Drive uncached each tick."""
    assert "setInterval(() => loadAll(), 30000)" in HTML
    assert "setInterval(() => refreshFromButton" not in HTML


def test_the_sub_tab_is_found_by_data_attribute_not_the_shared_class():
    """`.ap-sub-btn` is reused by seven sub-navs and each keeps its own
    `.active` button while hidden, so a class query always returns AP Invoices
    regardless of which page is visible."""
    assert "'.ap-sub-btn.active'" not in HTML
    assert "[data-' + attr + '].active" in HTML


def test_every_sub_tab_switcher_is_mapped():
    """A page wired into switchTab but missing from the map would Refresh as a
    silent no-op."""
    switchers = set(re.findall(r"function (switch\w+SubTab)\(", HTML))
    mapped_src = HTML[HTML.index("const _TAB_SUBVIEW"):HTML.index("const _TAB_LOADER")]
    mapped = set(re.findall(r"(switch\w+SubTab)\b", mapped_src))
    assert switchers, "the derivation found no sub-tab switchers"
    assert switchers <= mapped, f"not mapped: {sorted(switchers - mapped)}"


def test_the_map_covers_the_pages_switch_tab_dispatches():
    """Every tab switchTab loads must also be reachable from the map."""
    dispatch = HTML[HTML.index("function switchTab(name)"):HTML.index("function switchAdminSubTab")]
    loaders = set(re.findall(r"(load[A-Z]\w+)\(", dispatch))
    mapped_src = HTML[HTML.index("const _TAB_LOADER"):HTML.index("function _activeSubTab")]
    mapped = set(re.findall(r"(load[A-Z]\w+)\b", mapped_src))
    # loadAll covers the overview widgets itself.
    missing = loaders - mapped - {"loadRunConfigs", "loadStats", "loadAgents", "loadOllama", "loadSystem"}
    assert not missing, f"these tab loaders are not reachable from reloadActiveView: {sorted(missing)}"
