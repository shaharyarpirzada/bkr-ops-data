# BKR Ops — data jobs

These jobs fill the BKR_ERP_Database Google Sheet. The BKR Ops app (Google Apps Script) reads that sheet.

| Job | When (Bahrain time) | What it writes |
|---|---|---|
| **Rooster live** (`rooster_live.py`) | every 15 minutes | `Rooster_Live` (riders on shift now), `Live_Daily` (today's shifts, 120-day history) |
| **Tableau daily load** (`tableau_daily.py`) | 11:00 every day | `TB_RiderPerformance` (month to date), `TB_RiderPerformance7d` (last 7 days), `TB_LateLoginReport`, `TB_NoShowReport`, `TB_DailyPerformance`, `TB_AbsentRidersReport` |
| **Rooster riders** (`rooster_riders.py`) | 11:00 every day, after Tableau | `Rooster_Riders` (active contracts with vehicle type) |

Logins are automatic. The scripts type the Talabat email and password, then read the emailed login code from the
mailbox. The login is saved between runs, encrypted with `SESSION_KEY`, so a code is only needed when Talabat logs us out.

## Secrets (Settings → Secrets and variables → Actions)
`TALABAT_USER`, `TALABAT_PASSWORD`, `OTP_IMAP_HOST`, `OTP_IMAP_USER`, `OTP_IMAP_PASSWORD`, `OTP_FROM`,
`SESSION_KEY`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `ERP_DB_ID`. These are the same values as in the `.env` file on the PC.

## Changing things without code
- `config.json`: Tableau report names, the no-show threshold (minutes late), how many days of history to keep.
- Google Sheet → `Settings` tab: net profit rates (`RATE_MOTORBIKE_PICKUP`, …).
- Apps Script → `Code.gs` → `RULES`: fleet target, penalty rates, leave quotas.

## If a job fails
Open the **Actions** tab, click the red run, and read the last lines. Typical causes: Talabat changed a page,
or the login code email didn't arrive within 3 minutes.
