"""Security rules: staff 3-try block, Find 4-digit rule, headers, CSV formulas, contact-admin note.
Needs a fresh server with GK_PIN_REQUEST_NUMBER and GK_SMS_HOOK_SECRET set, e.g.:
  GK_DB=/tmp/gk_test.db PORT=5058 ADMIN_PASSWORD=admin GUARD_PASSWORD=guard \
  GK_PIN_REQUEST_NUMBER=919999900000 GK_SMS_HOOK_SECRET=test-hook-secret \
  GK_PHONE_WEBHOOK_URL=http://127.0.0.1:5998/wake .venv/bin/python app.py
"""
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import sqlite3

BASE = os.environ.get("GK_BASE", "http://127.0.0.1:5058")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
PASS = FAIL = 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Client:
    """One browser: its own cookie jar."""
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        cp = urllib.request.HTTPCookieProcessor(self.jar)
        self.follow = urllib.request.build_opener(cp)
        self.bare = urllib.request.build_opener(cp, _NoRedirect())

    def req(self, method, path, form=None, follow=True):
        data = urllib.parse.urlencode(form, doseq=True).encode() if form is not None else None
        r = urllib.request.Request(BASE + path, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with (self.follow if follow else self.bare).open(r, timeout=10) as resp:
                return resp.status, resp.read().decode(), resp.headers.get("Location", ""), resp.url
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers.get("Location", ""), ""

    def get(self, path, follow=True):
        return self.req("GET", path, follow=follow)

    def post(self, path, form, follow=True):
        return self.req("POST", path, form=form, follow=follow)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def section(t):
    print(f"\n--- {t} ---")



DB = os.environ.get("GK_DB", "/tmp/gk_test.db")


def db_exec(sql, args=()):
    c = sqlite3.connect(DB)
    c.execute(sql, args)
    c.commit()
    c.close()


db_exec("DELETE FROM staff_login_failures")

section("STAFF SIGN-IN: 3 TRIES PER DEVICE")
c = Client()
_, body, _, _ = c.post("/login", {"password": "nope1"})
check("1st wrong password: 2 tries left", "2 tries left" in body)
_, body, _, _ = c.post("/login", {"password": "nope2"})
check("2nd wrong password: 1 try left", "1 try left" in body)
_, body, _, _ = c.post("/login", {"password": "nope3"})
check("3rd wrong password: blocked + contact admin", "blocked here for 24 hours" in body and "tel:+919999900000" in body)
st, body, loc, _ = Client().post("/login", {"password": ADMIN_PASSWORD}, follow=False)
check("even the right password is refused from that device", st == 200 and "blocked here" in body, st)
_, body, _, _ = Client().get("/login")
check("sign-in form hidden while blocked", 'name="password"' not in body)
db_exec("DELETE FROM staff_login_failures")
a = Client()
a.post("/login", {"password": "nope"})
st, _, loc, _ = a.post("/login", {"password": ADMIN_PASSWORD}, follow=False)
check("right password after 1 miss works", st in (301, 302) and "/admin" in loc, loc)
_, body, _, _ = Client().post("/login", {"password": "nope"})
check("a success resets the count", "2 tries left" in body)
db_exec("DELETE FROM staff_login_failures")
for i in range(3):
    Client().post("/login", {"password": f"x{i}"})
_, body, _, _ = a.get("/admin")
check("admin page shows 1 blocked device", "1 device blocked" in body)
_, body, _, _ = a.post("/admin/staff-blocks/clear", {})
check("admin can unblock", "unblocked" in body and "No devices blocked" in body)
_, body, _, _ = Client().get("/login")
check("sign-in form back after unblock", 'name="password"' in body)

section("FIND: PARTIAL NEEDS 4 DIGITS")
db_exec("INSERT INTO houses (number, owner_name, phone, floor) VALUES ('777', 'Sec Test', '+919810000777', NULL)")
c2 = sqlite3.connect(DB); hid = c2.execute("SELECT MAX(id) FROM houses").fetchone()[0]; c2.close()
db_exec("INSERT INTO vehicles (house_id, plate) VALUES (?, 'HR26SC4321')", (hid,))
_, body, _, _ = Client().get("/?q=HR26")
check("'HR26' lists nobody", "Sec Test" not in body and "at least the last 4 digits" in body)
_, body, _, _ = Client().get("/?q=SC4")
check("3 digits lists nobody", "Sec Test" not in body and "at least the last 4 digits" in body)
_, body, _, _ = Client().get("/?q=4321")
check("last 4 digits lists the match", "HR26SC4321" in body and "Sec Test" in body)
_, body, _, _ = Client().get("/?q=hr26%20sc%204321")
check("full number (spaces, lower case) still exact", "HR26SC4321" in body and "+91 98100 00777" in body)

section("SECURITY HEADERS")
r = urllib.request.urlopen(BASE + "/", timeout=10)
h = r.headers
check("CSP with frame-ancestors 'none'", "frame-ancestors 'none'" in (h.get("Content-Security-Policy") or ""))
check("X-Frame-Options DENY", h.get("X-Frame-Options") == "DENY")
check("nosniff", h.get("X-Content-Type-Options") == "nosniff")
check("Referrer-Policy", h.get("Referrer-Policy") == "same-origin")

section("CSV FORMULAS")
db_exec("INSERT INTO movements (ts, plate, direction, kind, visitor_name, visitor_phone, note) "
        "VALUES (datetime('now'), 'DL1CSV0001', 'in', 'visitor', '=HYPERLINK(\"http://x\")', '+919810000001', '@SUM(1)')")
_, body, _, _ = a.get("/admin/logs/export.csv")
check("formula name is quoted", "'=HYPERLINK" in body)
check("@ note is quoted", "'@SUM(1)" in body)
check("+91 phone left alone", ",+919810000001," in body)

section("SMS PAGE: CONTACT ADMIN WHILE WAITING")
db_exec("DELETE FROM otp_codes")
_, body, _, _ = Client().post("/me/get-pin", {"phone": "9810000778", "action": "send"})
check("code-entry page says contact admin if trouble", "Having trouble getting the code" in body and "tel:+919999900000" in body)
db_exec("DELETE FROM otp_codes")

section("ADMIN RESETS A PIN TO 1234")
db_exec("DELETE FROM staff_login_failures")
adm = Client()
adm.post("/login", {"password": ADMIN_PASSWORD})
_, body, _, _ = adm.get("/admin/profiles/9810000777")
check("admin profile shows PIN section + reset button", "Reset PIN to 1234" in body and "No PIN set yet" in body)
st, _, _, _ = Client().post("/admin/profiles/9810000777/reset-pin", {}, follow=False)
check("reset needs admin", st in (301, 302))
_, body, _, _ = adm.post("/admin/profiles/9810000777/reset-pin", {})
check("reset done + status shown", "reset to 1234" in body and "waiting for them to choose" in body)
r = Client()
_, body, _, url = r.post("/me/login", {"phone": "9810000777", "pin": "1234"})
check("sign in with 1234 goes straight to Change PIN", "/me/change-pin" in url and "simple PIN like 1234 is not allowed" in body, url)
_, body, _, url = r.get("/me")
check("can't skip Change PIN", "/me/change-pin" in url, url)
_, body, _, url = r.post("/me/change-pin", {"current": "1234", "pin": "1234", "pin2": "1234"})
check("can't keep 1234", "too easy" in body)
_, body, _, url = r.post("/me/change-pin", {"current": "1234", "pin": "6831", "pin2": "6831"})
check("own PIN chosen → profile", "PIN changed" in body and url.endswith("/me"), url)
_, body, _, _ = adm.get("/admin/profiles/9810000777")
check("admin sees PIN is set", "PIN is set." in body)
_, body, _, url = Client().post("/me/login", {"phone": "9810000777", "pin": "6831"})
check("new PIN signs in normally", url.endswith("/me"), url)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
