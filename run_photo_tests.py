"""Gate photo check-in: photo + house number, plate read by (fake) Gemini.

Needs a fresh server started with:
  GK_GEMINI_API_KEY=test-gemini-key GK_GEMINI_URL=http://127.0.0.1:5997 GK_PHOTOS_DIR=/tmp/gk_photos
"""
import base64
import http.cookiejar
import http.server
import json
import os
import re
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = os.environ.get("GK_BASE", "http://127.0.0.1:5058")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
GUARD_PASSWORD = os.environ.get("GUARD_PASSWORD", "guard")
DB = os.environ.get("GK_DB", "/tmp/gk_test.db")
PHOTOS = os.environ.get("GK_PHOTOS_DIR", "/tmp/gk_photos")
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


def db_exec(sql, args=()):
    c = sqlite3.connect(DB)
    cur = c.execute(sql, args)
    c.commit()
    rows = cur.fetchall()
    c.close()
    return rows


# ---- fake Gemini: the "photo" carries a marker saying what to answer ----
CALLS = []


class FakeGemini(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = self.path.split("/models/")[1].split(":")[0]
        img = base64.b64decode(body["contents"][0]["parts"][0]["inline_data"]["data"])
        CALLS.append({"model": model, "key": self.headers.get("x-goog-api-key"), "body": json.dumps(body)})
        m = re.search(rb"SAY:([^;]*);", img)
        say = (m.group(1).decode() if m else "NONE")
        if say == "ERRALL" or (say.startswith("LITE429:") and model.endswith("lite")):
            self.send_response(429 if "429" in say else 500)
            self.end_headers()
            return
        if say.startswith("LITE429:"):
            say = say.split(":", 1)[1]
        out = json.dumps({"candidates": [{"content": {"parts": [{"text": say}]}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 5997), FakeGemini)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def jpeg(say):
    return b"\xff\xd8\xff\xe0" + f"SAY:{say};".encode() + os.urandom(64)


def upload(c, photo, house, last4="1111", follow=True):
    boundary = uuid.uuid4().hex
    parts = []
    if last4 is not None:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="last4"\r\n\r\n{last4}\r\n'.encode())
    if house is not None:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="house_number"\r\n\r\n{house}\r\n'.encode())
    if photo is not None:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="p.jpg"\r\n'
                     f'Content-Type: image/jpeg\r\n\r\n'.encode() + photo + b"\r\n")
    data = b"".join(parts) + f"--{boundary}--\r\n".encode()
    r = urllib.request.Request(BASE + "/api/checkin-photo", data=data, method="POST")
    r.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with (c.follow if follow else c.bare).open(r, timeout=20) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except urllib.error.URLError:
        return 413, "connection closed by server (too big)"


def j(body):
    try:
        return json.loads(body)
    except Exception:
        return {}


db_exec("DELETE FROM staff_login_failures")
guard = Client(); guard.post("/g/login", {"password": GUARD_PASSWORD})
admin = Client(); admin.post("/admin/login", {"password": ADMIN_PASSWORD})

section("WHO CAN UPLOAD")
st, _ = upload(Client(), jpeg("HR26AB1111"), "629", follow=False)
check("anonymous upload refused", st in (301, 302, 401, 403), st)
check("refused upload saved nothing", not db_exec("SELECT id FROM movements"))

section("CHECKS")
st, body = upload(guard, jpeg("HR26AB1111"), "629", last4=None)
check("no last 4 digits → 400", st == 400 and "last 4 digits" in body, body)
st, body = upload(guard, jpeg("HR26AB1111"), "629", last4="11a1")
check("last 4 must be 4 digits → 400", st == 400, body)
st, body = upload(guard, jpeg("HR26AB1111"), None)
check("no house number → 400", st == 400 and "house number" in body.lower(), body)
st, body = upload(guard, jpeg("HR26AB1111"), "50")
check("house outside 100–999 → 400", st == 400, body)
st, body = upload(guard, None, "629")
check("no photo → 400", st == 400 and "photo" in body.lower(), body)
st, body = upload(guard, b"GIF89a not a jpeg", "629")
check("not a photo → 400", st == 400 and "isn't a photo" in body, body)
st, body = upload(guard, b"\xff\xd8\xff" + b"x" * (7 * 1024 * 1024), "629")
check("huge upload refused", st in (400, 413), st)

section("PLATE READ")
CALLS.clear()
st, body = upload(guard, jpeg("hr 26 ab-1111"), "629")
r = j(body)
check("check-in saved, plate read + tidied", st == 200 and r.get("read") and r.get("plate") == "HR26AB1111", body)
check("Flash-Lite asked first", CALLS and CALLS[0]["model"] == "gemini-3.5-flash-lite", CALLS[:1])
check("API key sent in header", CALLS and CALLS[0]["key"] == "test-gemini-key")
check("only the photo goes to Gemini (no house number)", CALLS and "629" not in CALLS[0]["body"].replace(base64.b64encode(b"").decode(), ""))
mid = r.get("id")
row = db_exec("SELECT plate, kind, visitor_house, photo, plate_read, direction FROM movements WHERE id = ?", (mid,))[0]
check("stored as visitor for house 629", row[0] == "HR26AB1111" and row[1] == "visitor" and row[2] == "629" and row[5] == "in", row)
check("photo file on disk, outside static/", row[3] and os.path.isfile(os.path.join(PHOTOS, row[3])), row[3])
_, body, _, _ = guard.get("/api/recent-movements?limit=5")
rec = j(body)
check("recent activity shows plate + photo link", rec and rec[0]["plate"] == "HR26AB1111" and rec[0]["photo"], rec[:1])
with guard.follow.open(BASE + f"/movements/{mid}/photo", timeout=10) as resp:
    st, img, ctype = resp.status, resp.read(), resp.headers.get("Content-Type")
check("guard can open the photo (same bytes, image/jpeg)",
      st == 200 and img == open(os.path.join(PHOTOS, row[3]), "rb").read() and ctype == "image/jpeg", ctype)
st, _, _, _ = Client().get(f"/movements/{mid}/photo", follow=False)
check("anonymous can't open the photo", st in (301, 302, 401, 403), st)
res = Client()
db_exec("INSERT OR IGNORE INTO residents (phone, pin_hash, pin_version, failed_attempts, created_at) VALUES ('+919810000901', 'x', 'v', 0, '2026-01-01')")
st, _, _, _ = res.get(f"/movements/{mid}/photo", follow=False)
check("resident (not staff) can't open the photo", st in (301, 302, 401, 403), st)
st, _, _, _ = guard.get("/movements/999999/photo", follow=False)
check("unknown photo → 404", st == 404, st)
st, body = upload(guard, jpeg("HR26AB1111"), "629")
check("same car again within 2 min → 409", st == 409 and "already checked in" in body, body)
_, body, _, _ = Client().get("/old?q=HR26AB1111")
check("Find shows the photo-read visitor car", "HR26AB1111" in body and "629" in body)

section("NOT READ")
st, body = upload(guard, jpeg("NONE"), "640", last4="4589")
r = j(body)
check("unreadable plate: saved with the guard's 4 digits", st == 200 and r.get("read") is False and
      r.get("plate") == "4589" and str(r.get("house")) == "640", body)
nid = r.get("id")
_, body, _, _ = guard.get("/api/recent-movements?limit=5")
check("recent shows the 4 digits, flagged not read", j(body)[0]["plate"] == "4589" and j(body)[0]["read"] is False)
_, body, _, _ = Client().get("/old?q=4589")
check("Find '4589' finds the guard's entry", "4589" in body and "640" in body)
_, body, _, _ = admin.get("/log?kind=unread")
check("admin Log 'Number not read' filter lists it", "full number not read" in body and f"/admin/movements/{nid}/plate" in body)
st, _, _, _ = guard.post(f"/admin/movements/{nid}/plate", {"plate": "DL1CAA0001"}, follow=False)
check("guard can't fix plates (admin only)", st in (301, 302, 401, 403) and
      db_exec("SELECT plate FROM movements WHERE id = ?", (nid,))[0][0] == "4589", st)
_, body, _, _ = admin.post(f"/admin/movements/{nid}/plate", {"plate": "dl1c aa 4589"})
check("admin types the number from the photo", db_exec("SELECT plate, plate_read FROM movements WHERE id = ?", (nid,))[0] == ("DL1CAA4589", None))
st, body = upload(guard, jpeg("MH12ZZ9999"), "646", last4="1357")
check("Gemini reads a different number than the guard typed → guard's 4 digits win, flagged",
      j(body).get("plate") == "1357" and j(body).get("read") is False, body)
_, body, _, _ = admin.get("/log?kind=unread")
check("fixed entry leaves the 'not read' list", f"/admin/movements/{nid}/plate" not in body)

section("FALLBACKS")
CALLS.clear()
st, body = upload(guard, jpeg("LITE429:UP16XY4242"), "641", last4="4242")
check("Flash-Lite out of quota → 3.8 Flash reads it", st == 200 and j(body).get("plate") == "UP16XY4242" and
      [c["model"] for c in CALLS] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"], [c["model"] for c in CALLS])
st, body = upload(guard, jpeg("ERRALL"), "642", last4="2468")
check("both models down → still saved with the 4 digits", st == 200 and j(body).get("read") is False and j(body).get("plate") == "2468", body)
st, body = upload(guard, jpeg("<img src=x onerror=alert(1)>"), "643", last4="1001")
check("Gemini's reply can't inject HTML (letters/digits only)", "<" not in j(body).get("plate", "") and st == 200, body)
st, body = upload(guard, jpeg("Sorry, I can't see a plate"), "644", last4="1002")
check("a chatty reply without digits counts as not read", j(body).get("read") is False, body)

section("RESIDENT CAR WITHOUT STICKER")
db_exec("INSERT INTO houses (number, owner_name, phone, floor) VALUES ('655', 'Photo Owner', '+919810000655', NULL)")
hid = db_exec("SELECT MAX(id) FROM houses")[0][0]
db_exec("INSERT INTO vehicles (house_id, plate) VALUES (?, 'HR26PH6550')", (hid,))
st, body = upload(guard, jpeg("HR26PH6550"), "655", last4="6550")
row = db_exec("SELECT kind, house_id FROM movements WHERE id = ?", (j(body).get("id"),))[0]
check("registered plate → linked to its owner as resident", row == ("resident", hid), row)

section("OLD PHOTOS DELETED AFTER 30 DAYS")
os.makedirs(os.path.join(PHOTOS, "2026-10"), exist_ok=True)
old = "2026-10/old-test.jpg"
open(os.path.join(PHOTOS, old), "wb").write(jpeg("x"))
db_exec("INSERT INTO movements (plate, kind, direction, ts, photo, plate_read) VALUES "
        "('OLD1', 'visitor', 'in', datetime('now', '+330 minutes', '-31 days'), ?, 1)", (old,))
upload(guard, jpeg("HR26NE7777"), "645", last4="7777")
check("31-day-old photo file removed", not os.path.exists(os.path.join(PHOTOS, old)))
check("…and unlinked from its entry", db_exec("SELECT photo FROM movements WHERE plate = 'OLD1'")[0][0] is None)

section("VISITOR ENTRIES DELETED AFTER 90 DAYS")
db_exec("INSERT INTO movements (plate, kind, direction, ts) VALUES ('OLDV91', 'visitor', 'in', datetime('now', '+330 minutes', '-91 days'))")
db_exec("INSERT INTO movements (plate, kind, direction, ts) VALUES ('OLDV89', 'visitor', 'in', datetime('now', '+330 minutes', '-89 days'))")
db_exec("INSERT INTO movements (plate, kind, direction, ts) VALUES ('OLDR91', 'resident', 'in', datetime('now', '+330 minutes', '-91 days'))")
admin.get("/admin")
left = {r[0] for r in db_exec("SELECT plate FROM movements WHERE plate LIKE 'OLD%'")}
check("91-day-old visitor entry deleted", "OLDV91" not in left, left)
check("89-day-old visitor entry kept", "OLDV89" in left, left)
check("old resident entry kept", "OLDR91" in left, left)
_, body, _, _ = admin.get("/admin")
check("admin page says what is kept", "Visitor entries: 90 days" in body)

section("GUARD APP /g: HOME + BLUE FIND")
st, _, loc, _ = Client().get("/g", follow=False)
check("anonymous /g → sign-in", st in (301, 302) and "/login" in loc, loc)
st, _, _, _ = Client().get("/api/guard/find?last4=6550", follow=False)
check("anonymous can't use guard find API", st in (301, 302, 401, 403), st)
gg = Client()
st, _, loc, _ = gg.post("/g/login", {"password": GUARD_PASSWORD}, follow=False)
check("guard sign-in lands on /g", st in (301, 302) and loc.endswith("/g"), loc)
check("guard stays signed in (cookie with expiry)", any(c.expires for c in gg.jar), [(c.name, c.expires) for c in gg.jar])
_, body, _, _ = gg.get("/g")
check("home has blue Find + green Entry and nothing else", "g-blue" in body and "g-green" in body and "topbar" not in body)
check("home links the install manifest", "/manifest.webmanifest" in body)
_, body, _, _ = gg.get("/g/find")
check("find page: 4 boxes + numpad", len(re.findall(r'class="g-box( next)?"', body)) == 4 and 'id="pad"' in body)
st, body, _, _ = gg.get("/api/guard/find?last4=65")
check("find API needs exactly 4 digits", st == 400)
_, body, _, _ = gg.get("/api/guard/find?last4=6550")
res = j(body)
check("4 digits → resident card with house, name, phone", res and res[0]["kind"] == "resident" and res[0]["house"] == "655"
      and res[0]["name"] == "Photo Owner" and res[0]["phone"] == "+919810000655", res)
check("resident not repeated as visitor", len([r for r in res if r["plate"] == "HR26PH6550"]) == 1, res)
_, body, _, _ = gg.get("/api/guard/find?last4=7777")
res = j(body)
check("visitor car → last entry's house, time and photo", res and res[0]["kind"] == "visitor" and res[0]["house"] == "645"
      and res[0]["when"] and res[0]["photo"], res)
_, body, _, _ = gg.get("/api/guard/find?last4=0000")
check("no match → empty list", j(body) == [])
_, body, _, _ = Client().get("/manifest.webmanifest")
m = j(body)
check("manifest opens /g full screen", m.get("start_url") == "/g" and m.get("display") == "standalone" and len(m.get("icons", [])) == 2)

print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
sys.exit(1 if FAIL else 0)
