#!/usr/bin/env python3
"""End-to-end smoke tests. Run server first with SPICE_DB=/tmp/test.db, then: python3 tests_smoke.py"""
import json, urllib.request, urllib.error

BASE = "http://127.0.0.1:8765"
passed = failed = 0

def call(method, path, body=None, token=None):
    req = urllib.request.Request(BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read() or b"{}")
        except Exception: return e.code, {}

def check(name, cond, extra=""):
    global passed, failed
    if cond: passed += 1; print(f"  PASS {name}")
    else: failed += 1; print(f"  FAIL {name} {extra}")

print("== health / owner ==")
s, d = call("GET", "/api/health"); check("health", s == 200)
import urllib.parse as _up
for _label, _data in [("order-link QR PNG", "https://example.com/order/SPICE"),
                      ("UPI QR PNG", "upi://pay?pa=a@okbank&am=10")]:
    with urllib.request.urlopen(BASE + "/api/qr?data=" + _up.quote(_data)) as _r:
        _png = _r.read()
    check(_label, _r.status == 200 and _png[:8] == b"\x89PNG\r\n\x1a\n")
s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "wrong"})
check("owner wrong password rejected", s == 401)
s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "owner123"})
check("owner login", s == 200 and d.get("token")); owner = d["token"]
s, d = call("GET", "/api/owner/restaurants", token=owner)
check("seed restaurant SPICE exists", s == 200 and any(r["code"] == "SPICE" for r in d), str(d))

print("== restaurant open + staff login ==")
s, d = call("POST", "/api/open", {"code": "SPICE", "passcode": "wrong"})
check("wrong passcode rejected", s == 401)
s, d = call("POST", "/api/open", {"code": "SPICE", "passcode": "spice123"})
check("open restaurant", s == 200 and len(d["staff"]) == 7, str(d)[:200])
staff = {x["name"]: x for x in d["staff"]}
check("staff roles correct", staff["Krishna"]["role"] == "Manager" and staff["Chef Siva"]["role"] == "Kitchen")

def login(name, pin):
    s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": staff[name]["id"], "pin": pin})
    assert s == 200, (name, s, d)
    return d["token"]

admin = login("Vamsi", "1111"); manager = login("Krishna", "2222")
cashier = login("Rohit Yalla", "3333"); waiter = login("Vikram Singh", "4444")
waiter2 = login("Sneha Kulkarni", "4445"); kitchen = login("Chef Siva", "5555")
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": staff["Vamsi"]["id"], "pin": "9999"})
check("wrong PIN rejected", s == 401)

print("== role visibility ==")
for name, tok, expect in [("Admin", admin, True), ("Cashier", cashier, True),
                          ("Manager", manager, False), ("Waiter", waiter, False), ("Kitchen", kitchen, False)]:
    s, d = call("GET", "/api/dashboard", token=tok)
    check(f"today amount visible to {name} = {expect}", ("today_amount" in d) == expect, str(d))
s, d = call("GET", "/api/reports", token=waiter); check("waiter cannot see reports", s == 403)
s, d = call("GET", "/api/reports", token=manager); check("manager cannot see reports", s == 403)
s, d = call("GET", "/api/settings", token=cashier); check("cashier cannot open settings", s == 403)
s, d = call("POST", "/api/settings/online/0", {}, token=manager); check("manager cannot toggle online", s == 403)
s, d = call("GET", "/api/menu", token=kitchen)
check("kitchen menu has no prices", s == 200 and all("price" not in m for m in d))
check("menu seeded 23 items", len(d) == 23, str(len(d)))

print("== order -> kitchen -> add-on -> bill -> QR -> pay ==")
s, menu = call("GET", "/api/menu", token=admin)
biryani = next(m for m in menu if "Hyderabadi" in m["name"])
paneer = next(m for m in menu if m["name"] == "Paneer Tikka")
s, tables = call("GET", "/api/tables", token=admin)
check("12 tables seeded", len(tables) == 12)
s, o = call("POST", "/api/orders", {"type": "dinein", "table_id": tables[0]["id"],
    "waiter_id": staff["Vikram Singh"]["id"],
    "items": [{"menu_item_id": biryani["id"], "qty": 1}]}, token=cashier)
check("dine-in order created", s == 200 and o["token"] >= 1, str(o)[:200]); oid = o["id"]
s, tix = call("GET", "/api/kitchen", token=kitchen)
mine = [t for t in tix if t["order_id"] == oid]
check("kitchen ticket created, no prices", len(mine) == 1 and "price" not in json.dumps(mine))
call("POST", f"/api/kitchen/{mine[0]['id']}/status", {"status": "preparing"}, token=kitchen)
call("POST", f"/api/kitchen/{mine[0]['id']}/status", {"status": "ready"}, token=kitchen)
s, notifs = call("GET", "/api/notifications", token=waiter)
check("waiter got ready notification", any("ready" in n["message"].lower() for n in notifs), str(notifs))
s, o2 = call("POST", f"/api/orders/{oid}/items", [{"menu_item_id": paneer["id"], "qty": 1}], token=waiter)
check("add-on creates new ticket, one bill", s == 200 and o2.get("new_ticket_id") and len(o2["items"]) == 2)
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("add-on ticket in kitchen", any(t["id"] == o2["new_ticket_id"] for t in tix))
s, orders_w2 = call("GET", "/api/orders", token=waiter2)
check("other waiter cannot see this order", all(x["id"] != oid for x in orders_w2))
s, d = call("GET", f"/api/orders/{oid}", token=waiter2)
check("other waiter blocked from order detail", s == 403)
s, o3 = call("GET", f"/api/orders/{oid}", token=waiter)
check("waiter order has no amounts", "total" not in o3 and all("price" not in i for i in o3["items"]))

s, d = call("POST", f"/api/orders/{oid}/discount", {"discount_percent": 10}, token=cashier)
# subtotal 460+320=780, discount 78, GST 5% of 702=35.10, total 737.10
check("bill math discount+GST", abs(d["total"] - 737.10) < 0.01, str(d.get("total")))
s, d = call("POST", f"/api/orders/{oid}/display", {}, token=cashier)
check("display needs UPI ID first", s == 400)
s, st = call("GET", "/api/settings", token=admin)
st.update({"upi_id": "spicevilla@okbank", "location": "Main Road, Ongole",
           "access_open": "00:00", "access_close": "00:00"})  # 24h: tests are time-independent
s, d = call("PUT", "/api/settings", st, token=admin); check("admin saves UPI+location", s == 200)
s, d = call("POST", f"/api/orders/{oid}/display", {}, token=cashier)
check("QR payload has exact amount", s == 200 and "am=737.10" in d["qr_payload"]
      and "spicevilla%40okbank" in d["qr_payload"], str(d))
s, disp = call("GET", "/api/display/SPICE")
check("customer display shows amount", disp.get("amount") == 737.10, str(disp))
s, d = call("POST", f"/api/orders/{oid}/pay", {"amount": 737.10, "method": "upi"}, token=cashier)
check("payment -> balance zero", abs(d["balance"]) < 0.01, str(d.get("balance")))
s, o4 = call("GET", f"/api/orders/{oid}", token=admin)
check("order paid", o4["status"] == "paid")
s, disp = call("GET", "/api/display/SPICE")
check("display cleared after payment", disp.get("amount") is None)
s, tables = call("GET", "/api/tables", token=admin)
check("table freed after payment", tables[0]["status"] == "free")

print("== same table twice = one bill, occupied immediately ==")
t5 = tables[4]
s, oa = call("POST", "/api/orders", {"type": "dinein", "table_id": t5["id"],
    "items": [{"menu_item_id": biryani["id"], "qty": 1}]}, token=cashier)
check("first order on table created", s == 200 and not oa.get("added_to_existing"), str(oa)[:200])
s, tbls = call("GET", "/api/tables", token=admin)
row = next(t for t in tbls if t["id"] == t5["id"])
check("table Occupied immediately after first order",
      row["status"] == "occupied" and row["order"]["id"] == oa["id"], str(row))
s, ob = call("POST", "/api/orders", {"type": "dinein", "table_id": t5["id"],
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
check("second order same table adds to existing bill (no separate bill)",
      s == 200 and ob["id"] == oa["id"] and ob["code"] == oa["code"]
      and ob.get("added_to_existing") and ob.get("new_ticket_id"), str(ob)[:300])
check("one bill has both items + combined total",
      len(ob["items"]) == 2 and abs(ob["total"] - (460 + 320) * 1.05) < 0.01, str(ob.get("total")))
s, orders_all = call("GET", "/api/orders", token=admin)
check("only one active order on the table",
      len([x for x in orders_all if x.get("table_id") == t5["id"]
           and x["status"] not in ("paid", "cancelled", "rejected", "no_show")]) == 1)
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("add-on ticket sent to kitchen", any(t["id"] == ob["new_ticket_id"] for t in tix))
s, d = call("POST", f"/api/tables/{t5['id']}/free", {}, token=cashier)
check("cannot free an occupied table", s == 409, str(d))
s, d = call("POST", f"/api/orders/{oa['id']}/pay",
            {"amount": ob["total"], "method": "cash"}, token=cashier)
check("combined bill paid in full", s == 200 and abs(d["balance"]) < 0.01, str(d)[:200])
s, tbls = call("GET", "/api/tables", token=admin)
row = next(t for t in tbls if t["id"] == t5["id"])
check("table Free after combined bill paid", row["status"] == "free" and not row["order"], str(row))
s, oc = call("POST", "/api/orders", {"type": "dinein", "table_id": t5["id"],
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
check("new order after payment is a fresh bill",
      s == 200 and oc["id"] != oa["id"] and not oc.get("added_to_existing"), str(oc)[:200])
call("POST", f"/api/orders/{oc['id']}/status", {"status": "cancelled"}, token=cashier)
s, tbls = call("GET", "/api/tables", token=admin)
row = next(t for t in tbls if t["id"] == t5["id"])
check("table Free after cancel", row["status"] == "free" and not row["order"], str(row))

print("== online orders toggle ==")
s, pub = call("GET", "/api/public/SPICE")
check("public page shows location+menu", pub["restaurant"]["location"] == "Main Road, Ongole" and len(pub["menu"]) == 23)
call("POST", "/api/settings/online/0", {}, token=admin)
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Test", "phone": "9845098765",
    "type": "pickup", "items": [{"menu_item_id": biryani["id"], "qty": 1}]})
check("online OFF rejects order", s == 403, str(d))
call("POST", "/api/settings/online/1", {}, token=admin)
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Test", "phone": "9845098765",
    "type": "delivery", "address": "Some street", "items": [{"menu_item_id": biryani["id"], "qty": 1}]})
check("delivery rejected (pickup only)", s == 400 and "Pickup only" in str(d), str(d))
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Test", "phone": "9845098765",
    "type": "pickup", "items": [{"menu_item_id": biryani["id"], "qty": 2}]})
check("online ON accepts pickup, token given", s == 200 and d["token"] >= 1 and d["total"] > 0
      and "collect at the counter" in d["message"], str(d))

print("== reservations ==")
s, r1 = call("POST", "/api/public/SPICE/reserve", {"name": "A", "phone": "9845098765",
    "rdate": "2099-01-01", "rtime": "19:30", "guests": 2, "table_id": tables[1]["id"]})
check("reservation booked with code", s == 200 and r1["code"].startswith("RSV-"), str(r1))
s, d = call("POST", "/api/public/SPICE/reserve", {"name": "B", "phone": "9845098766",
    "rdate": "2099-01-01", "rtime": "19:30", "guests": 2, "table_id": tables[1]["id"]})
check("double booking prevented", s == 409, str(d))
s, d = call("GET", f"/api/public/SPICE/reservation/{r1['code']}")
check("booking lookup without phone blocked (privacy)", s == 404)
s, d = call("GET", f"/api/public/SPICE/reservation/{r1['code']}?phone=9000000000")
check("booking lookup wrong phone blocked", s == 404)
s, d = call("GET", f"/api/public/SPICE/reservation/{r1['code']}?phone=9845098765")
check("booking lookup works with code+phone, phone masked",
      s == 200 and d["status"] == "booked" and "984509" not in d["phone"] and d["phone"].endswith("8765"), str(d))
# duplicate booking same phone -> existing returned, no second table held
s, dup = call("POST", "/api/public/SPICE/reserve", {"name": "A", "phone": "+91 98450 98765",
    "rdate": "2099-01-03", "rtime": "20:00", "guests": 4})
check("duplicate booking returns existing", s == 200 and dup.get("duplicate") is True
      and dup["code"] == r1["code"], str(dup))
s, d = call("POST", f"/api/public/SPICE/reservation/{r1['code']}/cancel", {"phone": "9845098765"})
check("booking cancel works", s == 200)
s, r2 = call("POST", "/api/public/SPICE/reserve", {"name": "A", "phone": "9845098765",
    "rdate": "2099-01-03", "rtime": "20:00", "guests": 4})
check("rebook after cancel allowed", s == 200 and r2["code"] != r1["code"]
      and r2.get("duplicate") is False, str(r2))
call("POST", f"/api/public/SPICE/reservation/{r2['code']}/cancel", {"phone": "9845098765"})
# online order status lookup (refresh restore)
s, oo = call("POST", "/api/public/SPICE/order", {"customer_name": "Restore Me",
    "phone": "9845098765", "type": "pickup", "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
s, d = call("GET", f"/api/public/SPICE/order/{oo['code']}?phone=9845098765")
check("order status lookup works", s == 200 and d["token"] == oo["token"]
      and d["status"] == "pending_confirmation", str(d))
s, d = call("GET", f"/api/public/SPICE/order/{oo['code']}?phone=9000000000")
check("order lookup wrong phone blocked", s == 404)

print("== phone validation + online confirmation / no-show ==")
for bad in ["11111111111", "1111111111", "1234567890", "9876543210", "5845098765", "98450", "1212121212"]:
    s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Fake", "phone": bad,
        "type": "pickup", "items": [{"menu_item_id": biryani["id"], "qty": 1}]})
    check(f"fake/invalid phone rejected: {bad}", s == 400, str(d))
s, d = call("POST", "/api/public/SPICE/reserve", {"name": "Fake", "phone": "11111111111",
    "rdate": "2099-01-02", "rtime": "19:30", "guests": 2})
check("reservation fake phone rejected", s == 400, str(d))
# +91 with spaces accepted, normalized, pending confirmation, NO kitchen ticket yet
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Confirm Me",
    "phone": "+91 98450 11112", "type": "pickup",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
check("online order pending confirmation", s == 200 and d.get("status") == "pending_confirmation"
      and "confirm" in d["message"].lower(), str(d))
s, ol = call("GET", "/api/orders?status=pending_confirmation", token=admin)
pend = [o for o in ol if o["code"] == d["code"]]
check("pending order listed for staff", len(pend) == 1, str(ol)[:200]); pend_id = pend[0]["id"]
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("no kitchen ticket before confirm", all(t["order_id"] != pend_id for t in tix))
s, d = call("POST", f"/api/orders/{pend_id}/pay", {"amount": 10, "method": "cash"}, token=cashier)
check("cannot take payment before confirm", s == 400)
s, d = call("POST", f"/api/orders/{pend_id}/confirm", {}, token=waiter)
check("waiter cannot confirm online order", s == 403)
s, od = call("GET", f"/api/orders/{pend_id}", token=cashier)
check("cashier detail has confirm phone + history", od.get("confirm_phone") == "9845011112"
      and od["customer_history"]["total_orders"] >= 1, str(od)[:300])
s, d = call("POST", f"/api/orders/{pend_id}/confirm", {}, token=cashier)
check("confirm -> status new", s == 200 and d["status"] == "new", str(d)[:200])
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("kitchen ticket after confirm", any(t["order_id"] == pend_id for t in tix))
# reject flow
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Reject Me",
    "phone": "9845011113", "type": "pickup", "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
s, ol = call("GET", "/api/orders?status=pending_confirmation", token=admin)
rej_id = [o for o in ol if o["code"] == d["code"]][0]["id"]
s, d = call("POST", f"/api/orders/{rej_id}/reject", {}, token=manager)
check("manager can reject pending order", s == 200)
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("rejected order never reaches kitchen", all(t["order_id"] != rej_id for t in tix))
# no-show twice -> blocked -> unblock
for i in (1, 2):
    s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "No Show",
        "phone": "9845022223", "type": "pickup", "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
    check(f"no-show customer order {i} accepted", s == 200, str(d))
    s, ol = call("GET", "/api/orders?status=pending_confirmation", token=admin)
    ns_id = [o for o in ol if o["code"] == d["code"]][0]["id"]
    call("POST", f"/api/orders/{ns_id}/confirm", {}, token=cashier)
    s, d = call("POST", f"/api/orders/{ns_id}/no-show", {}, token=cashier)
    check(f"no-show {i} marked", s == 200 and d["no_shows"] == i, str(d))
check("repeat no-show phone blocked", d["blocked"] is True)
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "No Show",
    "phone": "9845022223", "type": "pickup", "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
check("blocked phone cannot order online", s == 403, str(d))
s, fl = call("GET", "/api/customers/flagged", token=admin)
check("flagged list shows blocked customer", any(f["phone"] == "9845022223" and f["blocked"] for f in fl), str(fl))
s, d = call("POST", "/api/customers/unblock", {"phone": "9845022223"}, token=cashier)
check("cashier cannot unblock", s == 403)
s, d = call("POST", "/api/customers/unblock", {"phone": "+91 9845022223"}, token=admin)
check("admin unblocks customer", s == 200)
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "No Show",
    "phone": "9845022223", "type": "pickup", "items": [{"menu_item_id": paneer["id"], "qty": 1}]})
check("unblocked phone can order again", s == 200, str(d))
s, dash = call("GET", "/api/dashboard", token=admin)
check("dashboard counts pending confirmation", dash.get("pending_confirmation", 0) >= 1, str(dash))


print("== attendance / reports ==")
s, d = call("POST", "/api/attendance/in", {}, token=waiter); check("check in", s == 200)
s, d = call("POST", "/api/attendance/out", {}, token=waiter); check("check out", s == 200)
s, rep = call("GET", "/api/reports", token=admin)
check("report collected includes UPI payment", rep["collected"] >= 737.10, str(rep))

print("== payment history ==")
for name, tok in [("Manager", manager), ("Waiter", waiter), ("Kitchen", kitchen)]:
    s, d = call("GET", "/api/payments", token=tok)
    check(f"{name} blocked from payment history", s == 403)
    s, d = call("GET", "/api/payments/export.csv", token=tok)
    check(f"{name} blocked from payment CSV export", s == 403)
s, ph = call("GET", "/api/payments", token=admin)
mine = [p for p in ph["payments"] if p["order_id"] == oid]
check("admin sees payment with full context", s == 200 and len(mine) == 1
      and abs(mine[0]["amount"] - 737.10) < 0.01 and mine[0]["method"] == "upi"
      and mine[0]["by_staff"] == "Rohit Yalla" and abs(mine[0]["bill_total"] - 737.10) < 0.01
      and abs(mine[0]["balance_after"]) < 0.01 and mine[0]["status"] == "paid in full"
      and mine[0]["type_label"] == "Dine-in" and mine[0]["table_name"] == "T1", str(mine))
s, ph_c = call("GET", "/api/payments", token=cashier)
check("cashier can see payment history", s == 200 and ph_c["summary"]["count"] >= 1)
sm = ph["summary"]
check("summary math adds up", abs(sm["total"] - (sm["cash"] + sm["upi"] + sm["card"] + sm["other"])) < 0.01
      and sm["upi"] >= 737.10 and sm["count"] == len(ph["payments"]), str(sm))
# partial payment, then settle by card
s, o5 = call("POST", "/api/orders", {"type": "takeaway", "customer_name": "Priya",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
total5 = o5["total"]  # 320 + 5% GST = 336
call("POST", f"/api/orders/{o5['id']}/pay", {"amount": 100, "method": "cash"}, token=cashier)
s, ph = call("GET", "/api/payments?q=Priya", token=admin)
check("search by customer + partial status/balance", len(ph["payments"]) == 1
      and ph["payments"][0]["status"] == "partial"
      and abs(ph["payments"][0]["balance_after"] - (total5 - 100)) < 0.01
      and ph["payments"][0]["type_label"] == "Takeaway", str(ph["payments"]))
call("POST", f"/api/orders/{o5['id']}/pay", {"amount": total5 - 100, "method": "card"}, token=admin)
s, ph = call("GET", f"/api/payments?q={o5['code']}", token=admin)
check("search by order code, both payments listed", len(ph["payments"]) == 2
      and abs(ph["summary"]["total"] - total5) < 0.01
      and abs(ph["summary"]["cash"] - 100) < 0.01
      and abs(ph["summary"]["card"] - (total5 - 100)) < 0.01, str(ph["summary"]))
s, od = call("GET", f"/api/orders/{o5['id']}", token=admin)
check("order detail lists its payments", len(od.get("payments", [])) == 2)
s, ph = call("GET", "/api/payments?method=upi", token=admin)
check("method filter UPI only", all(p["method"] == "upi" for p in ph["payments"])
      and ph["summary"]["cash"] == 0 and ph["summary"]["card"] == 0)
import datetime as _dt
yday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
s, ph = call("GET", f"/api/payments?date_from={yday}&date_to={yday}", token=admin)
check("yesterday range empty on fresh DB", s == 200 and ph["summary"]["count"] == 0, str(ph["summary"]))
week_ago = (_dt.date.today() - _dt.timedelta(days=6)).isoformat()
s, ph = call("GET", f"/api/payments?date_from={week_ago}", token=admin)
check("last-7-days range includes today", ph["summary"]["count"] >= 3, str(ph["summary"]))
s, d = call("GET", f"/api/payments?date_from={yday}&date_to={week_ago}", token=admin)
check("reversed date range rejected", s == 400)
s, d = call("GET", "/api/payments?method=bitcoin", token=admin)
check("invalid method filter rejected", s == 400)
req = urllib.request.Request(BASE + "/api/payments/export.csv",
                             headers={"Authorization": "Bearer " + admin})
with urllib.request.urlopen(req) as r:
    csv_text = r.read().decode(); csv_type = r.headers.get_content_type()
check("CSV export has header, rows, summary", csv_type == "text/csv"
      and csv_text.startswith("Date,Time,Order") and o5["code"] in csv_text
      and "Summary" in csv_text and "Priya" in csv_text, csv_text[:200])

print("== multi-restaurant separation ==")
s, d = call("POST", "/api/owner/restaurants", {"code": "TEST2", "name": "Test Dhaba",
    "passcode": "test123", "location": "Elsewhere"}, token=owner)
check("owner creates 2nd restaurant", s == 200, str(d))
s, d2 = call("POST", "/api/open", {"code": "TEST2", "passcode": "test123"})
check("2nd restaurant opens separately", s == 200 and d2["restaurant"]["name"] == "Test Dhaba")
check("new restaurant default access hours 10:15 AM-10:00 PM IST",
      d2["restaurant"]["access_open"] == "10:15" and d2["restaurant"]["access_close"] == "22:00"
      and d2["restaurant"]["access_hours_label"] == "10:15 AM \u2013 10:00 PM IST",
      str(d2["restaurant"]))
admin2_staff = d2["staff"][0]
s, d3 = call("POST", "/api/staff/login", {"code": "TEST2", "staff_id": admin2_staff["id"], "pin": "1111"})
admin2 = d3["token"]
s, orders2 = call("GET", "/api/orders", token=admin2)
check("2nd restaurant sees none of Spice Villa orders", s == 200 and len(orders2) == 0)
s, d = call("GET", f"/api/orders/{oid}", token=admin2)
check("cross-restaurant order access blocked", s == 404)
s, d = call("GET", "/api/dashboard", token=admin2)
check("2nd restaurant amount separate (0)", d.get("today_amount") == 0)
s, ph2 = call("GET", "/api/payments", token=admin2)
check("2nd restaurant payment history separate (empty)", s == 200 and ph2["summary"]["count"] == 0)
# deactivate + reactivate cleanup check
s, rests = call("GET", "/api/owner/restaurants", token=owner)
test2 = next(r for r in rests if r["code"] == "TEST2")
body = {"name": test2["name"], "location": test2["location"], "phone": "", "upi_id": "",
        "gst_percent": 5, "online_on": 1, "active": 0, "passcode": ""}
s, d = call("PUT", f"/api/owner/restaurants/{test2['id']}", body, token=owner)
s, d = call("POST", "/api/open", {"code": "TEST2", "passcode": "test123"})
check("deactivated restaurant cannot open", s == 403)


print("== hardening: privacy / security / 30-day history ==")
import datetime as _d2
# order with a real-looking customer phone, paid by UPI
s, o6 = call("POST", "/api/orders", {"type": "takeaway", "customer_name": "Privacy Test",
    "phone": "9812345678", "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
call("POST", f"/api/orders/{o6['id']}/pay", {"amount": o6["total"], "method": "upi"}, token=cashier)
s, ph = call("GET", "/api/payments?q=Privacy", token=cashier)
check("cashier payment history masks phone", s == 200 and ph["payments"]
      and "981234" not in ph["payments"][0]["phone"] and ph["payments"][0]["phone"].endswith("5678"), str(ph))
s, ph = call("GET", "/api/payments?q=Privacy", token=admin)
check("admin payment history shows full phone", ph["payments"][0]["phone"] == "9812345678")
req = urllib.request.Request(BASE + "/api/payments/export.csv?q=Privacy",
                             headers={"Authorization": "Bearer " + admin})
with urllib.request.urlopen(req) as r: csv_priv = r.read().decode()
check("CSV masks phone even for admin", "9812345678" not in csv_priv and "5678" in csv_priv)
s, od = call("GET", f"/api/orders/{o6['id']}", token=cashier)
check("cashier order detail masks phone", "981234" not in od["phone"])
s, od = call("GET", f"/api/orders/{o6['id']}", token=admin)
check("admin order detail shows full phone", od["phone"] == "9812345678")
s, ol = call("GET", "/api/orders", token=admin)
mine = [o for o in ol if o["id"] == o6["id"]]
check("order list masks phone even for admin", mine and "981234" not in mine[0]["phone"])
s, rl = call("GET", "/api/reservations", token=cashier)
check("cashier reservations mask phones", all("984509" not in (r["phone"] or "") for r in rl))
# 30-day range includes today's payments; summary consistent
_today_ist = (_d2.datetime.now(_d2.timezone.utc) + _d2.timedelta(hours=5, minutes=30)).date()
from30 = (_today_ist - _d2.timedelta(days=29)).isoformat()
s, ph30 = call("GET", f"/api/payments?date_from={from30}&date_to={_today_ist.isoformat()}", token=admin)
check("30-day payment history works", s == 200 and ph30["summary"]["count"] >= 3
      and ph30["from"] == from30, str(ph30.get("summary")))
req = urllib.request.Request(BASE + f"/api/payments/export.csv?date_from={from30}",
                             headers={"Authorization": "Bearer " + cashier})
with urllib.request.urlopen(req) as r: csv31 = r.read().decode()
check("30-day CSV export works", "Summary" in csv31 and "9812345678" not in csv31)
# 60-day storage: payment 59 days old included, 61 days old outside preset but kept permanently
import os as _os, sqlite3 as _sq
_db = _os.environ.get("SPICE_TEST_DB", "/tmp/test.db")
if _os.path.exists(_db):
    _c = _sq.connect(_db)
    _rid = _c.execute("SELECT restaurant_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    for _days, _amt in [(59, 59.11), (61, 61.22)]:
        _d = _today_ist - _d2.timedelta(days=_days)
        _c.execute("INSERT INTO payments(restaurant_id,order_id,amount,method,by_staff,created) VALUES(?,?,?,?,?,?)",
                   (_rid, oid, _amt, "cash", "Test", f"{_d.isoformat()}T06:30:00"))
    _c.commit(); _c.close()
    from60 = (_today_ist - _d2.timedelta(days=59)).isoformat()
    s, ph60 = call("GET", f"/api/payments?date_from={from60}&date_to={_today_ist.isoformat()}", token=admin)
    _amts = [p["amount"] for p in ph60["payments"]]
    check("60-day history includes 59-day-old payment", s == 200 and 59.11 in _amts, str(_amts))
    check("60-day history excludes 61-day-old payment", 61.22 not in _amts)
    check("60-day summary includes old payment", ph60["summary"]["cash"] >= 59.11, str(ph60["summary"]))
    from61 = (_today_ist - _d2.timedelta(days=61)).isoformat()
    s, ph61 = call("GET", f"/api/payments?date_from={from61}&date_to={from61}", token=admin)
    check("61-day-old payment kept permanently (custom dates)", s == 200
          and 61.22 in [p["amount"] for p in ph61["payments"]], str(ph61.get("summary")))
    req = urllib.request.Request(BASE + f"/api/payments/export.csv?date_from={from60}&date_to={_today_ist.isoformat()}",
                                 headers={"Authorization": "Bearer " + cashier})
    with urllib.request.urlopen(req) as r: csv60 = r.read().decode()
    check("60-day CSV export includes 59-day payment, not 61-day", "59.11" in csv60 and "61.22" not in csv60)
else:
    check("60-day tests need SPICE_TEST_DB", False, _db)
# security headers
req = urllib.request.Request(BASE + "/api/health")
with urllib.request.urlopen(req) as r: hdrs = r.headers
check("security headers present", hdrs.get("X-Content-Type-Options") == "nosniff"
      and hdrs.get("X-Frame-Options") == "DENY"
      and "frame-ancestors 'none'" in (hdrs.get("Content-Security-Policy") or "")
      and hdrs.get("Referrer-Policy") == "no-referrer", str(dict(hdrs)))
# XSS: stored payload must come back as data (frontend escapes with esc()); API must not execute/reflect raw HTML content-type
s, mx = call("POST", "/api/menu", {"name": "<script>alert(1)</script>", "category": "Test",
    "price": 10, "veg": 1, "available": 1, "stock": 5}, token=admin)
s, menu = call("GET", "/api/menu", token=admin)
xss = [m for m in menu if "alert(1)" in m["name"]]
check("XSS payload stored as plain data", len(xss) == 1)
import pathlib as _pl
appjs = (_pl.Path(__file__).parent / "static" / "app.js").read_text()
check("frontend escapes menu names (esc)", "esc(m.name)" in appjs and "esc(p.customer_name" in appjs)
if xss: call("DELETE", f"/api/menu/{xss[0]['id']}", token=admin)
# SQL injection attempts fail safely
s, d = call("POST", "/api/owner/login", {"username": "owner' OR '1'='1", "password": "x"})
check("SQL injection on owner login fails", s == 401)
import urllib.parse as _up
s, d = call("GET", "/api/payments?q=" + _up.quote("' OR 1=1 --"), token=admin)
check("SQL injection on payment search returns nothing", s == 200 and d["summary"]["count"] == 0, str(d)[:200])
s, d = call("POST", "/api/open", {"code": "SPICE' OR '1'='1", "passcode": "x"})
check("SQL injection on restaurant code fails", s in (401, 404))
# invalid UPI rejected in settings
s, st = call("GET", "/api/settings", token=admin)
bad = dict(st); bad["upi_id"] = "not a upi!!"
s, d = call("PUT", "/api/settings", bad, token=admin)
check("invalid UPI ID rejected", s == 400, str(d))
# display shows payee name + UPI id
s, o7 = call("POST", "/api/orders", {"type": "takeaway",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
s, d = call("POST", f"/api/orders/{o7['id']}/display", {}, token=cashier)
check("display response shows payee + UPI", s == 200 and d.get("upi_id") == "spicevilla@okbank"
      and "Spice Villa" in d.get("payee_name", ""), str(d))
s, disp = call("GET", "/api/display/SPICE")
check("customer display shows payee + UPI", disp.get("upi_id") == "spicevilla@okbank"
      and "spicevilla%40okbank" in disp.get("qr_payload", ""), str(disp))
call("POST", f"/api/orders/{o7['id']}/pay", {"amount": o7["total"], "method": "upi"}, token=cashier)
# logout invalidates session
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": staff["Gowtham"]["id"], "pin": "3334"})
tmp_tok = d["token"]
call("POST", "/api/logout", {}, token=tmp_tok)
s, d = call("GET", "/api/dashboard", token=tmp_tok)
check("logout invalidates session", s == 401)
# signed stateless sessions: survive restarts/redeploys, 30-day sliding refresh
s, d = call("POST", "/api/staff/login", {**{"code": "SPICE", "staff_id": staff["Gowtham"]["id"], "pin": "3334"}})
check("session token is signed v1 token", s == 200 and d["token"].startswith("v1.") and d["token"].count(".") == 2)
sig_tok = d["token"]
s, d = call("GET", "/api/session", token=sig_tok)
check("session refresh returns fresh token + staff", s == 200 and d.get("token", "").startswith("v1.")
      and d["staff"]["name"] == "Gowtham", str(d)[:200])
tampered = sig_tok[:-2] + ("aa" if not sig_tok.endswith("aa") else "bb")
s, d = call("GET", "/api/dashboard", token=tampered)
check("tampered session token rejected", s == 401)
s, d = call("GET", "/api/dashboard", token=sig_tok)
check("signed token still valid after refresh check", s == 200)
# IST times: health reports IST, attendance stored UTC shown IST by frontend
s, d = call("GET", "/api/health")
check("health includes IST time", s == 200 and "+05:30" in d.get("time_ist", ""), str(d))
s, d = call("POST", "/api/attendance/in", {}, token=admin)
s2, att = call("GET", "/api/attendance", token=admin)
check("attendance check-in recorded", s2 == 200 and any(a.get("checkin") for a in att), str(att)[:200])
# discount savings data for bill/display
s, od = call("POST", "/api/orders", {"type": "takeaway",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=admin)
call("POST", f"/api/orders/{od['id']}/discount", {"discount_percent": 10}, token=admin)
s, d = call("POST", f"/api/orders/{od['id']}/display", {}, token=admin)
check("display response shows savings", s == 200 and d.get("discount") == 32.0
      and d.get("subtotal") == 320 and abs(d.get("total", 0) - 302.4) < 0.01, str(d))
s, d = call("GET", "/api/display/SPICE")
check("customer display carries savings breakdown", d.get("discount") == 32.0
      and d.get("discount_percent") == 10, str(d))
call("POST", f"/api/orders/{od['id']}/pay", {"amount": d["amount"], "method": "cash"}, token=admin)
# cross-restaurant: payment history of TEST2 still separate (admin2 from earlier, may be deactivated restaurant)
# rate limit: hammer a fake restaurant code (does not affect real logins)
codes = []
for _ in range(35):
    s, d = call("POST", "/api/open", {"code": "FAKE99", "passcode": "x"})
    codes.append(s)
check("rate limit triggers on repeated attempts", 429 in codes, str(codes[-5:]))
s, d = call("GET", "/api/health")
check("app still healthy after attacks", s == 200 and d.get("ok"))



print("== table + menu editing ==")
s, d = call("POST", "/api/tables", {"name": "T13", "seats": 8}, token=manager)
check("manager adds table", s == 200 and d.get("id"), str(d)); t13 = d.get("id")
s, d = call("POST", "/api/tables", {"name": "t13", "seats": 4}, token=admin)
check("duplicate table name rejected", s == 409, str(d))
s, d = call("POST", "/api/tables", {"name": "TX", "seats": 4}, token=waiter)
check("waiter cannot add table", s == 403)
s, d = call("PUT", f"/api/tables/{t13}", {"name": "Family-1", "seats": 10}, token=manager)
s2, tbls = call("GET", "/api/tables", token=admin)
fam = next((t for t in tbls if t["id"] == t13), {})
check("manager edits table name+capacity", s == 200 and fam.get("name") == "Family-1" and fam.get("seats") == 10, str(fam))
# active order blocks removal
s, menu_now = call("GET", "/api/menu", token=admin)
paneer_now = next(m for m in menu_now if m["name"] == "Paneer Tikka")
s, o_fam = call("POST", "/api/orders", {"type": "dinein", "table_id": t13,
    "items": [{"menu_item_id": paneer_now["id"], "qty": 1}]}, token=admin)
s, d = call("DELETE", f"/api/tables/{t13}", token=admin)
check("remove blocked by active order", s == 409 and "active" in str(d).lower(), str(d))
call("POST", f"/api/orders/{o_fam['id']}/status", {"status": "cancelled"}, token=admin)
# future booking blocks removal
s, bk = call("POST", "/api/public/SPICE/reserve",
    {"name": "Edit Test", "phone": "9845012345", "rdate": "2099-02-02", "rtime": "20:00",
     "guests": 4, "table_id": t13})
check("booking on new table", s == 200, str(bk))
s, d = call("DELETE", f"/api/tables/{t13}", token=manager)
check("remove blocked by booking", s == 409 and "booking" in str(d).lower(), str(d))
s, res_list = call("GET", "/api/reservations", token=admin)
bk_row = next(r for r in res_list if r["code"] == bk["code"])
call("POST", f"/api/reservations/{bk_row['id']}/status", {"status": "cancelled"}, token=admin)
s, d = call("DELETE", f"/api/tables/{t13}", token=waiter)
check("waiter cannot remove table", s == 403)
s, d = call("DELETE", f"/api/tables/{t13}", token=manager)
s2, tbls = call("GET", "/api/tables", token=admin)
fam = next(t for t in tbls if t["id"] == t13)
check("manager removes table (deactivated)", s == 200 and fam["active"] == 0, str(fam))
s, pub = call("GET", "/api/public/SPICE")
check("removed table hidden from customers", all(t["id"] != t13 for t in pub["tables"]))
s, d = call("POST", f"/api/tables/{t13}/restore", {}, token=admin)
s2, tbls = call("GET", "/api/tables", token=admin)
check("table restored", s == 200 and next(t for t in tbls if t["id"] == t13)["active"] == 1)
call("DELETE", f"/api/tables/{t13}", token=admin)
# menu full edit
s, d = call("POST", "/api/menu", {"name": "Test Dosa", "category": "Breakfast", "price": 120,
    "veg": 1, "available": 1, "stock": 20}, token=manager)
check("manager adds menu item", s == 200 and d.get("id"), str(d)); dosa = d.get("id")
s, d = call("PUT", f"/api/menu/{dosa}", {"name": "Masala Dosa", "category": "Breakfast",
    "price": 150, "veg": 1, "available": 1, "stock": 15}, token=manager)
s2, menu_now = call("GET", "/api/menu", token=admin)
dosa_row = next((m for m in menu_now if m["id"] == dosa), {})
check("manager edits menu item", s == 200 and dosa_row.get("name") == "Masala Dosa" and dosa_row.get("price") == 150, str(dosa_row))
s, d = call("POST", f"/api/menu/{dosa}/availability", {"available": 0}, token=manager)
s2, pub = call("GET", "/api/public/SPICE")
check("availability off hides from customers", s == 200 and all(m["id"] != dosa for m in pub["menu"]))
s, d = call("POST", f"/api/menu/{dosa}/availability", {"available": 1}, token=waiter)
check("waiter cannot toggle availability", s == 403)
s, d = call("DELETE", f"/api/menu/{dosa}", token=waiter)
check("waiter cannot delete menu item", s == 403)
s, d = call("DELETE", f"/api/menu/{dosa}", token=manager)
s2, menu_now = call("GET", "/api/menu", token=admin)
check("manager deletes menu item", s == 200 and all(m["id"] != dosa for m in menu_now))
s, d = call("GET", "/api/audit", token=admin)
audit_text = json.dumps(d)
check("table/menu edits audit-logged", "Table added" in audit_text and "Menu item deleted" in audit_text, audit_text[:300])

print("== book another table / partner orders / access hours ==")
s, ba = call("POST", "/api/public/SPICE/reserve", {"name": "Another", "phone": "9845012345",
    "rdate": "2099-02-01", "rtime": "19:30", "guests": 2})
check("first booking for book-another", s == 200 and ba.get("duplicate") is False, str(ba))
s, dup2 = call("POST", "/api/public/SPICE/reserve", {"name": "Another", "phone": "9845012345",
    "rdate": "2099-02-01", "rtime": "20:30", "guests": 2})
check("accidental duplicate still returns existing", s == 200 and dup2.get("duplicate") is True
      and dup2["code"] == ba["code"], str(dup2))
s, bb = call("POST", "/api/public/SPICE/reserve", {"name": "Another", "phone": "9845012345",
    "rdate": "2099-02-01", "rtime": "20:30", "guests": 2, "allow_another": True})
check("Book another table creates intentional 2nd booking", s == 200
      and bb.get("duplicate") is False and bb["code"] != ba["code"], str(bb))
s, look = call("GET", f"/api/public/SPICE/reservation/{bb['code']}?phone=9845012345")
check("second booking status lookup works", s == 200 and look["status"] == "booked", str(look))

s, po = call("POST", "/api/orders/partner", {"platform": "zomato", "partner_order_id": "ZOM-TEST-1",
    "customer_name": "Zomato Guest", "amount": 483,
    "items": [{"menu_item_id": biryani["id"], "qty": 1}]}, token=admin)
check("manual Zomato order created+marked", s == 200 and po["type"] == "zomato"
      and po["partner_platform"] == "zomato" and po["partner_order_id"] == "ZOM-TEST-1", str(po)[:200])
check("partner amount recorded, balance settled", abs(po["paid"] - 483) < 0.01
      and abs(po["balance"]) < 0.01, str({k: po.get(k) for k in ("total","paid","balance")}))
s, tix = call("GET", "/api/kitchen", token=kitchen)
check("partner order kitchen ticket marked", any(t["order_id"] == po["id"]
      and t.get("partner_platform") == "zomato" for t in tix), str(tix)[:200])
s, d = call("POST", "/api/orders/partner", {"platform": "zomato", "partner_order_id": "ZOM-TEST-1",
    "items": [{"menu_item_id": biryani["id"], "qty": 1}]}, token=admin)
check("duplicate partner order ID rejected", s == 409, str(d))
s, so = call("POST", "/api/orders/partner", {"platform": "swiggy", "partner_order_id": "SWG-TEST-1",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=cashier)
check("manual Swiggy order by cashier", s == 200 and so["type"] == "swiggy", str(so)[:200])
s, d = call("POST", "/api/orders/partner", {"platform": "swiggy", "partner_order_id": "SWG-TEST-2",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=waiter)
check("waiter cannot add partner order", s == 403, str(d))
s, d = call("POST", "/api/orders/partner", {"platform": "ubereats",
    "items": [{"menu_item_id": paneer["id"], "qty": 1}]}, token=admin)
check("unknown platform rejected", s == 400, str(d))

import datetime as _dt
_ist = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
_open = f"{(_ist.hour + 2) % 24:02d}:00"; _close = f"{(_ist.hour + 3) % 24:02d}:00"
s, st = call("GET", "/api/settings", token=admin)
check("settings expose access hours", "access_open" in st and "access_close" in st, str(st))
st.update({"access_open": _open, "access_close": _close})
s, d = call("PUT", "/api/settings", st, token=admin)
check("admin sets access window", s == 200, str(d))
s, pub = call("GET", "/api/public/SPICE")
check("public page shows closed outside access hours",
      pub["restaurant"]["access_open_now"] is False
      and pub["restaurant"]["access_hours_label"], str(pub["restaurant"]))
s, d = call("POST", "/api/public/SPICE/order", {"customer_name": "Late", "phone": "9845098765",
    "type": "pickup", "items": [{"menu_item_id": biryani["id"], "qty": 1}]})
check("order rejected outside access hours", s == 403 and "closed" in str(d).lower(), str(d))
s, d = call("POST", "/api/public/SPICE/reserve", {"name": "Late", "phone": "9845098767",
    "rdate": "2099-03-01", "rtime": "19:30", "guests": 2})
check("booking rejected outside access hours", s == 403 and "closed" in str(d).lower(), str(d))
bad = dict(st); bad["access_open"] = "25:99"
s, d = call("PUT", "/api/settings", bad, token=admin)
check("invalid access time rejected", s == 400, str(d))
s, st = call("GET", "/api/settings", token=admin)
st.update({"access_open": "00:00", "access_close": "00:00"})
call("PUT", "/api/settings", st, token=admin)
s, pub = call("GET", "/api/public/SPICE")
check("access restored (24h open)", pub["restaurant"]["access_open_now"] is True
      and pub["restaurant"]["access_hours_label"] == "Open 24 hours", str(pub["restaurant"]))

print("== forgot PIN / password recovery ==")
# owner resets Admin PIN
s, rests = call("GET", "/api/owner/restaurants", token=owner)
spice = next(r for r in rests if r["code"] == "SPICE")
s, slist = call("GET", f"/api/owner/restaurants/{spice['id']}/staff", token=owner)
check("owner lists staff for PIN reset", s == 200 and len(slist) == 7)
vamsi_id = next(x["id"] for x in slist if x["name"] == "Vamsi")
s, d = call("POST", f"/api/owner/restaurants/{spice['id']}/staff/{vamsi_id}/reset-pin",
            {"pin": "4321"}, token=owner)
check("owner resets admin PIN", s == 200 and d["temporary_pin"] == "4321", str(d))
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": vamsi_id, "pin": "1111"})
check("old admin PIN fails after reset", s == 401)
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": vamsi_id, "pin": "4321"})
check("temp PIN works and forces change", s == 200 and d["must_change"] is True, str(d))
admin = d["token"]
s, d = call("POST", "/api/staff/pin", {"current": "4321", "new": "1111"}, token=admin)
check("admin sets own PIN again", s == 200 and d.get("token"))
admin = d["token"]  # PIN change rotates session; old token invalidated
s, d = call("POST", f"/api/owner/restaurants/{spice['id']}/staff/{vamsi_id}/reset-pin",
            {"pin": "4321"}, token=cashier)
check("non-owner cannot reset PINs via owner route", s == 403)
# admin resets another staff PIN (existing flow verified)
gowtham_id = next(x["id"] for x in slist if x["name"] == "Gowtham")
s, d = call("PUT", f"/api/staff/{gowtham_id}",
            {"name": "Gowtham", "role": "Cashier", "shift": "Flexible", "pin": "9876"}, token=admin)
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": gowtham_id, "pin": "9876"})
check("admin resets staff PIN, forced change", s == 200 and d["must_change"] is True)
call("POST", "/api/staff/pin", {"current": "9876", "new": "3334"}, token=d["token"])
# owner recovery code: generate, recover, code is one-time, restore
s, d = call("POST", "/api/owner/recovery-code", {}, token=owner)
rcode = d["recovery_code"]
check("recovery code generated", s == 200 and len(rcode) == 19, str(d))
s, d = call("POST", "/api/owner/recover",
            {"username": "owner", "recovery_code": "AAAA-BBBB-CCCC-DDDD", "new_password": "hacked123"})
check("wrong recovery code rejected", s == 401)
s, d = call("POST", "/api/owner/recover",
            {"username": "owner", "recovery_code": rcode, "new_password": "newowner456"})
check("recovery code resets owner password", s == 200, str(d))
s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "owner123"})
check("old owner password fails", s == 401)
s, d = call("POST", "/api/owner/recover",
            {"username": "owner", "recovery_code": rcode, "new_password": "again12345"})
check("recovery code is one-time only", s == 401)
s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "newowner456"})
check("new owner password works", s == 200 and d.get("token")); owner = d["token"]
s, d = call("POST", "/api/owner/recovery-code", {}, token=owner)
call("POST", "/api/owner/recover",
     {"username": "owner", "recovery_code": d["recovery_code"], "new_password": "owner123"})
s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "owner123"})
check("owner password restored for seed state", s == 200); owner = d["token"]
# reset_owner.py script on the same test DB (server-side only)
import os as _os, subprocess as _sp, pathlib as _pl2
_test_db = _os.environ.get("SPICE_DB", "")
if _test_db:
    env = dict(_os.environ)
    r = _sp.run([_os.sys.executable, str(_pl2.Path(__file__).parent / "reset_owner.py"),
                 "--password", "scriptpass789"], capture_output=True, text=True, env=env)
    check("reset_owner.py runs", r.returncode == 0, r.stdout + r.stderr)
    s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "scriptpass789"})
    check("script-reset password works", s == 200); owner = d["token"]
    r = _sp.run([_os.sys.executable, str(_pl2.Path(__file__).parent / "reset_owner.py"),
                 "--password", "owner123"], capture_output=True, text=True, env=env)
    s, d = call("POST", "/api/owner/login", {"username": "owner", "password": "owner123"})
    check("owner password restored after script test", s == 200); owner = d["token"]
else:
    print("  SKIP reset_owner.py (SPICE_DB not set for test process)")

print("== full backup / restore ==")
s, d = call("GET", "/api/settings/backup", token=cashier)
check("cashier cannot download backup", s == 403)
s, bk = call("GET", "/api/settings/backup", token=admin)
check("admin downloads full backup", s == 200 and bk.get("format") == "spice-villa-backup"
      and bk["counts"]["staff"] == 7 and bk["counts"]["menu_items"] >= 23
      and bk["counts"]["orders"] > 0 and bk["counts"]["payments"] > 0, str(bk)[:200])
_bk_json = json.dumps(bk)
check("backup has no PIN hashes or passcode",
      "pin_hash" not in _bk_json and "passcode_hash" not in _bk_json)
s, d = call("POST", "/api/settings/backup/restore", {"backup": bk}, token=admin)
check("restore without confirm rejected", s == 400)
s, d = call("POST", "/api/settings/backup/restore",
            {"confirm": True, "backup": {"format": "nope"}}, token=admin)
check("invalid backup rejected", s == 400)
s, d = call("POST", "/api/settings/backup/restore", {"confirm": True, "backup": bk}, token=cashier)
check("cashier cannot restore backup", s == 403)
# mutate live data ("wipe" simulation), then restore must bring backup state back
s, d = call("POST", "/api/menu", {"name": "Backup Wipe Test Item", "category": "Test",
            "price": 99, "veg": 1, "available": 1, "stock": 5}, token=admin)
check("mutate: extra menu item added", s == 200, str(d))
s, _st = call("GET", "/api/settings", token=admin)
_orig_name = _st["name"]; _st["name"] = "Wiped Name"
call("PUT", "/api/settings", _st, token=admin)
s, d = call("POST", "/api/settings/backup/restore", {"confirm": True, "backup": bk}, token=admin)
check("restore backup ok", s == 200 and d["counts"]["orders"] == bk["counts"]["orders"]
      and d["counts"]["payments"] == bk["counts"]["payments"], str(d))
if d.get("token"): admin = d["token"]  # restore rotates sessions; fresh Admin token returned
s, menu_after = call("GET", "/api/menu", token=admin)
check("restore removed post-backup menu item",
      not any(m["name"] == "Backup Wipe Test Item" for m in menu_after))
s, _st2 = call("GET", "/api/settings", token=admin)
check("restore brought settings back", _st2["name"] == _orig_name, str(_st2))
s, pays_after = call("GET", "/api/payments?date_from=2020-01-01&date_to=2100-01-01", token=admin)
check("restore kept payment history", s == 200
      and pays_after["summary"]["count"] == bk["counts"]["payments"], str(pays_after)[:200])
s, d = call("POST", "/api/open", {"code": "SPICE", "passcode": "spice123"})
_vamsi = next(x for x in d["staff"] if x["name"] == "Vamsi")
s, d = call("POST", "/api/staff/login", {"code": "SPICE", "staff_id": _vamsi["id"], "pin": "1111"})
check("admin PIN still works after restore", s == 200, str(d))
if s == 200: admin = d["token"]
s, aud = call("GET", "/api/audit", token=admin)
check("restore audit-logged", any("Backup restored" in a["action"] for a in aud), str(aud)[:200])



print("== backup viewer + merge (non-destructive) ==")
s, d = call("POST", "/api/settings/backup/view", {"backup": bk}, token=cashier)
check("cashier cannot view backup", s == 403)
s, menu_before = call("GET", "/api/menu", token=admin)
s, vw = call("POST", "/api/settings/backup/view", {"backup": bk}, token=admin)
check("admin views old backup read-only", s == 200 and vw.get("read_only") is True
      and vw["counts"]["orders"] == bk["counts"]["orders"]
      and vw["counts"]["payments"] == bk["counts"]["payments"]
      and len(vw["payments"]) == bk["counts"]["payments"]
      and len(vw["orders"]) == bk["counts"]["orders"], str(vw)[:200])
check("viewer by_date totals match",
      sum(d["payments"] for d in vw["by_date"]) == bk["counts"]["payments"]
      and sum(d["orders"] for d in vw["by_date"]) == bk["counts"]["orders"]
      and abs(sum(d["payment_total"] for d in vw["by_date"]) - vw["payment_total"]) < 0.01)
check("viewer payments carry order code + date",
      all(p["order_code"] and p["date"] for p in vw["payments"]))
s, menu_after_view = call("GET", "/api/menu", token=admin)
check("viewing changed nothing", len(menu_after_view) == len(menu_before))
s, d = call("POST", "/api/settings/backup/view", {"backup": {"format": "nope"}}, token=admin)
check("viewer rejects invalid backup", s == 400)
s, d = call("POST", "/api/settings/backup/merge", {"backup": bk}, token=admin)
check("merge without confirm rejected", s == 400)
s, d = call("POST", "/api/settings/backup/merge", {"confirm": True, "backup": bk}, token=cashier)
check("cashier cannot merge backup", s == 403)
s, d = call("POST", "/api/settings/backup/merge", {"confirm": True, "backup": bk}, token=admin)
check("merge same backup adds nothing (dedupe)", s == 200
      and d["added"]["orders"] == 0 and d["added"]["payments"] == 0
      and d["added"]["reservations"] == 0
      and d["skipped"]["orders"] == bk["counts"]["orders"]
      and d["skipped"]["payments"] == bk["counts"]["payments"], str(d))
# simulate an older day: one order + its payments + one booking not in current data
import copy as _copy
old = _copy.deepcopy(bk)
_old_order = old["data"]["orders"][0]
_old_order["code"] = "ORD-OLDDAY-0001"
_old_pays = [p for p in old["data"]["payments"] if p["order_id"] == _old_order["id"]]
if old["data"]["reservations"]:
    old["data"]["reservations"][0]["code"] = "BK-OLDDAY-1"
s, d = call("POST", "/api/menu", {"name": "Merge Keep Test Item", "category": "Test",
            "price": 55, "veg": 1, "available": 1, "stock": 5}, token=admin)
check("mutate: current-only menu item added", s == 200, str(d))
s, d = call("POST", "/api/settings/backup/merge", {"confirm": True, "backup": old}, token=admin)
check("merge adds missing old records only", s == 200 and d["added"]["orders"] == 1
      and d["added"]["payments"] == len(_old_pays)
      and d["added"]["reservations"] == (1 if old["data"]["reservations"] else 0), str(d))
s, menu_merged = call("GET", "/api/menu", token=admin)
check("merge kept current data", any(m["name"] == "Merge Keep Test Item" for m in menu_merged))
s, pays_merged = call("GET", "/api/payments?date_from=2020-01-01&date_to=2100-01-01", token=admin)
check("merge payment history = current + old day", s == 200 and
      pays_merged["summary"]["count"] == bk["counts"]["payments"] + len(_old_pays),
      str(pays_merged)[:200])
s, d = call("POST", "/api/settings/backup/merge", {"confirm": True, "backup": old}, token=admin)
check("merge again is idempotent", s == 200 and d["added"]["orders"] == 0
      and d["added"]["payments"] == 0 and d["added"]["reservations"] == 0, str(d))
s, aud = call("GET", "/api/audit", token=admin)
check("merge audit-logged", any("Backup merged" in a["action"] for a in aud), str(aud)[:200])

print("== service worker auto-update / cache-busting ==")
import urllib.request as _u
_idx = _u.urlopen(BASE + "/").read().decode()
check("index references versioned assets", "/static/app.js?v=v31" in _idx and "/static/style.css?v=v31" in _idx)
check("index reloads once on SW controllerchange", "controllerchange" in _idx and "sv-sw-reloaded" in _idx)
_sw = _u.urlopen(BASE + "/sw.js?v=v31")
_swt = _sw.read().decode()
check("sw is v31 with skipWaiting+claim+forced tab reload",
      'VERSION = "v31"' in _swt and "skipWaiting" in _swt and "clients.claim" in _swt and "navigate" in _swt)
check("sw served no-store", "no-store" in (_sw.headers.get("Cache-Control") or ""))
_ver = _u.urlopen(BASE + "/static/app.js?v=v31")
check("versioned asset immutable", "immutable" in (_ver.headers.get("Cache-Control") or ""))
_unver = _u.urlopen(BASE + "/static/app.js")
check("unversioned asset revalidates", "no-cache" in (_unver.headers.get("Cache-Control") or ""))

_appjs = _u.urlopen(BASE + "/static/app.js?v=v31").read().decode()
check("no pencil edit marks", "\u270f" not in _appjs and "table-actions" in _appjs)
check("waking gated by session warm flag + 1.5s delay",
      "sv_server_warm" in _appjs and "markServerWarm" in _appjs and "1500" in _appjs)
check("index waking delayed + session gated",
      "sv_server_warm" in _idx and "1500" in _idx and 'id="wake-msg" style="font-size:.92rem;color:#6b6b58">Loading' in _idx)

print("== reconnect banner gating / polling ==")
check("banner only after sustained failure (3 fails over 8s)",
      "_connFailCount >= 3" in _appjs and ">= 8000" in _appjs and "connOk()" in _appjs)
check("no instant banner on first failure", "reconnectBanner(true);\n        await" not in _appjs)
check("api timeout 20s + GET dedupe", "AbortController" in _appjs and "20000" in _appjs and "_inflightGets" in _appjs)
check("kitchen/display polling guarded, no interval leak",
      "kitchenBusy" in _appjs and "displayBusy" in _appjs and "setInterval(draw, 3000)" not in _appjs)


print("== stable sidebar ==")
check("sidebar shell not rebuilt on navigation", "_shellKey" in _appjs and "Stable shell" in _appjs)
check("sidebar state persisted (collapsed/active/scroll)", "sv_sidebar" in _appjs and "toggleSidebar" in _appjs)

print("== instant screen cache (no reload feel) ==")
check("stale-while-revalidate data cache", "_dataCache" in _appjs and "_cacheMarkStale" in _appjs
      and "instant paint, refresh behind" in _appjs)
check("no loading spinner on screen revisit", "_visitedScreens" in _appjs
      and "if (!_visitedScreens.has(screen)) loading(el)" in _appjs)
check("common screens prefetched role-wise", "prefetchScreens" in _appjs and "_prefetchedFor" in _appjs)
_css = _u.urlopen(BASE + "/static/style.css?v=v31").read().decode()
check("cart bar subtle sticky readable count+total",
      "cart bar: subtle sticky" in _css and ".cart-amount{font-size:1.1rem" in _css
      and "cart-count" in _appjs and "has-items" in _appjs)
print("== clock no-glitch ==")
check("clock tabular fixed-width nowrap", ".live-clock{" in _css
      and "tabular-nums" in _css and "white-space:nowrap" in _css)
check("clock tick mutates text node only, aligned, seeded",
      "_setTextNode" in _appjs and "nodeValue" in _appjs
      and "1020 - (Date.now() % 1000)" in _appjs
      and 'live-clock" style="text-align:right">${clockText()}' in _appjs
      and '<span class="live-clock">${clockText()}</span>' in _appjs)
check("clock hour zero-padded, formatters cached",
      "_istFmt" in _appjs and 'hour: "2-digit", minute: "2-digit", second: "2-digit"' in _appjs)

check("background refresh never disturbs typing/forms",
      "_scheduleScreenRefresh" in _appjs and '"neworder", "settings", "payments"' in _appjs)

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
