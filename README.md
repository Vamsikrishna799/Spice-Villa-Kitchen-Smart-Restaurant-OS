# Spice Villa's Kitchen — Smart Restaurant OS

A complete, installable restaurant app: staff PIN login, orders, kitchen display,
billing with UPI scan-and-pay QR, customer QR display, online ordering with
Admin ON/OFF control, table reservations, reports, payment history with
filters/summary/CSV export (last-30-days default, kept permanently),
customer-phone privacy masking, PIN/password recovery, and multi-restaurant
support with an Owner panel. Built with Python FastAPI + SQLite + vanilla JS.
No build step, no paid services needed.

## Run locally

```bash
./run.sh
# open http://localhost:8000
```

`run.sh` installs dependencies and generates the PWA icons
(`static/icons/icon-192.png`, `icon-512.png`) via `generate_icons.py` on
first run — icons are generated from code, not committed as binaries.

Or manually:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # PORT env var to change port
```

## First-time logins

Temporary first-login details are given privately by the owner. Change them immediately.

The app asks each person to set their own PIN/password on first login.
Owner can change the restaurant passcode in the Owner panel; Admin can reset
staff PINs under Staff → Edit.

## Daily use

1. **Open restaurant**: enter code + passcode, tap your profile, enter PIN.
2. **Orders**: New Order → table → items → Send to Kitchen. Add-on items create
   a new kitchen ticket; the bill stays one consolidated bill.
3. **Kitchen**: tickets appear live; Start → Ready notifies the assigned waiter.
4. **Billing** (Admin/Cashier): apply discount, then *Send QR to customer
   display* — the amount + UPI QR appears on the counter display
   (`/display/SPICE` on a tablet/phone). Customer scans, exact amount shows in
   their UPI app, pays; cashier taps *Payment received*. Display clears.
   Set your **UPI ID** first in Settings. Print bill also carries the QR.
5. **Online orders**: customers use `/order/SPICE`. Admin turns online orders
   ON/OFF from Home or Settings. When OFF, customers see "closed" and orders
   are rejected. Phone numbers are strictly validated (Indian mobile: 10 digits
   starting 6-9, fake/repeated numbers rejected). Online orders arrive as
   **Pending confirmation** — kitchen does not start until staff call/WhatsApp
   the customer and tap Confirm (or Reject). Mark **No-show** if the customer
   never comes; after 2 no-shows that number is blocked from online ordering
   (Admin can unblock in Settings → Flagged customers). Customer history
   (past orders / no-shows) shows on the order for Admin/Cashier. **Pickup
   only** — there is no delivery (no delivery staff); customers collect at
   the counter and pay there (cash or UPI scan) after confirmation. The
   customer's order/booking is saved on their phone, so refresh/reopen shows
   live status again.
6. **Bookings**: customers use `/book/SPICE` (double-booking is prevented,
   booking code for lookup/cancel). One active booking per phone by default —
   an accidental second booking returns the existing one instead of holding
   another table; **Book another table** on the booking card intentionally
   adds one more. Every screen has a Back button, including the Book page.
   **Customer access time**: Admin sets open/close time in Settings
   (default 10:15 AM–10:00 PM IST; same open & close = 24 hours). Outside
   that window the customer order/book pages show closed with the timings,
   and orders/bookings are rejected. Admin can update it anytime.
   **Zomato/Swiggy**: automatic orders need partner registration and
   approval from Zomato/Swiggy — there is no direct access to give. Until
   then staff use New Order → *Zomato/Swiggy (manual entry)*: platform,
   partner order ID, items and amount go straight to kitchen + billing,
   clearly marked ZOMATO/SWIGGY (duplicate partner IDs are rejected).
7. **Payment history** (Admin/Cashier): **Payments** screen lists every payment
   (date/time, order/token, table/type, customer, amount, method, received by,
   bill total, balance after, partial/paid-in-full status). Filter by
   today/yesterday/last 7 days/last 30 days/**last 60 days (default)**/custom dates, method,
   or search; summary shows
   total + cash/UPI/card split; tap a payment for the full order & bill;
   **Export CSV** downloads the filtered list.
8. **Roles**: today's amount, reports & payment history — Admin + Cashier only. Waiters see only
   their own orders. Kitchen sees tickets only, never prices. Manager runs
   operations without amounts/settings. Enforced in the backend, not just UI.
9. **Owner**: `/owner` — create more restaurants (each gets its own code,
   passcode, staff, menu, data — fully separate), set location/UPI, activate
   or deactivate. Give the app to another restaurant by creating it here.
10. **Edit from inside**: Admin edits menu/prices/stock, staff, location, UPI,
   GST %, online ON/OFF — no code changes needed. Admin/Manager can add, edit,
   remove and restore tables (Tables screen) and add/edit/delete food items or
   switch their availability (Menu screen). A table with an active order or an
   upcoming booking cannot be removed until that is finished/cancelled.

## Install as an app (Android)

1. Host the app (below) so it has an `https://` link.
2. Open the link in Chrome on the phone.
3. Tap **Install App** on the home screen, or Chrome menu (⋮) →
   **Add to Home screen / Install app**.
4. It installs with the Spice Villa icon and opens full-screen like an app.
   Same for the counter QR display tablet: open `/display/SPICE` and add to
   home screen.

## Live hosting (full version — data must not be lost)

This is the full version, ready for anyone to use immediately once hosted.
The app is one Python process + one SQLite file. On hosting, the database
lives at **`SPICE_DB=/data/spice_villa.db`**, so **`/data` must be a
persistent volume/disk**. Hosting files in this repo: `Dockerfile`,
`render.yaml`, `railway.toml`, `Procfile`, `.dockerignore`. The container
generates PWA icons, serves on `$PORT`, and health-checks `/api/health`.

> ⚠️ **Free-tier warning:** without a persistent volume/disk, the database
> resets on every redeploy/restart — orders, payments and settings would be
> lost. Free tiers are only for trying the screens. For real use, pick one
> of the persistent options below.

- **Railway (recommended, easy):** New Project → Deploy from GitHub repo
  (uses `Dockerfile` + `railway.toml`) → add a **Volume mounted at `/data`**
  → set variable `SPICE_DB=/data/spice_villa.db`. HTTPS link is automatic;
  open it and the app is live.
- **Render:** New → Blueprint → connect this repo (`render.yaml`). It
  configures a Docker web service, health check `/api/health`,
  `SPICE_DB=/data/spice_villa.db`, and a 1 GB persistent disk at `/data`.
  **The disk requires a paid plan** — on the free plan Render gives no
  persistent disk and the database would reset.
- **Any VPS** (most reliable for daily restaurant use): clone, then
  `docker build -t spice-villa . && docker run -d --restart unless-stopped
  -p 8000:8000 -v spice-data:/data spice-villa` behind nginx/Caddy for
  HTTPS — or simply `./run.sh` behind Caddy. Keep backups (below).
- **Restaurant computer**: run `./run.sh` on the counter PC and open
  `http://<pc-ip>:8000` from phones/tablets on the same Wi-Fi. Works fully
  offline inside the restaurant (online customer ordering needs hosting).

**Sessions (no repeated sign-in):** staff/owner sessions are signed tokens
valid **30 days** with sliding refresh, so restarts/redeploys do not log
staff out during work. Set a long random **`SPICE_SECRET`** env var on the
host (Render: service → Environment → Add Environment Variable →
`SPICE_SECRET`; Railway: Variables) and keep it unchanged — changing it
logs everyone out once. Without it the app uses a public demo fallback and
prints a warning. The device also remembers restaurant + last staff, so
reopening goes straight to the PIN pad, and in-progress order carts are
kept on the device across refreshes.

**First run anywhere:** the database seeds itself (Spice Villa restaurant +
staff). Immediately change all temporary logins/PINs (table above), set the
restaurant location and UPI ID inside the app, and generate the Owner
recovery code. Then anyone can use it straight away.

**Permanent cloud database (free, recommended)**: like Atoms' cloud DB, data
can live permanently outside the free host. Create a free Turso account
(turso.tech — no card), create one database, then in Render → service →
Environment set `DATABASE_URL=libsql://<your-db>.turso.io` and
`DATABASE_AUTH_TOKEN=<token from Turso>`. Redeploy: the app syncs its SQLite
data to Turso cloud on every save (`/api/health` shows `"db":"cloud"`), so
redeploys/restarts no longer reset orders, payments or settings. Existing
data: download a full backup first, then Restore it once after switching.
Keep downloading backups anyway — free tiers can change.

**Backup (important on free hosting)**: free hosting has no permanent disk,
so an update/restart can reset all data. In the app, Admin → **Settings →
Full backup & restore → Download full backup** saves one JSON file with menu,
tables, staff (names/roles/shifts only — never PINs), orders, payments,
bookings, attendance and settings. Download it regularly (daily is best) and
keep it safe on your phone/Drive — it contains customer phone numbers, so do
not share it publicly. **View old backup** in the same card opens a backup
read-only — summary plus payments/orders/bookings by date — without touching
current data. **Merge old backup** adds only missing old records into current
data (duplicates skipped by order/booking code and payment identity, nothing
deleted), so yesterday and today stay together in one payment history.
**Monthly auto-cleanup** (Admin → Settings, ON by default): once a day the
app deletes finished orders, bookings and notifications older than 30 days
so the database stays light. Payments and payment history are **never**
deleted — bill details are snapshotted onto each payment before its old
order is removed, so history/CSV stay complete permanently. Staff, menu,
tables and settings are never touched. Turn the toggle OFF in Settings to
keep everything.
**Restore** in the same Settings card replaces that
restaurant's data with the backup (with confirmation); existing staff keep
their current PIN, new staff from a backup get temporary PIN `1234` and must
change it. On your own server/PC you can also run `./backup.sh` for a
timestamped whole-database copy in `backups/` (keeps newest 30).

## Tests

```bash
SPICE_DB=/tmp/test.db PORT=8765 .venv/bin/python app.py &
SPICE_DB=/tmp/test.db python3 tests_smoke.py   # 141 end-to-end checks
```

## Money, privacy & security

- **Your money goes to YOUR account.** Set your own UPI ID in
  Settings (Admin). The QR is a standard UPI QR with your UPI ID + exact bill
  amount; the customer pays from their UPI app straight into your bank. The
  app never holds or touches money. Payee name + UPI ID are shown on the
  customer display and printed bill so customers pay the right account. If
  UPI ID is empty/invalid, billing shows a clear "UPI not set" message
  instead of a broken QR.
- **Payment history is stored for 60 days and kept permanently** (never
  auto-deleted) — last 60 days is the default view (summary + CSV included);
  older history is one custom-date search away, for any issue/verification.
- **Customer numbers are private.** Phone numbers are masked
  (••••••3210) in payment history, order lists, reservations and CSV export.
  Only Admin sees the full number, only in order/payment detail. Booking
  lookup/cancel needs booking code **and** the customer's phone. Public
  pages never show another customer's data.
- **Anti-hack:** hashed PINs/passwords, wrong-PIN lockout, rate limits on
  login/PIN/public order/booking/recovery, security headers (CSP,
  X-Frame-Options, nosniff, no-referrer), input validation/length limits,
  parameterized SQL everywhere, escaped rendering (XSS-safe), restaurant
  data separation enforced in the backend, sessions expire and logout
  invalidates them, no stack traces shown to users.
- **No crash:** SQLite WAL + busy-timeout (concurrent orders safe),
  `/api/health` endpoint, `run.sh` auto-restarts the app if it ever stops.
  Data survives kill/restart (tested).

## Forgot PIN / password?

- **Staff/Admin forgot PIN:** Owner panel → restaurant → **🔑 Staff PINs** →
  Reset PIN. They get a temporary PIN and must change it on next login
  (audit-logged). Restaurant Admin can also reset other staff PINs in
  Staff → Edit / Reset PIN.
- **Owner forgot password:** Owner panel → **🆘 Recovery code** — generate
  once, write it down, keep it safe (shown once, stored hashed, one-time
  use). Then owner sign-in → "Forgot password? Use recovery code".
  Generate a new code after every recovery.
- **No recovery code:** on the server/PC hosting the app run
  `.venv/bin/python reset_owner.py` (or `--staff SPICE Vamsi 1234` to reset
  an Admin PIN). Only someone with access to that computer can do this —
  there is deliberately no email/SMS/internet reset anyone could abuse.

## Honest limits

- UPI QR payment is confirmed manually by the cashier (no payment gateway);
  automatic confirmation needs a gateway account (e.g. Razorpay) later.
- Zomato/Swiggy are not auto-connected: that needs partner registration/
  approval with each platform. Manual partner-order entry is built in.
- **Free hosting sleeps:** on Render free the service spins down when idle,
  so the first open after a break can take ~30 seconds (the app shows a
  "Waking up…" screen instead of a blank page, and repeat opens are fast
  from cache). This is a free-plan limit — the app does not use external
  keep-alive pinging. A paid/always-on host or the counter PC removes it.
- PWA install needs HTTPS hosting (or localhost) — plain LAN IP works in the
  browser but Chrome may not offer install.
- One SQLite database suits a single/few restaurants well; for many
  restaurants with heavy load, move to Postgres later.
- For real internet use, host behind **HTTPS** (Render/Railway/VPS+Caddy):
  security headers and PWA install assume it; plain HTTP on a LAN is for
  inside-restaurant use only. Keep the server/PC itself updated and locked.
- Rate limits are per-process (reset on restart); PIN lockout is in the DB.
  A determined attacker with the restaurant code can still try passcodes
  slowly — use a strong passcode and change all temporary logins.
