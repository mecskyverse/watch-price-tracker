# Watch price tracker

Checks Amazon.in and Flipkart prices every ~15 minutes on GitHub Actions and
sends an alert when a price drops by at least ₹150 (`default_min_drop` in
`products.json`; set `"min_drop"` on a product to override it).

You get an alert when:
- a price falls ₹150+ below the last price you were alerted at (or the first price seen)
- an out-of-stock product comes back in stock
- a store can't be read 3 checks in a row (usually means GitHub's IP is blocked), and again when it recovers

## Setup
1. Install **ntfy** on Android (Play Store / F-Droid), tap **+**, and subscribe to
   the topic name stored in the `NTFY_TOPIC` secret.
2. Repo secrets (Settings → Secrets and variables → Actions):
   - `NTFY_TOPIC`: long random topic name (anyone who knows it can read/send, so keep it secret)
   - Optional email: `GMAIL_USER`, `GMAIL_APP_PASSWORD` (from
     https://myaccount.google.com/apppasswords, needs 2-Step Verification), `ALERT_EMAIL`
3. Actions → **Track watch prices** → **Run workflow** (tick "test alert" to just test notifications).

## Files
- `products.json`: what to track
- `state.json`: last price, alert baseline and stock status (committed by the workflow)
- `history.csv`: one row each time a price or stock status changes

## Local run
```
python3 tracker.py --dry-run
```
