"""Usage log: page views, searches with results, clicks, sign-ins, profile changes, 90-day archive,
admin Usage page. Needs a fresh server like the other suites."""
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
                return resp.status, resp.read().decode(errors="replace"), resp.headers.get("Location", ""), resp.url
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


ARCHIVE = os.environ.get("GK_ARCHIVE_DIR", os.path.join(os.path.dirname(DB), "archive"))


def events(where="1", args=()):
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute(f"SELECT * FROM events WHERE {where} ORDER BY id", args)]
    c.close()
    for r in rows:
        r["d"] = json.loads(r["detail"]) if r["detail"] else {}
    return rows


def beacon(client, payload):
    r = urllib.request.Request(BASE + "/api/event", data=json.dumps(payload).encode(), method="POST",
                               headers={"Content-Type": "text/plain;charset=UTF-8"})
    try:
        with client.follow.open(r, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


section("ARCHIVE BEFORE DELETE (first logged request of the day)")
db_exec("INSERT INTO events (ts, kind, name, detail) VALUES ('2026-01-05 10:00:00', 'search', 'find', '{\"q\": \"old\"}')")
db_exec("INSERT INTO events (ts, kind, name) VALUES (datetime('now', '-10 days'), 'view', 'page')")
st, body, _, _ = Client().get("/")
check("home opens", st == 200)
check("track.js on the page", "/static/track.js" in body)
check("row older than 90 days left the live table", not events("detail LIKE '%old%'"))
check("recent row kept", len(events("ts < datetime('now', '-5 days')")) == 1)
p = os.path.join(ARCHIVE, "events-2026-01.jsonl.gz")
import gzip
got = [json.loads(l) for l in gzip.open(p, "rt")] if os.path.exists(p) else []
check("…and is in archive/events-2026-01.jsonl.gz", got and got[0]["name"] == "find" and "old" in got[0]["detail"], p)

section("VISITS")
v = Client()
v.get("/")
vid = [c.value for c in v.jar if c.name == "gk_vid"]
check("visitor cookie set (HttpOnly id)", vid and len(vid[0]) >= 16, vid)
v.get("/")
rows = events("kind='view' AND visitor = ?", (vid[0],))
check("two page views, same visitor", len(rows) == 2 and rows[0]["path"] == "/" and rows[0]["ui"] == "resident", rows)
check("IP stored only as a hash", rows and rows[0]["ip_hash"] and "127.0.0.1" not in json.dumps(rows))

section("SEARCHES: exactly what was typed + results shown")
db_exec("INSERT INTO houses (number, owner_name, phone, floor) VALUES ('633', 'Log Owner', '+919810000633', 'ground')")
db_exec("INSERT INTO vehicles (house_id, plate) SELECT MAX(id), 'HR26AB1234' FROM houses")
v.get("/api/find?by=vehicle&q=Ab%201234")
r = events("kind='search' AND name='find'")[-1]
check("typed text kept as typed", r["d"].get("q") == "Ab 1234", r["d"])
check("result names/phones/plates kept", "Log Owner" in r["detail"] and "+919810000633" in r["detail"] and r["d"].get("n") == 1, r["d"])
v.get("/api/find?by=vehicle&q=5555")
r = events("kind='search' AND name='find'")[-1]
check("not-found search logged with n=0", r["d"].get("q") == "5555" and r["d"].get("n") == 0, r["d"])
v.get("/api/find?by=house&q=633")
r = events("kind='search' AND name='find'")[-1]
check("house search logged", r["d"].get("by") == "house" and "Log Owner" in r["detail"], r["d"])
v.get("/api/find?by=vehicle&q=12")
r = events("kind='search' AND name='find'")[-1]
check("too-short typing marked short", r["d"].get("short") is True, r["d"])
v.get("/old?q=1234")
check("old Find page search logged", any(e["name"] == "find_old" for e in events("kind='search'")))

section("CLICKS (beacon)")
check("known click → 204", beacon(v, {"name": "call", "plate": "HR26AB1234", "house": "633"}) == 204)
r = events("kind='click'")[-1]
check("click stored with plate/house", r["name"] == "call" and r["d"] == {"plate": "HR26AB1234", "house": "633"}, r)
n = len(events("kind='click'"))
beacon(v, {"name": "drop_table", "plate": "x"})
check("unknown click name ignored", len(events("kind='click'")) == n)
beacon(v, {"name": "whatsapp", "plate": "A" * 500, "evil": "x"})
r = events("kind='click'")[-1]
check("values cut to 60 chars, unknown keys dropped", len(r["d"]["plate"]) == 60 and "evil" not in r["d"], r["d"])
st, body, _, _ = v.req("POST", "/api/event", form={"name": "call"})
check("form-encoded junk → 204, nothing stored", st == 204 and len(events("kind='click'")) == n + 1)

section("SIGN-IN + PROFILE")
r_ = Client()
r_.post("/me/get-pin", {"phone": "9810000700", "action": "send"})
code = re.search(r"\d{6}", phone_sends()).group(0)
r_.post("/me/get-pin", {"phone": "9810000700", "action": "verify", "code": "000000" if code != "000000" else "111111"})
r_.post("/me/get-pin", {"phone": "9810000700", "action": "verify", "code": code})
r_.post("/me/set-pin", {"pin": "4826", "pin2": "4826"})
names = [e["name"] for e in events("kind='auth'")]
check("code sent / wrong / ok / pin set logged", all(n in names for n in ("code_sent", "code_wrong", "code_ok", "pin_set")), names)
check("SMS code itself never logged", code not in json.dumps(events()))
check("PIN never logged", "4826" not in json.dumps(events()))
r_.post("/me/setup", {"owner_name": "Neha Log", "number": "701", "floor": "second", "plate": "HR26NL7001"})
r_.post("/me/vehicles", {"plate": "DL5SN7002"})
r_.post("/me/vehicles", {"plate": "HR26AB1234"})
r_.post("/me/details", {"owner_name": "Neha L", "number": "701", "floor": "second"})
pe = events("kind='profile'")
check("profile_created / vehicle_added / plate_taken / details_changed",
      [e["name"] for e in pe] == ["profile_created", "vehicle_added", "plate_taken", "details_changed"], [e["name"] for e in pe])
check("name change keeps before → after", "Neha Log" in pe[-1]["detail"] and "Neha L" in pe[-1]["detail"], pe[-1]["d"])
check("events carry the resident's phone", pe[0]["resident"] == "+919810000700", pe[0]["resident"])
c = sqlite3.connect(DB)
vid2 = c.execute("SELECT id FROM vehicles WHERE plate='DL5SN7002'").fetchone()[0]
c.close()
r_.post(f"/me/vehicles/{vid2}/remove", {})
check("vehicle_removed logged with plate", events("name='vehicle_removed'")[-1]["d"].get("plate") == "DL5SN7002")
r_.post("/me/logout", {})
x = Client()
x.post("/me/login", {"phone": "9810000700", "pin": "0000"})
x.post("/me/login", {"phone": "9810000700", "pin": "4826"})
names = [e["name"] for e in events("kind='auth'")]
check("wrong PIN, login, logout logged", all(n in names for n in ("login_wrong_pin", "login", "logout")), names)

section("ADMIN USAGE PAGE")
st, _, loc, _ = Client().get("/admin/usage", follow=False)
check("usage page needs admin", st in (301, 302) and "/admin/login" in loc, (st, loc))
gd = Client()
gd.post("/g/login", {"password": "guard"})
st, _, loc, _ = gd.get("/admin/usage", follow=False)
check("guard can't see usage", st in (301, 302, 403), st)
st, _, _, _ = gd.get("/admin/usage.csv", follow=False)
check("guard can't download CSV", st in (301, 302, 403), st)
a = Client()
a.post("/admin/login", {"password": "admin"})
names = [e["name"] for e in events("kind='auth'")]
check("staff sign-in logged", "staff_login" in names, names)
st, body, _, _ = a.get("/admin/usage")
check("usage page opens", st == 200 and "Who has signed up" in body, st)
check("sign-ups list shows the new resident + profile + last login",
      "98100 00700" in body or "9810000700" in body or "+91 98100" in body, "phone missing")
check("…with house · name", "701" in body and "Neha L" in body)
check("not-found query 5555 listed", "<code>5555</code>" in body)
check("profile change details shown", "details_changed" in body)
st, body, _, _ = a.get("/admin/usage?kind=click")
rec = body.split("Recent activity")[-1]
check("filter: clicks only", st == 200 and "<td>whatsapp</td>" in rec and "details_changed" not in rec)
st, body, _, _ = a.get("/admin/usage?kind=view")
check("filter: page views", st == 200 and "<td>view</td>" in body)
st, body, _, _ = a.get("/admin/usage.csv")
check("CSV download", st == 200 and body.startswith("id,") and "5555" in body, body[:80])
st, body, _, _ = a.get("/admin/usage/archive/events-2026-01.jsonl.gz")
check("archive file downloads", st == 200)
for bad in ("..%2Fgatekeeping.db", "events-2026-01.jsonl.gz%2F..%2F..%2Fx", "notes.txt"):
    st, _, _, _ = a.get("/admin/usage/archive/" + bad)
    check(f"archive path {bad!r} refused", st == 404, st)
st, body, _, _ = a.get("/admin")
check("admin page links to Usage + says what's kept", "/admin/usage" in body and "Usage log" in body)

section("ERRORS DON'T BREAK THE PAGE")
os.chmod(DB, 0o644)
st, body, _, _ = Client().get("/")
check("home still fine after all of this", st == 200)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
