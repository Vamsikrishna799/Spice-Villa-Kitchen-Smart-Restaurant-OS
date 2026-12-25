#!/usr/bin/env python3
"""Server-side recovery — run ONLY on the PC/server where the app lives.

Forgot the Owner password and have no recovery code? Run this on the
computer hosting the app (someone with access to that computer only):

    .venv/bin/python reset_owner.py                 # asks for new password
    .venv/bin/python reset_owner.py --password NEW  # non-interactive
    .venv/bin/python reset_owner.py --staff SPICE Vamsi 1234
        # reset a staff/Admin PIN for a restaurant code (temporary, forced change)

This cannot be run from the internet — that is the point. It is the secure
fallback, like real apps' server-side reset. No email/SMS reset exists.
"""
import argparse, getpass, os, sqlite3, sys
from pathlib import Path

import hashlib, secrets

DB_PATH = os.environ.get("SPICE_DB", str(Path(__file__).parent / "spice_villa.db"))

def db():
    c = sqlite3.connect(DB_PATH, timeout=30); c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA busy_timeout=30000")
    return c

def one(cur):
    r = cur.fetchone(); return dict(r) if r else None

def hash_secret(s: str) -> str:  # same format as app.py
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", s.encode(), bytes.fromhex(salt), 120_000)
    return f"{salt}${dk.hex()}"


def reset_owner(password: str) -> None:
    if len(password) < 6:
        sys.exit("Password must be at least 6 characters.")
    c = db()
    o = one(c.execute("SELECT * FROM owners ORDER BY id LIMIT 1"))
    if not o:
        sys.exit("No owner account found in this database.")
    cols = [r[1] for r in c.execute("PRAGMA table_info(owners)")]
    if "recovery_hash" not in cols:
        c.execute("ALTER TABLE owners ADD COLUMN recovery_hash TEXT DEFAULT ''")
    c.execute("UPDATE owners SET pass_hash=?, recovery_hash='', must_change=1 WHERE id=?",
              (hash_secret(password), o["id"]))
    c.execute("DELETE FROM sessions WHERE kind='owner'")
    c.commit(); c.close()
    print(f"Owner password reset for '{o['username']}'. "
          "Sign in at /owner, change it, and generate a new recovery code.")


def reset_staff(code: str, name: str, pin: str) -> None:
    if not (pin.isdigit() and len(pin) == 4):
        sys.exit("PIN must be exactly 4 digits.")
    c = db()
    r = one(c.execute("SELECT * FROM restaurants WHERE code=?", (code.upper(),)))
    if not r:
        sys.exit(f"Restaurant code {code} not found.")
    st = one(c.execute("SELECT * FROM staff WHERE restaurant_id=? AND name=?", (r["id"], name)))
    if not st:
        names = [x[0] for x in c.execute(
            "SELECT name FROM staff WHERE restaurant_id=? AND active=1", (r["id"],))]
        sys.exit(f"Staff '{name}' not found. Staff here: {', '.join(names)}")
    c.execute("UPDATE staff SET pin_hash=?, must_change=1, failed=0, locked_until=NULL WHERE id=?",
              (hash_secret(pin), st["id"]))
    c.execute("DELETE FROM sessions WHERE kind='staff' AND staff_id=?", (st["id"],))
    c.commit(); c.close()
    print(f"Temporary PIN set for {name} ({st['role']}) at {r['name']}. "
          "They must change it on next login.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--password", help="new owner password (omit to be prompted)")
    ap.add_argument("--staff", nargs=3, metavar=("CODE", "NAME", "PIN"),
                    help="reset a staff/Admin PIN, e.g. --staff SPICE Vamsi 1234")
    a = ap.parse_args()
    if a.staff:
        reset_staff(*a.staff)
    else:
        pw = a.password or getpass.getpass("New owner password: ")
        if not a.password and pw != getpass.getpass("Repeat new password: "):
            sys.exit("Passwords do not match.")
        reset_owner(pw)
