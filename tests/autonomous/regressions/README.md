# Autonomous regressions

Deterministic pytest replays of **confirmed** defects found by the autonomous
harness. One test per finding, named for the defect. This directory is what
makes the work compound: an agentic session disappears when the agent stops, a
regression test does not.

## Rules (from docs/internal/CLINE_PROMPT_AUTONOMOUS_TEST.md, Phase 5)

- **One pytest-playwright test per finding.** Locators come from
  `browser_generate_locator` during the session (dashboard row action buttons
  carry no ids — `dashboard/templates/dashboard.html:3106-3147`), so the test
  asserts on the same elements the agent actually touched.
- **Reuse the cloud auth fixtures**: import from `tests/cloud_auth.py`, never
  redefine the IAP audience precedence.
- **Written failing-first**: verified RED against the unpatched revision,
  green after. A test that has never been red proves nothing.
- Marked `@pytest.mark.autonomous` and gated by
  `tests/capabilities.autonomous_regressions_reason()`.
- **Expectations derive from `config_loader.get_config()`**, never a tenant
  literal — the suite stays valid against both a real tenant and the sanitised
  template.

`test_sample_splash_dismiss.py` is the template — copy it, name the file for
the defect, replace the locators with the session's captured ones.
