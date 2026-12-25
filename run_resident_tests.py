"""Resident profile tests: PIN request → admin approval → set PIN → profile,
plus the abuse cases (someone else's number, other people's houses, guessing
PINs, stale sessions, open redirects).

Needs a fresh server with GK_PIN_REQUEST_NUMBER set, e.g.:
  GK_DB=/tmp/gk_test.db PORT=5058 ADMIN_PASSWORD=admin GUARD_PASSWORD=guard \
  GK_PIN_REQUEST_NUMBER=919999900000 .venv/bin/python app.py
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


def request_pin(c, phone):
    """Start a PIN request in browser c; return the code shown on screen."""
    _, body, _, _ = c.post("/me/pin-request", {"phone": phone})
    m = re.search(r"\b(\d{4}-\d{4})\b", body)
    return m.group(1) if m else None


def admin_request_id(admin, code):
    _, body, _, _ = admin.get("/admin")
    # find the form whose card contains this code
    for card in body.split('class="card" style="margin:.5rem 0'):
        if code in card:
            m = re.search(r"/admin/pin-requests/(\d+)/reject", card)
            return m.group(1) if m else None
    return None


def status(c):
    _, body, _, _ = c.get("/me/pin-request/status")
    return json.loads(body)["state"]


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

section("FIRST PIN: HAPPY PATH")
alice = Client()  # owner of 512
code = request_pin(alice, "9810000512")
check("request shows an 8-digit code", bool(code), code)
_, body, _, _ = alice.get("/me/pin-request/wait")
check("wait page has the SMS link to the admin number", "sms:+919999900000" in body)
check("no WhatsApp option any more", "wa.me" not in body and "WhatsApp" not in body)
check("wait page shows copyable 'To' number and exact message",
      "+91 99999 00000" in body and f"Gatekeeper PIN request {code}" in body and 'data-copy="+919999900000"' in body)
check("status is pending", status(alice) == "pending")
st, _, loc, _ = alice.get("/me/set-pin", follow=False)
check("cannot set PIN before approval", st in (301, 302) and "/me/pin-request/wait" in loc, f"{st} {loc}")
_, body, _, _ = admin.get("/admin")
check("admin sees request with phone + code", code in body and "+91 98100 00512" in body)
check("admin sees which house the phone owns", "512 (Second)" in body)
check("admin list links to the review page", f"/admin/pin/{code}" in body)
rid = admin_request_id(admin, code)
st, _, _, _ = anon.post(f"/admin/pin-requests/{rid}/approve", {}, follow=False)
check("non-admin cannot approve", st in (301, 302))
check("still pending after non-admin attempt", status(alice) == "pending")
st, _, loc, _ = anon.get(f"/admin/pin/{code}", follow=False)
check("review link needs admin login", st in (301, 302) and "/login" in loc)
_, body, _, _ = admin.get(f"/admin/pin/{code}")
check("review page shows the request's phone", "+91 98100 00512" in body and "512 (Second Floor)" in body)
_, body, _, _ = admin.post(f"/admin/pin-requests/{rid}/approve", {})
check("approve without sender digits refused", "last 4 digits" in body and status(alice) == "pending")
_, body, _, _ = admin.post(f"/admin/pin-requests/{rid}/approve", {"sender_last4": "9252"})
check("approve with mismatched sender refused", "Doesn" in body and "Do not approve" in body)
check("still pending after mismatch", status(alice) == "pending")
admin.post(f"/admin/pin-requests/{rid}/approve", {"sender_last4": "0512"})
check("status approved after admin approves with matching digits", status(alice) == "approved")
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
check("approved request can't be reused", st in (301, 302))

section("SOMEONE ELSE'S NUMBER")
mallory = Client()
code_m = request_pin(mallory, "9810000513")  # Sunita's number
rid_m = admin_request_id(admin, code_m)
admin.post(f"/admin/pin-requests/{rid_m}/reject", {})
check("admin rejects → requester sees rejected", status(mallory) == "rejected")
st, _, loc, _ = mallory.get("/me/set-pin", follow=False)
check("rejected requester cannot set PIN", st in (301, 302))
eve = Client()
st, _, loc, _ = eve.get("/me/set-pin", follow=False)
check("a different browser can't use someone's approved request", st in (301, 302))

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
code_r = request_pin(carol, "9810000512")
_, body, _, _ = admin.get("/admin")
check("admin sees it's a PIN reset", "PIN reset" in body)
admin.post(f"/admin/pin-requests/{admin_request_id(admin, code_r)}/approve", {"sender_last4": "0512"})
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

section("SMS AUTO-APPROVE HOOK")
import hashlib, hmac, time
HOOK_SECRET = os.environ.get("GK_SMS_HOOK_SECRET", "test-hook-secret")


def hook(payload, secret=HOOK_SECRET, sig=None):
    raw = json.dumps(payload).encode()
    r = urllib.request.Request(BASE + "/hooks/sms", data=raw, method="POST")
    r.add_header("Content-Type", "application/json; charset=utf-8")
    r.add_header("X-Signature", sig if sig is not None else hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest())
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


now_ms = int(time.time() * 1000)
dave = Client()
code_d = request_pin(dave, "9810000513")
msg = {"from": "+919810000513", "text": f"Gatekeeper PIN request {code_d}\nAdmin: https://x/admin/pin/{code_d}",
       "sentStamp": now_ms, "receivedStamp": now_ms, "sim": "sim1"}
st, _ = hook(msg, secret="wrong-secret")
check("hook rejects wrong secret (401)", st == 401, st)
st, _ = hook(msg, sig="")
check("hook rejects missing signature (401)", st == 401, st)
check("still pending after bad signatures", status(dave) == "pending")
st, res = hook(dict(msg, receivedStamp=now_ms - 3 * 86_400_000))
check("hook ignores stale SMS (replay)", st == 200 and res.get("result") == "ignored" and status(dave) == "pending", res)
st, res = hook(dict(msg, **{"from": "+919876500099"}))
check("SMS from a different number is flagged, not approved", res.get("result") == "flagged" and status(dave) == "pending", res)
_, body, _, _ = admin.get("/admin")
check("admin sees mismatch warning", "came from" in body and "+91 98765 00099" in body)
st, res = hook(dict(msg, **{"from": "09810000513"}))
check("SMS from the right number auto-approves (any format)", res.get("result") == "approved" and status(dave) == "approved", res)
st, res = hook(msg)
check("repeat delivery is harmless", res.get("result") == "ignored", res)
st, res = hook({"from": "+919810000513", "text": "hello", "receivedStamp": now_ms})
check("unrelated SMS ignored", res.get("result") == "ignored", res)

section("SMS HOOK VIA MACRODROID (token header)")


def hook_token(raw, token=HOOK_SECRET, ctype="application/json"):
    r = urllib.request.Request(BASE + "/hooks/sms", data=raw, method="POST")
    r.add_header("Content-Type", ctype)
    if token is not None:
        r.add_header("X-Hook-Token", token)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, {}


frank = Client()
code_f = request_pin(frank, "9810000514")
# MacroDroid pastes the SMS text as-is, so the JSON has a raw newline in it.
raw = ('{"from":"+919810000514","text":"Gatekeeper PIN request ' + code_f + '\nAdmin: https://x/admin/pin/' + code_f + '"}').encode()
st, _ = hook_token(raw, token="wrong")
check("token: wrong token rejected (401)", st == 401, st)
st, _ = hook_token(raw, token=None)
check("token: no token rejected (401)", st == 401, st)
st, res = hook_token(raw)
check("token: right token + raw-newline JSON auto-approves", res.get("result") == "approved" and status(frank) == "approved", res)
grace = Client()
code_g = request_pin(grace, "9810000515")
form = urllib.parse.urlencode({"from": "9810000515", "text": f"Gatekeeper PIN request {code_g}"}).encode()
st, res = hook_token(form, ctype="application/x-www-form-urlencoded")
check("token: form-encoded body also works", res.get("result") == "approved", res)

section("ADMIN SEES HOOK EVENTS")
_, body, _, _ = admin.get("/admin")
check("admin shows recent SMS forwards", "Recent SMS forwards" in body and "approved" in body and "bad signature" in body)

section("RATE LIMIT")
spam = Client()
codes = [request_pin(spam, "9810000777") for _ in range(4)]
check("3 requests per phone per day, 4th refused", all(codes[:3]) and codes[3] is None, codes)

section("OPEN REDIRECT")
st, _, loc, _ = Client().post("/login?next=//evil.example/x", {"password": ADMIN_PASSWORD}, follow=False)
check("staff login ignores off-site next=", st in (301, 302) and "evil.example" not in loc, loc)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
