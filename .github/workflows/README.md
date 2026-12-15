# CI lives on the machine, not here

**There are deliberately no workflow files in this directory.** Do not add one.

GitHub Actions is billed per minute on a private repository, and this repo's
`CI` workflow was already `disabled_manually` on 2026-08-23 — its jobs had begun
aborting in ~4 seconds with:

```
The job was not started because recent account payments have failed or your
spending limit needs to be increased.
```

Rather than pay to run these checks on a GitHub runner, they run here:

```bash
bash scripts/local-ci.sh          # every phase
bash scripts/local-ci.sh --fast   # lint + secrets + config
```

The five former jobs map one-to-one onto phases of that script:

| Former GitHub job | Local phase |
|---|---|
| `ci.yml` → `test` (ap-checker) | `tests` |
| `ci.yml` → `test` (provider abstraction) | `providers` |
| `ci.yml` → `test` (Pulumi AST syntax) | `pulumi-syntax` |
| `ci.yml` → `test` (W12 AWS guards) | `aws-guards` |
| `ci.yml` → `lint` | `lint` |
| `ci.yml` → `security-audit` | `audit` |
| `secret-scan.yml` → `gitleaks` | `secrets` |
| `secret-scan.yml` → `config-validation` | `config` |

`tests/test_no_github_ci.py` enforces both halves of this: that no workflow file
reappears here (which would silently restart billing), and that every phase the
former jobs performed still exists in `scripts/local-ci.sh`.

To make the checks actually block a bad push, install the hooks once per clone:

```bash
bash scripts/install-git-hooks.sh
```