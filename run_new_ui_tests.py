"""New resident UI under /new: same data + PIN rules as the current pages, new screens.
Needs a fresh server like the other suites (GK_SMS_HOOK_SECRET, GK_PHONE_WEBHOOK_URL set)."""
import http.cookiejar
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("GK_BASE", "http://127.0.0.1:5058")
HOOK_SECRET = os.environ.get("GK_SMS_HOOK_SECRET", "test-hook-secret")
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



def phone_sends():
    def call(path):
        r = urllib.request.Request(BASE + path, headers={"X-Hook-Token": HOOK_SECRET})
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.read().decode()
    to = call("/hooks/outbox/next")
    return call("/hooks/outbox/text?to=" + urllib.parse.quote(to)) if to else ""


def find(by, q):
    st, body, _, _ = Client().get(f"/api/find?by={by}&q={urllib.parse.quote(q)}")
    return json.loads(body) if st == 200 else {"status": st}


db_exec("INSERT INTO houses (number, owner_name, phone, floor) VALUES ('633', 'New Ground', '+919810000633', 'ground')")
db_exec("INSERT INTO vehicles (house_id, plate) SELECT MAX(id), 'HR26AB1234' FROM houses")
db_exec("INSERT INTO houses (number, owner_name, phone, floor) VALUES ('633', 'New First', '+919810000634', 'first')")
db_exec("INSERT INTO vehicles (house_id, plate) SELECT MAX(id), 'DL3SB1234' FROM houses")
db_exec("INSERT INTO movements (plate, kind, direction, ts, visitor_house) "
        "VALUES ('UP16CT9876', 'visitor', 'in', datetime('now', '+330 minutes'), '512')")

section("HOME: NO LOGIN, BOTH UIs LIVE")
st, body, _, _ = Client().get("/")
check("/ opens the new home without login", st == 200 and 'id="tabV"' in body and 'id="tabH"' in body, st)
check("vehicle tab first, numeric keyboard", 'aria-selected="true"' in body.split('id="tabH"')[0] and 'inputmode="numeric"' in body)
check("profile link + credits + WhatsApp report, no old-version link", 'href="/me"' in body and 'href="/old"' not in body
      and "Made by Happy Mittal" in body and "wa.me/919999900000?text=Gatekeeper" in body)
check("install manifest linked", "/app.webmanifest" in body)
st, body, _, _ = Client().get("/old")
check("old Find page at /old", st == 200 and "<h1>Find</h1>" in body)
st, body, _, _ = Client().get("/app.webmanifest")
m = json.loads(body) if st == 200 else {}
check("manifest starts at /new, standalone", m.get("start_url") == "/" and m.get("display") == "standalone")

section("LIVE SEARCH API")
d = find("vehicle", "1234")
check("4 digits → both owners, call + WhatsApp numbers", [r["plate"] for r in d["residents"]] == ["DL3SB1234", "HR26AB1234"]
      and d["residents"][1]["phone"] == "+919810000633" and d["residents"][1]["wa"] == "919810000633", d)
d = find("vehicle", "hr 26 ab 1234")
check("spaces / lower case: exact plate first", d["residents"][0]["plate"] == "HR26AB1234")
d = find("vehicle", "123")
check("3 digits on vehicle tab lists nobody", d["residents"] == [] and d.get("need") == "vehicle")
d = find("vehicle", "HR26")
check("'HR26' lists nobody", d["residents"] == [] and d.get("need") == "vehicle")
d = find("vehicle", "9876")
check("visitor plate shows as visitor with house", d["residents"] == [] and d["visitors"][0]["house"] == "512")
d = find("vehicle", "5555")
check("unknown → empty (page offers WhatsApp group)", d["residents"] == [] and d["visitors"] == [])
d = find("house", "633")
check("house 633 → both owners, ground first, with plates",
      [r["name"] for r in d["residents"]] == ["New Ground", "New First"] and d["residents"][1]["plates"] == ["DL3SB1234"])
d = find("house", "63")
check("house needs 3 digits", d["residents"] == [] and d.get("need") == "house")

section("LOGIN + SMS CODE (same rules as today)")
st, body, _, url = Client().get("/me")
check("profile needs login → new login page", "/me/login" in url and 'name="pin"' in body, url)
check("login page: forgot PIN → new get-PIN page, call admin", "/me/get-pin" in body and "tel:+919999900000" in body)
r = Client()
st, body, _, _ = r.post("/me/get-pin", {"phone": "9810000700", "action": "send"})
check("code sent, code box + 60s wait", "Code sent by SMS" in body and 'name="code"' in body and 'data-wait="6' in body)
code = re.search(r"\d{6}", phone_sends()).group(0)
st, body, _, url = r.post("/me/get-pin", {"phone": "9810000700", "action": "verify", "code": code})
check("right code → new choose-PIN page", url.endswith("/me/set-pin") and 'name="pin2"' in body, url)
st, body, _, url = r.post("/me/set-pin", {"pin": "4826", "pin2": "4826"})
check("PIN saved → new profile, first-time setup form", url.endswith("/me") and "new_me_setup" not in body
      and 'action="/me/setup"' in body, url)

section("PROFILE: SETUP, ADD, REMOVE")
st, body, _, url = r.post("/me/setup", {"owner_name": "Neha Test", "number": "701", "floor": "second",
                                            "plate": "hr 26 nt 7001"})
check("setup saved: name + house at top, car listed", "Neha Test" in body and "H.No. 701" in body
      and "HR26NT7001" in body and "Second floor" in body, url)
st, body, _, _ = r.post("/me/vehicles", {"plate": "DL5SN7002"})
check("add vehicle", "DL5SN7002 added" in body)
st, body, _, _ = r.post("/me/vehicles", {"plate": "HR26AB1234"})
check("someone else's plate refused with owner shown", "already registered to New Ground" in body and "633" in body)
d = find("vehicle", "7002")
check("new vehicle findable at once", d["residents"] and d["residents"][0]["name"] == "Neha Test")
c = sqlite3.connect(DB)
vid = c.execute("SELECT id FROM vehicles WHERE plate = 'DL5SN7002'").fetchone()[0]
other = c.execute("SELECT id FROM vehicles WHERE plate = 'HR26AB1234'").fetchone()[0]
c.close()
st, _, _, _ = r.post(f"/me/vehicles/{other}/remove", {})
check("can't remove another person's vehicle", st == 404, st)
st, _, _, _ = Client().post(f"/me/vehicles/{vid}/remove", {}, follow=False)
check("remove needs login", st in (301, 302), st)
st, body, _, _ = r.post(f"/me/vehicles/{vid}/remove", {})
check("remove own vehicle", "DL5SN7002 removed" in body and "DL5SN7002</span>" not in body)
st, body, _, _ = r.post("/me/details", {"owner_name": "Neha T", "number": "702", "floor": ""})
check("edit name / house", "Neha T" in body and "H.No. 702" in body)
st, body, _, _ = r.get("/me")
check("same profile shows in the current UI", "Neha T" in body and "HR26NT7001" in body)

section("PIN RULES SHARED")
st, body, _, url = r.post("/me/change-pin", {"current": "4826", "pin": "4826", "pin2": "4826"})
check("new PIN must differ", "must be different" in body)
st, body, _, url = r.post("/me/change-pin", {"current": "4826", "pin": "5937", "pin2": "5937"})
check("change PIN → back to new profile", "PIN changed" in body and url.endswith("/me"), url)
st, body, _, url = r.post("/me/logout", {})
check("logout → new home", url.endswith(":5058/") or url.endswith("/"), url)
x = Client()
for i in range(3):
    st, body, _, _ = x.post("/me/login", {"phone": "9810000700", "pin": "0000"})
check("3 wrong PINs → must reset by SMS code (new page)", "3 wrong PINs" in body and "/me/get-pin" in body)
st, body, _, url = x.post("/me/login", {"phone": "9810000700", "pin": "5937"})
check("…even the right PIN is refused now", not url.endswith("/me"), url)

section("ADDRESSES")
st, _, loc, _ = Client().get("/new/me/login?next=/me", follow=False)
check("/new/... still works (moved to /...)", st == 308 and loc.endswith("/me/login?next=/me"), (st, loc))
st, body, _, _ = Client().get("/old/me/login")
check("old login page at /old/me/login", st == 200 and 'name="pin"' in body and "n-panel" not in body)
st, body, _, _ = Client().get("/me/login")
check("new login page at /me/login", st == 200 and "n-panel" in body)
g = Client()
st, body, _, _ = g.post("/admin/login", {"password": "guard"})
check("guard password refused on admin sign-in", "Incorrect password" in body)
st, _, loc, _ = g.post("/g/login", {"password": "guard"}, follow=False)
check("guard password works on /g/login → /g", st in (301, 302) and loc.endswith("/g"), loc)
a = Client()
st, body, _, _ = a.post("/g/login", {"password": "admin"})
check("admin password refused on guard sign-in", "Incorrect password" in body)
st, _, loc, _ = a.post("/admin/login", {"password": "admin"}, follow=False)
check("admin password works on /admin/login", st in (301, 302) and loc.endswith("/admin"), loc)
st, _, loc, _ = Client().get("/g/find", follow=False)
check("guard pages send to /g/login", "/g/login" in loc, loc)
st, _, loc, _ = Client().get("/admin", follow=False)
check("admin pages send to /admin/login", "/admin/login" in loc, loc)
st, _, loc, _ = Client().get("/login?next=/g", follow=False)
check("old /login → guard sign-in for guard pages", "/g/login" in loc, loc)
st, body, _, _ = Client().get("/")
check("no Staff link for residents", "Staff" not in body and "/admin" not in body)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
