# Gmail OAuth2 Setup — AR Checker Email Notifications

One-time setup to allow the AR Checker to send summary emails from
`CHANGE_ME@example.com` via the Gmail API.

> **Skip this if you already completed setup for the Monthly Invoicing project.**
> The AR Checker reuses `credentials.json` from that project automatically.
> It looks for it at: `..\Monthly Invoicing\scripts\credentials.json`
>
> If that file exists, no further setup is needed — the AR Checker will prompt
> for Gmail consent on the first email run and cache its own token in
> `scripts\token_ar.json`.

---

## When You Need This Guide

- The Monthly Invoicing project is not set up on this machine, **or**
- You want a separate GCP OAuth2 app for the AR Checker, **or**
- You're setting up from scratch

---

## Step 1 — Create or Reuse a Google Cloud Project

If you already have a GCP project from the Monthly Invoicing setup, you can
add the Gmail API to it and create a second set of credentials. Otherwise:

1. Go to [console.cloud.google.com](https://console.cloud.google.com)
2. Sign in with **CHANGE_ME@example.com**
3. Click the project dropdown → **New Project**
4. Name it: `your-gcp-project-id-tools`
5. Click **Create**

---

## Step 2 — Enable the Gmail API

1. Go to **APIs & Services → Library**
2. Search **Gmail API** → click it → **Enable**

---

## Step 3 — Configure the OAuth Consent Screen

1. Go to **APIs & Services → OAuth consent screen**
2. Choose **Internal** (Google Workspace account — recommended)
   - If unavailable, choose **External** and add your email as a test user
3. Fill in:
   - **App name**: `AR Checker`
   - **User support email**: `CHANGE_ME@example.com`
   - **Developer contact**: `CHANGE_ME@example.com`
4. **Scopes** page → **Add or Remove Scopes** → add:
   ```
   https://mail.google.com/
   ```
   (Full Gmail access — needed for creating drafts and sending)
5. Save and Continue through the remaining screens

---

## Step 4 — Create OAuth2 Credentials

1. Go to **APIs & Services → Credentials**
2. Click **+ Create Credentials → OAuth client ID**
3. Application type: **Desktop app**
4. Name: `AR Checker Desktop`
5. Click **Create** → **Download JSON**
6. Rename the downloaded file to `credentials.json`
7. Place it in the `scripts\` folder:

   ```
   AR Checker\
   └── scripts\
       ├── credentials.json    ← place it here
       ├── run_ar_check.py
       └── ...
   ```

   > ⚠️ Never commit `credentials.json` or `token_ar.json` to version control.

---

## Step 5 — First-Time Authentication

The browser consent screen opens automatically on the first email run:

```powershell
cd "/path/to/ar-checker"
python scripts\run_ar_check.py --report-only   # generates report + triggers email auth
```

A browser window opens → sign in as `CHANGE_ME@example.com` → click **Allow**.

The token is cached in `scripts\token_ar.json`. All future runs use this
cached token silently — no browser needed.

---

## Token Management

| Action | Command |
|--------|---------|
| Force re-authentication | `del scripts\token_ar.json` then re-run |
| Send immediately (not draft) | Add `--send` flag |
| Skip email entirely | Add `--no-email` flag |

The refresh token auto-renews on each use. It only expires if unused for >6 months
or if access is revoked in Google Account settings.

---

## Troubleshooting

| Problem | Solution |
|---------|---------|
| "credentials.json not found" | Complete steps 1–4 above; place file in `scripts\` |
| "Access blocked" | Ensure OAuth consent screen is saved and Gmail API is enabled |
| Token errors | Delete `token_ar.json` and re-run to re-authenticate |
| "This app isn't verified" | Click **Advanced** → **Go to AR Checker (unsafe)** — safe for internal use |
| Emails land in wrong account | Confirm you authenticated as `CHANGE_ME@example.com`, not `@gmail.com` |
| Draft not appearing in Gmail | Check `from_email` in ar-config.json matches your authenticated account |
