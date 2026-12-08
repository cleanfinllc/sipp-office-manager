# Google Cloud OAuth2 Setup for CHANGE_ME@example.com

This guide sets up the OAuth2 credentials that `1_download_uptime_report.py` needs
to access Gmail at `CHANGE_ME@example.com`.

You only need to do this **once**. After the first run, a token is cached locally.

---

## Step 1 — Create a Google Cloud Project

1. Go to [https://console.cloud.google.com](https://console.cloud.google.com)
2. Sign in with **CHANGE_ME@example.com**
3. Click the project dropdown (top left) → **New Project**
4. Name it: `your-invoicing` (or similar)
5. Click **Create** and wait ~30 seconds

---

## Step 2 — Enable the Gmail API

1. In the left sidebar, go to **APIs & Services → Library**
2. Search for **Gmail API**
3. Click **Gmail API** → **Enable**

---

## Step 3 — Configure the OAuth Consent Screen

1. Go to **APIs & Services → OAuth consent screen**
2. Choose **Internal** (since this is a Workspace account — recommended)
   - If "Internal" is unavailable, choose **External** and add your email as a test user
3. Fill in:
   - **App name**: `Invoicing`
   - **User support email**: `CHANGE_ME@example.com`
   - **Developer contact email**: `CHANGE_ME@example.com`
4. Click **Save and Continue**
5. On the **Scopes** screen, click **Add or Remove Scopes**
   - Add: `https://www.googleapis.com/auth/gmail.readonly`
6. Click **Save and Continue** through the remaining screens

---

## Step 4 — Create OAuth2 Credentials

1. Go to **APIs & Services → Credentials**
2. Click **+ Create Credentials → OAuth client ID**
3. Application type: **Desktop app**
4. Name: `Invoicing Desktop`
5. Click **Create**
6. In the popup, click **Download JSON**
7. Rename the downloaded file to `credentials.json`
8. Place it in the `scripts/` folder (same folder as the Python scripts)

   ```
   Monthly Invoicing/
   └── scripts/
       ├── credentials.json        ← place it here
       ├── 1_download_uptime_report.py
       └── 2_process_uptime_report.py
   ```

   > ⚠️ **SECURITY**: Never commit `credentials.json` or `token.json` to Git.
   > Add both to your `.gitignore`.

---

## Step 5 — First-Time Authentication

Run the downloader script for the first time:

```bash
cd "Monthly Invoicing/scripts"
pip install google-auth google-auth-oauthlib google-auth-httplib2 \
            google-api-python-client python-dateutil pandas openpyxl
python 1_download_uptime_report.py
```

A browser window will open asking you to sign in with `CHANGE_ME@example.com`
and grant read access to Gmail. After you click **Allow**:
- A `token.json` file is saved in the `scripts/` folder
- The script proceeds to search for and download the report

**Subsequent runs** use the cached token automatically — no browser needed.
The token auto-refreshes when it expires (every ~1 hour).

---

## Troubleshooting

| Problem | Solution |
|---|---|
| "Access blocked: This app's request is invalid" | Make sure the OAuth consent screen is saved and the Gmail API is enabled |
| "redirect_uri_mismatch" | Use Desktop app type, not Web application |
| "No report found" | Check `REPORT_SUBJECT_KEYWORDS` in the script matches the actual email subject |
| Token expired errors | Delete `token.json` and re-run to re-authenticate |
| "This app isn't verified" | Click "Advanced" → "Go to Invoicing (unsafe)" — safe for internal use |

---

## Security Notes

- `credentials.json` — your app's identity (like a password). Keep it private.
- `token.json` — your personal access token. Keep it private.
- The script uses **read-only** Gmail access (`gmail.readonly`). It cannot send, delete, or modify any email.
- Token files are stored locally only. They are never transmitted anywhere.
