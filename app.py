#!/usr/bin/env python3
"""Spice Villa's Kitchen — Smart Restaurant OS. FastAPI + SQLite + PWA frontend."""
import base64, csv, hashlib, hmac, io, json, os, re, secrets, sqlite3, threading, time
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

import qrcode
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

BASE = Path(__file__).parent
DB = os.environ.get("SPICE_DB", str(BASE / "spice_villa.db"))
# Session signing secret. MUST be set (SPICE_SECRET env var) on real hosting so
# signed sessions survive redeploys/restarts. The fallback only keeps local/demo
# runs working; it is public in this repo, so never rely on it in production.
SPICE_SECRET = os.environ.get("SPICE_SECRET", "")
if not SPICE_SECRET:
    print("WARNING: SPICE_SECRET not set — using demo fallback secret. "
          "Set SPICE_SECRET in hosting env vars for production.", flush=True)
    SPICE_SECRET = "spice-villa-demo-fallback-secret-change-me"
SESSION_DAYS = 30
DEFAULT_ACCESS_OPEN = "10:15"   # 10:15 AM IST
DEFAULT_ACCESS_CLOSE = "22:00"  # 10:00 PM IST
Path(DB).parent.mkdir(parents=True, exist_ok=True)  # e.g. /data volume on hosting
app = FastAPI(title="Spice Villa's Kitchen", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=500)  # smaller payloads on slow connections

# ---------- security middleware ----------
@app.middleware("http")
async def security_middleware(req, call_next):
    _limit = 10_000_000 if req.url.path.startswith("/api/settings/backup/") else 1_000_000
    _maybe_daily_cleanup()  # monthly auto-cleanup, checked once a day
    if int(req.headers.get("content-length") or 0) > _limit:
        return JSONResponse({"detail": "Request too large"}, status_code=413)
    try:
        resp = await call_next(req)
    except Exception:
        return JSONResponse({"detail": "Something went wrong. Please try again."}, status_code=500)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'")
    if req.url.path.startswith("/static/"):
        # Versioned assets (?v=v22) are immutable; unversioned ones must
        # revalidate so they can never pin a browser to a stale release.
        if req.query_params.get("v"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            resp.headers["Cache-Control"] = "no-cache"
    elif req.url.path in ("/",) or req.url.path.startswith(("/order/", "/book/", "/display/", "/owner")):
        resp.headers["Cache-Control"] = "no-cache"
    if req.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
        # Sliding session refresh: if the signed token is >1 day old, hand back
        # a fresh 30-day token so active staff never hit expiry mid-work.
        try:
            tok = (req.headers.get("authorization") or "").replace("Bearer ", "")
            payload = parse_token(tok) if tok else None
            if payload and resp.status_code < 400 and \
                    int(time.time()) - int(payload.get("iat", 0)) > 86400:
                resp.headers["X-New-Token"] = make_token(
                    payload["kind"], owner_id=payload.get("owner_id"),
                    staff_id=payload.get("staff_id"), rid=payload.get("rid"),
                    ver=payload.get("ver", 0))
        except Exception:
            pass
    return resp

@app.exception_handler(Exception)
async def unhandled(req, exc):
    return JSONResponse({"detail": "Something went wrong. Please try again."}, status_code=500)

# simple in-memory rate limiter (per IP + key); resets on restart, PIN lockout is in DB
_rl = {}; _rl_lock = threading.Lock()
def rate_limit(req, key, limit, window=300):
    ip = req.client.host if req.client else "?"
    k = f"{ip}:{key}"; t = time.time()
    with _rl_lock:
        hits = [x for x in _rl.get(k, []) if t - x < window]
        if len(hits) >= limit:
            raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.")
        hits.append(t); _rl[k] = hits

def mask_phone(phone):
    """Customer privacy: show only last 4 digits, e.g. ••••••3210."""
    d = re.sub(r"\D", "", str(phone or ""))
    if not d: return ""
    return "•" * max(len(d) - 4, 2) + d[-4:] if len(d) > 4 else "••••"

def clean(v, maxlen):
    return str(v or "").strip()[:maxlen]

def validate_phone(raw, required=True):
    """Indian mobile: exactly 10 digits, starts 6-9. Strips +91 / 0 prefix, spaces.
    Rejects fake patterns: all-identical, sequential, 1-2 digit repeats. Returns normalized."""
    d = re.sub(r"\D", "", str(raw or ""))
    if not d:
        if required: raise HTTPException(400, "Enter a valid 10-digit mobile number")
        return ""
    if len(d) == 12 and d.startswith("91"): d = d[2:]
    elif len(d) == 11 and d.startswith("0"): d = d[1:]
    if len(d) != 10:
        raise HTTPException(400, "Phone number must be exactly 10 digits")
    if d[0] not in "6789":
        raise HTTPException(400, "Enter a valid Indian mobile number (starts with 6, 7, 8 or 9)")
    if len(set(d)) <= 2 or d in ("1234567890", "9876543210", "0123456789"):
        raise HTTPException(400, "That phone number looks fake. Enter your real mobile number so we can call to confirm.")
    return d

# ---------- helpers ----------
# Permanent cloud database (optional, free): set DATABASE_URL to a Turso
# libsql:// URL + DATABASE_AUTH_TOKEN and data lives in Turso cloud SQLite
# (same SQL dialect, embedded replica synced on every commit), surviving
# Render free redeploys/restarts. Unset = local SQLite file, as before.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATABASE_AUTH_TOKEN = (os.environ.get("DATABASE_AUTH_TOKEN")
                       or os.environ.get("TURSO_AUTH_TOKEN", "")).strip()
CLOUD_DB = DATABASE_URL.startswith(("libsql://", "https://"))

class _Row(dict):
    """dict row that also supports r[0] indexing like sqlite3.Row."""
    def __getitem__(self, k):
        return list(self.values())[k] if isinstance(k, int) else super().__getitem__(k)

class _Cursor:
    def __init__(self, cur): self._cur = cur
    @property
    def lastrowid(self): return self._cur.lastrowid
    @property
    def rowcount(self): return self._cur.rowcount
    @property
    def description(self): return self._cur.description
    def _wrap(self, row):
        if row is None: return None
        cols = [d[0] for d in self._cur.description]
        return _Row(zip(cols, row))
    def fetchone(self): return self._wrap(self._cur.fetchone())
    def fetchall(self): return [self._wrap(r) for r in self._cur.fetchall()]

_LAST_SYNC = 0
class _CloudConn:
    """libsql embedded-replica connection with sqlite3.Row-style access.
    Writes go to the local replica and sync to Turso on commit, so data
    is permanent in the cloud even though the host disk is ephemeral."""
    def __init__(self):
        import libsql
        self._c = libsql.connect(DB, sync_url=DATABASE_URL,
                                 auth_token=DATABASE_AUTH_TOKEN)
        global _LAST_SYNC
        import time as _t
        if _t.time() - _LAST_SYNC > 60:
            _LAST_SYNC = _t.time(); self._c.sync()
    def execute(self, sql, params=()):
        return _Cursor(self._c.execute(sql, params))
    def executescript(self, sql):
        return _Cursor(self._c.executescript(sql))
    def commit(self):
        self._c.commit(); self._c.sync()
    def rollback(self): self._c.rollback()
    def close(self): self._c.close()

def db():
    if CLOUD_DB:
        c = _CloudConn()
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=30000")
        return c
    c = sqlite3.connect(DB, timeout=30); c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c

IST = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")
def now():
    """Stored timestamps are UTC (naive ISO). Display converts to IST."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
def now_ist(): return datetime.now(IST)
def today(): return now_ist().date().isoformat()  # IST calendar day
def to_ist(iso):
    """UTC stored timestamp -> IST datetime (for CSV/report display)."""
    try:
        return datetime.fromisoformat(str(iso)).replace(tzinfo=timezone.utc).astimezone(IST)
    except Exception:
        return None

def hash_secret(s: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", s.encode(), bytes.fromhex(salt), 120_000)
    return f"{salt}${dk.hex()}"

def verify(s: str, stored: str) -> bool:
    try:
        salt, h = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", s.encode(), bytes.fromhex(salt), 120_000)
        return hmac.compare_digest(dk.hex(), h)
    except Exception:
        return False

def rows(cur): return [dict(r) for r in cur.fetchall()]
def one(cur):
    r = cur.fetchone(); return dict(r) if r else None

def audit(c, rid, actor, action):
    c.execute("INSERT INTO audit(restaurant_id,actor,action,created) VALUES(?,?,?,?)",
              (rid, actor, action, now()))

def next_counter(c, rid, kind):
    c.execute("INSERT INTO counters(restaurant_id,kind,value) VALUES(?,?,1) "
              "ON CONFLICT(restaurant_id,kind) DO UPDATE SET value=value+1", (rid, kind))
    return c.execute("SELECT value FROM counters WHERE restaurant_id=? AND kind=?",
                     (rid, kind)).fetchone()[0]

# ---------- schema + seed ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS owners(id INTEGER PRIMARY KEY, username TEXT UNIQUE, pass_hash TEXT, must_change INT DEFAULT 1, recovery_hash TEXT DEFAULT '', token_version INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS restaurants(id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, passcode_hash TEXT,
  location TEXT DEFAULT '', phone TEXT DEFAULT '', upi_id TEXT DEFAULT '', gst_percent REAL DEFAULT 5,
  online_on INT DEFAULT 1, active INT DEFAULT 1, created TEXT,
  access_open TEXT DEFAULT '10:15', access_close TEXT DEFAULT '22:00', auto_cleanup INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS staff(id INTEGER PRIMARY KEY, restaurant_id INT, name TEXT, role TEXT, shift TEXT,
  pin_hash TEXT, must_change INT DEFAULT 1, failed INT DEFAULT 0, locked_until TEXT, active INT DEFAULT 1, token_version INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS menu_items(id INTEGER PRIMARY KEY, restaurant_id INT, name TEXT, category TEXT,
  price REAL, veg INT DEFAULT 1, available INT DEFAULT 1, stock INT DEFAULT 50);
CREATE TABLE IF NOT EXISTS tables_(id INTEGER PRIMARY KEY, restaurant_id INT, name TEXT, seats INT DEFAULT 4, status TEXT DEFAULT 'free', active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, restaurant_id INT, code TEXT, token INT, type TEXT,
  table_id INT, waiter_id INT, customer_name TEXT DEFAULT '', phone TEXT DEFAULT '', address TEXT DEFAULT '',
  status TEXT DEFAULT 'new', discount_percent REAL DEFAULT 0, created TEXT,
  partner_platform TEXT DEFAULT '', partner_order_id TEXT DEFAULT '', partner_amount REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS kitchen_tickets(id INTEGER PRIMARY KEY, restaurant_id INT, order_id INT,
  status TEXT DEFAULT 'pending', created TEXT);
CREATE TABLE IF NOT EXISTS order_items(id INTEGER PRIMARY KEY, order_id INT, menu_item_id INT, name TEXT,
  price REAL, qty INT, note TEXT DEFAULT '', ticket_id INT);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, restaurant_id INT, order_id INT, amount REAL,
  method TEXT, by_staff TEXT DEFAULT '', created TEXT,
  order_code TEXT DEFAULT '', order_token INT, order_type TEXT DEFAULT '',
  customer_name TEXT DEFAULT '', phone TEXT DEFAULT '', table_name TEXT DEFAULT '',
  bill_total REAL, discount_percent REAL DEFAULT 0, order_status TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS reservations(id INTEGER PRIMARY KEY, restaurant_id INT, code TEXT, name TEXT, phone TEXT,
  rdate TEXT, rtime TEXT, guests INT, table_id INT, status TEXT DEFAULT 'booked', created TEXT);
CREATE TABLE IF NOT EXISTS attendance(id INTEGER PRIMARY KEY, restaurant_id INT, staff_id INT, adate TEXT,
  checkin TEXT, checkout TEXT);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, restaurant_id INT, staff_id INT, message TEXT,
  is_read INT DEFAULT 0, created TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, restaurant_id INT, actor TEXT, action TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS display_state(restaurant_id INT PRIMARY KEY, order_id INT, amount REAL,
  qr_payload TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS counters(restaurant_id INT, kind TEXT, value INT, PRIMARY KEY(restaurant_id,kind));
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, kind TEXT, owner_id INT, staff_id INT,
  restaurant_id INT, expires TEXT);
CREATE TABLE IF NOT EXISTS customer_flags(restaurant_id INT, phone TEXT, no_shows INT DEFAULT 0,
  blocked INT DEFAULT 0, updated TEXT, PRIMARY KEY(restaurant_id, phone));
CREATE TABLE IF NOT EXISTS revoked_tokens(jti TEXT PRIMARY KEY, expires TEXT);
CREATE TABLE IF NOT EXISTS app_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS idx_orders_r_status ON orders(restaurant_id,status);
CREATE INDEX IF NOT EXISTS idx_orders_r_created ON orders(restaurant_id,created);
CREATE INDEX IF NOT EXISTS idx_tickets_r_status ON kitchen_tickets(restaurant_id,status);
CREATE INDEX IF NOT EXISTS idx_payments_r_created ON payments(restaurant_id,created);
CREATE INDEX IF NOT EXISTS idx_res_r_date ON reservations(restaurant_id,rdate,status);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_notif_staff ON notifications(staff_id,is_read);
CREATE INDEX IF NOT EXISTS idx_menu_r ON menu_items(restaurant_id,category,name);
CREATE INDEX IF NOT EXISTS idx_staff_r ON staff(restaurant_id,active);

"""

MENU = [
 ("Hyderabadi Chicken Biryani","Biryani",299,0),("Mutton Biryani","Biryani",379,0),
 ("Veg Biryani","Biryani",199,1),("Egg Biryani","Biryani",229,0),("Family Chicken Biryani","Biryani",649,0),
 ("Paneer Tikka","Starters",229,1),("Chicken 65","Starters",249,0),("Apollo Fish","Starters",299,0),
 ("Crispy Corn","Starters",179,1),("Gobi Manchuria","Starters",169,1),
 ("Veg Manchuria","Starters",169,1),("Chicken Manchuria","Starters",239,0),
 ("Butter Chicken","Main Course",299,0),("Paneer Butter Masala","Main Course",249,1),
 ("Dal Tadka","Main Course",189,1),("Chicken Curry","Main Course",269,0),("Mutton Rogan Josh","Main Course",369,0),
 ("Mixed Veg Curry","Main Course",199,1),("Kadai Veg","Main Course",219,1),
 ("Butter Naan","Breads",49,1),("Garlic Naan","Breads",59,1),("Rumali Roti","Breads",39,1),
 ("Jeera Rice","Rice",159,1),("Curd Rice","Rice",129,1),
 ("Gulab Jamun (4 pc)","Desserts",99,1),("Double Ka Meetha","Desserts",119,1),
 ("Sweet Lassi","Beverages",89,1),
 ("Chocolate Milkshake","Milkshakes",149,1),("Strawberry Milkshake","Milkshakes",149,1),
 ("Vanilla Milkshake","Milkshakes",129,1),
]
STAFF = [("Vamsi","Admin","Flexible","1111"),("Krishna","Manager","Flexible","2222"),
 ("Rohit Yalla","Cashier","Morning","3333"),("Gowtham","Cashier","Flexible","3334"),
 ("Vikram Singh","Waiter","Morning","4444"),("Sneha Kulkarni","Waiter","Evening","4445"),
 ("Chef Siva","Kitchen","Morning","5555")]

def seed():
    c = db(); c.executescript(SCHEMA)
    cols = [r[1] for r in c.execute("PRAGMA table_info(owners)").fetchall()]
    if "recovery_hash" not in cols:
        c.execute("ALTER TABLE owners ADD COLUMN recovery_hash TEXT DEFAULT ''")
    if "token_version" not in cols:
        c.execute("ALTER TABLE owners ADD COLUMN token_version INT DEFAULT 0")
    tcols = [r[1] for r in c.execute("PRAGMA table_info(tables_)").fetchall()]
    if "active" not in tcols:
        c.execute("ALTER TABLE tables_ ADD COLUMN active INT DEFAULT 1")
    rcols = [r[1] for r in c.execute("PRAGMA table_info(restaurants)").fetchall()]
    if "access_open" not in rcols:
        c.execute("ALTER TABLE restaurants ADD COLUMN access_open TEXT DEFAULT '10:15'")
    if "access_close" not in rcols:
        c.execute("ALTER TABLE restaurants ADD COLUMN access_close TEXT DEFAULT '22:00'")
    # One-time migration: restaurants still on the old 9 AM-11 PM default move
    # to 10:15 AM-10:00 PM. Custom Admin-set hours are untouched, and the
    # marker means an Admin can later set 9-23 again without it reverting.
    if not c.execute("SELECT value FROM app_meta WHERE key='access_hours_default_v2'").fetchone():
        c.execute("UPDATE restaurants SET access_open=?, access_close=? "
                  "WHERE access_open='09:00' AND access_close='23:00'",
                  (DEFAULT_ACCESS_OPEN, DEFAULT_ACCESS_CLOSE))
        c.execute("INSERT INTO app_meta(key,value) VALUES('access_hours_default_v2','1')")
    if "auto_cleanup" not in rcols:
        c.execute("ALTER TABLE restaurants ADD COLUMN auto_cleanup INT DEFAULT 1")
    pcols = [r[1] for r in c.execute("PRAGMA table_info(payments)").fetchall()]
    for col, ddl in [("order_code", "TEXT DEFAULT ''"), ("order_token", "INT"),
                     ("order_type", "TEXT DEFAULT ''"), ("customer_name", "TEXT DEFAULT ''"),
                     ("phone", "TEXT DEFAULT ''"), ("table_name", "TEXT DEFAULT ''"),
                     ("bill_total", "REAL"), ("discount_percent", "REAL DEFAULT 0"),
                     ("order_status", "TEXT DEFAULT ''")]:
        if col not in pcols:
            c.execute(f"ALTER TABLE payments ADD COLUMN {col} {ddl}")
    ocols = [r[1] for r in c.execute("PRAGMA table_info(orders)").fetchall()]
    for col, ddl in [("partner_platform", "TEXT DEFAULT ''"),
                     ("partner_order_id", "TEXT DEFAULT ''"),
                     ("partner_amount", "REAL DEFAULT 0")]:
        if col not in ocols:
            c.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
    scols = [r[1] for r in c.execute("PRAGMA table_info(staff)").fetchall()]
    if "token_version" not in scols:
        c.execute("ALTER TABLE staff ADD COLUMN token_version INT DEFAULT 0")
    if not c.execute("SELECT id FROM owners").fetchone():
        c.execute("INSERT INTO owners(username,pass_hash) VALUES('owner',?)", (hash_secret("owner123"),))
    if not c.execute("SELECT id FROM restaurants").fetchone():
        cur = c.execute("INSERT INTO restaurants(code,name,passcode_hash,location,phone,gst_percent,online_on,created)"
                        " VALUES('SPICE',?,?,?,?,5,1,?)",
                        ("Spice Villa's Kitchen", hash_secret("spice123"), "", "", now()))
        rid = cur.lastrowid
        for name, role, shift, pin in STAFF:
            c.execute("INSERT INTO staff(restaurant_id,name,role,shift,pin_hash) VALUES(?,?,?,?,?)",
                      (rid, name, role, shift, hash_secret(pin)))
        for name, cat, price, veg in MENU:
            c.execute("INSERT INTO menu_items(restaurant_id,name,category,price,veg) VALUES(?,?,?,?,?)",
                      (rid, name, cat, price, veg))
        for i in range(1, 13):
            c.execute("INSERT INTO tables_(restaurant_id,name,seats) VALUES(?,?,?)",
                      (rid, f"T{i}", 2 if i <= 4 else 4 if i <= 10 else 6))

    # one-time default menu update (reasonable prices, milkshakes, no water bottle)
    if not one(c.execute("SELECT value FROM app_meta WHERE key='menu_v2'")):
        for r in rows(c.execute("SELECT id FROM restaurants")):
            for name,cat,price,veg in MENU:
                ex = one(c.execute("SELECT id FROM menu_items WHERE restaurant_id=? AND name=?", (r["id"],name)))
                if ex:
                    c.execute("UPDATE menu_items SET category=?,price=?,veg=? WHERE id=?", (cat,price,veg,ex["id"]))
                else:
                    c.execute("INSERT INTO menu_items(restaurant_id,name,category,price,veg) VALUES(?,?,?,?,?)", (r["id"],name,cat,price,veg))
            c.execute("DELETE FROM menu_items WHERE restaurant_id=? AND lower(name) LIKE '%water bottle%'", (r["id"],))
        c.execute("INSERT INTO app_meta(key,value) VALUES('menu_v2','1') ON CONFLICT(key) DO UPDATE SET value='1'")

    c.commit(); c.close()


# ---------- monthly auto-cleanup ----------
# Keeps the database small: once a day (and on startup) delete finished
# orders / bookings / notifications older than 30 days. Payments and
# payment history are NEVER deleted: before an old order goes, its bill
# context (code, customer, table, bill total) is snapshotted onto its
# payment rows, so payment history + CSV stay complete forever. Staff,
# menu, tables, settings and audit are never touched. Admin can turn
# this off in Settings (auto_cleanup, ON by default).
CLEANUP_DAYS = 17
_cleanup_lock = threading.Lock()
_cleanup_last_check = ""

def _snapshot_payments(c, rid, order_ids):
    """Copy bill context onto payment rows so history survives order deletion."""
    if not order_ids: return
    gstp = c.execute("SELECT gst_percent FROM restaurants WHERE id=?", (rid,)).fetchone()[0]
    for oid in order_ids:
        o = one(c.execute("SELECT * FROM orders WHERE id=? AND restaurant_id=?", (oid, rid)))
        if not o: continue
        sub = c.execute("SELECT COALESCE(SUM(price*qty),0) FROM order_items WHERE order_id=?",
                        (oid,)).fetchone()[0]
        disc = round(sub * (o["discount_percent"] or 0) / 100, 2)
        total = round(sub - disc + round((sub - disc) * gstp / 100, 2), 2)
        tbl = one(c.execute("SELECT name FROM tables_ WHERE id=?", (o["table_id"],))) if o["table_id"] else None
        c.execute("UPDATE payments SET order_code=?,order_token=?,order_type=?,customer_name=?,"
                  "phone=?,table_name=?,bill_total=?,discount_percent=?,order_status=? "
                  "WHERE restaurant_id=? AND order_id=?",
                  (o["code"], o["token"], o["type"], o["customer_name"] or "",
                   o["phone"] or "", tbl["name"] if tbl else "", total,
                   o["discount_percent"] or 0, o["status"], rid, oid))

def monthly_cleanup(c=None, force=False, only_rid=None):
    """Delete >30-day finished data per restaurant. Returns {rid: counts}."""
    own = c is None
    if own: c = db()
    result = {}
    try:
        cutoff = (datetime.now(timezone.utc).replace(tzinfo=None)
                  - timedelta(days=CLEANUP_DAYS)).isoformat(timespec="seconds")
        cutoff_date = (now_ist().date() - timedelta(days=CLEANUP_DAYS)).isoformat()
        for r in rows(c.execute("SELECT id, auto_cleanup FROM restaurants")):
            rid = r["id"]
            if only_rid is not None and rid != only_rid:
                continue
            if not r.get("auto_cleanup", 1):
                continue  # Admin turned it OFF: delete nothing
            marker = f"auto_cleanup_last_{rid}"
            last = one(c.execute("SELECT value FROM app_meta WHERE key=?", (marker,)))
            if not force and last and last["value"] == today():
                continue  # already checked today
            old_orders = [x["id"] for x in rows(c.execute(
                "SELECT id FROM orders WHERE restaurant_id=? AND created<? "
                "AND status IN ('paid','cancelled','rejected','no_show')", (rid, cutoff)))]
            _snapshot_payments(c, rid, old_orders)  # history first, always
            items = tickets = 0
            for oid in old_orders:
                items += c.execute("DELETE FROM order_items WHERE order_id=?", (oid,)).rowcount
                tickets += c.execute("DELETE FROM kitchen_tickets WHERE order_id=?", (oid,)).rowcount
                c.execute("DELETE FROM display_state WHERE restaurant_id=? AND order_id=?", (rid, oid))
                c.execute("DELETE FROM orders WHERE id=? AND restaurant_id=?", (oid, rid))
            bookings = c.execute(
                "DELETE FROM reservations WHERE restaurant_id=? AND (rdate<? "
                "OR (status IN ('cancelled','no-show','seated') AND created<?))",
                (rid, cutoff_date, cutoff)).rowcount
            notifs = c.execute("DELETE FROM notifications WHERE restaurant_id=? AND created<?",
                               (rid, cutoff)).rowcount
            counts = {"orders": len(old_orders), "order_items": items,
                      "kitchen_tickets": tickets, "bookings": bookings,
                      "notifications": notifs}
            result[rid] = counts
            if any(counts.values()):
                audit(c, rid, "system",
                      f"Monthly auto-cleanup: deleted {counts['orders']} old orders, "
                      f"{bookings} bookings, {notifs} notifications (older than "
                      f"{CLEANUP_DAYS} days). Payments/payment history kept.")
            c.execute("INSERT INTO app_meta(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (marker, today()))
        c.commit()
    except Exception:
        try: c.rollback()
        except Exception: pass
        raise
    finally:
        if own: c.close()
    return result

def _maybe_daily_cleanup():
    """Daily check from live traffic (server may run for weeks without restart)."""
    global _cleanup_last_check
    if _cleanup_last_check == today():
        return
    with _cleanup_lock:
        if _cleanup_last_check == today():
            return
        _cleanup_last_check = today()
    def _run():
        try: monthly_cleanup()
        except Exception: pass  # cleanup must never break the app
    threading.Thread(target=_run, daemon=True).start()

seed()
try:
    monthly_cleanup()  # startup check (once a day per restaurant)
except Exception:
    pass  # never block startup on cleanup

# ---------- auth ----------
# Stateless signed session tokens (HMAC-SHA256). Sessions survive server
# restarts and redeploys (incl. Render free wiping the SQLite DB) as long as
# SPICE_SECRET stays the same. Staff/owner row + token_version are still
# checked in the DB on every request, so deactivation / PIN reset / logout
# (jti denylist) invalidate tokens immediately where the DB persists.
def _b64e(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def _b64d(t): return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))

def make_token(kind, owner_id=None, staff_id=None, rid=None, ver=0):
    payload = {"kind": kind, "owner_id": owner_id, "staff_id": staff_id,
               "rid": rid, "ver": int(ver or 0), "jti": secrets.token_hex(12),
               "iat": int(time.time()),
               "exp": int(time.time()) + SESSION_DAYS * 86400}
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64e(hmac.new(SPICE_SECRET.encode(), body.encode(), hashlib.sha256).digest())
    return f"v1.{body}.{sig}"

def parse_token(tok):
    try:
        ver, body, sig = tok.split(".")
        if ver != "v1": return None
        expect = _b64e(hmac.new(SPICE_SECRET.encode(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expect): return None
        payload = json.loads(_b64d(body))
        if int(payload.get("exp", 0)) < int(time.time()): return None
        return payload
    except Exception:
        return None

def make_session(c, kind, owner_id=None, staff_id=None, rid=None):
    ver = 0
    if kind == "staff" and staff_id:
        r = one(c.execute("SELECT token_version FROM staff WHERE id=?", (staff_id,)))
        ver = (r or {}).get("token_version") or 0
    elif kind == "owner" and owner_id:
        r = one(c.execute("SELECT token_version FROM owners WHERE id=?", (owner_id,)))
        ver = (r or {}).get("token_version") or 0
    return make_token(kind, owner_id=owner_id, staff_id=staff_id, rid=rid, ver=ver)

def auth(req: Request):
    tok = (req.headers.get("authorization") or "").replace("Bearer ", "")
    if not tok: raise HTTPException(401, "Please sign in")
    c = db()
    payload = parse_token(tok)
    if payload:
        if one(c.execute("SELECT jti FROM revoked_tokens WHERE jti=?", (payload.get("jti", ""),))):
            c.close(); raise HTTPException(401, "Session expired, sign in again")
        s = {"kind": payload["kind"], "owner_id": payload.get("owner_id"),
             "staff_id": payload.get("staff_id"), "restaurant_id": payload.get("rid"),
             "ver": payload.get("ver", 0), "jti": payload.get("jti"), "_c": c}
        return s
    # Legacy DB session tokens (pre-signed-token deploys) still honoured.
    s = one(c.execute("SELECT * FROM sessions WHERE token=?", (tok,)))
    if not s or s["expires"] < now():
        c.close(); raise HTTPException(401, "Session expired, sign in again")
    s["_c"] = c; return s

def staff_auth(req: Request):
    s = auth(req)
    if s["kind"] != "staff": s["_c"].close(); raise HTTPException(403, "Staff sign-in needed")
    st = one(s["_c"].execute("SELECT * FROM staff WHERE id=? AND active=1", (s["staff_id"],)))
    if not st: s["_c"].close(); raise HTTPException(403, "Staff account inactive")
    if int(st.get("token_version") or 0) != int(s.get("ver") or 0):
        s["_c"].close(); raise HTTPException(401, "Session expired, sign in again")
    if s.get("restaurant_id") and int(s["restaurant_id"]) != int(st["restaurant_id"]):
        s["_c"].close(); raise HTTPException(403, "Staff account inactive")
    s["staff"] = st; s["rid"] = st["restaurant_id"]; return s

def owner_auth(req: Request):
    s = auth(req)
    if s["kind"] != "owner": s["_c"].close(); raise HTTPException(403, "Owner sign-in needed")
    o = one(s["_c"].execute("SELECT * FROM owners WHERE id=?", (s["owner_id"],)))
    if not o: s["_c"].close(); raise HTTPException(403, "Owner sign-in needed")
    if int(o.get("token_version") or 0) != int(s.get("ver") or 0):
        s["_c"].close(); raise HTTPException(401, "Session expired, sign in again")
    s["owner"] = o
    return s

AMOUNT_ROLES = ("Admin", "Cashier")
def require(s, *roles):
    if s["staff"]["role"] not in roles:
        raise HTTPException(403, "Your role cannot access this")

def restaurant_by_code(c, code):
    r = one(c.execute("SELECT * FROM restaurants WHERE code=?", (code.upper(),)))
    if not r: raise HTTPException(404, "Restaurant not found. Check the code.")
    if not r["active"]: raise HTTPException(403, "This restaurant is currently inactive")
    return r

def pub_restaurant(r):
    d = {k: r[k] for k in ("id","code","name","location","phone","gst_percent","online_on","active")}
    d["access_open"] = r.get("access_open") or DEFAULT_ACCESS_OPEN
    d["access_close"] = r.get("access_close") or DEFAULT_ACCESS_CLOSE
    d["access_open_now"] = access_open_now(r)
    d["access_hours_label"] = access_hours_label(r)
    d["auto_cleanup"] = 1 if r.get("auto_cleanup", 1) else 0
    return d

def _mins(hhmm, default):
    try:
        h, m = str(hhmm).split(":"); h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59: return h * 60 + m
    except Exception: pass
    return default

def access_open_now(r, at=None):
    """Customer access window (IST). Equal open/close = open 24 hours.
    Close earlier than open = overnight window (e.g. 18:00-02:00)."""
    o = _mins(r.get("access_open"), 10 * 60 + 15); cl = _mins(r.get("access_close"), 22 * 60)
    if o == cl: return True
    t = at or now_ist(); cur = t.hour * 60 + t.minute
    return o <= cur < cl if o < cl else (cur >= o or cur < cl)

def _fmt12(hhmm):
    mins = _mins(hhmm, 0); h, m = divmod(mins, 60)
    ap = "AM" if h < 12 else "PM"; h12 = h % 12 or 12
    return f"{h12}:{m:02d} {ap}"

def access_hours_label(r):
    o = r.get("access_open") or DEFAULT_ACCESS_OPEN; cl = r.get("access_close") or DEFAULT_ACCESS_CLOSE
    if _mins(o, 0) == _mins(cl, 1): return "Open 24 hours"
    return f"{_fmt12(o)} – {_fmt12(cl)} IST"

def require_access_open(r, what="Online orders"):
    if not access_open_now(r):
        raise HTTPException(403, f"{what} are closed right now. "
                            f"We accept them {access_hours_label(r)}. Please come back then.")

# ---------- models ----------
class OwnerLogin(BaseModel): username: str = Field(max_length=60); password: str = Field(max_length=200)
class OwnerPass(BaseModel): current: str; new: str
class RestaurantIn(BaseModel):
    code: str; name: str; passcode: str; location: str = ""; phone: str = ""; upi_id: str = ""
class RestaurantEdit(BaseModel):
    name: str = ""; location: str = ""; phone: str = ""; upi_id: str = ""
    gst_percent: float = 5; online_on: int = 1; active: int = 1; passcode: str = ""
class OpenRestaurant(BaseModel): code: str = Field(max_length=30); passcode: str = Field(max_length=100)
class StaffLogin(BaseModel): code: str = Field(max_length=30); staff_id: int; pin: str = Field(max_length=10)
class PinChange(BaseModel): current: str; new: str
class StaffIn(BaseModel): name: str; role: str; shift: str = "Flexible"; pin: str = "1234"
class MenuIn(BaseModel): name: str; category: str; price: float; veg: int = 1; available: int = 1; stock: int = 50
class MenuAvailIn(BaseModel): available: int
class TableIn(BaseModel): name: str; seats: int = 4
class ItemIn(BaseModel): menu_item_id: int; qty: int = 1; note: str = ""
class OrderIn(BaseModel):
    type: str = "dinein"; table_id: int | None = None; waiter_id: int | None = None
    customer_name: str = ""; phone: str = ""; address: str = ""; items: list[ItemIn] = []
class StatusIn(BaseModel): status: str
class AssignIn(BaseModel): waiter_id: int
class DiscountIn(BaseModel): discount_percent: float
class PayIn(BaseModel): amount: float; method: str = "cash"
class PublicOrderIn(BaseModel):
    customer_name: str; phone: str; type: str = "pickup"; address: str = ""; items: list[ItemIn]
class ReservationIn(BaseModel):
    name: str; phone: str; rdate: str; rtime: str; guests: int = 2; table_id: int | None = None
    allow_another: bool = False  # explicit "Book another table" only; accidental dup still guarded
class PartnerOrderIn(BaseModel):
    platform: str; partner_order_id: str = ""; customer_name: str = ""; phone: str = ""
    amount: float = 0; items: list[ItemIn] = []
class SettingsIn(BaseModel):
    name: str = ""; location: str = ""; phone: str = ""; upi_id: str = ""
    gst_percent: float = 5; online_on: int = 1
    access_open: str | None = None; access_close: str | None = None
    auto_cleanup: int | None = None

# ---------- serializers ----------
def order_dict(c, o, role, detail=False):
    items = rows(c.execute("SELECT * FROM order_items WHERE order_id=? ORDER BY id", (o["id"],)))
    d = dict(o)
    raw_phone = re.sub(r"\D", "", str(o.get("phone") or ""))[-10:]
    if raw_phone and role in ("Admin", "Manager", "Cashier"):
        hist = one(c.execute(
            "SELECT COUNT(*) total, SUM(status='paid') paid, SUM(status='no_show') no_shows,"
            " SUM(status='rejected') rejected FROM orders WHERE restaurant_id=? AND phone LIKE ?",
            (o["restaurant_id"], "%" + raw_phone))) or {}
        flag = one(c.execute("SELECT no_shows, blocked FROM customer_flags WHERE restaurant_id=? AND phone=?",
                             (o["restaurant_id"], raw_phone)))
        d["customer_history"] = {
            "total_orders": hist.get("total") or 0, "paid_orders": hist.get("paid") or 0,
            "no_shows": max(hist.get("no_shows") or 0, flag["no_shows"] if flag else 0),
            "rejected": hist.get("rejected") or 0,
            "blocked": bool(flag and flag["blocked"])}
        if detail and str(o["type"]).startswith("online") and o["status"] not in ("paid", "cancelled", "rejected"):
            d["confirm_phone"] = raw_phone  # staff must call/WhatsApp to confirm
    if not (detail and role == "Admin"):
        d["phone"] = mask_phone(d.get("phone"))
    tbl = one(c.execute("SELECT name FROM tables_ WHERE id=?", (o["table_id"],))) if o["table_id"] else None
    d["table_name"] = tbl["name"] if tbl else ""
    w = one(c.execute("SELECT name FROM staff WHERE id=?", (o["waiter_id"],))) if o["waiter_id"] else None
    d["waiter_name"] = w["name"] if w else ""
    if role in AMOUNT_ROLES:
        sub = round(sum(i["price"] * i["qty"] for i in items), 2)
        disc = round(sub * o["discount_percent"] / 100, 2)
        gstp = c.execute("SELECT gst_percent FROM restaurants WHERE id=?", (o["restaurant_id"],)).fetchone()[0]
        gst = round((sub - disc) * gstp / 100, 2)
        paid = c.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE order_id=?", (o["id"],)).fetchone()[0]
        d.update(subtotal=sub, discount=disc, gst=gst, gst_percent=gstp,
                 total=round(sub - disc + gst, 2), paid=round(paid, 2),
                 balance=round(sub - disc + gst - paid, 2))
        d["payments"] = rows(c.execute(
            "SELECT id,amount,method,by_staff,created FROM payments WHERE order_id=? ORDER BY id",
            (o["id"],)))
    else:
        for i in items: i.pop("price", None)
    d["items"] = items
    return d

def get_order(c, rid, oid):
    o = one(c.execute("SELECT * FROM orders WHERE id=? AND restaurant_id=?", (oid, rid)))
    if not o: raise HTTPException(404, "Order not found")
    return o

ACTIVE_ORDER_SQL = "status NOT IN ('paid','cancelled','rejected','no_show')"

def active_table_order(c, rid, table_id):
    """The one live dine-in order on a table, if any. A table must never
    carry two separate bills: a second order on an occupied table adds
    its items to this order instead (add-on ticket, one bill)."""
    return one(c.execute(
        f"SELECT * FROM orders WHERE restaurant_id=? AND table_id=? AND type='dinein' "
        f"AND {ACTIVE_ORDER_SQL} ORDER BY id", (rid, table_id)))

def sync_table_status(c, rid, table_id):
    """Table status follows its live order, never the other way round —
    so Occupied shows immediately after the first order and Free only
    once no active order remains on the table."""
    if not table_id: return
    o = active_table_order(c, rid, table_id)
    status = ("billed" if o and o["status"] == "billed" else "occupied") if o else "free"
    c.execute("UPDATE tables_ SET status=? WHERE id=? AND restaurant_id=?",
              (status, table_id, rid))

def add_items(c, rid, order, items, actor, defer_kitchen=False):
    if not items: raise HTTPException(400, "Add at least one item")
    if len(items) > 100: raise HTTPException(400, "Too many items in one order")
    tid = None
    if not defer_kitchen:
        cur = c.execute("INSERT INTO kitchen_tickets(restaurant_id,order_id,created) VALUES(?,?,?)",
                        (rid, order["id"], now())); tid = cur.lastrowid
    for it in items:
        m = one(c.execute("SELECT * FROM menu_items WHERE id=? AND restaurant_id=?", (it.menu_item_id, rid)))
        if not m: raise HTTPException(400, "Menu item not found")
        if not m["available"]: raise HTTPException(400, f"{m['name']} is not available")
        if it.qty < 1 or it.qty > 200: raise HTTPException(400, "Quantity must be 1-200")
        c.execute("INSERT INTO order_items(order_id,menu_item_id,name,price,qty,note,ticket_id) VALUES(?,?,?,?,?,?,?)",
                  (order["id"], m["id"], m["name"], m["price"], it.qty, clean(it.note, 200), tid))
        if not defer_kitchen:
            c.execute("UPDATE menu_items SET stock=MAX(stock-?,0) WHERE id=?", (it.qty, m["id"]))
    audit(c, rid, actor, f"Items added to {order['code']}" + (f" (ticket #{tid})" if tid else " (awaiting confirmation)"))
    return tid

def create_order(c, rid, type_, table_id, waiter_id, name, phone, address, items, actor, defer_kitchen=False):
    token = next_counter(c, rid, "token")
    code = f"ORD-{now_ist():%y%m%d}-{token:04d}"
    status = "pending_confirmation" if defer_kitchen else "new"
    cur = c.execute("INSERT INTO orders(restaurant_id,code,token,type,table_id,waiter_id,customer_name,phone,address,status,created)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, code, token, type_, table_id, waiter_id, clean(name, 80),
                     clean(phone, 20), clean(address, 300), status, now()))
    oid = cur.lastrowid
    if table_id:
        sync_table_status(c, rid, table_id)
    o = get_order(c, rid, oid)
    add_items(c, rid, o, items, actor, defer_kitchen=defer_kitchen)
    audit(c, rid, actor, f"Order {code} created ({type_})" + (" — pending confirmation" if defer_kitchen else ""))
    return get_order(c, rid, oid)

# ---------- owner ----------
@app.post("/api/owner/login")
def owner_login(body: OwnerLogin, req: Request):
    rate_limit(req, "owner-login:" + body.username.strip().lower(), 20)
    c = db(); o = one(c.execute("SELECT * FROM owners WHERE username=?", (body.username.strip(),)))
    if not o or not verify(body.password, o["pass_hash"]):
        c.close(); raise HTTPException(401, "Wrong username or password")
    tok = make_session(c, "owner", owner_id=o["id"]); c.commit(); c.close()
    return {"token": tok, "must_change": bool(o["must_change"])}

@app.post("/api/owner/password")
def owner_password(body: OwnerPass, req: Request):
    s = owner_auth(req); c = s["_c"]
    o = one(c.execute("SELECT * FROM owners WHERE id=?", (s["owner_id"],)))
    if not verify(body.current, o["pass_hash"]): c.close(); raise HTTPException(401, "Current password is wrong")
    if len(body.new) < 6: c.close(); raise HTTPException(400, "New password must be at least 6 characters")
    c.execute("UPDATE owners SET pass_hash=?, must_change=0, token_version=COALESCE(token_version,0)+1 WHERE id=?",
              (hash_secret(body.new), o["id"]))
    tok = make_session(c, "owner", owner_id=o["id"])
    c.commit(); c.close(); return {"ok": True, "token": tok}

@app.post("/api/owner/recovery-code")
def owner_recovery_code(req: Request):
    """Generate a one-time recovery code (shown once, stored hashed)."""
    s = owner_auth(req); c = s["_c"]
    code = "-".join(secrets.token_hex(2).upper() for _ in range(4))  # XXXX-XXXX-XXXX-XXXX
    c.execute("UPDATE owners SET recovery_hash=? WHERE id=?",
              (hash_secret(code.replace("-", "")), s["owner_id"]))
    c.commit(); c.close()
    return {"recovery_code": code,
            "note": "Write this down and keep it safe. It works once. Generating a new code cancels the old one."}

class OwnerRecover(BaseModel):
    username: str = Field(max_length=60); recovery_code: str = Field(max_length=40)
    new_password: str = Field(max_length=200)
@app.post("/api/owner/recover")
def owner_recover(body: OwnerRecover, req: Request):
    rate_limit(req, "owner-recover:" + body.username.strip().lower(), 10)
    c = db(); o = one(c.execute("SELECT * FROM owners WHERE username=?", (body.username.strip(),)))
    code = re.sub(r"[^A-Za-z0-9]", "", body.recovery_code).upper()
    if not o or not o.get("recovery_hash") or not verify(code, o["recovery_hash"]):
        c.close(); raise HTTPException(401, "Wrong username or recovery code")
    if len(body.new_password) < 6:
        c.close(); raise HTTPException(400, "New password must be at least 6 characters")
    c.execute("UPDATE owners SET pass_hash=?, recovery_hash='', must_change=0 WHERE id=?",
              (hash_secret(body.new_password), o["id"]))
    c.execute("UPDATE owners SET token_version=COALESCE(token_version,0)+1 WHERE id=?", (o["id"],))
    c.commit(); c.close()
    return {"ok": True, "note": "Password reset. Sign in and generate a new recovery code."}

class PinResetIn(BaseModel): pin: str = ""
@app.get("/api/owner/restaurants/{rid}/staff")
def owner_staff_list(rid: int, req: Request):
    s = owner_auth(req); c = s["_c"]
    out = rows(c.execute("SELECT id,name,role,shift,active FROM staff WHERE restaurant_id=? ORDER BY id", (rid,)))
    c.close(); return out

@app.post("/api/owner/restaurants/{rid}/staff/{sid}/reset-pin")
def owner_reset_pin(rid: int, sid: int, body: PinResetIn, req: Request):
    """Owner resets any staff/Admin PIN (forgot-PIN recovery). Temporary, forced change."""
    s = owner_auth(req); c = s["_c"]
    st = one(c.execute("SELECT * FROM staff WHERE id=? AND restaurant_id=?", (sid, rid)))
    if not st: c.close(); raise HTTPException(404, "Staff not found in this restaurant")
    pin = body.pin.strip() or f"{secrets.randbelow(9000) + 1000}"
    if not (pin.isdigit() and len(pin) == 4):
        c.close(); raise HTTPException(400, "PIN must be exactly 4 digits")
    c.execute("UPDATE staff SET pin_hash=?, must_change=1, failed=0, locked_until=NULL WHERE id=?",
              (hash_secret(pin), sid))
    c.execute("UPDATE staff SET token_version=COALESCE(token_version,0)+1 WHERE id=?", (sid,))
    audit(c, rid, "owner", f"PIN reset by owner for {st['name']} ({st['role']})")
    c.commit(); c.close()
    return {"ok": True, "staff": st["name"], "temporary_pin": pin,
            "note": "Give this temporary PIN to them; they must change it on next login."}

@app.get("/api/owner/restaurants")
def owner_restaurants(req: Request):
    s = owner_auth(req); c = s["_c"]
    out = []
    for r in rows(c.execute("SELECT * FROM restaurants ORDER BY id")):
        d = pub_restaurant(r); d["upi_id"] = r["upi_id"]
        d["staff_count"] = c.execute("SELECT COUNT(*) FROM staff WHERE restaurant_id=? AND active=1", (r["id"],)).fetchone()[0]
        d["today_orders"] = c.execute("SELECT COUNT(*) FROM orders WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=?",
                                       (r["id"], today())).fetchone()[0]
        out.append(d)
    c.close(); return out

@app.post("/api/owner/restaurants")
def owner_create(body: RestaurantIn, req: Request):
    s = owner_auth(req); c = s["_c"]
    code = body.code.strip().upper()
    if len(code) < 3 or not code.isalnum():
        c.close(); raise HTTPException(400, "Code must be at least 3 letters/numbers")
    if c.execute("SELECT id FROM restaurants WHERE code=?", (code,)).fetchone():
        c.close(); raise HTTPException(400, "That restaurant code is already used")
    if len(body.passcode) < 4:
        c.close(); raise HTTPException(400, "Passcode must be at least 4 characters")
    try: phone = validate_phone(body.phone, required=False)
    except HTTPException: c.close(); raise
    cur = c.execute("INSERT INTO restaurants(code,name,passcode_hash,location,phone,upi_id,created) VALUES(?,?,?,?,?,?,?)",
                    (code, body.name.strip(), hash_secret(body.passcode), body.location, phone, body.upi_id, now()))
    rid = cur.lastrowid
    c.execute("INSERT INTO staff(restaurant_id,name,role,shift,pin_hash) VALUES(?,?,?,?,?)",
              (rid, "Admin", "Admin", "Flexible", hash_secret("1111")))
    for name, cat, price, veg in MENU:
        c.execute("INSERT INTO menu_items(restaurant_id,name,category,price,veg) VALUES(?,?,?,?,?)", (rid, name, cat, price, veg))
    for i in range(1, 13):
        c.execute("INSERT INTO tables_(restaurant_id,name,seats) VALUES(?,?,?)", (rid, f"T{i}", 4))
    audit(c, rid, "owner", f"Restaurant {body.name} created")
    c.commit(); c.close()
    return {"ok": True, "code": code, "note": "Admin staff PIN is temporarily 1111 — change it after first login."}

@app.put("/api/owner/restaurants/{rid}")
def owner_edit(rid: int, body: RestaurantEdit, req: Request):
    s = owner_auth(req); c = s["_c"]
    r = one(c.execute("SELECT * FROM restaurants WHERE id=?", (rid,)))
    if not r: c.close(); raise HTTPException(404, "Restaurant not found")
    try: phone = validate_phone(body.phone, required=False)
    except HTTPException: c.close(); raise
    c.execute("UPDATE restaurants SET name=?,location=?,phone=?,upi_id=?,gst_percent=?,online_on=?,active=? WHERE id=?",
              (body.name or r["name"], body.location, phone, body.upi_id,
               body.gst_percent, body.online_on, body.active, rid))
    if body.passcode:
        if len(body.passcode) < 4: c.close(); raise HTTPException(400, "Passcode must be at least 4 characters")
        c.execute("UPDATE restaurants SET passcode_hash=? WHERE id=?", (hash_secret(body.passcode), rid))
    audit(c, rid, "owner", "Restaurant updated by owner")
    c.commit(); c.close(); return {"ok": True}

# ---------- restaurant open + staff login ----------
@app.post("/api/open")
def open_restaurant(body: OpenRestaurant, req: Request):
    rate_limit(req, "open:" + body.code.strip().upper(), 30)
    c = db(); r = restaurant_by_code(c, body.code)
    if not verify(body.passcode, r["passcode_hash"]):
        c.close(); raise HTTPException(401, "Wrong restaurant passcode")
    staff = rows(c.execute("SELECT id,name,role,shift FROM staff WHERE restaurant_id=? AND active=1 ORDER BY id", (r["id"],)))
    c.close(); return {"restaurant": pub_restaurant(r), "staff": staff}

@app.post("/api/staff/login")
def staff_login(body: StaffLogin, req: Request):
    rate_limit(req, f"pin:{body.code.strip().upper()}:{body.staff_id}", 30)
    c = db(); r = restaurant_by_code(c, body.code)
    st = one(c.execute("SELECT * FROM staff WHERE id=? AND restaurant_id=? AND active=1", (body.staff_id, r["id"])))
    if not st: c.close(); raise HTTPException(404, "Staff not found")
    if st["locked_until"] and st["locked_until"] > now():
        c.close(); raise HTTPException(423, "Locked after wrong PINs. Try again in 15 minutes.")
    if not verify(body.pin, st["pin_hash"]):
        failed = st["failed"] + 1
        locked = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15)).isoformat(timespec="seconds") if failed >= 5 else None
        c.execute("UPDATE staff SET failed=?, locked_until=? WHERE id=?", (failed, locked, st["id"]))
        c.commit(); c.close()
        raise HTTPException(401, "Wrong PIN" + (" — locked for 15 minutes" if locked else ""))
    c.execute("UPDATE staff SET failed=0, locked_until=NULL WHERE id=?", (st["id"],))
    tok = make_session(c, "staff", staff_id=st["id"], rid=r["id"])
    audit(c, r["id"], st["name"], "Signed in"); c.commit(); c.close()
    return {"token": tok, "staff": {k: st[k] for k in ("id","name","role","shift")},
            "restaurant": pub_restaurant(r), "must_change": bool(st["must_change"])}

@app.post("/api/staff/pin")
def change_pin(body: PinChange, req: Request):
    s = staff_auth(req); c = s["_c"]; st = s["staff"]
    if not verify(body.current, st["pin_hash"]): c.close(); raise HTTPException(401, "Current PIN is wrong")
    if not (body.new.isdigit() and len(body.new) == 4):
        c.close(); raise HTTPException(400, "New PIN must be exactly 4 digits")
    c.execute("UPDATE staff SET pin_hash=?, must_change=0, token_version=COALESCE(token_version,0)+1 WHERE id=?",
              (hash_secret(body.new), st["id"]))
    tok = make_session(c, "staff", staff_id=st["id"], rid=st["restaurant_id"])
    c.commit(); c.close(); return {"ok": True, "token": tok}

@app.post("/api/logout")
def logout(req: Request):
    tok = (req.headers.get("authorization") or "").replace("Bearer ", "")
    c = db()
    payload = parse_token(tok)
    if payload and payload.get("jti"):
        exp = datetime.fromtimestamp(int(payload["exp"])).isoformat(timespec="seconds")
        c.execute("INSERT OR IGNORE INTO revoked_tokens(jti,expires) VALUES(?,?)",
                  (payload["jti"], exp))
    c.execute("DELETE FROM sessions WHERE token=?", (tok,))
    c.execute("DELETE FROM revoked_tokens WHERE expires < ?", (now(),))
    c.commit(); c.close()
    return {"ok": True}

@app.get("/api/session")
def session_info(req: Request):
    """Validate current token (staff or owner) and return a fresh 30-day one."""
    s = auth(req); c = s["_c"]
    if s["kind"] == "staff":
        s = staff_auth(req)
        tok = make_session(c, "staff", staff_id=s["staff"]["id"], rid=s["rid"])
        st = s["staff"]
        r = one(c.execute("SELECT * FROM restaurants WHERE id=?", (s["rid"],)))
        out = {"ok": True, "token": tok,
               "staff": {k: st[k] for k in ("id", "name", "role", "shift")},
               "restaurant": pub_restaurant(r) if r else None,
               "must_change": bool(st["must_change"])}
    else:
        s = owner_auth(req)
        out = {"ok": True, "token": make_session(c, "owner", owner_id=s["owner_id"])}
    c.close(); return out

# ---------- dashboard / menu / tables ----------
@app.get("/api/dashboard")
def dashboard(req: Request):
    s = staff_auth(req); c = s["_c"]; rid, role = s["rid"], s["staff"]["role"]
    d = {"role": role, "name": s["staff"]["name"]}
    d["active_orders"] = c.execute("SELECT COUNT(*) FROM orders WHERE restaurant_id=? AND status NOT IN ('paid','cancelled','rejected','no_show')", (rid,)).fetchone()[0]
    d["pending_confirmation"] = c.execute("SELECT COUNT(*) FROM orders WHERE restaurant_id=? AND status='pending_confirmation'", (rid,)).fetchone()[0]
    d["kitchen_pending"] = c.execute("SELECT COUNT(*) FROM kitchen_tickets WHERE restaurant_id=? AND status IN ('pending','preparing')", (rid,)).fetchone()[0]
    d["tables_free"] = c.execute(
        "SELECT COUNT(*) FROM tables_ t WHERE t.restaurant_id=? AND COALESCE(t.active,1)=1 "
        "AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.restaurant_id=t.restaurant_id "
        "AND o.table_id=t.id AND o.type='dinein' "
        "AND o.status NOT IN ('paid','cancelled','rejected','no_show'))", (rid,)).fetchone()[0]
    d["today_reservations"] = c.execute("SELECT COUNT(*) FROM reservations WHERE restaurant_id=? AND rdate=? AND status='booked'", (rid, today())).fetchone()[0]
    r = one(c.execute("SELECT online_on FROM restaurants WHERE id=?", (rid,))); d["online_on"] = r["online_on"]
    if role in AMOUNT_ROLES:
        d["today_amount"] = round(c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM payments WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=?",
            (rid, today())).fetchone()[0], 2)
        d["today_orders"] = c.execute("SELECT COUNT(*) FROM orders WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=?", (rid, today())).fetchone()[0]
    if role == "Waiter":
        d["my_orders"] = c.execute("SELECT COUNT(*) FROM orders WHERE restaurant_id=? AND waiter_id=? AND status NOT IN ('paid','cancelled')",
                                   (rid, s["staff"]["id"])).fetchone()[0]
        d["unread"] = c.execute("SELECT COUNT(*) FROM notifications WHERE staff_id=? AND is_read=0", (s["staff"]["id"],)).fetchone()[0]
    c.close(); return d

@app.get("/api/menu")
def get_menu(req: Request):
    s = staff_auth(req); c = s["_c"]
    out = rows(c.execute("SELECT * FROM menu_items WHERE restaurant_id=? ORDER BY category,name", (s["rid"],)))
    if s["staff"]["role"] == "Kitchen":
        for m in out: m.pop("price", None)
    c.close(); return out

def _menu_values(body):
    name, category = clean(body.name, 80), clean(body.category, 40) or "General"
    if not name or not (0 <= body.price <= 100000):
        raise HTTPException(400, "Enter a valid item name and price")
    return (name, category, round(body.price, 2), 1 if body.veg else 0,
            1 if body.available else 0, max(0, min(body.stock, 100000)))

@app.post("/api/menu")
def add_menu(body: MenuIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    try: vals = _menu_values(body)
    except HTTPException: c.close(); raise
    cur = c.execute("INSERT INTO menu_items(restaurant_id,name,category,price,veg,available,stock) VALUES(?,?,?,?,?,?,?)",
                    (s["rid"],) + vals)
    audit(c, s["rid"], s["staff"]["name"], f"Menu item added: {vals[0]}")
    c.commit(); c.close(); return {"ok": True, "id": cur.lastrowid}

@app.put("/api/menu/{mid}")
def edit_menu(mid: int, body: MenuIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    try: vals = _menu_values(body)
    except HTTPException: c.close(); raise
    cur = c.execute("UPDATE menu_items SET name=?,category=?,price=?,veg=?,available=?,stock=? WHERE id=? AND restaurant_id=?",
                    vals + (mid, s["rid"]))
    if cur.rowcount == 0: c.close(); raise HTTPException(404, "Menu item not found")
    audit(c, s["rid"], s["staff"]["name"], f"Menu item edited: {vals[0]}")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/menu/{mid}/availability")
def menu_availability(mid: int, body: MenuAvailIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    m = one(c.execute("SELECT name FROM menu_items WHERE id=? AND restaurant_id=?", (mid, s["rid"])))
    if not m: c.close(); raise HTTPException(404, "Menu item not found")
    avail = 1 if body.available else 0
    c.execute("UPDATE menu_items SET available=? WHERE id=? AND restaurant_id=?", (avail, mid, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"],
          f"Menu item {'made available' if avail else 'made unavailable'}: {m['name']}")
    c.commit(); c.close(); return {"ok": True, "available": avail}

@app.delete("/api/menu/{mid}")
def del_menu(mid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    m = one(c.execute("SELECT name FROM menu_items WHERE id=? AND restaurant_id=?", (mid, s["rid"])))
    if not m: c.close(); raise HTTPException(404, "Menu item not found")
    c.execute("DELETE FROM menu_items WHERE id=? AND restaurant_id=?", (mid, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"], f"Menu item deleted: {m['name']}")
    c.commit(); c.close(); return {"ok": True}

@app.get("/api/tables")
def get_tables(req: Request):
    s = staff_auth(req); c = s["_c"]
    out = rows(c.execute("SELECT * FROM tables_ WHERE restaurant_id=? ORDER BY COALESCE(active,1) DESC, id", (s["rid"],)))
    for t in out:
        t["active"] = 1 if t.get("active") is None else t["active"]
        o = one(c.execute("SELECT id,code,status,waiter_id FROM orders WHERE restaurant_id=? AND table_id=? "
                          "AND status NOT IN ('paid','cancelled','rejected','no_show') ORDER BY id DESC", (s["rid"], t["id"])))
        t["order"] = o
        # Status is derived from the live order so it can never disagree:
        # active order -> Occupied immediately, none -> Free.
        if o:
            t["status"] = "billed" if o["status"] == "billed" else "occupied"
        elif t["status"] in ("occupied", "billed"):
            t["status"] = "free"
    c.close(); return out

def _table_values(c, rid, body, exclude_id=None):
    name = clean(body.name, 20)
    if not name: raise HTTPException(400, "Enter a table name or number")
    if not (1 <= body.seats <= 50): raise HTTPException(400, "Capacity must be 1-50 seats")
    dup = one(c.execute("SELECT id FROM tables_ WHERE restaurant_id=? AND COALESCE(active,1)=1 "
                        "AND LOWER(name)=LOWER(?) AND id IS NOT ?", (rid, name, exclude_id)))
    if dup: raise HTTPException(409, f"Table {name} already exists")
    return name, body.seats

@app.post("/api/tables")
def add_table(body: TableIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    try: name, seats = _table_values(c, s["rid"], body)
    except HTTPException: c.close(); raise
    cur = c.execute("INSERT INTO tables_(restaurant_id,name,seats,status,active) VALUES(?,?,?,'free',1)",
                    (s["rid"], name, seats))
    audit(c, s["rid"], s["staff"]["name"], f"Table added: {name} ({seats} seats)")
    c.commit(); c.close(); return {"ok": True, "id": cur.lastrowid}

@app.put("/api/tables/{tid}")
def edit_table(tid: int, body: TableIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    t = one(c.execute("SELECT * FROM tables_ WHERE id=? AND restaurant_id=?", (tid, s["rid"])))
    if not t: c.close(); raise HTTPException(404, "Table not found")
    try: name, seats = _table_values(c, s["rid"], body, exclude_id=tid)
    except HTTPException: c.close(); raise
    c.execute("UPDATE tables_ SET name=?,seats=? WHERE id=? AND restaurant_id=?", (name, seats, tid, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"], f"Table edited: {t['name']} -> {name} ({seats} seats)")
    c.commit(); c.close(); return {"ok": True}

@app.delete("/api/tables/{tid}")
def remove_table(tid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    t = one(c.execute("SELECT * FROM tables_ WHERE id=? AND restaurant_id=?", (tid, s["rid"])))
    if not t: c.close(); raise HTTPException(404, "Table not found")
    o = one(c.execute("SELECT code FROM orders WHERE restaurant_id=? AND table_id=? "
                      "AND status NOT IN ('paid','cancelled','rejected','no_show') ORDER BY id DESC", (s["rid"], tid)))
    if o:
        c.close(); raise HTTPException(409, f"Cannot remove Table {t['name']}: order {o['code']} is still active on it. Finish or cancel that order first.")
    r = one(c.execute("SELECT code,rdate,rtime FROM reservations WHERE restaurant_id=? AND table_id=? "
                      "AND status='booked' AND rdate>=? ORDER BY rdate,rtime", (s["rid"], tid, today())))
    if r:
        c.close(); raise HTTPException(409, f"Cannot remove Table {t['name']}: booking {r['code']} on {r['rdate']} {r['rtime']} is on it. Cancel or move that booking first.")
    c.execute("UPDATE tables_ SET active=0,status='free' WHERE id=? AND restaurant_id=?", (tid, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"], f"Table removed: {t['name']}")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/tables/{tid}/restore")
def restore_table(tid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    t = one(c.execute("SELECT * FROM tables_ WHERE id=? AND restaurant_id=?", (tid, s["rid"])))
    if not t: c.close(); raise HTTPException(404, "Table not found")
    dup = one(c.execute("SELECT id FROM tables_ WHERE restaurant_id=? AND COALESCE(active,1)=1 AND LOWER(name)=LOWER(?) AND id<>?",
                        (s["rid"], t["name"], tid)))
    if dup: c.close(); raise HTTPException(409, f"Table {t['name']} already exists")
    c.execute("UPDATE tables_ SET active=1,status='free' WHERE id=? AND restaurant_id=?", (tid, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"], f"Table restored: {t['name']}")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/tables/{tid}/free")
def free_table(tid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    o = active_table_order(c, s["rid"], tid)
    if o:
        c.close(); raise HTTPException(409, f"Table is occupied by order {o['code']} — finish or cancel that order first")
    c.execute("UPDATE tables_ SET status='free' WHERE id=? AND restaurant_id=? AND COALESCE(active,1)=1", (tid, s["rid"]))
    c.commit(); c.close(); return {"ok": True}

# ---------- orders ----------
@app.get("/api/orders")
def list_orders(req: Request, status: str = ""):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    q = "SELECT * FROM orders WHERE restaurant_id=?"; args = [s["rid"]]
    if s["staff"]["role"] == "Waiter":
        q += " AND waiter_id=?"; args.append(s["staff"]["id"])
    if status: q += " AND status=?"; args.append(status)
    q += " ORDER BY id DESC LIMIT 200"
    out = [order_dict(c, o, s["staff"]["role"]) for o in rows(c.execute(q, args))]
    c.close(); return out

@app.post("/api/orders")
def new_order(body: OrderIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    waiter_id = body.waiter_id
    if s["staff"]["role"] == "Waiter": waiter_id = s["staff"]["id"]
    tbl = None
    if body.table_id:
        tbl = one(c.execute("SELECT id,name FROM tables_ WHERE id=? AND restaurant_id=? AND COALESCE(active,1)=1", (body.table_id, s["rid"])))
        if not tbl:
            c.close(); raise HTTPException(400, "Table not found")
    try:
        phone = validate_phone(body.phone, required=False)
        # One active dine-in order per table: ordering again on an occupied
        # table adds the items to the existing order (add-on kitchen ticket,
        # one bill) instead of opening a second separate bill.
        existing = active_table_order(c, s["rid"], body.table_id) \
            if body.type == "dinein" and body.table_id else None
        if existing:
            if s["staff"]["role"] == "Waiter" and existing["waiter_id"] not in (None, s["staff"]["id"]):
                raise HTTPException(409, f"Table {tbl['name']} is occupied by order {existing['code']} "
                                         "assigned to another waiter")
            tid = add_items(c, s["rid"], existing, body.items, s["staff"]["name"])
            if existing["status"] in ("ready", "served", "billed"):
                c.execute("UPDATE orders SET status='preparing' WHERE id=?", (existing["id"],))
            if waiter_id and not existing["waiter_id"]:
                c.execute("UPDATE orders SET waiter_id=? WHERE id=?", (waiter_id, existing["id"]))
            if body.customer_name and not existing["customer_name"]:
                c.execute("UPDATE orders SET customer_name=? WHERE id=?",
                          (clean(body.customer_name, 80), existing["id"]))
            if phone and not existing["phone"]:
                c.execute("UPDATE orders SET phone=? WHERE id=?", (phone, existing["id"]))
            sync_table_status(c, s["rid"], body.table_id)
            audit(c, s["rid"], s["staff"]["name"],
                  f"Items added to {existing['code']} on occupied Table {tbl['name']} (one bill)")
            d = order_dict(c, get_order(c, s["rid"], existing["id"]), s["staff"]["role"], detail=True)
            d["added_to_existing"] = True; d["new_ticket_id"] = tid
            d["message"] = (f"Table {tbl['name']} already has order {existing['code']} — "
                            "items added to the same bill")
            c.commit(); c.close(); return d
        o = create_order(c, s["rid"], body.type, body.table_id, waiter_id,
                         body.customer_name, phone, body.address, body.items, s["staff"]["name"])
    except HTTPException:
        c.rollback(); c.close(); raise
    d = order_dict(c, o, s["staff"]["role"]); c.commit(); c.close(); return d

@app.post("/api/orders/partner")
def partner_order(body: PartnerOrderIn, req: Request):
    """Manual Zomato/Swiggy entry. No fake API: auto orders need partner
    registration/approval with the platform; staff copy the order here so
    kitchen + billing see it marked ZOMATO/SWIGGY."""
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    platform = body.platform.strip().lower()
    if platform not in ("zomato", "swiggy"):
        c.close(); raise HTTPException(400, "Choose Zomato or Swiggy")
    pid = clean(body.partner_order_id, 60)
    if pid and one(c.execute("SELECT id FROM orders WHERE restaurant_id=? AND partner_platform=? "
                             "AND partner_order_id=? AND status NOT IN ('cancelled','rejected')",
                             (s["rid"], platform, pid))):
        c.close(); raise HTTPException(409, f"{platform.upper()} order {pid} is already entered")
    if body.amount < 0 or body.amount > 1000000:
        c.close(); raise HTTPException(400, "Enter a valid amount")
    try:
        phone = validate_phone(body.phone, required=False)
        o = create_order(c, s["rid"], platform, None, None,
                         body.customer_name or platform.upper() + " customer",
                         phone, "", body.items, s["staff"]["name"])
    except HTTPException:
        c.rollback(); c.close(); raise
    c.execute("UPDATE orders SET partner_platform=?, partner_order_id=?, partner_amount=? WHERE id=?",
              (platform, pid, round(body.amount, 2), o["id"]))
    if body.amount > 0:
        # Amount already paid on the platform / collected: record it so the
        # bill balance is right. Method shows as ZOMATO/SWIGGY in history.
        c.execute("INSERT INTO payments(restaurant_id,order_id,amount,method,by_staff,created)"
                  " VALUES(?,?,?,?,?,?)",
                  (s["rid"], o["id"], round(body.amount, 2), platform,
                   s["staff"]["name"], now()))
    audit(c, s["rid"], s["staff"]["name"],
          f"{platform.upper()} order {pid or o['code']} entered manually -> kitchen")
    d = order_dict(c, get_order(c, s["rid"], o["id"]), s["staff"]["role"], detail=True)
    c.commit(); c.close(); return d

@app.get("/api/orders/{oid}")
def one_order(oid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if s["staff"]["role"] == "Waiter" and o["waiter_id"] != s["staff"]["id"]:
        c.close(); raise HTTPException(403, "This order is assigned to another waiter")
    d = order_dict(c, o, s["staff"]["role"], detail=True); c.close(); return d

@app.post("/api/orders/{oid}/items")
def add_order_items(oid: int, items: list[ItemIn], req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] in ("paid", "cancelled", "rejected", "no_show"): c.close(); raise HTTPException(400, "Order is closed")
    if o["status"] == "pending_confirmation":
        c.close(); raise HTTPException(400, "Confirm this online order first, then add items")
    if s["staff"]["role"] == "Waiter" and o["waiter_id"] != s["staff"]["id"]:
        c.close(); raise HTTPException(403, "This order is assigned to another waiter")
    try:
        tid = add_items(c, s["rid"], o, items, s["staff"]["name"])
    except HTTPException:
        c.rollback(); c.close(); raise
    if o["status"] in ("ready", "served"):
        c.execute("UPDATE orders SET status='preparing' WHERE id=?", (oid,))
    d = order_dict(c, get_order(c, s["rid"], oid), s["staff"]["role"])
    d["new_ticket_id"] = tid; c.commit(); c.close(); return d

@app.post("/api/orders/{oid}/status")
def order_status(oid: int, body: StatusIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier", "Waiter"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if body.status not in ("new","preparing","ready","served","billed","cancelled"):
        c.close(); raise HTTPException(400, "Invalid status")
    if o["status"] in ("pending_confirmation", "rejected", "no_show"):
        c.close(); raise HTTPException(400, "Use Confirm / Reject / No-show for this order")
    if s["staff"]["role"] == "Waiter" and o["waiter_id"] != s["staff"]["id"]:
        c.close(); raise HTTPException(403, "This order is assigned to another waiter")
    c.execute("UPDATE orders SET status=? WHERE id=?", (body.status, oid))
    if body.status == "cancelled" and o["table_id"]:
        sync_table_status(c, s["rid"], o["table_id"])
    audit(c, s["rid"], s["staff"]["name"], f"{o['code']} -> {body.status}")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/orders/{oid}/assign")
def assign_waiter(oid: int, body: AssignIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    w = one(c.execute("SELECT * FROM staff WHERE id=? AND restaurant_id=? AND role='Waiter' AND active=1",
                      (body.waiter_id, s["rid"])))
    if not w: c.close(); raise HTTPException(400, "Waiter not found")
    c.execute("UPDATE orders SET waiter_id=? WHERE id=?", (w["id"], oid))
    c.execute("INSERT INTO notifications(restaurant_id,staff_id,message,created) VALUES(?,?,?,?)",
              (s["rid"], w["id"], f"Order {o['code']} assigned to you", now()))
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/orders/{oid}/confirm")
def confirm_order(oid: int, req: Request):
    """Online order confirmed by staff (called/WhatsApped customer) -> kitchen ticket created now."""
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] != "pending_confirmation":
        c.close(); raise HTTPException(400, "Only pending-confirmation orders can be confirmed")
    cur = c.execute("INSERT INTO kitchen_tickets(restaurant_id,order_id,created) VALUES(?,?,?)",
                    (s["rid"], oid, now())); tid = cur.lastrowid
    for it in rows(c.execute("SELECT * FROM order_items WHERE order_id=? AND ticket_id IS NULL", (oid,))):
        c.execute("UPDATE order_items SET ticket_id=? WHERE id=?", (tid, it["id"]))
        c.execute("UPDATE menu_items SET stock=MAX(stock-?,0) WHERE id=?", (it["qty"], it["menu_item_id"]))
    c.execute("UPDATE orders SET status='new' WHERE id=?", (oid,))
    audit(c, s["rid"], s["staff"]["name"], f"{o['code']} confirmed — sent to kitchen (ticket #{tid})")
    d = order_dict(c, get_order(c, s["rid"], oid), s["staff"]["role"], detail=True)
    c.commit(); c.close(); return d

@app.post("/api/orders/{oid}/reject")
def reject_order(oid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] != "pending_confirmation":
        c.close(); raise HTTPException(400, "Only pending-confirmation orders can be rejected")
    c.execute("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
    audit(c, s["rid"], s["staff"]["name"], f"{o['code']} rejected (not confirmed)")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/orders/{oid}/no-show")
def no_show_order(oid: int, req: Request):
    """Customer never came. Repeat no-shows (>=2) block the phone from online ordering."""
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] in ("paid", "cancelled", "rejected", "no_show"):
        c.close(); raise HTTPException(400, "This order is already closed")
    c.execute("UPDATE orders SET status='no_show' WHERE id=?", (oid,))
    c.execute("UPDATE kitchen_tickets SET status='done' WHERE order_id=? AND status!='done'", (oid,))
    if o["table_id"]:
        sync_table_status(c, s["rid"], o["table_id"])
    phone = re.sub(r"\D", "", str(o.get("phone") or ""))[-10:]
    blocked = False; count = 0
    if len(phone) == 10:
        c.execute("INSERT INTO customer_flags(restaurant_id,phone,no_shows,blocked,updated) VALUES(?,?,1,0,?) "
                  "ON CONFLICT(restaurant_id,phone) DO UPDATE SET no_shows=no_shows+1, updated=excluded.updated",
                  (s["rid"], phone, now()))
        flag = one(c.execute("SELECT * FROM customer_flags WHERE restaurant_id=? AND phone=?", (s["rid"], phone)))
        count = flag["no_shows"]
        if count >= 2 and not flag["blocked"]:
            c.execute("UPDATE customer_flags SET blocked=1 WHERE restaurant_id=? AND phone=?", (s["rid"], phone))
            blocked = True
        elif flag["blocked"]:
            blocked = True
    audit(c, s["rid"], s["staff"]["name"],
          f"{o['code']} marked no-show" + (f" — phone blocked from online ordering ({count} no-shows)" if blocked else ""))
    c.commit(); c.close()
    return {"ok": True, "no_shows": count, "blocked": blocked}

@app.get("/api/customers/flagged")
def flagged_customers(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    out = rows(c.execute("SELECT phone,no_shows,blocked,updated FROM customer_flags "
                         "WHERE restaurant_id=? ORDER BY no_shows DESC", (s["rid"],)))
    c.close(); return out

class UnblockIn(BaseModel): phone: str
@app.post("/api/customers/unblock")
def unblock_customer(body: UnblockIn, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    phone = validate_phone(body.phone)
    c.execute("UPDATE customer_flags SET blocked=0, no_shows=0, updated=? WHERE restaurant_id=? AND phone=?",
              (now(), s["rid"], phone))
    audit(c, s["rid"], s["staff"]["name"], f"Customer {mask_phone(phone)} unblocked from online ordering")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/orders/{oid}/discount")
def set_discount(oid: int, body: DiscountIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if not 0 <= body.discount_percent <= 100:
        c.close(); raise HTTPException(400, "Discount must be 0-100%")
    c.execute("UPDATE orders SET discount_percent=? WHERE id=?", (body.discount_percent, oid))
    d = order_dict(c, get_order(c, s["rid"], oid), s["staff"]["role"])
    c.commit(); c.close(); return d

def upi_payload(c, rid, amount, code):
    r = one(c.execute("SELECT name,upi_id FROM restaurants WHERE id=?", (rid,)))
    if not r["upi_id"]: return ""
    from urllib.parse import quote
    return (f"upi://pay?pa={quote(r['upi_id'])}&pn={quote(r['name'])}"
            f"&am={amount:.2f}&cu=INR&tn={quote(code)}")

@app.post("/api/orders/{oid}/display")
def send_display(oid: int, req: Request):
    s = staff_auth(req); require(s, "Admin", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] in ("pending_confirmation", "rejected", "no_show", "cancelled"):
        c.close(); raise HTTPException(400, "Confirm this order before billing")
    d = order_dict(c, o, s["staff"]["role"])
    payload = upi_payload(c, s["rid"], d["balance"], o["code"])
    if not payload:
        c.close(); raise HTTPException(400, "UPI not set — Admin: add your UPI ID in Settings so payment goes to your account")
    c.execute("INSERT INTO display_state VALUES(?,?,?,?,?) ON CONFLICT(restaurant_id) DO UPDATE SET "
              "order_id=excluded.order_id, amount=excluded.amount, qr_payload=excluded.qr_payload, updated=excluded.updated",
              (s["rid"], oid, d["balance"], payload, now()))
    c.execute("UPDATE orders SET status='billed' WHERE id=? AND status NOT IN ('paid','cancelled')", (oid,))
    r = one(c.execute("SELECT name,upi_id FROM restaurants WHERE id=?", (s["rid"],)))
    c.commit(); c.close()
    return {"ok": True, "amount": d["balance"], "qr_payload": payload,
            "payee_name": r["name"], "upi_id": r["upi_id"],
            "subtotal": d["subtotal"], "discount": d["discount"],
            "discount_percent": o["discount_percent"], "gst": d["gst"],
            "gst_percent": d["gst_percent"], "total": d["total"]}

@app.post("/api/orders/{oid}/pay")
def pay_order(oid: int, body: PayIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Cashier"); c = s["_c"]
    o = get_order(c, s["rid"], oid)
    if o["status"] in ("pending_confirmation", "rejected", "no_show", "cancelled"):
        c.close(); raise HTTPException(400, "Confirm this order before taking payment")
    d = order_dict(c, o, s["staff"]["role"])
    if body.amount <= 0 or body.amount > 1000000: c.close(); raise HTTPException(400, "Enter a valid amount")
    if body.method not in ("cash", "upi", "card"): c.close(); raise HTTPException(400, "Invalid method")
    c.execute("INSERT INTO payments(restaurant_id,order_id,amount,method,by_staff,created) VALUES(?,?,?,?,?,?)",
              (s["rid"], oid, round(body.amount, 2), body.method, s["staff"]["name"], now()))
    d2 = order_dict(c, o, s["staff"]["role"])
    if d2["balance"] <= 0.01:
        c.execute("UPDATE orders SET status='paid' WHERE id=?", (oid,))
        if o["table_id"]: sync_table_status(c, s["rid"], o["table_id"])
        c.execute("DELETE FROM display_state WHERE restaurant_id=? AND order_id=?", (s["rid"], oid))
    audit(c, s["rid"], s["staff"]["name"], f"Payment ₹{body.amount} ({body.method}) for {o['code']}")
    c.commit(); c.close(); return d2

# ---------- kitchen ----------
@app.get("/api/kitchen")
def kitchen(req: Request):
    s = staff_auth(req); require(s, "Kitchen", "Admin", "Manager"); c = s["_c"]
    out = []
    for t in rows(c.execute("SELECT * FROM kitchen_tickets WHERE restaurant_id=? AND status!='done' ORDER BY id", (s["rid"],))):
        o = get_order(c, s["rid"], t["order_id"])
        items = rows(c.execute("SELECT name,qty,note FROM order_items WHERE ticket_id=?", (t["id"],)))
        tbl = one(c.execute("SELECT name FROM tables_ WHERE id=?", (o["table_id"],))) if o["table_id"] else None
        out.append({**t, "order_code": o["code"], "token": o["token"], "type": o["type"],
                    "partner_platform": o.get("partner_platform") or "",
                    "partner_order_id": o.get("partner_order_id") or "",
                    "table_name": tbl["name"] if tbl else "", "items": items})
    c.close(); return out

@app.post("/api/kitchen/{tid}/status")
def kitchen_status(tid: int, body: StatusIn, req: Request):
    s = staff_auth(req); require(s, "Kitchen", "Admin", "Manager"); c = s["_c"]
    t = one(c.execute("SELECT * FROM kitchen_tickets WHERE id=? AND restaurant_id=?", (tid, s["rid"])))
    if not t: c.close(); raise HTTPException(404, "Ticket not found")
    if body.status not in ("pending", "preparing", "ready", "done"):
        c.close(); raise HTTPException(400, "Invalid status")
    c.execute("UPDATE kitchen_tickets SET status=? WHERE id=?", (body.status, tid))
    o = get_order(c, s["rid"], t["order_id"])
    if body.status == "preparing" and o["status"] == "new":
        c.execute("UPDATE orders SET status='preparing' WHERE id=?", (o["id"],))
    if body.status == "ready":
        open_t = c.execute("SELECT COUNT(*) FROM kitchen_tickets WHERE order_id=? AND status NOT IN ('ready','done')",
                           (o["id"],)).fetchone()[0]
        if open_t == 0:
            c.execute("UPDATE orders SET status='ready' WHERE id=? AND status NOT IN ('paid','cancelled','billed')", (o["id"],))
        if o["waiter_id"]:
            c.execute("INSERT INTO notifications(restaurant_id,staff_id,message,created) VALUES(?,?,?,?)",
                      (s["rid"], o["waiter_id"], f"Food ready: {o['code']} (Token {o['token']})", now()))
    c.commit(); c.close(); return {"ok": True}

@app.get("/api/notifications")
def notifications(req: Request):
    s = staff_auth(req); c = s["_c"]
    out = rows(c.execute("SELECT * FROM notifications WHERE staff_id=? ORDER BY id DESC LIMIT 50", (s["staff"]["id"],)))
    c.execute("UPDATE notifications SET is_read=1 WHERE staff_id=?", (s["staff"]["id"],))
    c.commit(); c.close(); return out

@app.get("/api/waiters")
def waiters(req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    out = rows(c.execute("SELECT id,name,shift FROM staff WHERE restaurant_id=? AND role='Waiter' AND active=1", (s["rid"],)))
    c.close(); return out

# ---------- staff / attendance / reports / settings ----------
@app.get("/api/staff")
def list_staff(req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager"); c = s["_c"]
    out = rows(c.execute("SELECT id,name,role,shift,active FROM staff WHERE restaurant_id=? ORDER BY id", (s["rid"],)))
    c.close(); return out

@app.post("/api/staff")
def add_staff(body: StaffIn, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    if body.role not in ("Admin","Manager","Cashier","Waiter","Kitchen"):
        c.close(); raise HTTPException(400, "Invalid role")
    if not (body.pin.isdigit() and len(body.pin) == 4):
        c.close(); raise HTTPException(400, "PIN must be exactly 4 digits")
    cur = c.execute("INSERT INTO staff(restaurant_id,name,role,shift,pin_hash) VALUES(?,?,?,?,?)",
                    (s["rid"], body.name.strip(), body.role, body.shift, hash_secret(body.pin)))
    audit(c, s["rid"], s["staff"]["name"], f"Staff added: {body.name} ({body.role})")
    c.commit(); c.close(); return {"ok": True, "id": cur.lastrowid}

@app.put("/api/staff/{sid}")
def edit_staff(sid: int, body: StaffIn, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    st = one(c.execute("SELECT * FROM staff WHERE id=? AND restaurant_id=?", (sid, s["rid"])))
    if not st: c.close(); raise HTTPException(404, "Staff not found")
    c.execute("UPDATE staff SET name=?,role=?,shift=? WHERE id=?",
              (body.name.strip(), body.role, body.shift, sid))
    if body.pin:
        if not (body.pin.isdigit() and len(body.pin) == 4):
            c.close(); raise HTTPException(400, "PIN must be exactly 4 digits")
        c.execute("UPDATE staff SET pin_hash=?, must_change=1, failed=0, locked_until=NULL WHERE id=?",
                  (hash_secret(body.pin), sid))
        c.execute("UPDATE staff SET token_version=COALESCE(token_version,0)+1 WHERE id=?", (sid,))
        audit(c, s["rid"], s["staff"]["name"], f"PIN reset for {st['name']} ({st['role']})")
    c.commit(); c.close(); return {"ok": True}

@app.delete("/api/staff/{sid}")
def del_staff(sid: int, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    if sid == s["staff"]["id"]: c.close(); raise HTTPException(400, "You cannot remove yourself")
    c.execute("UPDATE staff SET active=0 WHERE id=? AND restaurant_id=?", (sid, s["rid"]))
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/attendance/{action}")
def attendance(action: str, req: Request):
    s = staff_auth(req); c = s["_c"]; sid = s["staff"]["id"]
    row = one(c.execute("SELECT * FROM attendance WHERE staff_id=? AND adate=?", (sid, today())))
    if action == "in":
        if row and row["checkin"]: c.close(); raise HTTPException(400, "Already checked in today")
        c.execute("INSERT INTO attendance(restaurant_id,staff_id,adate,checkin) VALUES(?,?,?,?)",
                  (s["rid"], sid, today(), now()))
    elif action == "out":
        if not row or not row["checkin"]: c.close(); raise HTTPException(400, "Check in first")
        c.execute("UPDATE attendance SET checkout=? WHERE id=?", (now(), row["id"]))
    else:
        c.close(); raise HTTPException(400, "Invalid action")
    c.commit(); c.close(); return {"ok": True}

@app.get("/api/attendance")
def attendance_list(req: Request):
    s = staff_auth(req); c = s["_c"]
    if s["staff"]["role"] in ("Admin", "Manager"):
        out = rows(c.execute("SELECT a.*, st.name, st.role FROM attendance a JOIN staff st ON st.id=a.staff_id "
                             "WHERE a.restaurant_id=? ORDER BY a.id DESC LIMIT 100", (s["rid"],)))
    else:
        out = rows(c.execute("SELECT a.*, st.name, st.role FROM attendance a JOIN staff st ON st.id=a.staff_id "
                             "WHERE a.staff_id=? ORDER BY a.id DESC LIMIT 30", (s["staff"]["id"],)))
    c.close(); return out

@app.get("/api/reports")
def reports(req: Request, day: str = ""):
    s = staff_auth(req); require(s, "Admin", "Cashier"); c = s["_c"]
    day = day or today()
    pays = rows(c.execute("SELECT method, COUNT(*) n, COALESCE(SUM(amount),0) total FROM payments "
                          "WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=? GROUP BY method", (s["rid"], day)))
    orders = rows(c.execute("SELECT * FROM orders WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=? ORDER BY id", (s["rid"], day)))
    gst_total = 0; sales = 0
    for o in orders:
        d = order_dict(c, o, "Admin")
        if o["status"] == "paid": gst_total += d["gst"]; sales += d["total"]
    out = {"day": day, "payments_by_method": pays,
           "collected": round(sum(p["total"] for p in pays), 2),
           "orders_count": len(orders), "paid_orders": sum(1 for o in orders if o["status"] == "paid"),
           "sales_total": round(sales, 2), "gst_total": round(gst_total, 2),
           "by_type": rows(c.execute("SELECT type, COUNT(*) n FROM orders WHERE restaurant_id=? AND date(created,'+5 hours','+30 minutes')=? GROUP BY type",
                                     (s["rid"], day)))}
    c.close(); return out

# ---------- payment history (Admin + Cashier only) ----------
PAY_METHODS = ("cash", "upi", "card")
TYPE_LABELS = {"dinein": "Dine-in", "takeaway": "Takeaway",
               "online-pickup": "Online · Pickup", "online-delivery": "Online · Delivery",
               "zomato": "ZOMATO", "swiggy": "SWIGGY"}

def payment_history(c, rid, date_from, date_to, method, q, show_phone=False):
    """Filtered payments with bill context + summary. Amount roles only (caller checks)."""
    date_to = date_to or today(); date_from = date_from or date_to
    for d in (date_from, date_to):
        try: date.fromisoformat(d)
        except ValueError: raise HTTPException(400, "Dates must be YYYY-MM-DD")
    if date_from > date_to: raise HTTPException(400, "From date must be before To date")
    if method and method not in PAY_METHODS + ("other",):
        raise HTTPException(400, "Invalid payment method filter")
    # LEFT JOIN + snapshot columns: payment history stays complete even after
    # monthly auto-cleanup deletes the old order itself.
    sql = ("SELECT p.id,p.restaurant_id,p.order_id,p.amount,p.method,p.by_staff,"
           "p.created,p.bill_total, COALESCE(o.code, NULLIF(p.order_code,'')) order_code, "
           "COALESCE(o.token, p.order_token) token, COALESCE(o.type, p.order_type) type, "
           "COALESCE(o.customer_name, p.customer_name) customer_name, "
           "COALESCE(o.phone, p.phone) phone, "
           "COALESCE(o.status, NULLIF(p.order_status,''), 'paid') order_status, "
           "COALESCE(o.discount_percent, p.discount_percent, 0) discount_percent, "
           "COALESCE(t.name, p.table_name) table_name, "
           "(SELECT COALESCE(SUM(p2.amount),0) FROM payments p2 WHERE p2.order_id=p.order_id AND p2.id<=p.id) paid_up_to "
           "FROM payments p LEFT JOIN orders o ON o.id=p.order_id "
           "LEFT JOIN tables_ t ON t.id=o.table_id "
           "WHERE p.restaurant_id=? AND date(p.created,'+5 hours','+30 minutes') BETWEEN ? AND ?")
    args = [rid, date_from, date_to]
    if method == "other":
        sql += " AND p.method NOT IN ('cash','upi','card')"
    elif method:
        sql += " AND p.method=?"; args.append(method)
    if q:
        sql += (" AND (COALESCE(o.code,p.order_code) LIKE ? ESCAPE '\\' "
                "OR COALESCE(o.customer_name,p.customer_name) LIKE ? ESCAPE '\\' "
                "OR COALESCE(o.phone,p.phone) LIKE ? ESCAPE '\\' "
                "OR CAST(COALESCE(o.token,p.order_token) AS TEXT)=?)")
        esc_q = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{esc_q}%"; args += [like, like, like, q.strip().lstrip("#")]
    sql += " ORDER BY p.id DESC"
    pays = rows(c.execute(sql, args))
    totals = {}  # order_id -> (bill_total, paid_total, balance) via order_dict math
    for p in pays:
        if p["order_id"] not in totals:
            o = one(c.execute("SELECT * FROM orders WHERE id=? AND restaurant_id=?",
                              (p["order_id"], rid)))
            if o:  # order still present: live bill math
                d = order_dict(c, o, "Admin")
                totals[p["order_id"]] = (d["total"], d["paid"], d["balance"])
            else:  # order auto-cleaned: snapshot taken before deletion
                paid_total = c.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM payments WHERE order_id=?",
                    (p["order_id"],)).fetchone()[0]
                total = p.get("bill_total")
                total = round(total, 2) if total is not None else round(paid_total, 2)
                totals[p["order_id"]] = (total, round(paid_total, 2),
                                         round(total - paid_total, 2))
        total, paid, balance = totals[p["order_id"]]
        p["amount"] = round(p["amount"], 2)
        p["bill_total"] = total; p["paid_total"] = paid; p["balance"] = balance
        p["balance_after"] = round(total - p["paid_up_to"], 2)
        p["type_label"] = TYPE_LABELS.get(p["type"], p["type"])
        if not show_phone: p["phone"] = mask_phone(p["phone"])
        p["status"] = ("cancelled" if p["order_status"] == "cancelled"
                       else "paid in full" if p["balance_after"] <= 0.01 else "partial")
    summary = {"count": len(pays), "total": round(sum(p["amount"] for p in pays), 2),
               "cash": 0.0, "upi": 0.0, "card": 0.0, "other": 0.0}
    for p in pays:
        summary[p["method"] if p["method"] in PAY_METHODS else "other"] += p["amount"]
    for k in ("cash", "upi", "card", "other"): summary[k] = round(summary[k], 2)
    return pays, summary, date_from, date_to

@app.get("/api/payments")
def list_payments(req: Request, date_from: str = "", date_to: str = "",
                  method: str = "", q: str = ""):
    s = staff_auth(req); require(s, *AMOUNT_ROLES); c = s["_c"]
    try:
        pays, summary, f, t = payment_history(c, s["rid"], date_from, date_to, method, q,
                                              show_phone=(s["staff"]["role"] == "Admin"))
    except HTTPException:
        c.close(); raise
    c.close()
    return {"payments": pays[:500], "summary": summary, "from": f, "to": t,
            "truncated": len(pays) > 500}

@app.get("/api/payments/export.csv")
def export_payments(req: Request, date_from: str = "", date_to: str = "",
                    method: str = "", q: str = ""):
    s = staff_auth(req); require(s, *AMOUNT_ROLES); c = s["_c"]
    try:
        pays, summary, f, t = payment_history(c, s["rid"], date_from, date_to, method, q)
    except HTTPException:
        c.close(); raise
    c.close()
    buf = io.StringIO(); w = csv.writer(buf)
    w.writerow(["Date", "Time", "Order", "Token", "Type", "Table", "Customer", "Phone",
                "Amount (INR)", "Method", "Received by", "Bill total (INR)",
                "Balance after payment (INR)", "Status"])
    for p in reversed(pays):  # chronological in the file
        ist = to_ist(p["created"])
        w.writerow([ist.date().isoformat() if ist else p["created"][:10],
                    ist.strftime("%H:%M") if ist else p["created"][11:16],
                    p["order_code"], p["token"],
                    p["type_label"], p["table_name"] or "", p["customer_name"], p["phone"],
                    f"{p['amount']:.2f}", p["method"].upper(), p["by_staff"],
                    f"{p['bill_total']:.2f}", f"{p['balance_after']:.2f}", p["status"]])
    w.writerow([])
    w.writerow(["Summary", f"{f} to {t}", f"{summary['count']} payments",
                f"Total {summary['total']:.2f}", f"Cash {summary['cash']:.2f}",
                f"UPI {summary['upi']:.2f}", f"Card {summary['card']:.2f}",
                f"Other {summary['other']:.2f}"])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="payment-history-{f}-to-{t}.csv"'})

@app.get("/api/settings")
def get_settings(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    r = one(c.execute("SELECT * FROM restaurants WHERE id=?", (s["rid"],)))
    d = pub_restaurant(r); d["upi_id"] = r["upi_id"]; c.close(); return d

@app.put("/api/settings")
def put_settings(body: SettingsIn, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    r = one(c.execute("SELECT * FROM restaurants WHERE id=?", (s["rid"],)))
    upi = body.upi_id.strip()
    if upi and not re.fullmatch(r"[\w.\-]{2,}@[a-zA-Z]{2,}", upi):
        c.close(); raise HTTPException(400, "UPI ID looks wrong — example: yourname@okhdfcbank")
    if not (0 <= body.gst_percent <= 50):
        c.close(); raise HTTPException(400, "GST % must be 0-50")
    try: phone = validate_phone(body.phone, required=False)
    except HTTPException: c.close(); raise
    ao = body.access_open if body.access_open is not None else (r.get("access_open") or DEFAULT_ACCESS_OPEN)
    ac = body.access_close if body.access_close is not None else (r.get("access_close") or DEFAULT_ACCESS_CLOSE)
    for label, v in (("open", ao), ("close", ac)):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
            c.close(); raise HTTPException(400, f"Access {label} time must be HH:MM (24-hour)")
    aclean = (1 if body.auto_cleanup else 0) if body.auto_cleanup is not None \
        else (1 if r.get("auto_cleanup", 1) else 0)
    c.execute("UPDATE restaurants SET name=?,location=?,phone=?,upi_id=?,gst_percent=?,online_on=?,"
              "access_open=?,access_close=?,auto_cleanup=? WHERE id=?",
              (clean(body.name, 80) or r["name"], clean(body.location, 200), phone, upi,
               body.gst_percent, body.online_on, ao, ac, aclean, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"],
          f"Settings updated (customer access {ao}-{ac} IST)")
    c.commit(); c.close(); return {"ok": True}

@app.post("/api/settings/cleanup/run")
def run_cleanup_now(req: Request):
    """Admin: run monthly auto-cleanup now (same rules; payments kept)."""
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    r = one(c.execute("SELECT auto_cleanup FROM restaurants WHERE id=?", (s["rid"],)))
    counts = monthly_cleanup(c, force=True, only_rid=s["rid"]).get(s["rid"], {})
    c.close()
    return {"ok": True, "deleted": counts, "auto_cleanup": 1 if r.get("auto_cleanup", 1) else 0,
            "note": "Payments/payment history are never deleted."}

@app.post("/api/settings/online/{state}")
def toggle_online(state: int, req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    c.execute("UPDATE restaurants SET online_on=? WHERE id=?", (1 if state else 0, s["rid"]))
    audit(c, s["rid"], s["staff"]["name"], f"Online orders {'ON' if state else 'OFF'}")
    c.commit(); c.close(); return {"ok": True, "online_on": 1 if state else 0}

# ---------- full backup / restore (Admin only) ----------
# Free hosting (e.g. Render free, no persistent disk) can reset the database
# on redeploy/restart. This JSON backup is the owner's safety copy: download
# it regularly and keep it somewhere safe (phone/Drive/email). It contains
# customer phone numbers, so treat the file as private. PIN hashes and the
# restaurant passcode are NEVER exported; on restore, existing staff keep
# their current PINs (matched by name+role), brand-new staff get temporary
# PIN 1234 and must change it at first login.
BACKUP_FORMAT = "spice-villa-backup"
BACKUP_VERSION = 1

def _backup_data(c, rid):
    r = one(c.execute("SELECT * FROM restaurants WHERE id=?", (rid,)))
    data = {
        "restaurant": {k: r.get(k) for k in
                       ("code", "name", "location", "phone", "upi_id", "gst_percent",
                        "online_on", "active", "access_open", "access_close",
                        "auto_cleanup")},
        "staff": rows(c.execute(
            "SELECT id,name,role,shift,active FROM staff WHERE restaurant_id=? ORDER BY id", (rid,))),
        "menu_items": rows(c.execute(
            "SELECT id,name,category,price,veg,available,stock FROM menu_items "
            "WHERE restaurant_id=? ORDER BY id", (rid,))),
        "tables": rows(c.execute(
            "SELECT id,name,seats,status,active FROM tables_ WHERE restaurant_id=? ORDER BY id", (rid,))),
        "orders": rows(c.execute(
            "SELECT id,code,token,type,table_id,waiter_id,customer_name,phone,address,status,"
            "discount_percent,created,partner_platform,partner_order_id,partner_amount "
            "FROM orders WHERE restaurant_id=? ORDER BY id", (rid,))),
        "order_items": rows(c.execute(
            "SELECT oi.id,oi.order_id,oi.menu_item_id,oi.name,oi.price,oi.qty,oi.note,oi.ticket_id "
            "FROM order_items oi JOIN orders o ON o.id=oi.order_id "
            "WHERE o.restaurant_id=? ORDER BY oi.id", (rid,))),
        "kitchen_tickets": rows(c.execute(
            "SELECT id,order_id,status,created FROM kitchen_tickets "
            "WHERE restaurant_id=? ORDER BY id", (rid,))),
        "payments": rows(c.execute(
            "SELECT id,order_id,amount,method,by_staff,created,order_code,order_token,"
            "order_type,customer_name,phone,table_name,bill_total,discount_percent,"
            "order_status FROM payments WHERE restaurant_id=? ORDER BY id", (rid,))),
        "reservations": rows(c.execute(
            "SELECT id,code,name,phone,rdate,rtime,guests,table_id,status,created "
            "FROM reservations WHERE restaurant_id=? ORDER BY id", (rid,))),
        "attendance": rows(c.execute(
            "SELECT id,staff_id,adate,checkin,checkout FROM attendance "
            "WHERE restaurant_id=? ORDER BY id", (rid,))),
        "customer_flags": rows(c.execute(
            "SELECT phone,no_shows,blocked,updated FROM customer_flags WHERE restaurant_id=?", (rid,))),
        "counters": rows(c.execute(
            "SELECT kind,value FROM counters WHERE restaurant_id=?", (rid,))),
        "notifications": rows(c.execute(
            "SELECT id,staff_id,message,is_read,created FROM notifications "
            "WHERE restaurant_id=? ORDER BY id", (rid,))),
        "audit": rows(c.execute(
            "SELECT id,actor,action,created FROM audit WHERE restaurant_id=? ORDER BY id", (rid,))),
    }
    return {"format": BACKUP_FORMAT, "version": BACKUP_VERSION,
            "exported_at": now(), "restaurant_code": r["code"],
            "counts": {k: len(v) for k, v in data.items() if isinstance(v, list)},
            "data": data}

@app.get("/api/settings/backup")
def download_backup(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    payload = _backup_data(c, s["rid"])
    audit(c, s["rid"], s["staff"]["name"], "Full backup downloaded")
    c.commit(); c.close()
    fname = f"spice-villa-backup-{payload['restaurant_code']}-{now_ist():%Y%m%d-%H%M}.json"
    return Response(json.dumps(payload, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})

def _bk_err(msg): raise HTTPException(400, f"Invalid backup file: {msg}")

def _bk_list(data, key, limit):
    v = data.get(key, [])
    if not isinstance(v, list) or len(v) > limit: _bk_err(f"{key} must be a list (max {limit})")
    if any(not isinstance(x, dict) for x in v): _bk_err(f"{key} entries must be objects")
    return v

def _bk_ids(items, key):
    ids = [x.get("id") for x in items]
    if any(not isinstance(i, int) or isinstance(i, bool) or i <= 0 for i in ids):
        _bk_err(f"{key} ids must be positive numbers")
    if len(set(ids)) != len(ids): _bk_err(f"{key} has duplicate ids")
    return set(ids)

def _bk_num(v, lo, hi, label):
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not (lo <= v <= hi):
        _bk_err(f"{label} must be between {lo} and {hi}")
    return v

def _bk_str(v, maxlen, label, required=False):
    if v is None: v = ""
    if not isinstance(v, str) or len(v) > maxlen or (required and not v.strip()):
        _bk_err(f"{label} is missing or too long")
    return v.strip()

def _validate_backup(bk, cur, actor_name=None):
    """Validate a backup payload; returns dict of its lists. Raises 400.
    actor_name set (full restore) also requires that Admin inside backup."""
    if not isinstance(bk, dict) or bk.get("format") != BACKUP_FORMAT \
            or bk.get("version") != BACKUP_VERSION or not isinstance(bk.get("data"), dict):
        _bk_err("wrong format or version — download a fresh backup from Settings")
    data = bk["data"]
    rest = data.get("restaurant") or {}
    if not isinstance(rest, dict): _bk_err("restaurant settings missing")
    if rest.get("code") and str(rest["code"]).upper() != str(cur["code"]).upper():
        _bk_err(f"backup is for restaurant {rest.get('code')}, "
                           f"but you are signed in to {cur['code']}")
    staff = _bk_list(data, "staff", 200); menu = _bk_list(data, "menu_items", 1000)
    tables = _bk_list(data, "tables", 500); orders = _bk_list(data, "orders", 20000)
    items = _bk_list(data, "order_items", 50000); tickets = _bk_list(data, "kitchen_tickets", 20000)
    payments = _bk_list(data, "payments", 20000); reservations = _bk_list(data, "reservations", 20000)
    attendance = _bk_list(data, "attendance", 50000); flags = _bk_list(data, "customer_flags", 10000)
    counters = _bk_list(data, "counters", 100); notifs = _bk_list(data, "notifications", 50000)
    audit_rows = _bk_list(data, "audit", 50000)
    staff_ids = _bk_ids(staff, "staff"); menu_ids = _bk_ids(menu, "menu_items")
    table_ids = _bk_ids(tables, "tables"); order_ids = _bk_ids(orders, "orders")
    ticket_ids = _bk_ids(tickets, "kitchen_tickets")
    _bk_ids(items, "order_items"); _bk_ids(payments, "payments")
    _bk_ids(reservations, "reservations"); _bk_ids(attendance, "attendance")
    _bk_ids(notifs, "notifications"); _bk_ids(audit_rows, "audit")
    roles = ("Admin", "Manager", "Cashier", "Waiter", "Kitchen")
    for x in staff:
        _bk_str(x.get("name"), 80, "staff name", True)
        if x.get("role") not in roles: _bk_err("staff role is invalid")
        _bk_str(x.get("shift"), 40, "staff shift")
    if not any(x["role"] == "Admin" and x.get("active", 1) for x in staff):
        _bk_err("backup has no active Admin — restore would lock you out")
    if actor_name and not any(x["role"] == "Admin" and x.get("active", 1)
               and str(x["name"]).strip().lower() == actor_name.strip().lower()
               for x in staff):
        _bk_err(f"backup does not contain you ({actor_name}, Admin) — "
                "restore would lock you out")
    for x in menu:
        _bk_str(x.get("name"), 120, "menu name", True); _bk_str(x.get("category"), 60, "menu category")
        _bk_num(x.get("price"), 0, 100000, "menu price"); _bk_num(x.get("stock", 50), 0, 1000000, "menu stock")
    for x in tables:
        _bk_str(x.get("name"), 40, "table name", True); _bk_num(x.get("seats", 4), 1, 50, "table seats")
        if x.get("status", "free") not in ("free", "occupied", "reserved", "billed"):
            _bk_err("table status is invalid")
    order_statuses = ("new", "pending_confirmation", "preparing", "ready", "served",
                      "billed", "paid", "cancelled", "rejected", "no_show")
    for x in orders:
        _bk_str(x.get("code"), 40, "order code", True); _bk_str(x.get("type"), 30, "order type", True)
        if x.get("status") not in order_statuses: _bk_err("order status is invalid")
        _bk_num(x.get("discount_percent", 0), 0, 100, "discount")
        _bk_num(x.get("partner_amount", 0) or 0, 0, 10000000, "partner amount")
        if x.get("table_id") is not None and x["table_id"] not in table_ids:
            _bk_err("order refers to a missing table")
        if x.get("waiter_id") is not None and x["waiter_id"] not in staff_ids:
            _bk_err("order refers to missing staff")
    for x in items:
        if x.get("order_id") not in order_ids: _bk_err("order item refers to a missing order")
        if x.get("menu_item_id") is not None and x["menu_item_id"] not in menu_ids:
            _bk_err("order item refers to a missing menu item")
        if x.get("ticket_id") is not None and x["ticket_id"] not in ticket_ids:
            _bk_err("order item refers to a missing kitchen ticket")
        _bk_num(x.get("price"), 0, 100000, "item price"); _bk_num(x.get("qty"), 1, 10000, "item qty")
    for x in tickets:
        if x.get("order_id") not in order_ids: _bk_err("kitchen ticket refers to a missing order")
        if x.get("status", "pending") not in ("pending", "preparing", "ready", "done", "cancelled"):
            _bk_err("kitchen ticket status is invalid")
    for x in payments:
        # A payment whose order was monthly-auto-cleaned carries a snapshot
        # (order_code etc.) and is valid on its own — history is permanent.
        if x.get("order_id") not in order_ids and not x.get("order_code"):
            _bk_err("payment refers to a missing order")
        _bk_num(x.get("amount"), 0, 10000000, "payment amount")
        # cash/upi/card plus partner methods (zomato/swiggy) from manual orders
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,19}", str(x.get("method") or "")):
            _bk_err("payment method is invalid")
    for x in reservations:
        _bk_str(x.get("code"), 40, "booking code", True)
        if x.get("table_id") is not None and x["table_id"] not in table_ids:
            _bk_err("booking refers to a missing table")
        if x.get("status", "booked") not in ("booked", "seated", "cancelled", "no-show"):
            _bk_err("booking status is invalid")
    for x in attendance + notifs:
        if x.get("staff_id") not in staff_ids: _bk_err("attendance/notification refers to missing staff")
    gst = _bk_num(rest.get("gst_percent", cur["gst_percent"]), 0, 50, "GST %")
    for k in ("access_open", "access_close"):
        if rest.get(k) and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(rest[k])):
            _bk_err(f"{k} must be HH:MM")
    return {"data": data, "rest": rest, "staff": staff, "menu": menu,
            "tables": tables, "orders": orders, "items": items, "tickets": tickets,
            "payments": payments, "reservations": reservations,
            "attendance": attendance, "flags": flags, "counters": counters,
            "notifs": notifs, "audit_rows": audit_rows, "gst": gst}

@app.post("/api/settings/backup/restore")
async def restore_backup(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]; rid = s["rid"]
    try: body = await req.json()
    except Exception: c.close(); _bk_err("not valid JSON")
    if not isinstance(body, dict) or body.get("confirm") is not True:
        c.close(); raise HTTPException(400, "Restore not confirmed")
    bk = body.get("backup")
    cur = one(c.execute("SELECT * FROM restaurants WHERE id=?", (rid,)))
    try:
        v = _validate_backup(bk, cur, actor_name=s["staff"]["name"])
    except HTTPException:
        c.close(); raise
    (data, rest, staff, menu, tables, orders, items, tickets, payments,
     reservations, attendance, flags, counters, notifs, audit_rows, gst) = (
        v["data"], v["rest"], v["staff"], v["menu"], v["tables"], v["orders"],
        v["items"], v["tickets"], v["payments"], v["reservations"],
        v["attendance"], v["flags"], v["counters"], v["notifs"],
        v["audit_rows"], v["gst"])
    # ---- replace this restaurant's data in one transaction ----
    existing = {(x["name"].strip().lower(), x["role"]): x for x in rows(c.execute(
        "SELECT * FROM staff WHERE restaurant_id=?", (rid,)))}
    actor = s["staff"]["name"]
    try:
        c.execute("BEGIN")
        for tbl, where in (("order_items", "order_id IN (SELECT id FROM orders WHERE restaurant_id=?)"),
                           ("payments", "restaurant_id=?"), ("kitchen_tickets", "restaurant_id=?"),
                           ("notifications", "restaurant_id=?"), ("attendance", "restaurant_id=?"),
                           ("reservations", "restaurant_id=?"), ("orders", "restaurant_id=?"),
                           ("customer_flags", "restaurant_id=?"), ("counters", "restaurant_id=?"),
                           ("display_state", "restaurant_id=?"), ("audit", "restaurant_id=?"),
                           ("menu_items", "restaurant_id=?"), ("tables_", "restaurant_id=?"),
                           ("staff", "restaurant_id=?")):
            c.execute(f"DELETE FROM {tbl} WHERE {where}", (rid,))
        staff_map, temp_pin_staff = {}, []
        for x in staff:
            old = existing.get((str(x["name"]).strip().lower(), x["role"]))
            if old:
                # Staff ids change on restore: bump token_version so every old
                # session is invalidated (never points at a different person).
                # The restoring Admin gets a fresh token in the response.
                pin_hash, must, ver = (old["pin_hash"], old.get("must_change", 1),
                                       int(old.get("token_version") or 0) + 1)
            else:
                pin_hash, must, ver = hash_secret("1234"), 1, 0
                temp_pin_staff.append(x["name"])
            cur2 = c.execute(
                "INSERT INTO staff(restaurant_id,name,role,shift,pin_hash,must_change,active,token_version)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (rid, clean(x["name"], 80), x["role"], clean(x.get("shift") or "Flexible", 40),
                 pin_hash, must, 1 if x.get("active", 1) else 0, ver))
            staff_map[x["id"]] = cur2.lastrowid
        menu_map = {}
        for x in menu:
            cur2 = c.execute(
                "INSERT INTO menu_items(restaurant_id,name,category,price,veg,available,stock)"
                " VALUES(?,?,?,?,?,?,?)",
                (rid, clean(x["name"], 120), clean(x.get("category") or "General", 60),
                 float(x["price"]), 1 if x.get("veg", 1) else 0,
                 1 if x.get("available", 1) else 0, int(x.get("stock", 50))))
            menu_map[x["id"]] = cur2.lastrowid
        table_map = {}
        for x in tables:
            cur2 = c.execute(
                "INSERT INTO tables_(restaurant_id,name,seats,status,active) VALUES(?,?,?,?,?)",
                (rid, clean(x["name"], 40), int(x.get("seats", 4)), x.get("status", "free"),
                 1 if x.get("active", 1) else 0))
            table_map[x["id"]] = cur2.lastrowid
        order_map = {}
        for x in orders:
            cur2 = c.execute(
                "INSERT INTO orders(restaurant_id,code,token,type,table_id,waiter_id,customer_name,"
                "phone,address,status,discount_percent,created,partner_platform,partner_order_id,"
                "partner_amount) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, clean(x["code"], 40), int(x.get("token") or 0), clean(x["type"], 30),
                 table_map.get(x.get("table_id")), staff_map.get(x.get("waiter_id")),
                 clean(x.get("customer_name"), 80), clean(x.get("phone"), 20),
                 clean(x.get("address"), 300), x["status"],
                 float(x.get("discount_percent") or 0), clean(x.get("created") or now(), 40),
                 clean(x.get("partner_platform"), 30), clean(x.get("partner_order_id"), 60),
                 float(x.get("partner_amount") or 0)))
            order_map[x["id"]] = cur2.lastrowid
        ticket_map = {}
        for x in tickets:
            cur2 = c.execute(
                "INSERT INTO kitchen_tickets(restaurant_id,order_id,status,created) VALUES(?,?,?,?)",
                (rid, order_map[x["order_id"]], x.get("status", "pending"),
                 clean(x.get("created") or now(), 40)))
            ticket_map[x["id"]] = cur2.lastrowid
        for x in items:
            c.execute(
                "INSERT INTO order_items(order_id,menu_item_id,name,price,qty,note,ticket_id)"
                " VALUES(?,?,?,?,?,?,?)",
                (order_map[x["order_id"]], menu_map.get(x.get("menu_item_id")),
                 clean(x.get("name"), 120), float(x["price"]), int(x["qty"]),
                 clean(x.get("note"), 200), ticket_map.get(x.get("ticket_id"))))
        for x in payments:
            c.execute(
                "INSERT INTO payments(restaurant_id,order_id,amount,method,by_staff,created,"
                "order_code,order_token,order_type,customer_name,phone,table_name,bill_total,discount_percent,order_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, order_map.get(x["order_id"], -int(x["order_id"])),
                 float(x["amount"]), x["method"],
                 clean(x.get("by_staff"), 80), clean(x.get("created") or now(), 40),
                 clean(x.get("order_code"), 40), x.get("order_token"),
                 clean(x.get("order_type"), 30), clean(x.get("customer_name"), 80),
                 clean(x.get("phone"), 20), clean(x.get("table_name"), 40),
                 x.get("bill_total"), float(x.get("discount_percent") or 0),
                 clean(x.get("order_status"), 30)))
        for x in reservations:
            c.execute(
                "INSERT INTO reservations(restaurant_id,code,name,phone,rdate,rtime,guests,table_id,"
                "status,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rid, clean(x["code"], 40), clean(x.get("name"), 80), clean(x.get("phone"), 20),
                 clean(x.get("rdate"), 20), clean(x.get("rtime"), 20), int(x.get("guests") or 2),
                 table_map.get(x.get("table_id")), x.get("status", "booked"),
                 clean(x.get("created") or now(), 40)))
        for x in attendance:
            c.execute(
                "INSERT INTO attendance(restaurant_id,staff_id,adate,checkin,checkout)"
                " VALUES(?,?,?,?,?)",
                (rid, staff_map[x["staff_id"]], clean(x.get("adate"), 20),
                 clean(x.get("checkin"), 40) or None, clean(x.get("checkout"), 40) or None))
        for x in flags:
            c.execute(
                "INSERT OR REPLACE INTO customer_flags(restaurant_id,phone,no_shows,blocked,updated)"
                " VALUES(?,?,?,?,?)",
                (rid, clean(x.get("phone"), 20), int(x.get("no_shows") or 0),
                 1 if x.get("blocked") else 0, clean(x.get("updated") or now(), 40)))
        for x in counters:
            c.execute("INSERT OR REPLACE INTO counters(restaurant_id,kind,value) VALUES(?,?,?)",
                      (rid, clean(x.get("kind"), 40), int(x.get("value") or 0)))
        for x in notifs:
            c.execute(
                "INSERT INTO notifications(restaurant_id,staff_id,message,is_read,created)"
                " VALUES(?,?,?,?,?)",
                (rid, staff_map[x["staff_id"]], clean(x.get("message"), 500),
                 1 if x.get("is_read") else 0, clean(x.get("created") or now(), 40)))
        for x in audit_rows:
            c.execute("INSERT INTO audit(restaurant_id,actor,action,created) VALUES(?,?,?,?)",
                      (rid, clean(x.get("actor"), 80), clean(x.get("action"), 500),
                       clean(x.get("created") or now(), 40)))
        c.execute(
            "UPDATE restaurants SET name=?,location=?,phone=?,upi_id=?,gst_percent=?,online_on=?,"
            "access_open=?,access_close=?,auto_cleanup=? WHERE id=?",
            (clean(rest.get("name"), 80) or cur["name"], clean(rest.get("location"), 200),
             clean(rest.get("phone"), 20), clean(rest.get("upi_id"), 80), float(gst),
             1 if rest.get("online_on", cur["online_on"]) else 0,
             rest.get("access_open") or cur.get("access_open") or DEFAULT_ACCESS_OPEN,
             rest.get("access_close") or cur.get("access_close") or DEFAULT_ACCESS_CLOSE,
             1 if rest.get("auto_cleanup", cur.get("auto_cleanup", 1)) else 0, rid))
        counts = {"staff": len(staff), "menu_items": len(menu), "tables": len(tables),
                  "orders": len(orders), "payments": len(payments),
                  "reservations": len(reservations)}
        audit(c, rid, actor, f"Backup restored ({counts['orders']} orders, "
                             f"{counts['payments']} payments, {counts['reservations']} bookings)")
        c.commit()
        actor_backup_id = next(x["id"] for x in staff
                               if x["role"] == "Admin"
                               and str(x["name"]).strip().lower() == actor.strip().lower())
        fresh_token = make_session(c, "staff", staff_id=staff_map[actor_backup_id], rid=rid)
    except Exception:
        c.rollback(); c.close()
        raise HTTPException(400, "Restore failed — nothing was changed. Check the backup file.")
    c.close()
    return {"ok": True, "counts": counts, "temporary_pin_staff": temp_pin_staff,
            "token": fresh_token,
            "note": "Staff who already existed keep their current PIN. "
                    "New staff from the backup use temporary PIN 1234 and must change it."}

# ---------- backup viewer + merge (Admin only, non-destructive) ----------
# Viewer: upload an old backup and READ it (summary, payments/orders/bookings
# by date) without touching current data. Merge: add only the records that
# are missing from current data (dedupe by order code / booking code /
# payment identity), never deleting or overwriting what is already here.
# This is the answer to "yesterday + today both in one place": keep daily
# backups, view any day, merge old days back in when needed.

async def _read_backup_body(req, s, need_confirm):
    c = s["_c"]
    try: body = await req.json()
    except Exception: c.close(); _bk_err("not valid JSON")
    if not isinstance(body, dict):
        c.close(); _bk_err("not valid JSON")
    if need_confirm and body.get("confirm") is not True:
        c.close(); raise HTTPException(400, "Merge not confirmed")
    cur = one(c.execute("SELECT * FROM restaurants WHERE id=?", (s["rid"],)))
    try:
        v = _validate_backup(body.get("backup"), cur)
    except HTTPException:
        c.close(); raise
    return body.get("backup"), v

def _ist_date(iso):
    d = to_ist(iso)
    return d.date().isoformat() if d else str(iso or "")[:10]

@app.post("/api/settings/backup/view")
async def view_backup(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    bk, v = await _read_backup_body(req, s, need_confirm=False)
    c.close()  # read-only: current data is never touched
    orders, payments, reservations = v["orders"], v["payments"], v["reservations"]
    order_by_id = {x["id"]: x for x in orders}
    table_by_id = {x["id"]: x["name"] for x in v["tables"]}
    items_by_order = {}
    for it in v["items"]:
        items_by_order.setdefault(it["order_id"], []).append(it)
    paid_by_order = {}
    for pay in payments:
        paid_by_order[pay["order_id"]] = paid_by_order.get(pay["order_id"], 0) + float(pay["amount"])
    by_date = {}
    def day(d):
        return by_date.setdefault(d, {"date": d, "orders": 0, "payments": 0,
                                      "payment_total": 0.0, "bookings": 0})
    for x in orders: day(_ist_date(x.get("created")))["orders"] += 1
    for x in payments:
        e = day(_ist_date(x.get("created"))); e["payments"] += 1
        e["payment_total"] = round(e["payment_total"] + float(x["amount"]), 2)
    for x in reservations: day(str(x.get("rdate") or "")[:10])["bookings"] += 1
    CAP = 1000
    out_payments = [{
        "id": x["id"],
        "order_code": (order_by_id.get(x["order_id"]) or {}).get("code")
                      or x.get("order_code") or "",
        "amount": float(x["amount"]), "method": x["method"],
        "by_staff": x.get("by_staff") or "", "created": x.get("created"),
        "date": _ist_date(x.get("created")),
    } for x in sorted(payments, key=lambda z: str(z.get("created") or ""), reverse=True)[:CAP]]
    out_orders = []
    for x in sorted(orders, key=lambda z: str(z.get("created") or ""), reverse=True)[:CAP]:
        its = items_by_order.get(x["id"], [])
        out_orders.append({
            "code": x["code"], "token": x.get("token"), "type": x["type"],
            "status": x["status"], "customer_name": x.get("customer_name") or "",
            "phone": mask_phone(x.get("phone") or ""),
            "table": table_by_id.get(x.get("table_id"), ""),
            "items": ", ".join(f"{i.get('name')} x{i.get('qty')}" for i in its),
            "subtotal": round(sum(float(i["price"]) * int(i["qty"]) for i in its), 2),
            "paid": round(paid_by_order.get(x["id"], 0), 2),
            "created": x.get("created"), "date": _ist_date(x.get("created")),
        })
    out_bookings = [{
        "code": x["code"], "name": x.get("name") or "",
        "phone": mask_phone(x.get("phone") or ""), "rdate": x.get("rdate"),
        "rtime": x.get("rtime"), "guests": x.get("guests"),
        "table": table_by_id.get(x.get("table_id"), ""), "status": x.get("status"),
        "date": str(x.get("rdate") or "")[:10],
    } for x in sorted(reservations, key=lambda z: (str(z.get("rdate") or ""),
                                                   str(z.get("rtime") or "")), reverse=True)[:CAP]]
    return {
        "ok": True, "read_only": True,
        "exported_at": bk.get("exported_at"),
        "restaurant": {k: v["rest"].get(k) for k in ("code", "name", "location")},
        "counts": {k: len(v[k]) for k in ("staff", "menu", "tables", "orders",
                                          "payments", "reservations", "attendance")},
        "payment_total": round(sum(float(x["amount"]) for x in payments), 2),
        "by_date": sorted(by_date.values(), key=lambda z: z["date"], reverse=True),
        "payments": out_payments, "orders": out_orders, "bookings": out_bookings,
        "truncated": len(payments) > CAP or len(orders) > CAP or len(reservations) > CAP,
    }

@app.post("/api/settings/backup/merge")
async def merge_backup(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]; rid = s["rid"]
    bk, v = await _read_backup_body(req, s, need_confirm=True)
    added = {"staff": 0, "menu_items": 0, "tables": 0, "orders": 0,
             "payments": 0, "reservations": 0, "attendance": 0}
    skipped = {"orders": 0, "payments": 0, "reservations": 0}
    temp_pin_staff = []
    try:
        c.execute("BEGIN")
        staff_map = {}
        existing_staff = {(x["name"].strip().lower(), x["role"]): x["id"] for x in rows(
            c.execute("SELECT id,name,role FROM staff WHERE restaurant_id=?", (rid,)))}
        for x in v["staff"]:
            key = (str(x["name"]).strip().lower(), x["role"])
            if key in existing_staff:
                staff_map[x["id"]] = existing_staff[key]
            else:
                cur2 = c.execute(
                    "INSERT INTO staff(restaurant_id,name,role,shift,pin_hash,must_change,active,token_version)"
                    " VALUES(?,?,?,?,?,1,?,0)",
                    (rid, clean(x["name"], 80), x["role"],
                     clean(x.get("shift") or "Flexible", 40), hash_secret("1234"),
                     1 if x.get("active", 1) else 0))
                staff_map[x["id"]] = cur2.lastrowid
                existing_staff[key] = cur2.lastrowid
                temp_pin_staff.append(x["name"]); added["staff"] += 1
        menu_map = {}
        existing_menu = {x["name"].strip().lower(): x["id"] for x in rows(
            c.execute("SELECT id,name FROM menu_items WHERE restaurant_id=?", (rid,)))}
        for x in v["menu"]:
            key = str(x["name"]).strip().lower()
            if key in existing_menu:
                menu_map[x["id"]] = existing_menu[key]
            else:
                cur2 = c.execute(
                    "INSERT INTO menu_items(restaurant_id,name,category,price,veg,available,stock)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (rid, clean(x["name"], 120), clean(x.get("category") or "General", 60),
                     float(x["price"]), 1 if x.get("veg", 1) else 0,
                     1 if x.get("available", 1) else 0, int(x.get("stock", 50))))
                menu_map[x["id"]] = cur2.lastrowid
                existing_menu[key] = cur2.lastrowid; added["menu_items"] += 1
        table_map = {}
        existing_tables = {x["name"].strip().lower(): x["id"] for x in rows(
            c.execute("SELECT id,name FROM tables_ WHERE restaurant_id=?", (rid,)))}
        for x in v["tables"]:
            key = str(x["name"]).strip().lower()
            if key in existing_tables:
                table_map[x["id"]] = existing_tables[key]
            else:
                cur2 = c.execute(
                    "INSERT INTO tables_(restaurant_id,name,seats,status,active) VALUES(?,?,?,?,?)",
                    (rid, clean(x["name"], 40), int(x.get("seats", 4)), "free",
                     1 if x.get("active", 1) else 0))
                table_map[x["id"]] = cur2.lastrowid
                existing_tables[key] = cur2.lastrowid; added["tables"] += 1
        # orders: dedupe by order code; existing orders are left exactly as-is
        order_map, new_order_ids = {}, set()
        existing_orders = {x["code"]: x["id"] for x in rows(
            c.execute("SELECT id,code FROM orders WHERE restaurant_id=?", (rid,)))}
        for x in v["orders"]:
            if x["code"] in existing_orders:
                order_map[x["id"]] = existing_orders[x["code"]]; skipped["orders"] += 1
            else:
                cur2 = c.execute(
                    "INSERT INTO orders(restaurant_id,code,token,type,table_id,waiter_id,customer_name,"
                    "phone,address,status,discount_percent,created,partner_platform,partner_order_id,"
                    "partner_amount) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, clean(x["code"], 40), int(x.get("token") or 0), clean(x["type"], 30),
                     table_map.get(x.get("table_id")), staff_map.get(x.get("waiter_id")),
                     clean(x.get("customer_name"), 80), clean(x.get("phone"), 20),
                     clean(x.get("address"), 300), x["status"],
                     float(x.get("discount_percent") or 0), clean(x.get("created") or now(), 40),
                     clean(x.get("partner_platform"), 30), clean(x.get("partner_order_id"), 60),
                     float(x.get("partner_amount") or 0)))
                order_map[x["id"]] = cur2.lastrowid
                existing_orders[x["code"]] = cur2.lastrowid
                new_order_ids.add(x["id"]); added["orders"] += 1
        ticket_map = {}
        for x in v["tickets"]:
            if x["order_id"] in new_order_ids:
                cur2 = c.execute(
                    "INSERT INTO kitchen_tickets(restaurant_id,order_id,status,created) VALUES(?,?,?,?)",
                    (rid, order_map[x["order_id"]], x.get("status", "pending"),
                     clean(x.get("created") or now(), 40)))
                ticket_map[x["id"]] = cur2.lastrowid
        for x in v["items"]:
            if x["order_id"] in new_order_ids:
                c.execute(
                    "INSERT INTO order_items(order_id,menu_item_id,name,price,qty,note,ticket_id)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (order_map[x["order_id"]], menu_map.get(x.get("menu_item_id")),
                     clean(x.get("name"), 120), float(x["price"]), int(x["qty"]),
                     clean(x.get("note"), 200), ticket_map.get(x.get("ticket_id"))))
        # payments: dedupe by payment identity — same order code + amount +
        # method + time (backup payment ids alone are not stable across a
        # database reset, so identity is what prevents double-counting).
        order_code = {x["id"]: x["code"] for x in v["orders"]}
        existing_pays = {(x["code"], round(float(x["amount"]), 2), x["method"], x["created"])
                         for x in rows(c.execute(
                             "SELECT COALESCE(o.code,p.order_code) code,p.amount,p.method,"
                             "p.created FROM payments p LEFT JOIN orders o ON o.id=p.order_id "
                             "WHERE p.restaurant_id=?", (rid,)))}
        for x in v["payments"]:
            key = (order_code.get(x["order_id"]) or x.get("order_code"),
                   round(float(x["amount"]), 2), x["method"], x.get("created"))
            if key in existing_pays:
                skipped["payments"] += 1
            else:
                c.execute(
                    "INSERT INTO payments(restaurant_id,order_id,amount,method,by_staff,created,"
                    "order_code,order_token,order_type,customer_name,phone,table_name,bill_total,discount_percent,order_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, order_map.get(x["order_id"], -int(x["order_id"])),
                     float(x["amount"]), x["method"],
                     clean(x.get("by_staff"), 80), clean(x.get("created") or now(), 40),
                     clean(x.get("order_code"), 40), x.get("order_token"),
                 clean(x.get("order_type"), 30), clean(x.get("customer_name"), 80),
                 clean(x.get("phone"), 20), clean(x.get("table_name"), 40),
                 x.get("bill_total"), float(x.get("discount_percent") or 0),
                 clean(x.get("order_status"), 30)))
                existing_pays.add(key); added["payments"] += 1
        existing_res = {x["code"] for x in rows(
            c.execute("SELECT code FROM reservations WHERE restaurant_id=?", (rid,)))}
        for x in v["reservations"]:
            if x["code"] in existing_res:
                skipped["reservations"] += 1
            else:
                c.execute(
                    "INSERT INTO reservations(restaurant_id,code,name,phone,rdate,rtime,guests,table_id,"
                    "status,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (rid, clean(x["code"], 40), clean(x.get("name"), 80), clean(x.get("phone"), 20),
                     clean(x.get("rdate"), 20), clean(x.get("rtime"), 20), int(x.get("guests") or 2),
                     table_map.get(x.get("table_id")), x.get("status", "booked"),
                     clean(x.get("created") or now(), 40)))
                existing_res.add(x["code"]); added["reservations"] += 1
        existing_att = {(x["staff_id"], x["adate"], x["checkin"]) for x in rows(
            c.execute("SELECT staff_id,adate,checkin FROM attendance WHERE restaurant_id=?", (rid,)))}
        for x in v["attendance"]:
            key = (staff_map[x["staff_id"]], x.get("adate"), x.get("checkin"))
            if key not in existing_att:
                c.execute(
                    "INSERT INTO attendance(restaurant_id,staff_id,adate,checkin,checkout)"
                    " VALUES(?,?,?,?,?)",
                    (rid, staff_map[x["staff_id"]], clean(x.get("adate"), 20),
                     clean(x.get("checkin"), 40) or None, clean(x.get("checkout"), 40) or None))
                existing_att.add(key); added["attendance"] += 1
        for x in v["flags"]:
            old = one(c.execute("SELECT * FROM customer_flags WHERE restaurant_id=? AND phone=?",
                                (rid, clean(x.get("phone"), 20))))
            if old:
                c.execute("UPDATE customer_flags SET no_shows=?,blocked=? "
                          "WHERE restaurant_id=? AND phone=?",
                          (max(int(old["no_shows"] or 0), int(x.get("no_shows") or 0)),
                           1 if (old["blocked"] or x.get("blocked")) else 0,
                           rid, clean(x.get("phone"), 20)))
            else:
                c.execute("INSERT INTO customer_flags(restaurant_id,phone,no_shows,blocked,updated)"
                          " VALUES(?,?,?,?,?)",
                          (rid, clean(x.get("phone"), 20), int(x.get("no_shows") or 0),
                           1 if x.get("blocked") else 0, clean(x.get("updated") or now(), 40)))
        for x in v["counters"]:
            c.execute("INSERT INTO counters(restaurant_id,kind,value) VALUES(?,?,?) "
                      "ON CONFLICT(restaurant_id,kind) DO UPDATE SET value=max(value,excluded.value)",
                      (rid, clean(x.get("kind"), 40), int(x.get("value") or 0)))
        audit(c, rid, s["staff"]["name"],
              f"Backup merged (+{added['orders']} orders, +{added['payments']} payments, "
              f"+{added['reservations']} bookings; current data kept)")
        c.commit()
    except Exception:
        c.rollback(); c.close()
        raise HTTPException(400, "Merge failed — nothing was changed. Check the backup file.")
    c.close()
    return {"ok": True, "added": added, "skipped": skipped,
            "temporary_pin_staff": temp_pin_staff,
            "note": "Current data was kept. Only missing old records were added; "
                    "duplicates (same order/booking code or same payment) were skipped."}

@app.get("/api/audit")
def get_audit(req: Request):
    s = staff_auth(req); require(s, "Admin"); c = s["_c"]
    out = rows(c.execute("SELECT * FROM audit WHERE restaurant_id=? ORDER BY id DESC LIMIT 100", (s["rid"],)))
    c.close(); return out

@app.get("/api/reservations")
def list_reservations(req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    out = rows(c.execute("SELECT r.*, t.name table_name FROM reservations r LEFT JOIN tables_ t ON t.id=r.table_id "
                         "WHERE r.restaurant_id=? ORDER BY r.rdate DESC, r.rtime LIMIT 100", (s["rid"],)))
    if s["staff"]["role"] != "Admin":
        for r in out: r["phone"] = mask_phone(r["phone"])
    c.close(); return out

@app.post("/api/reservations/{rid_}/status")
def reservation_status(rid_: int, body: StatusIn, req: Request):
    s = staff_auth(req); require(s, "Admin", "Manager", "Cashier"); c = s["_c"]
    if body.status not in ("booked", "seated", "cancelled", "no-show"):
        c.close(); raise HTTPException(400, "Invalid status")
    c.execute("UPDATE reservations SET status=? WHERE id=? AND restaurant_id=?", (body.status, rid_, s["rid"]))
    c.commit(); c.close(); return {"ok": True}

# ---------- public (customer) ----------
@app.get("/api/public/{code}")
def public_info(code: str):
    c = db(); r = restaurant_by_code(c, code)
    menu = rows(c.execute("SELECT id,name,category,price,veg,available FROM menu_items WHERE restaurant_id=? AND available=1 ORDER BY category,name", (r["id"],)))
    tables = rows(c.execute("SELECT id,name,seats FROM tables_ WHERE restaurant_id=? AND COALESCE(active,1)=1 ORDER BY id", (r["id"],)))
    c.close(); return {"restaurant": pub_restaurant(r), "menu": menu, "tables": tables}

@app.post("/api/public/{code}/order")
def public_order(code: str, body: PublicOrderIn, req: Request):
    rate_limit(req, "pub-order:" + code.upper(), 30, window=600)
    c = db(); r = restaurant_by_code(c, code)
    if not r["online_on"]:
        c.close(); raise HTTPException(403, "Online orders are currently closed")
    try: require_access_open(r, "Online orders")
    except HTTPException: c.close(); raise
    if not body.customer_name.strip():
        c.close(); raise HTTPException(400, "Enter your name")
    try: phone = validate_phone(body.phone)
    except HTTPException: c.close(); raise
    flag = one(c.execute("SELECT blocked FROM customer_flags WHERE restaurant_id=? AND phone=?", (r["id"], phone)))
    if flag and flag["blocked"]:
        c.close(); raise HTTPException(403, "Online ordering is not available for this number. Please call the restaurant to order.")
    if body.type == "delivery":
        c.close(); raise HTTPException(400, "Pickup only — we do not deliver. "
                                       "Please collect your order at the counter.")
    if body.type != "pickup":
        c.close(); raise HTTPException(400, "Pickup only — collect at the counter")
    try:
        o = create_order(c, r["id"], "online-pickup", None, None,
                         body.customer_name.strip(), phone, "", body.items,
                         "online customer", defer_kitchen=True)
    except HTTPException:
        c.rollback(); c.close(); raise
    d = order_dict(c, o, "Admin"); c.commit(); c.close()
    return {"code": d["code"], "token": d["token"], "total": d["total"],
            "status": "pending_confirmation",
            "message": "Order received! We will call or WhatsApp you to confirm before cooking. "
                       "Please keep your phone reachable. Pickup only — collect at the counter and pay there after confirmation."}

@app.get("/api/public/{code}/order/{ocode}")
def public_order_lookup(code: str, ocode: str, req: Request, phone: str = ""):
    rate_limit(req, "pub-lookup:" + code.upper(), 30, window=600)
    c = db(); r = restaurant_by_code(c, code)
    o = one(c.execute("SELECT * FROM orders WHERE restaurant_id=? AND code=? AND type LIKE 'online%'",
                      (r["id"], ocode.upper())))
    if not o or re.sub(r"\D", "", phone)[-10:] != re.sub(r"\D", "", o["phone"] or "")[-10:]:
        c.close(); raise HTTPException(404, "Order not found. Check your order code and phone number.")
    d = order_dict(c, o, "Admin"); c.close()
    return {"code": d["code"], "token": d["token"], "status": d["status"],
            "total": d["total"], "type": d["type"], "created": d["created"]}

@app.post("/api/public/{code}/reserve")
def public_reserve(code: str, body: ReservationIn, req: Request):
    rate_limit(req, "pub-reserve:" + code.upper(), 30, window=600)
    c = db(); r = restaurant_by_code(c, code)
    if not body.name.strip():
        c.close(); raise HTTPException(400, "Enter your name")
    try: phone = validate_phone(body.phone)
    except HTTPException: c.close(); raise
    try: require_access_open(r, "Table bookings")
    except HTTPException: c.close(); raise
    if body.rdate < today():
        c.close(); raise HTTPException(400, "Choose today or a future date")
    # one active/upcoming booking per phone: return existing instead of holding a 2nd table
    existing = one(c.execute(
        "SELECT r.*, t.name table_name FROM reservations r LEFT JOIN tables_ t ON t.id=r.table_id "
        "WHERE r.restaurant_id=? AND r.phone=? AND r.status IN ('booked','seated') AND r.rdate>=? "
        "ORDER BY r.rdate, r.rtime LIMIT 1", (r["id"], phone, today())))
    if existing and not body.allow_another:
        c.close()
        return {"code": existing["code"], "table": existing["table_name"],
                "rdate": existing["rdate"], "rtime": existing["rtime"],
                "guests": existing["guests"], "status": existing["status"],
                "duplicate": True,
                "message": "You already have a booking with this phone number. "
                           "We did not book a second table. Use 'Book another table' "
                           "on your booking card if you really want one more."}
    table_id = body.table_id
    if table_id and not one(c.execute("SELECT id FROM tables_ WHERE id=? AND restaurant_id=? AND COALESCE(active,1)=1", (table_id, r["id"]))):
        c.close(); raise HTTPException(400, "Table not found")
    if table_id:
        clash = c.execute("SELECT id FROM reservations WHERE restaurant_id=? AND table_id=? AND rdate=? AND rtime=? AND status='booked'",
                          (r["id"], table_id, body.rdate, body.rtime)).fetchone()
        if clash:
            c.close(); raise HTTPException(409, "That table is already booked at that time. Choose another table/time.")
    else:
        booked = {x[0] for x in c.execute("SELECT table_id FROM reservations WHERE restaurant_id=? AND rdate=? AND rtime=? AND status='booked'",
                                          (r["id"], body.rdate, body.rtime)).fetchall()}
        free = [t for t in rows(c.execute("SELECT * FROM tables_ WHERE restaurant_id=? AND COALESCE(active,1)=1 ORDER BY seats", (r["id"],)))
                if t["id"] not in booked and t["seats"] >= body.guests]
        if not free:
            c.close(); raise HTTPException(409, "No table available at that time. Try another time.")
        table_id = free[0]["id"]
    code_ = "RSV-" + secrets.token_hex(3).upper()
    c.execute("INSERT INTO reservations(restaurant_id,code,name,phone,rdate,rtime,guests,table_id,created) VALUES(?,?,?,?,?,?,?,?,?)",
              (r["id"], code_, clean(body.name, 80), phone, body.rdate, body.rtime,
               max(1, min(body.guests, 50)), table_id, now()))
    tname = c.execute("SELECT name FROM tables_ WHERE id=?", (table_id,)).fetchone()[0]
    c.commit(); c.close()
    return {"code": code_, "table": tname, "rdate": body.rdate, "rtime": body.rtime,
            "guests": body.guests, "status": "booked", "duplicate": False,
            "message": "Booked! Your table is reserved."}

@app.get("/api/public/{code}/reservation/{rcode}")
def public_reservation_lookup(code: str, rcode: str, req: Request, phone: str = ""):
    rate_limit(req, "pub-lookup:" + code.upper(), 30, window=600)
    c = db(); r = restaurant_by_code(c, code)
    res = one(c.execute("SELECT r.*, t.name table_name FROM reservations r LEFT JOIN tables_ t ON t.id=r.table_id "
                        "WHERE r.restaurant_id=? AND r.code=?", (r["id"], rcode.upper())))
    c.close()
    # booking code alone is not enough: phone must match (customer privacy)
    if not res or re.sub(r"\D", "", phone)[-10:] != re.sub(r"\D", "", res["phone"])[-10:]:
        raise HTTPException(404, "Booking not found. Check your booking code and phone number.")
    res["phone"] = mask_phone(res["phone"])
    return res

class CancelIn(BaseModel): phone: str = ""
@app.post("/api/public/{code}/reservation/{rcode}/cancel")
def public_reservation_cancel(code: str, rcode: str, req: Request, body: CancelIn = CancelIn()):
    rate_limit(req, "pub-lookup:" + code.upper(), 30, window=600)
    c = db(); r = restaurant_by_code(c, code)
    res = one(c.execute("SELECT phone FROM reservations WHERE restaurant_id=? AND code=?",
                        (r["id"], rcode.upper())))
    if not res or re.sub(r"\D", "", body.phone)[-10:] != re.sub(r"\D", "", res["phone"])[-10:]:
        c.close(); raise HTTPException(404, "Booking not found. Check your booking code and phone number.")
    cur = c.execute("UPDATE reservations SET status='cancelled' WHERE restaurant_id=? AND code=? AND status='booked'",
                    (r["id"], rcode.upper()))
    c.commit(); c.close()
    if cur.rowcount == 0: raise HTTPException(404, "Booking not found or already cancelled")
    return {"ok": True}

@app.get("/api/display/{code}")
def display_state(code: str):
    c = db(); r = restaurant_by_code(c, code)
    d = one(c.execute("SELECT * FROM display_state WHERE restaurant_id=?", (r["id"],)))
    if not d:
        c.close(); return {"restaurant": r["name"], "amount": None, "upi_id": r["upi_id"]}
    out = {"restaurant": r["name"], "amount": d["amount"], "qr_payload": d["qr_payload"],
           "payee_name": r["name"], "upi_id": r["upi_id"], "updated": d["updated"]}
    o = one(c.execute("SELECT * FROM orders WHERE id=? AND restaurant_id=?",
                      (d["order_id"], r["id"])))
    if o:
        od = order_dict(c, o, "Admin")
        out.update(subtotal=od["subtotal"], discount=od["discount"],
                   discount_percent=o["discount_percent"], gst=od["gst"],
                   gst_percent=od["gst_percent"], total=od["total"])
    c.close(); return out

@app.get("/api/qr")
def qr_png(data: str):
    if len(data) > 500 or not (data.startswith("upi://pay?")
                               or data.startswith(("https://", "http://"))):
        raise HTTPException(400, "Invalid QR data")
    img = qrcode.make(data)
    buf = io.BytesIO(); img.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})

@app.get("/api/health")
def health():
    try:
        c = db(); c.execute("SELECT 1").fetchone(); c.close()
        return {"ok": True, "db": "cloud" if CLOUD_DB else "local",
                "time": now(), "time_ist": now_ist().isoformat(timespec="seconds")}
    except Exception:
        return JSONResponse({"ok": False}, status_code=503)

# ---------- static / PWA ----------
@app.get("/")
def index(): return FileResponse(BASE / "static" / "index.html")

@app.get("/sw.js")
def service_worker():
    # Served from root so its scope covers "/" (a /static/ worker cannot
    # control the app pages, breaking instant-open/PWA behaviour).
    return FileResponse(BASE / "static" / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/",
                                 "Cache-Control": "no-store"})

@app.get("/order/{code}")
@app.get("/book/{code}")
@app.get("/display/{code}")
@app.get("/owner")
def spa(code: str = ""): return FileResponse(BASE / "static" / "index.html")

app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
