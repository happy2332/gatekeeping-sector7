"""Resident profile tests: SMS "GK PIN" → one-time code → set PIN → profile,
plus the abuse cases (someone else's number, other people's houses, guessing
PINs and codes, stale sessions, open redirects).

Needs a fresh server with GK_PIN_REQUEST_NUMBER and GK_SMS_HOOK_SECRET set, e.g.:
  GK_DB=/tmp/gk_test.db PORT=5058 ADMIN_PASSWORD=admin GUARD_PASSWORD=guard \
  GK_PIN_REQUEST_NUMBER=919999900000 GK_SMS_HOOK_SECRET=test-hook-secret .venv/bin/python app.py
"""
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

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


import hashlib, hmac, sqlite3
HOOK_SECRET = os.environ.get("GK_SMS_HOOK_SECRET", "test-hook-secret")


def hook_raw(raw, token=HOOK_SECRET, sig=None, ctype="application/json"):
    """POST to /hooks/sms like MacroDroid; returns (status, reply text)."""
    r = urllib.request.Request(BASE + "/hooks/sms", data=raw, method="POST")
    r.add_header("Content-Type", ctype)
    if token is not None:
        r.add_header("X-Hook-Token", token)
    if sig is not None:
        r.add_header("X-Signature", sig)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def sms(sender, text="GK PIN", **kw):
    return hook_raw(json.dumps({"from": sender, "text": text}).encode(), **kw)


def code_in(reply):
    m = re.search(r"\b(\d{6})\b", reply)
    return m.group(1) if m else None


def get_code(phone):
    """Resident SMSes GK PIN from `phone`; returns the code texted back."""
    return code_in(sms(phone)[1])


def verify(c, phone, code, follow=True):
    return c.post("/me/get-pin", {"phone": phone, "code": code}, follow=follow)


admin = Client()
admin.post("/login", {"password": ADMIN_PASSWORD})
admin.post("/houses/new", {"number": "512", "floor": "second", "owner_name": "Ramesh Kumar",
                           "phone": "98100 00512", "plate": "DL3CAB4821"})
admin.post("/houses/new", {"number": "513", "floor": "second", "owner_name": "Sunita Das",
                           "phone": "+91-98100-00513", "plate": "HR26FM7305"})

section("PHONE NORMALISATION")
_, body, _, _ = admin.get("/vehicles")
check("staff-entered phones are stored/shown in one format",
      "+91 98100 00512" in body and "+91 98100 00513" in body)
_, body, _, _ = admin.post("/houses/new", {"number": "514", "floor": "ground", "owner_name": "X",
                                           "phone": "12345", "plate": "BAD0001"})
check("invalid mobile rejected on staff Add", "valid 10-digit mobile" in body)

section("FIND PAGE PRIVACY")
anon = Client()
_, body, _, _ = anon.get("/?q=DL3CAB4821")
check("anon Find shows house", "512" in body and "Second Floor" in body)
check("anon Find hides owner name", "Ramesh Kumar" not in body)
check("anon Find hides phone", "98100" not in body)
_, body, _, _ = anon.get("/?q=4821")
check("anon partial matches hide owner", "DL3CAB4821" in body and "Ramesh Kumar" not in body)
_, body, _, _ = admin.get("/?q=DL3CAB4821")
check("staff Find still shows owner + phone", "Ramesh Kumar" in body and "+91 98100 00512" in body)

section("GET-PIN PAGE")
_, body, _, _ = anon.get("/me/get-pin")
check("shows the number to SMS and the keyword, copyable",
      "+91 99999 00000" in body and 'data-copy="+919999900000"' in body and 'data-copy="GK PIN"' in body)
check("no SMS-app button / WhatsApp link", "href=\"sms:" not in body and "wa.me" not in body)
check("has phone + code form", 'name="code"' in body and 'name="phone"' in body)
_, body, _, _ = anon.get("/me/login")
check("sign-in links to Get my PIN", "/me/get-pin" in body)
for old in ("/me/pin-request", "/me/pin-request/wait", "/admin/pin/1234-5678"):
    st, _, _, _ = admin.get(old, follow=False)
    check(f"old route {old} is gone", st == 404, st)

section("FIRST PIN: HAPPY PATH")
alice = Client()  # owner of 512
st, _, loc, _ = alice.get("/me/set-pin", follow=False)
check("cannot set PIN without a verified code", st in (301, 302) and "/me/get-pin" in loc, f"{st} {loc}")
st, reply = sms("+919810000512", "gk pin")
code = code_in(reply)
check("GK PIN (any case) → reply text with a 6-digit code", st == 200 and bool(code) and "Gatekeeper" in reply, reply)
check("reply doesn't contain the trigger phrase (no SMS loop)", "GK PIN" not in reply.upper())
_, body, _, _ = verify(alice, "9810000512", "000000" if code != "000000" else "111111")
check("wrong code refused", "wrong or has expired" in body)
_, body, _, _ = verify(Client(), "9810000513", code)
check("code doesn't work for a different number", "wrong or has expired" in body)
st, _, loc, _ = verify(alice, "98100 00512", code, follow=False)
check("right code (any phone format) → set PIN", st in (301, 302) and "/me/set-pin" in loc, f"{st} {loc}")
_, body, _, _ = alice.get("/me/set-pin")
check("set-PIN page shows the verified number", "+91 98100 00512" in body)
_, body, _, _ = verify(Client(), "9810000512", code)
check("code is single-use", "wrong or has expired" in body)
_, body, _, _ = alice.post("/me/set-pin", {"pin": "482611", "pin2": "482611"})
check("6-digit PIN rejected (exactly 4)", "exactly 4 digits" in body)
_, body, _, _ = alice.post("/me/set-pin", {"pin": "1234", "pin2": "1234"})
check("weak PIN 1234 rejected", "too easy" in body)
_, body, _, _ = alice.post("/me/set-pin", {"pin": "4826", "pin2": "4827"})
check("mismatched PINs rejected", "don't match" in body or "don&#39;t match" in body)
_, body, _, url = alice.post("/me/set-pin", {"pin": "4826", "pin2": "4826"})
check("PIN set → lands on My profile", "/me" in url and "My profile" in body, url)
check("profile shows own house + vehicle", "House 512" in body and "DL3CAB4821" in body)
check("profile does NOT show neighbour's house", "513" not in body and "HR26FM7305" not in body)
st, _, _, _ = alice.post("/me/set-pin", {"pin": "5555", "pin2": "5555"}, follow=False)
check("verification can't be reused to set another PIN", st in (301, 302))

section("SOMEONE ELSE'S NUMBER")
# Mallory knows Sunita's number but can only SMS from her own phone:
# the code goes to Mallory's own number and works only for it.
mallory = Client()
code_m = get_code("+919810000999")
_, body, _, _ = verify(mallory, "9810000513", code_m)
check("own code can't unlock a neighbour's number", "wrong or has expired" in body)
st, _, _, _ = mallory.get("/me/set-pin", follow=False)
check("…and gives no set-PIN access", st in (301, 302))

section("CODE GUESSING + EXPIRY")
code_s = get_code("+919810000513")
g_client = Client()
for i in range(5):
    wrong = f"{(int(code_s) + 1 + i) % 10**6:06d}"
    verify(g_client, "9810000513", wrong)
_, body, _, _ = verify(g_client, "9810000513", code_s)
check("5 wrong guesses burn the code (right one then fails)", "wrong or has expired" in body)
code_s2 = get_code("+919810000513")
dbc = sqlite3.connect(os.environ.get("GK_DB", "/tmp/gk_test.db"))
dbc.execute("UPDATE otp_codes SET expires_at = '2000-01-01 00:00:00' WHERE phone = '+919810000513' AND used_at IS NULL")
dbc.commit()
_, body, _, _ = verify(Client(), "9810000513", code_s2)
check("expired code refused", "wrong or has expired" in body)
c_old = get_code("+919810000516")
c_new = get_code("+919810000516")
_, body, _, _ = verify(Client(), "9810000516", c_old)
check("asking again replaces the earlier code", "wrong or has expired" in body or c_old == c_new)
_, _, loc, _ = verify(Client(), "9810000516", c_new, follow=False)
check("newest code works", "/me/set-pin" in loc, loc)
dbc.close()

section("PROFILE EDITS + AUTHORISATION")
_, body, _, _ = alice.get("/me")
hid_512 = re.search(r"/me/houses/(\d+)/owner", body).group(1)
_, body, _, _ = admin.get("/vehicles")
vid_513 = re.search(r"/admin/vehicles/(\d+)/edit[\s\S]{0,400}?HR26FM7305|HR26FM7305[\s\S]{0,800}?/admin/vehicles/(\d+)/edit", body)
vid_513 = next(g for g in vid_513.groups() if g)
_, body, _, _ = admin.get("/api/vehicles/search?q=7305")
hid_513 = str(json.loads(body)[0]["house_id"])
alice.post(f"/me/houses/{hid_512}/owner", {"owner_name": "Ramesh K. Kumar"})
_, body, _, _ = alice.get("/me")
check("resident can edit own owner name", "Ramesh K. Kumar" in body)
_, body, _, _ = alice.post(f"/me/houses/{hid_513}/owner", {"owner_name": "HACKED"})
check("cannot edit neighbour's house (not found)", "House not found" in body)
_, body, _, _ = alice.post(f"/me/houses/{hid_513}/vehicles", {"plate": "HACK0001"})
check("cannot add vehicle to neighbour's house", "House not found" in body)
_, body, _, _ = alice.post(f"/me/vehicles/{vid_513}/delete", {})
check("cannot delete neighbour's vehicle", "Vehicle not found" in body)
_, body, _, _ = admin.get("/vehicles")
check("neighbour's data untouched", "Sunita Das" in body and "HR26FM7305" in body and "HACK" not in body)
_, body, _, _ = alice.post(f"/me/houses/{hid_512}/vehicles", {"plate": "dl 1c ab 0001"})
check("resident can add a vehicle (normalised)", "DL1CAB0001" in body)
_, body, _, _ = alice.post(f"/me/houses/{hid_512}/vehicles", {"plate": "HR26FM7305"})
check("can't add a plate registered elsewhere", "already registered" in body)
_, body, _, _ = alice.post("/me/houses", {"number": "513", "floor": "second", "owner_name": "Me", "plate": "ZZ0001"})
check("can't claim a house registered to another phone", "different phone number" in body)
_, body, _, _ = alice.post("/me/houses", {"number": "700", "floor": "ground", "owner_name": "Ramesh Kumar", "plate": "UP16AB0700"})
check("resident can register another house", "House 700" in body and "UP16AB0700" in body)
_, body, _, _ = alice.get("/me")
m = re.search(r"UP16AB0700</strong>\s*<form method=\"post\" action=\"/me/vehicles/(\d+)/delete", body)
_, body, _, _ = alice.post(f"/me/vehicles/{m.group(1)}/delete", {})
check("removing last vehicle removes that house", "House 700 · " not in body and "removed too" in body)

section("SIGN IN, LOCKOUT, FORMATS")
alice.post("/me/logout", {})
st, _, loc, _ = alice.get("/me", follow=False)
check("signed out → /me redirects to sign-in", st in (301, 302) and "/me/login" in loc)
bob = Client()
_, body, _, url = bob.post("/me/login", {"phone": "+91 98100-00512", "pin": "4826"})
check("sign in works with any phone format", "/me" in url and "House 512" in body, url)
_, body, _, _ = Client().post("/me/login", {"phone": "9810000599", "pin": "4826"})
check("unknown phone: generic error", "Phone number or PIN is wrong" in body)
guesser = Client()
for i in range(5):
    _, body, _, _ = guesser.post("/me/login", {"phone": "9810000512", "pin": f"{1000 + i}"})
_, body, _, _ = guesser.post("/me/login", {"phone": "9810000512", "pin": "4826"})
check("after 5 wrong PINs even the right PIN is locked out", "Too many wrong PINs" in body)
_, body, _, _ = bob.get("/me")
check("already-signed-in device stays signed in during lockout", "House 512" in body)

section("PIN RESET SIGNS OUT OLD DEVICES")
carol = Client()
verify(carol, "9810000512", get_code("+919810000512"))
carol.post("/me/set-pin", {"pin": "7391", "pin2": "7391"})
st, _, loc, _ = bob.get("/me", follow=False)
check("old device signed out after PIN reset", st in (301, 302) and "/me/login" in loc, f"{st} {loc}")
_, body, _, url = Client().post("/me/login", {"phone": "9810000512", "pin": "7391"})
check("new PIN works (reset also clears lockout)", "House 512" in body, url)

section("24-HOUR GUESS CAP")
import sqlite3
dbc = sqlite3.connect(os.environ.get("GK_DB", "/tmp/gk_test.db"))
dbc.executemany("INSERT INTO pin_failures (phone, ts) VALUES (?, datetime('now', '+330 minutes', '-1 hour'))",
                [("+919810000512",)] * 9)
dbc.commit()
_, body, _, _ = Client().post("/me/login", {"phone": "9810000512", "pin": "0001"})
locked = dbc.execute("SELECT locked_until FROM residents WHERE phone = '+919810000512'").fetchone()[0]
check("10th wrong PIN in 24h locks for a day", "Too many wrong PINs" in body or locked is not None)
check("day-long lock (not just 15 min)", locked is not None and locked[:10] != body and
      dbc.execute("SELECT julianday(?) - julianday('now', '+330 minutes')", (locked,)).fetchone()[0] > 0.9, locked)
dbc.close()

section("SMS HOOK AUTH + PARSING")
st, body = sms("+919810000520", token="wrong")
check("wrong token rejected (401), empty reply", st == 401 and body == "", (st, body))
st, body = sms("+919810000520", token=None)
check("no token rejected (401)", st == 401, st)
raw = json.dumps({"from": "+919810000520", "text": "GK PIN"}).encode()
st, body = hook_raw(raw, token=None, sig=hmac.new(HOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest())
check("HMAC signature also accepted", st == 200 and code_in(body), (st, body))
st, body = hook_raw(raw, token=None, sig="0" * 64)
check("bad HMAC rejected", st == 401, st)
# MacroDroid pastes the SMS text as-is, so the JSON can contain a raw newline.
st, body = hook_raw(b'{"from":"+919810000521","text":"Hi\nGK PIN\nthanks"}')
check("raw-newline JSON with GK PIN inside works", code_in(body), body)
form = urllib.parse.urlencode({"from": "09810000522", "text": "Gk Pin"}).encode()
st, body = hook_raw(form, ctype="application/x-www-form-urlencoded")
check("form-encoded body, 0-prefixed sender works", code_in(body), body)
st, body = sms("+919810000523", "hello there")
check("unrelated SMS: 200 with empty reply", st == 200 and body == "", (st, body))
st, body = sms("VM-HDFCBK", "GK PIN")
check("non-mobile sender: empty reply", st == 200 and body == "", (st, body))
st, body = sms("+12025550100", "GK PIN")
check("foreign number: empty reply", st == 200 and body == "", (st, body))

section("RATE LIMITS")
replies = [sms("+919810000777")[1] for _ in range(4)]
check("3 codes per phone per day, 4th gets empty reply",
      all(code_in(r) for r in replies[:3]) and replies[3] == "", replies)
dbc = sqlite3.connect(os.environ.get("GK_DB", "/tmp/gk_test.db"))
n = dbc.execute("SELECT COUNT(*) FROM otp_codes").fetchone()[0]
dbc.executemany("INSERT INTO otp_codes (phone, code_hash, created_at, expires_at, used_at) "
                "VALUES ('+919000000000', 'x', datetime('now', '+330 minutes'), '2000-01-01', 'x')",
                [()] * max(0, 50 - n))
dbc.commit()
dbc.close()
st, body = sms("+919810000778")
check("global cap of 50 reply SMS a day", st == 200 and body == "", (st, body))

section("ADMIN")
_, body, _, _ = admin.get("/admin")
check("admin shows recent SMS forwards", "Recent SMS forwards" in body and "code sent" in body and "bad signature" in body)
check("admin log never shows codes", not re.search(r"\b\d{6}\b", body.split("Recent SMS forwards")[1].split("</section>")[0]))
check("no approval queue any more", "Review &amp; approve" not in body and "/admin/pin-requests/" not in body)

section("OPEN REDIRECT")
st, _, loc, _ = Client().post("/login?next=//evil.example/x", {"password": ADMIN_PASSWORD}, follow=False)
check("staff login ignores off-site next=", st in (301, 302) and "evil.example" not in loc, loc)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
