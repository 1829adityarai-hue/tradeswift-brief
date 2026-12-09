# Tradeswift Opening Bell

A daily, password-locked morning brief, hosted on GitHub Pages and built only from official exchange or regulator data.

- **Automatic:** the workflow runs at 07:45 IST, Monday to Friday, and publishes `data.enc.json`.
- **Generate:** the "⟳ Generate today's poster" button on the page starts the same workflow whenever you need it.
- **Locked:** all data is encrypted with AES-256-GCM. The key comes from your site password through PBKDF2. Without the password, the page shows nothing.
- **Shareable:** send the Pages link, and share the password separately.

## One-time setup

1. Push this folder to a new repository.
2. Under **Settings → Secrets and variables → Actions**, add these repository secrets:
   | Secret | Required | What it is |
   |---|---|---|
   | `SITE_PASSWORD` | yes | The password people type to unlock the page |
   | `DISPATCH_TOKEN` | for the Generate button | A fine-grained personal access token for **this repo only**, with permission **Actions: Read and write** |
   | `EIA_API_KEY` | for Brent/WTI | A free key from https://www.eia.gov/opendata/ |
3. Under **Settings → Pages**, set the source to *Deploy from a branch*, branch `main`, folder `/ (root)`. GitHub Pages on a private repo needs a paid GitHub plan. On a free plan, make the repo public: the brief stays encrypted.
4. In **Actions → Generate Opening Bell**, click **Run workflow** once. The first run backfills 45 sessions of NSE history, which takes about 1 minute.

## Data sources and methods

| Section | Source | Method |
|---|---|---|
| Nifty / Bank Nifty levels | NSE `ind_close_all_DDMMYYYY.csv` | Classic floor pivots on the last session's H/L/C, rounded to 5. Support = S1–S2, resistance = R1–R2, "accelerate towards" = S3 |
| Sensex levels | BSE website | Same pivot method. The bullet is left out if BSE blocks the request |
| GIFT Nifty / gap | NSE IX | Near-month future vs Nifty close. A gap of more than ±30 pts counts as gap up/down |
| Unusual volume | NSE CM UDiFF bhavcopy | F&O stocks, last-session volume ÷ 20-session average. Rising/falling is decided by the close vs the previous close |
| 30 DSMA | NSE CM bhavcopy | Fresh crosses of the 30-session SMA of closes. History is adjusted for splits and bonuses using NSE's ex-adjusted previous close |
| Previous week high/low | NSE CM bhavcopy | Last-session close above or below the previous Mon–Fri high or low |
| **Derivative positions** | NSE F&O UDiFF bhavcopy | Stock futures, **all expiries combined** (so expiry rollover doesn't distort the numbers). **OI % = ΣΔOI ÷ prior ΣOI**. Price direction comes from the near-month future. Long buildup = price up and OI up; Short buildup = price down and OI up; Short covering = price up and OI down; Long unwinding = price down and OI down. **Top 3 ranked by OI % change, not by absolute OI** |
| F&O ban | NSE `fo_secban_DDMMYYYY.csv` | For the poster date |
| Market sentiment | NSE | 60% F&O-stock advance/decline breadth + 40% India VIX direction |
| NASDAQ | nasdaq.com | Last close |
| Brent / WTI | U.S. EIA | Daily spot price. EIA publishes with a lag of a few days |
| Events | Federal Reserve FOMC calendar (automatic) + `events.json` | Add India and UK releases from MOSPI, RBI and ONS calendars |
| DJI, FTSE, Nikkei, HSI | — | The index owners (S&P DJI, LSEG, Nikkei, HKEX/HSI) block automated access, so these show "—". Use **Edit text** to fill them in before downloading |

Any source that fails shows "—" and is listed in red above the poster. The page never falls back to unofficial data.

### events.json format
```json
[{"date": "2026-12-14", "country": "India", "name": "CPI"},
 {"date": "2026-12-11", "country": "UK", "name": "GDP"}]
```
`country` must be one of `India`, `UK`, `US`. The poster shows events from the next 7 days.
