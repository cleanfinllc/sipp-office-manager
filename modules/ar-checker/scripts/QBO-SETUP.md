# QuickBooks Online API Setup — AR Checker

One-time setup guide to connect the AR Checker to your QuickBooks Online company.
After completing this guide, `2_scan_qbo.py` refreshes its token automatically on
every run — you never need to re-authorise unless you revoke access.

---

## What You'll Need

- Access to [developer.intuit.com](https://developer.intuit.com) (free account — sign in with your Intuit credentials)
- Your QBO **Realm ID** (visible in the QBO URL bar)
- About 10 minutes

---

## Step 1 — Find Your QBO Realm ID

1. Log in to [QuickBooks Online](https://app.qbo.intuit.com)
2. Look at the URL — it will contain something like:
   ```
   https://app.qbo.intuit.com/app/homepage?...realmId=1234567890123456
   ```
   The number after `realmId=` is your **Realm ID**. Write it down.

   Alternatively, the Realm ID appears after `/company/` in any QBO API URL.

---

## Step 2 — Create a Developer App

1. Go to [developer.intuit.com](https://developer.intuit.com) and sign in
2. Click **Dashboard** (top right)
3. Click **+ Create an app**
4. Select **QuickBooks Online and Payments**
5. Name your app: `AR Checker`
6. Select scope: **com.intuit.quickbooks.accounting**
7. Click **Create app**

---

## Step 3 — Configure the Redirect URI

1. In your app dashboard, click **Keys & OAuth** (left sidebar)
2. Under **Redirect URIs**, click **Add URI**
3. Enter exactly:
   ```
   https://www.CHANGE_ME.example.com
   ```
4. Click **Save**

   > This is where Intuit sends the auth code after you approve access.
   > The setup script reads it from the URL you paste back — the site doesn't
   > need to actually load anything.

---

## Step 4 — Copy Your Credentials

1. Still on the **Keys & OAuth** page, scroll to **Production Keys**
   (use Sandbox keys only for testing — they connect to a test company, not your real QBO data)
2. Copy your **Client ID** and **Client Secret**

   Keep these private — treat them like a password.

---

## Step 5 — Run the Setup Script

```powershell
cd "/path/to/ar-checker"
python scripts\setup_qbo_auth.py
```

The script will:
1. Ask for your **Client ID**, **Client Secret**, and **Realm ID**
2. Open your browser to the Intuit OAuth consent screen
3. After you click **Connect**, Intuit redirects to `https://www.CHANGE_ME.example.com`
   — the page may not load, and that's fine
4. Copy the **full URL** from the browser address bar and paste it into the terminal
5. The script exchanges the code for tokens and saves them to `qbo-creds.json`
6. It verifies the connection by calling the QBO company info API

On success, you'll see:
```
Connected to: CHANGE_ME LLC  (or your company name)
qbo-creds.json saved to: C:\...\AR Checker\qbo-creds.json
Setup complete. Run 2_scan_qbo.py to start pulling deposits.
```

---

## Step 6 — Verify the Connection

```powershell
python scripts\2_scan_qbo.py --list-accounts
```

This lists all active bank accounts in QBO. You should see all the LLC accounts.
Cross-check that the `AcctNum` values match the `account_number` fields in
`ar-config.json` (at least the last 4 digits must match for auto-mapping).

---

## Files Created

| File | Contents | Keep Secret? |
|------|----------|-------------|
| `qbo-creds.json` | Client ID, Client Secret, access token, refresh token, realm ID | **Yes — never commit** |

The `qbo-creds.json` file lives in the project root (not in `scripts/`).
Token refresh happens automatically inside `2_scan_qbo.py` — the refresh token
is valid for 100 days and resets on each use, so it effectively never expires
as long as you run the pipeline at least monthly.

---

## Token Expiry and Re-authentication

The refresh token is valid for **100 days from last use**. If you haven't run
the pipeline in over 3 months:

```powershell
python scripts\setup_qbo_auth.py
# Browser opens again — approve access — paste URL — done
```

This overwrites `qbo-creds.json` with a fresh token set.

---

## Troubleshooting

| Problem | Solution |
|---------|---------|
| "Invalid client" error | Check that Client ID and Secret are from **Production** keys, not Sandbox |
| "Redirect URI mismatch" | Confirm `https://www.CHANGE_ME.example.com` is saved in your app's Redirect URIs |
| "No QBO accounts matched" | Run `--list-accounts` and compare AcctNum to ar-config.json |
| "Token expired" error | Run `python scripts\setup_qbo_auth.py` to refresh manually |
| Wrong company data | Check Realm ID — it must match your production QBO company |
| "qbo-creds.json not found" | Run `setup_qbo_auth.py` — setup hasn't been completed |

---

## Security Notes

- `qbo-creds.json` gives full accounting read access to your QBO company. Keep it private.
- The AR Checker only **reads** from QBO (Deposit, Payment, SalesReceipt queries).
  It never creates, modifies, or deletes any QBO data.
- Add `qbo-creds.json` to `.gitignore` if using version control.
