# Gmail via Service Account (Domain-Wide Delegation)

Removes OAuth refresh tokens from the Gmail path entirely. The service account
signs a JWT and exchanges it for an access token on every run, impersonating a
mailbox in the Workspace domain — there is no refresh token, so nothing expires
after 7 days and nothing is revoked when someone changes their password.

**This is opt-in.** With no configuration, every agent keeps using OAuth tokens
exactly as before.

---

## Why

| | OAuth user token | Service account + DWD |
|---|---|---|
| Consent screen in Testing | refresh token dies after **7 days** | not applicable |
| Account password change | refresh token revoked | unaffected |
| 6 months unused | revoked | unaffected |
| Setup | browser consent per mailbox, repeated | one admin authorization |
| Needs | any Google account | Google **Workspace** domain + super-admin |

---

## One-time setup

### 1. Get the values the admin needs

```bash
python3 setup/check-gmail-delegation.py --admin
```

Prints the service account's **numeric client ID** (not the email) and the scope
string. The client ID comes from `credentials/sipp-runner-key.json`, or from
`GMAIL_SA_KEY_FILE` / `GOOGLE_APPLICATION_CREDENTIALS` if set.

### 2. Workspace super-admin authorizes it

In the Google Admin console (admin.google.com):

**Security → Access and data control → API controls → Manage Domain Wide
Delegation → Add new**

* **Client ID** — the numeric ID from step 1
* **OAuth scopes** — comma-separated, exactly as printed:

  ```
  https://mail.google.com/,https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/gmail.settings.basic
  ```

Scopes are matched by exact string. A trailing-slash mismatch on
`https://mail.google.com/` is the most common cause of `unauthorized_client`.

### `gmail.settings.basic` — needed only to WRITE filters

`scripts/gmail_intake.py` reconciles the server-side AR/AP filters, and that is
the one thing `https://mail.google.com/` does **not** cover.

Measured 2026-09-01, because read and write differ and the difference is not
documented anywhere obvious:

| Call | `mail.google.com` alone |
|---|---|
| `users.settings.filters.list` | **works** |
| `users.settings.filters.create` / `.delete` | **403 `insufficientPermissions`** |

So a successful audit is *not* evidence that the reconcile will run — the first
live attempt listed the filters happily and then 403'd on its first write. Add
the scope above to the existing delegation grant (keep the other two; the
console replaces the whole list). Nothing else in the platform needs it: the
sweep, the label writes and every agent use `gmail.modify`-level access, which
`mail.google.com` already covers.

Drive is included because the Drive storage provider uses the same delegation —
see **Drive** below. Drop it only if Gmail is all you need.

### 3. Enable it

In `config/local/tenant.json` (never the tracked template):

```json
{
  "gmail_auth": "service_account",
  "gmail_delegated_user": "ops@yourdomain.com"
}
```

If agents use different mailboxes, override per purpose — `om`, `ap`, `ar`,
`cash`, `invoicing`, `file-renamer`:

```json
{
  "gmail_auth": "service_account",
  "gmail_delegated_user": "ops@yourdomain.com",
  "gmail_delegated_users": {
    "ar": "billing@yourdomain.com",
    "invoicing": "invoices@yourdomain.com"
  }
}
```

Resolution order for the impersonated mailbox:
`gmail_delegated_users[purpose]` → `GMAIL_DELEGATED_USER` →
`gmail_delegated_user` → company-profile `gmail.from_email` → `admin_email`.

### 4. Drive

`drive_auth` controls the Drive storage provider and **defaults to whatever
`gmail_auth` is set to**, since one Admin console entry authorizes both scopes.
Pin it separately only if you want them to differ:

```json
{ "drive_auth": "oauth" }
```

Impersonation matters more for Drive than for Gmail: a *non-impersonating*
service account has no Drive storage quota and fails uploads with
`storageQuotaExceeded`. Impersonating a real user borrows that user's quota, so
uploads behave exactly as they did under an OAuth user token — which is why
`credentials/gdrive-token.json` is no longer needed.

### 5. Verify

```bash
python3 setup/check-gmail-delegation.py
```

Impersonates each mailbox and calls `users.getProfile`. Read-only — sends
nothing, writes nothing. Every line should read `[OK]`.

---

## Rollback

Set `"gmail_auth": "oauth"` (or delete the key) in `config/local/tenant.json`
and rebuild the dashboard. The OAuth code path is untouched by this feature, so
it resumes as soon as valid tokens are present.

Note that once delegation is live the `credentials/token-*.json` files stop
being read and can be retired (this deployment archived them under
`credentials/retired-oauth-<date>/`). To roll back you either restore that
folder or re-mint:

```bash
python3 setup/refresh-gmail-token.py --purpose om        # and ap/ar/cash/invoicing
python3 setup/auth-gdrive.py                             # gdrive-token.json
```

---

## Environment variables

| Variable | Purpose |
|---|---|
| `GMAIL_AUTH` | `service_account` or `oauth` — overrides tenant config, per process |
| `GMAIL_DELEGATED_USER` | Default mailbox to impersonate |
| `GMAIL_SA_KEY_FILE` | Service-account key path, checked before `GOOGLE_APPLICATION_CREDENTIALS` |
| `DRIVE_AUTH` | Pins Drive's mode independently of `GMAIL_AUTH` |

## Cloud deployments

A key **file** is required: only `service_account.Credentials` supports
`with_subject`, so an attached Cloud Run identity cannot impersonate a user
without going through the IAM Credentials API. Mount the key from Secret Manager
and point `GOOGLE_APPLICATION_CREDENTIALS` at it. Once delegation is on, the
`token-*` secrets are no longer read by the Gmail path.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `unauthorized_client` | Client ID not authorized, or the scope string doesn't match exactly |
| `invalid_grant` on impersonation | Mailbox doesn't exist in the domain, or isn't in the delegating org |
| Probe reaches the wrong address | A `gmail_delegated_users` override is pointing elsewhere |
| `no service-account key found` | Set `GMAIL_SA_KEY_FILE`, or place the key at `credentials/sipp-runner-key.json` |

`infra_check` is delegation-aware: when `gmail_auth=service_account` its Gmail
checks probe impersonation instead of inspecting token files, and warn if the
mailbox reached isn't the one configured.
