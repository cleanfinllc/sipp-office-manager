# Contributing

Thank you for helping. Contributions are accepted under the project's
[MIT License](LICENSE). By opening a pull request you agree that your
contribution may be distributed under it.

## Before you start

- Read [CLAUDE.md](CLAUDE.md). It holds the repository's hard rules, and
  [docs/README.md](docs/README.md) maps the architecture.
- Open an issue before a large change, so the design can be agreed first.

## Rules that a pull request must follow

1. **No tenant data in a tracked file.** Real company, LLC, site, vendor and
   contact names, domains, project IDs and account numbers live only in
   `config/local/` (gitignored). Tests, docs and comments use synthetic names
   (Pine Hollow, Fairhaven, Maplewood, Acme …).
   `tests/unit/test_no_tenant_data_in_tracked_files.py` enforces this wherever
   tenant config exists.
2. **Never open a config path directly.** Use `core.config_loader.get_config()`
   or `config_path()`. The tracked copies hold only `CHANGE_ME` placeholders.
3. **No secrets.** Credentials go in `credentials/`, `.env.local` or a cloud
   secret manager. `scripts/local-ci.sh` runs gitleaks.
4. **Prompts live in `config/prompts/`**, never inline in Python.
5. **Tests ship with the change.** Pin the behaviour you fixed, and assert on
   what a user sees, not on how the code was written.

## Running the checks

```bash
python3 -m pytest tests/unit/ tests/compliance/ -q   # no external services
python3 -m ruff check .
bash scripts/local-ci.sh                             # the full local CI
```

The integration, browser and cloud suites need services. See the Testing
section of [CLAUDE.md](CLAUDE.md).

## Pull requests

- One topic per pull request, with a description of the problem and the fix.
- Keep commits focused. Do not reformat unrelated code.
- Be kind in review. See the [Code of Conduct](CODE_OF_CONDUCT.md).
