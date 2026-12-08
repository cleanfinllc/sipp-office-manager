# Security Policy

## Reporting a vulnerability

**Please do not open a public issue for a security problem.**

Report it privately through GitHub:
**Security → Report a vulnerability** on
[cleanfinllc/sipp-office-manager](https://github.com/cleanfinllc/sipp-office-manager/security/advisories/new).
Please include:

- the affected file, endpoint or agent;
- steps to reproduce, or a proof of concept;
- the impact as you understand it.

We aim to acknowledge a report within 3 business days and to agree a disclosure
date with you once a fix is ready.

## Supported versions

Security fixes go to the `main` branch. No older release lines are maintained.

## Scope notes for deployers

This platform handles bank, invoicing and mailbox credentials. When you deploy
it:

- keep `config/local/`, `credentials/` and `.env*` out of version control and
  out of images (`core/build_context.py` refuses a build context that holds a
  credential);
- put the dashboard behind an identity-aware proxy or `DASHBOARD_REQUIRE_AUTH=1`;
- use a service account with least privilege for unattended jobs.
