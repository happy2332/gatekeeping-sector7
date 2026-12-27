"""Resident profile tests: "Send me a code" → admin's phone SMSes a one-time
code → set PIN → profile,
plus the abuse cases (someone else's number, other people's houses, guessing
PINs and codes, stale sessions, open redirects).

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


import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
HOOK_SECRET = os.environ.get("GK_SMS_HOOK_SECRET", "test-hook-secret")
DB = os.environ.get("GK_DB", "/tmp/gk_test.db")
WAKES = []


class _Phone(BaseHTTPRequestHandler):
    """Stands in for MacroDroid's webhook trigger: records each wake-up."""
    def do_GET(self):
        WAKES.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


threading.Thread(target=HTTPServer(("127.0.0.1", 5998), _Phone).serve_forever, daemon=True).start()


def phone_call(path, token=HOOK_SECRET):
    """The admin's phone calling /hooks/outbox/*; returns (status, text)."""
    r = urllib.request.Request(BASE + path)
    if token is not None:
        r.add_header("X-Hook-Token", token)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def phone_sends():
    """What MacroDroid does after a wake-up: fetch number, then message."""
    _, to = phone_call("/hooks/outbox/next")
    if not to:
        return None, None
    _, text = phone_call("/hooks/outbox/text?to=" + urllib.parse.quote(to))
    return to, text


def code_in(text):
    m = re.search(r"\b(\d{6})\b", text or "")
    return m.group(1) if m else None


def unthrottle():
    """Age earlier codes past the 1-minute cooldown and per-IP count (tests all come from one IP)."""
    dbc = sqlite3.connect(DB)
    dbc.execute("UPDATE otp_codes SET created_at = datetime(created_at, '-61 seconds'), ip = 'old'")
    dbc.commit()
    dbc.close()


def send_code(c, phone):
    return c.post("/old/me/get-pin", {"phone": phone, "action": "send"})


def get_code(phone, c=None):
    """Resident taps Send me a code; the phone delivers it; returns the code."""
    unthrottle()
    send_code(c or Client(), phone)
    to, text = phone_sends()
    return code_in(text)


def verify(c, phone, code, follow=True):
    return c.post("/old/me/get-pin", {"phone": phone, "code": code, "action": "verify"}, follow=follow)


admin = Client()
admin.post("/admin/login", {"password": ADMIN_PASSWORD})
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
_, body, _, _ = anon.get("/old?q=DL3CAB4821")
check("anon Find shows house", "512" in body and "Second Floor" in body)
check("anon Find shows the name", "Ramesh Kumar" in body)
check("anon Find shows the phone (public by choice)", "+91 98100 00512" in body)
check("anon Find doesn't list the person's other vehicles", "HR26FM7305" not in body)
_, body, _, _ = anon.get("/old?q=4821")
check("anon partial matches show name (phone only on the full result)", "DL3CAB4821" in body and "Ramesh Kumar" in body)
_, body, _, _ = admin.get("/old?q=DL3CAB4821")
check("staff Find still shows owner + phone", "Ramesh Kumar" in body and "+91 98100 00512" in body)

section("GET-PIN PAGE")
_, body, _, _ = anon.get("/old/me/get-pin")
check("has a Send me a code button", "Send me a code" in body and 'name="phone"' in body)
check("says which number the SMS comes from", "+91 99999 00000" in body)
check("no SMS-it-yourself instructions any more", "GK PIN" not in body and 'href="sms:' not in body)
_, body, _, _ = anon.get("/old/me/login")
check("sign-in links to Get my PIN", "/old/me/get-pin" in body)
for old in ("/old/me/pin-request", "/old/me/pin-request/wait", "/admin/pin/1234-5678"):
    st, _, _, _ = admin.get(old, follow=False)
    check(f"old route {old} is gone", st == 404, st)
st, _, _, _ = Client().post("/hooks/sms", {"from": "+919810000512", "text": "GK PIN"})
check("old inbound SMS hook is gone", st in (404, 405), st)

section("FIRST PIN: HAPPY PATH")
alice = Client()  # owner of 512
st, _, loc, _ = alice.get("/old/me/set-pin", follow=False)
check("cannot set PIN without a verified code", st in (301, 302) and "/old/me/get-pin" in loc, f"{st} {loc}")
n_wakes = len(WAKES)
_, body, _, _ = send_code(alice, "98100 00512")
check("tap Send → 'code sent' + code box", "Code sent by SMS to +91 98100 00512" in body and 'name="code"' in body)
import time
for _ in range(20):
    if len(WAKES) > n_wakes:
        break
    time.sleep(0.1)
check("site wakes the phone (no data in the ping)", len(WAKES) == n_wakes + 1 and WAKES[-1] == "/wake", WAKES)
st, body = phone_call("/hooks/outbox/next", token="wrong")
check("phone: wrong token → 401, nothing revealed", st == 401 and body == "", (st, body))
st, body = phone_call("/hooks/outbox/next", token=None)
check("phone: no token → 401", st == 401, st)
st, body = phone_call("/hooks/outbox/text?to=%2B919810000512", token="wrong")
check("phone: wrong token on text → 401", st == 401 and body == "", (st, body))
st, body = phone_call("/hooks/outbox/text?to=%2B919810000512")
check("text before number fetched → empty (must claim first)", st == 200 and body == "", (st, body))
to, text = phone_sends()
code = code_in(text)
check("phone gets the number, then the message", to == "+919810000512" and bool(code) and "Gatekeeper" in text, (to, text))
check("queue now empty", phone_sends() == (None, None))
st, body = phone_call("/hooks/outbox/text?to=%2B919810000512")
check("message can't be fetched twice", body == "", body)
dbc = sqlite3.connect(DB)
check("code text not kept after sending",
      dbc.execute("SELECT COUNT(*) FROM otp_codes WHERE sms_text IS NOT NULL").fetchone()[0] == 0)
dbc.close()
_, body, _, _ = verify(alice, "9810000512", "000000" if code != "000000" else "111111")
check("wrong code refused", "wrong or has expired" in body)
_, body, _, _ = verify(Client(), "9810000513", code)
check("code doesn't work for a different number", "wrong or has expired" in body)
st, _, loc, _ = verify(alice, "98100 00512", code, follow=False)
check("right code (any phone format) → set PIN", st in (301, 302) and "/old/me/set-pin" in loc, f"{st} {loc}")
_, body, _, _ = alice.get("/old/me/set-pin")
check("set-PIN page shows the verified number", "+91 98100 00512" in body)
_, body, _, _ = verify(Client(), "9810000512", code)
check("code is single-use", "wrong or has expired" in body)
_, body, _, _ = alice.post("/old/me/set-pin", {"pin": "482611", "pin2": "482611"})
check("6-digit PIN rejected (exactly 4)", "exactly 4 digits" in body)
_, body, _, _ = alice.post("/old/me/set-pin", {"pin": "4826", "pin2": "4827"})
check("mismatched PINs rejected", "don't match" in body or "don&#39;t match" in body)
_, body, _, url = alice.post("/old/me/set-pin", {"pin": "4826", "pin2": "4826"})
check("PIN set → lands on My profile", "/old/me" in url and "My profile" in body, url)
check("profile shows own details + vehicle", "Ramesh Kumar" in body and ">512<" in body and "DL3CAB4821" in body)
check("profile does NOT show neighbour's house", "513" not in body and "HR26FM7305" not in body)
st, _, _, _ = alice.post("/old/me/set-pin", {"pin": "5555", "pin2": "5555"}, follow=False)
check("verification can't be reused to set another PIN", st in (301, 302))

section("SOMEONE ELSE'S NUMBER")
# Mallory asks for Sunita's number: the SMS goes to Sunita's phone, not Mallory.
mallory = Client()
unthrottle()
send_code(mallory, "9810000513")
to, text = phone_sends()
check("code is sent to the number typed, i.e. the real owner", to == "+919810000513")
for guess in ("000000", "123456", "999999"):
    verify(mallory, "9810000513", guess)
st, _, _, _ = mallory.get("/old/me/set-pin", follow=False)
check("without that SMS Mallory gets no set-PIN access", st in (301, 302))

section("CODE GUESSING + EXPIRY")
code_s = get_code("9810000513")
g_client = Client()
for i in range(5):
    verify(g_client, "9810000513", f"{(int(code_s) + 1 + i) % 10**6:06d}")
_, body, _, _ = verify(g_client, "9810000513", code_s)
check("5 wrong guesses burn the code (right one then fails)", "wrong or has expired" in body)
code_s2 = get_code("9810000513")
dbc = sqlite3.connect(DB)
dbc.execute("UPDATE otp_codes SET expires_at = '2000-01-01 00:00:00' WHERE phone = '+919810000513' AND used_at IS NULL")
dbc.commit()
dbc.close()
_, body, _, _ = verify(Client(), "9810000513", code_s2)
check("expired code refused", "wrong or has expired" in body)
c_old = get_code("9810000516")
c_new = get_code("9810000516")
_, body, _, _ = verify(Client(), "9810000516", c_old)
check("asking again replaces the earlier code", "wrong or has expired" in body or c_old == c_new)
_, _, loc, _ = verify(Client(), "9810000516", c_new, follow=False)
check("newest code works", "/old/me/set-pin" in loc, loc)
# Unsent codes expire too: the phone never sends a stale code.
unthrottle()
send_code(Client(), "9810000518")
dbc = sqlite3.connect(DB)
dbc.execute("UPDATE otp_codes SET expires_at = '2000-01-01 00:00:00' WHERE phone = '+919810000518'")
dbc.commit()
dbc.close()
check("phone never sends an expired code", phone_sends() == (None, None))
# A fetched number whose message never got picked up is re-offered after 2 minutes.
unthrottle()
send_code(Client(), "9810000519")
st, to = phone_call("/hooks/outbox/next")
check("claimed number isn't handed out twice at once", to == "+919810000519" and phone_call("/hooks/outbox/next")[1] == "")
dbc = sqlite3.connect(DB)
dbc.execute("UPDATE otp_codes SET claimed_at = datetime(claimed_at, '-3 minutes') WHERE phone = '+919810000519'")
dbc.commit()
dbc.close()
to, text = phone_sends()
check("…but is retried if the phone didn't finish", to == "+919810000519" and code_in(text), (to, text))

section("PROFILE VIEW + EDIT")
def save(c, **f):
    form = {"owner_name": f.get("name", ""), "number": f.get("number", ""), "floor": f.get("floor", ""),
            "plate": f.get("plates", [])}
    return c.post("/old/me", form)


_, body, _, _ = alice.get("/old/me")
check("signed-in profile opens in view mode with an Edit button", "/old/me?edit=1" in body and 'name="owner_name"' not in body)
check("no 'register your house' wording", "Register" not in body)
_, body, _, _ = alice.get("/old/me?edit=1")
check("Edit shows the form pre-filled", 'value="Ramesh Kumar"' in body and 'value="512"' in body
      and 'value="DL3CAB4821"' in body and "+ Add vehicle" in body)
check("mandatory fields are red-asterisked (name, house, vehicle)", body.count('class="req"') == 3)
check("phone is shown but not editable", "+91 98100 00512" in body and 'name="phone"' not in body)
_, body, _, _ = save(alice, name="Ramesh K. Kumar", number="512", floor="", plates=["DL3CAB4821", "dl 1c ab 0001"])
check("save: name changed, floor cleared (optional), vehicle added + normalised",
      "Profile saved" in body and "Ramesh K. Kumar" in body and "DL1CAB0001" in body and "—" in body)
_, body, _, _ = save(alice, name="Ramesh K. Kumar", number="512", floor="second", plates=["DL1CAB0001"])
check("save: removing a vehicle from the list deletes it", "DL3CAB4821" not in body and "DL1CAB0001" in body)
_, body, _, _ = admin.get("/vehicles")
check("staff list reflects resident edits", "DL3CAB4821" not in body and "DL1CAB0001" in body)
_, body, _, _ = save(alice, name="", number="512", plates=["DL1CAB0001"])
check("name is required", "Please enter the name" in body)
_, body, _, _ = save(alice, name="R", number="5", plates=["DL1CAB0001"])
check("house number must be valid", "House number must be between" in body)
_, body, _, _ = save(alice, name="R", number="512", floor="tenth", plates=["DL1CAB0001"])
check("floor must come from the list", "Pick a floor from the list" in body or "pick a floor from the list" in body)
_, body, _, _ = save(alice, name="R", number="512", plates=["", " "])
check("at least one vehicle required", "at least one vehicle" in body)
_, body, _, _ = save(alice, name="Typed Name", number="512", plates=["DL1CAB0001", "HR26FM7305"])
check("vehicle registered to someone else is refused, showing who has it",
      "HR26FM7305</strong> is already registered to" in body and "Sunita Das" in body and "house 513" in body)
check("…their phone is masked", "+91 98••• ••513" in body and "98100 00513" not in body)
check("…and the form keeps what was typed", 'value="Typed Name"' in body)
_, body, _, _ = admin.get("/vehicles")
check("neighbour's data untouched", "Sunita Das" in body and "HR26FM7305" in body and "Typed Name" not in body)
# Same house, different phone: allowed (family member / tenant with own vehicle).
spouse = Client()
verify(spouse, "9810000530", get_code("9810000530"))
spouse.post("/old/me/set-pin", {"pin": "5827", "pin2": "5827"})
_, body, _, _ = spouse.get("/old/me")
check("new profile opens straight into the form", 'name="owner_name"' in body and 'value=""' in body)
_, body, _, _ = save(spouse, name="Priya Kumar", number="512", floor="second", plates=["HR26AB1111"])
check("second profile can use the same house + floor", "Profile saved" in body and "Priya Kumar" in body)
_, body, _, _ = alice.get("/old/me")
check("first profile unaffected by the second", "Ramesh K. Kumar" in body and "Priya" not in body)
_, body, _, _ = admin.get("/old?q=HR26AB1111")
check("guard Find shows the second profile's vehicle at 512", "Priya Kumar" in body and "512" in body)
_, body, _, _ = admin.get("/vehicles?q=" + urllib.parse.quote("dl 1c-ab"))
check("staff vehicle search ignores spaces/case", "DL1CAB0001" in body)
_, body, _, _ = Client().get("/old?q=" + urllib.parse.quote("hr26 ab 1111"))
check("Find ignores spaces/case", "512" in body and "HR26AB1111" in body)
_, body, _, _ = save(spouse, name="Priya Kumar", number="512", floor="second", plates=["hr 26 ab 1111", "Hr26-Ab-1111"])
check("same plate typed two ways counts once", "Profile saved" in body and body.count("HR26AB1111") == 1)
st, _, loc, _ = Client().post("/old/me", {"owner_name": "X", "number": "512", "plate": ["ZZ0001"]}, follow=False)
check("saving needs sign-in", st in (301, 302) and "/old/me/login" in loc)
for old in ("/old/me/houses", "/old/me/houses/1/owner", "/old/me/houses/1/vehicles", "/old/me/vehicles/1/delete"):
    st, _, _, _ = alice.post(old, {}, follow=False)
    check(f"old route {old} is gone", st in (404, 405), st)

section("FIND WHEN SIGNED IN AS A RESIDENT")
_, body, _, _ = alice.get("/old?q=HR26FM7305")
check("signed-in resident sees name + phone on Find", "Sunita Das" in body and "+91 98100 00513" in body)
fresh = Client()
_, _, loc, _ = fresh.post("/old/me/login?next=" + urllib.parse.quote("/old?q=HR26FM7305"),
                          {"phone": "9810000512", "pin": "4826"}, follow=False)
check("'Sign in to see' returns to the Find result", loc.endswith("/old?q=HR26FM7305"), loc)
_, _, loc, _ = Client().post("/old/me/login?next=//evil.example/x", {"phone": "9810000512", "pin": "4826"}, follow=False)
check("resident sign-in ignores off-site next=", "evil.example" not in loc, loc)

section("SIGN IN, LOCKOUT, FORMATS")
alice.post("/old/me/logout", {})
st, _, loc, _ = alice.get("/old/me", follow=False)
check("signed out → /me redirects to sign-in", st in (301, 302) and "/old/me/login" in loc)
bob = Client()
_, body, _, url = bob.post("/old/me/login", {"phone": "+91 98100-00512", "pin": "4826"})
check("sign in works with any phone format", "/old/me" in url and ">512<" in body, url)
_, body, _, _ = Client().post("/old/me/login", {"phone": "9810000599", "pin": "4826"})
check("unknown phone: generic error", "Phone number or PIN is wrong" in body)
guesser = Client()
_, body, _, _ = guesser.post("/old/me/login", {"phone": "9810000512", "pin": "1000"})
check("1st wrong PIN says 2 tries left", "2 tries left" in body)
_, body, _, _ = guesser.post("/old/me/login", {"phone": "9810000512", "pin": "1001"})
check("2nd wrong PIN says 1 try left", "1 try left" in body)
_, body, _, _ = guesser.post("/old/me/login", {"phone": "9810000512", "pin": "1002"})
check("3rd wrong PIN forces a reset by SMS code", "no longer works" in body and "/old/me/get-pin" in body)
_, body, _, _ = guesser.post("/old/me/login", {"phone": "9810000512", "pin": "4826"})
check("after 3 wrong PINs even the right PIN needs a reset", "no longer works" in body)
check("no time lock any more", "Try again after" not in body and "Too many wrong PINs" not in body)
_, body, _, _ = bob.get("/old/me")
check("already-signed-in device stays signed in after forced reset", ">512<" in body)

section("PIN RESET SIGNS OUT OLD DEVICES")
carol = Client()
verify(carol, "9810000512", get_code("9810000512"))
carol.post("/old/me/set-pin", {"pin": "7391", "pin2": "7391"})
st, _, loc, _ = bob.get("/old/me", follow=False)
check("old device signed out after PIN reset", st in (301, 302) and "/old/me/login" in loc, f"{st} {loc}")
_, body, _, url = Client().post("/old/me/login", {"phone": "9810000512", "pin": "7391"})
check("new PIN works (reset clears the forced reset)", ">512<" in body, url)

section("CHANGE PIN (signed in)")
dave = Client()
dave.post("/old/me/login", {"phone": "9810000512", "pin": "7391"})
_, body, _, _ = dave.get("/old/me")
check("profile page links to Change PIN", "/old/me/change-pin" in body)
_, body, _, _ = dave.post("/old/me/change-pin", {"current": "0000", "pin": "5824", "pin2": "5824"})
check("wrong current PIN refused with tries left", "Current PIN is wrong" in body and "2 tries left" in body)
_, body, _, _ = dave.post("/old/me/change-pin", {"current": "7391", "pin": "5824", "pin2": "5825"})
check("mismatched new PINs refused", "don't match" in body or "don&#39;t match" in body)
eve = Client()
eve.post("/old/me/login", {"phone": "9810000512", "pin": "7391"})
_, body, _, url = dave.post("/old/me/change-pin", {"current": "7391", "pin": "5824", "pin2": "5824"})
check("PIN changed, still signed in here", "PIN changed" in body and ">512<" in body, url)
st, _, loc, _ = eve.get("/old/me", follow=False)
check("other device signed out after PIN change", st in (301, 302) and "/old/me/login" in loc)
_, body, _, _ = Client().post("/old/me/login", {"phone": "9810000512", "pin": "7391"})
check("old PIN no longer works", "Wrong PIN" in body)
_, body, _, _ = Client().post("/old/me/login", {"phone": "9810000512", "pin": "5824"})
check("new PIN works", ">512<" in body)
_, body, _, _ = dave.post("/old/me/change-pin", {"current": "5824", "pin": "5824", "pin2": "5824"})
check("new PIN must differ from current", "must be different" in body)
_, body, _, _ = dave.post("/old/me/change-pin", {"current": "5824", "pin": "1111", "pin2": "1111"})
check("any 4-digit PIN allowed (1111)", "PIN changed" in body)
_, body, _, _ = dave.post("/old/me/change-pin", {"current": "1111", "pin": "5824", "pin2": "5824"})
check("and back", "PIN changed" in body)
st, _, loc, _ = Client().get("/old/me/change-pin", follow=False)
check("change PIN needs sign-in", st in (301, 302) and "/old/me/login" in loc)

section("RATE LIMITS")
spam = Client()
unthrottle()
_, body, _, _ = send_code(spam, "9810000777")
_, body, _, _ = send_code(spam, "9810000777")
check("1 code per number per minute", "Wait a minute" in body)
phone_sends()
for _ in range(2):
    unthrottle()
    send_code(spam, "9810000777")
    phone_sends()
dbc = sqlite3.connect(DB)
dbc.execute("UPDATE otp_codes SET created_at = datetime(created_at, '-61 seconds')")  # keep ip
dbc.commit()
dbc.close()
_, body, _, _ = send_code(spam, "9810000777")
check("3 codes per number per day, 4th refused", "No more codes can be sent today" in body)
check("limit message shows the admin's number", "tel:+919999900000" in body and "contact the admin directly" in body)
check("…and nothing queued for the phone", phone_sends() == (None, None))
unthrottle()
ip_client = Client()
dbc = sqlite3.connect(DB)
dbc.executemany("INSERT INTO otp_codes (phone, code_hash, created_at, expires_at, ip, used_at) "
                "VALUES ('+919000000001', 'x', datetime('now', '+330 minutes', '-5 minutes'), '2000-01-01', '127.0.0.1', 'x')",
                [()] * 10)
dbc.commit()
_, body, _, _ = send_code(ip_client, "9810000780")
check("10 codes per internet connection per day", "No more codes can be sent today" in body)
dbc.execute("UPDATE otp_codes SET ip = 'old'")
n = dbc.execute("SELECT COUNT(*) FROM otp_codes WHERE created_at >= datetime('now', '+330 minutes', '-1 day')").fetchone()[0]
dbc.executemany("INSERT INTO otp_codes (phone, code_hash, created_at, expires_at, ip, used_at) "
                "VALUES ('+919000000000', 'x', datetime('now', '+330 minutes', '-5 minutes'), '2000-01-01', 'old', 'x')",
                [()] * max(0, 89 - n))
dbc.commit()
dbc.close()
_, body, _, _ = send_code(Client(), "9810000781")
check("90th SMS of the day still allowed", "Code sent" in body, body[:200])
phone_sends()
unthrottle()
_, body, _, _ = send_code(Client(), "9810000782")
check("91st refused (90/day from your phone)", "No more codes can be sent today" in body)

section("ADMIN")
_, body, _, _ = admin.get("/admin")
panel = body.split("Recent phone activity")[1].split("</section>")[0]
check("admin shows recent phone activity", "number fetched" in panel and "code sent" in panel and "bad token" in panel)
check("admin log never shows codes", not re.search(r"\b\d{6}\b", panel))
check("no approval queue any more", "Review &amp; approve" not in body and "/admin/pin-requests/" not in body)

section("ADMIN ADD USER")
_, body, _, _ = admin.get("/vehicles/new")
check("Add starts with the mobile number", 'name="phone"' in body and "Add user" in body and 'name="owner_name"' not in body)
_, body, _, url = admin.get("/vehicles/new?phone=" + urllib.parse.quote("+91 98100 00513"))
check("existing number → 'User already exists' + Edit", "User already exists" in body and "Sunita Das" in body
      and "/admin/profiles/9810000513" in body, url)
_, body, _, url = admin.get("/vehicles/new?phone=12345")
check("invalid number refused", "valid 10-digit mobile" in body)
st, _, loc, _ = admin.get("/vehicles/new?phone=9810000540", follow=False)
check("new number → straight to the profile form", st in (301, 302) and "/admin/profiles/9810000540" in loc, loc)
_, body, _, _ = admin.get("/admin/profiles/9810000540")
check("new-user form = resident form (red stars, + Add vehicle, phone fixed)",
      body.count('class="req"') == 3 and "+ Add vehicle" in body and "+91 98100 00540" in body and 'name="phone"' not in body)
_, body, _, _ = admin.post("/admin/profiles/9810000540", {"owner_name": "Neha Rao", "number": "540", "floor": "",
                                                         "plate": ["hr 26 nr 0540"]})
check("admin saves new user", "Saved Neha Rao" in body and "HR26NR0540" in body)
_, body, _, _ = admin.get("/admin/profiles/9810000540")
check("edit shows saved values", 'value="Neha Rao"' in body and 'value="HR26NR0540"' in body)
_, body, _, _ = admin.post("/admin/profiles/9810000540", {"owner_name": "Neha Rao", "number": "540",
                                                         "plate": ["HR26NR0540", "HR26FM7305"]})
check("admin edit also refuses a vehicle registered to someone else", "is already registered to" in body and "Sunita Das" in body)
for path in ("/vehicles/new", "/admin/profiles/9810000540"):
    st, _, loc, _ = Client().get(path, follow=False)
    check(f"anon can't open {path}", st in (301, 302) and "/login" in loc)
    st, _, loc, _ = alice.get(path, follow=False)
    check(f"resident can't open {path}", st in (301, 302) and "/login" in loc)
st, _, loc, _ = alice.post("/admin/profiles/9810000540", {"owner_name": "HACK", "number": "540", "plate": ["X1"]}, follow=False)
check("resident can't save someone else's profile", st in (301, 302) and "/login" in loc)

section("OPEN REDIRECT")
st, _, loc, _ = Client().post("/admin/login?next=//evil.example/x", {"password": ADMIN_PASSWORD}, follow=False)
check("staff login ignores off-site next=", st in (301, 302) and "evil.example" not in loc, loc)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
