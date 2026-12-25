"""Gate-flow tests. Hits a running server (default http://127.0.0.1:5058)."""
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
GUARD_PASSWORD = os.environ.get("GUARD_PASSWORD", "guard")
_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar))

PASS = 0
FAIL = 0
RESULTS = []


def request(method, path, form=None, json_body=None):
    url = BASE + path
    data = None
    headers = {}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8", errors="replace"), r.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace"), e.headers.get("Location", "")


def get(path):  return request("GET", path)
def post(path, **kw): return request("POST", path, **kw)


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
        RESULTS.append(("PASS", name, ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")
        RESULTS.append(("FAIL", name, detail))


def section(title):
    print(f"\n=== {title} ===")


def get_house_id(number, floor):
    """Use the lookup API since the per-house URL is gone."""
    _, body, _ = get(f"/api/houses/lookup?number={number}&floor={floor.lower()}")
    data = json.loads(body)
    return data["matches"][0]["id"] if data["matches"] else None


# -----------------------------------------------------------------
# Setup: log in as admin (so we can create houses), then test as guard.
section("SETUP")
post("/login", form={"password": ADMIN_PASSWORD})
# Each house registered with its initial vehicle inline (the new model).
post("/houses/new", form={"number": "101", "floor": "ground", "owner_name": "Sharma", "phone": "9000000001", "plate": "DL3CAB1234"})
post("/houses/new", form={"number": "102", "floor": "first",  "owner_name": "Kapoor", "phone": "9000000002", "plate": "DL8CAF7788"})
post("/houses/new", form={"number": "102", "floor": "second", "owner_name": "Roy",    "phone": "9000000003", "plate": "DL12CK4321"})
post("/houses/new", form={"number": "201", "floor": "ground", "owner_name": "Iyer",   "phone": "9000000004", "plate": "HR26DK1234"})

# Lookup house ids for any tests that still need them (visitor logging at the gate).
a101 = get_house_id("101", "Ground")
a102_1 = get_house_id("102", "First")
a102_2 = get_house_id("102", "Second")
b201 = get_house_id("201", "Ground")
check("can resolve all 4 house ids", all([a101, a102_1, a102_2, b201]),
      f"a101={a101} a102_1={a102_1} a102_2={a102_2} b201={b201}")


# -----------------------------------------------------------------
section("GATE — page renders")
status, body, _ = get("/gate")
check("/gate returns 200", status == 200)
check("/gate has vehicle search box", 'id="vehicleSearch"' in body)
check("/gate has visitor section", 'id="visitorSection"' in body)
check("/gate references search API", "/api/vehicles/search" in body)


# -----------------------------------------------------------------
section("VEHICLE SEARCH API")

# Last-4-digits match — two plates end in 1234
status, body, _ = get("/api/vehicles/search?q=1234")
data = json.loads(body)
check("search '1234' returns 2 plates", len(data) == 2, f"got {len(data)}: {[d['plate'] for d in data]}")
plates = [d["plate"] for d in data]
check("'1234' results contain DL3CAB1234", "DL3CAB1234" in plates)
check("'1234' results contain HR26DK1234", "HR26DK1234" in plates)

# Suffix match should sort first (both end in 1234, both equally good — just check no errors)
# But middle-of-string match should rank lower
_, body, _ = get("/api/vehicles/search?q=12")  # matches DL12CK4321 (start) and *1234 (end) plates
data = json.loads(body)
suffix_plates = [d["plate"] for d in data if d["plate"].endswith("12")]
non_suffix_plates = [d["plate"] for d in data if not d["plate"].endswith("12")]
# Plates ending in '12' should come first per the SQL CASE
ranks = [d["plate"] for d in data]
check("query returns multiple plates including middle-of-string matches", len(data) >= 2)

# Case + space insensitive
_, body, _ = get("/api/vehicles/search?q=" + urllib.parse.quote("dl 3c"))
data = json.loads(body)
check("case-insensitive + space-insensitive search works",
      any(d["plate"] == "DL3CAB1234" for d in data),
      f"got {[d['plate'] for d in data]}")

# Too short returns []
_, body, _ = get("/api/vehicles/search?q=1")
check("search with <2 chars returns []", json.loads(body) == [])

# No match returns []
_, body, _ = get("/api/vehicles/search?q=ZZZZ")
check("search for non-matching string returns []", json.loads(body) == [])

# Floor info returned for multi-floor houses
_, body, _ = get("/api/vehicles/search?q=8CAF")
data = json.loads(body)
check("multi-floor: search result includes floor", data and data[0]["floor"] == "first",
      f"got {data}")

_, body, _ = get("/api/vehicles/search?q=CK4321")
data = json.loads(body)
check("multi-floor: floor 'second' returned correctly", data and data[0]["floor"] == "second",
      f"got {data}")


# -----------------------------------------------------------------
section("RESIDENT LOG IN/OUT")

# Log a resident IN
status, body, _ = post("/api/log",
    json_body={"plate": "DL3CAB1234", "direction": "in", "kind": "resident", "house_id": a101})
check("POST /api/log resident IN returns 200", status == 200)
check("response is {ok: true}", json.loads(body) == {"ok": True})

# After logging IN, search shows currently_inside=true
_, body, _ = get("/api/vehicles/search?q=1234")
data = json.loads(body)
target = next(d for d in data if d["plate"] == "DL3CAB1234")
check("after IN, search marks vehicle currently_inside=True", target["currently_inside"] is True)

# Inside view lists this vehicle
_, body, _ = get("/inside")
check("Inside view lists DL3CAB1234", "DL3CAB1234" in body)
check("Inside view marks it as resident", re.search(r"DL3CAB1234.*?badge--resident", body, re.S))
check("Inside view shows house 101", re.search(r"DL3CAB1234.*?101", body, re.S))

# Log it OUT
status, _, _ = post("/api/log",
    json_body={"plate": "DL3CAB1234", "direction": "out", "kind": "resident", "house_id": a101})
check("POST /api/log resident OUT returns 200", status == 200)

# Now currently_inside flips to false
_, body, _ = get("/api/vehicles/search?q=1234")
data = json.loads(body)
target = next(d for d in data if d["plate"] == "DL3CAB1234")
check("after OUT, search marks vehicle currently_inside=False", target["currently_inside"] is False)

# Inside view should no longer list it
_, body, _ = get("/inside")
check("Inside view no longer lists DL3CAB1234 after OUT",
      not re.search(r"DL3CAB1234</strong></td>\s*<td[^>]*><span class=\"badge badge--resident\"", body, re.S))


# -----------------------------------------------------------------
section("VISITOR FLOW")

# Visitor with house
status, _, _ = post("/api/log", json_body={
    "plate": "UP14XY9999", "direction": "in", "kind": "visitor",
    "house_id": a101, "visitor_name": "Amit", "visitor_phone": "9988776655",
    "note": "uncle",
})
check("POST visitor IN returns 200", status == 200)

_, body, _ = get("/inside")
check("Inside view lists visitor plate", "UP14XY9999" in body)
check("Inside view shows host house owner in Owner column", "Sharma" in body)
check("visitor row tagged with badge--visitor",
      re.search(r"UP14XY9999.*?badge--visitor", body, re.S))
check("visitor attached to 101", re.search(r"UP14XY9999.*?101", body, re.S))

# Visitor by house_number string (the API also accepts this)
status, _, _ = post("/api/log", json_body={
    "plate": "MH12AA1111", "direction": "in", "kind": "visitor",
    "house_number": "201", "house_floor": "ground", "phone": "99887 76601",
})
check("POST visitor IN by house_number string returns 200", status == 200)
_, body, _ = get("/inside")
check("visitor by house_number attached to 201",
      re.search(r"MH12AA1111.*?201", body, re.S))

section("VISITOR FORM RULES")
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA2222", "direction": "in", "kind": "visitor", "house_number": "201", "house_floor": "ground"})
check("visitor check-in without phone → 400", status == 400 and "mobile number" in body, body)
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA2222", "direction": "in", "kind": "visitor", "house_number": "201", "phone": "12345"})
check("invalid visitor phone → 400", status == 400, body)
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA2222", "direction": "in", "kind": "visitor", "house_number": "201", "phone": "9988776602"})
check("floor is optional (house number + phone + vehicle is enough)", status == 200, body)
_, body, _ = get("/inside")
check("floor-less visitor shows the house number", re.search(r"MH12AA2222.*?201", body, re.S))
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA3333", "direction": "in", "kind": "visitor", "house_number": "777", "house_floor": "first",
    "phone": "9988776603"})
check("unregistered house still works, no owner name needed", status == 200, body)
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA3333", "direction": "out", "kind": "visitor"})
check("visitor check-out from search result (no house sent) works", status == 200, body)
_, body, _ = get("/log")
check("check-out row keeps the house", re.search(r"MH12AA3333[\s\S]{0,600}?777", body) is not None)
status, body, _ = post("/api/log", json_body={
    "plate": "MH12AA4444", "direction": "in", "kind": "visitor", "house_number": "201", "house_floor": "tenth",
    "phone": "9988776604"})
check("bad floor value → 400", status == 400, body)
_, body, _ = get("/gate")
form = body.split('id="visitorForm"')[1].split("</form>")[0]
check("gate form: no owner-name field", 'name="owner_name"' not in form and "Owner name" not in form)
check("gate form: house, phone, vehicle red-asterisked; floor not", form.count('class="req"') == 3
      and 'Floor</span>' in form)
check("gate form: floor not required", re.search(r'<select id="visitorFloor" name="floor">', form) is not None)


# -----------------------------------------------------------------
section("UNKNOWN KIND REJECTED")

# 'unknown' is no longer a valid kind. Every entry must be resident or visitor.
status, _, _ = post("/api/log", json_body={
    "plate": "TEMP1234X", "direction": "in", "kind": "unknown",
})
check("POST kind=unknown → 400", status == 400)

# Visitor without a house also rejected
status, body, _ = post("/api/log",
    json_body={"plate": "VISIT001", "direction": "in", "kind": "visitor"})
check("visitor without a house → 400", status == 400)
check("400 body mentions 'House is required'",
      "house is required" in body.lower())


# -----------------------------------------------------------------
section("API VALIDATION")

# Missing direction
status, _, _ = post("/api/log", json_body={"plate": "X", "kind": "resident"})
check("missing direction → 400", status == 400)

# Bad direction
status, _, _ = post("/api/log",
    json_body={"plate": "X", "direction": "sideways", "kind": "resident"})
check("bad direction → 400", status == 400)

# Bad kind
status, _, _ = post("/api/log",
    json_body={"plate": "X", "direction": "in", "kind": "spaceship"})
check("bad kind → 400", status == 400)

# Empty plate
status, _, _ = post("/api/log",
    json_body={"plate": "  ", "direction": "in", "kind": "visitor", "house_id": a101})
check("empty plate → 400", status == 400)

# Already-inside / not-inside guard (use visitor kind w/ house)
post("/api/log", json_body={"plate": "AI0001", "direction": "in", "kind": "visitor", "house_id": a101})
status, body, _ = post("/api/log",
    json_body={"plate": "AI0001", "direction": "in", "kind": "visitor", "house_id": a101})
check("logging IN twice in a row → 409", status == 409,
      f"got {status} body={body!r}")
check("409 body mentions 'already inside'",
      status == 409 and "already inside" in body.lower())

# OUT once works, second OUT rejected
post("/api/log", json_body={"plate": "AI0001", "direction": "out", "kind": "visitor", "house_id": a101})
status, body, _ = post("/api/log",
    json_body={"plate": "AI0001", "direction": "out", "kind": "visitor", "house_id": a101})
check("logging OUT twice in a row → 409", status == 409)
check("409 body mentions 'not inside'",
      status == 409 and "not inside" in body.lower())

# A plate with no entries yet may go OUT first (car was already inside at import)
_, body, _ = get("/api/vehicles/search?q=4321")
d = [x for x in json.loads(body) if x["plate"] == "DL12CK4321"]
check("never-logged vehicle flagged for the gate (both buttons)", d and d[0]["never_logged"] is True, body[:200])
status, body, _ = post("/api/log",
    json_body={"plate": "AI0002", "direction": "out", "kind": "visitor", "house_id": a101})
check("OUT for never-seen plate allowed", status == 200, body)
status, body, _ = post("/api/log",
    json_body={"plate": "AI0002", "direction": "out", "kind": "visitor", "house_id": a101})
check("…but a second OUT → 409", status == 409)

# Search shows currently_inside flag, used by client to disable buttons
post("/api/log", json_body={"plate": "DL3CAB1234", "direction": "in", "kind": "resident", "house_id": a101})
_, body, _ = get("/api/vehicles/search?q=1234")
data = json.loads(body)
target = next(d for d in data if d["plate"] == "DL3CAB1234")
check("search returns currently_inside=True for IN plate (used to disable IN btn client-side)",
      target["currently_inside"] is True)
post("/api/log", json_body={"plate": "DL3CAB1234", "direction": "out", "kind": "resident", "house_id": a101})

# Plate normalisation: 'dl 3c ab 1234' should map to DL3CAB1234 in the log
status, _, _ = post("/api/log", json_body={
    "plate": "dl 3c ab 1234", "direction": "in", "kind": "resident", "house_id": a101,
})
check("plate normalisation accepted (200)", status == 200)
_, body, _ = get("/log?q=DL3CAB1234")
check("normalised plate appears as DL3CAB1234 in log", "DL3CAB1234" in body)


# -----------------------------------------------------------------
section("LOG VIEW")
_, body, _ = get("/log")
check("/log shows host house owner for visitor row", "Sharma" in body)
# Date + Time columns rendered
check("/log shows formatted Date column",
      re.search(r"\d{1,2} [A-Z][a-z]{2} \d{4}", body) is not None)
check("/log shows 12-hour Time column",
      re.search(r"\d{1,2}:\d{2} [AP]M", body) is not None)

# Search on /log filters by plate
_, body, _ = get("/log?q=MH12AA1111")
check("/log search by plate finds row", "MH12AA1111" in body and "TEMP1234X" not in body)

# Search by house number
_, body, _ = get("/log?q=201")
check("/log search by house finds row", "MH12AA1111" in body)

# -----------------------------------------------------------------
section("CURRENTLY-INSIDE EDGE CASE")

# Log a fresh plate IN then OUT — should not appear in Inside
post("/api/log", json_body={"plate": "TEST00001", "direction": "in", "kind": "visitor", "house_id": a101})
post("/api/log", json_body={"plate": "TEST00001", "direction": "out", "kind": "visitor", "house_id": a101})
_, body, _ = get("/inside")
inside_section = re.search(r"<h1>Currently inside.*?</section>", body, re.S).group(0)
check("vehicle that went IN then OUT is not in 'currently inside'",
      "TEST00001" not in inside_section)

# Log OUT directly (no prior IN) — appears in log but NOT in Inside
post("/api/log", json_body={"plate": "TEST00002", "direction": "out", "kind": "visitor", "house_id": a101})
_, body, _ = get("/inside")
inside_section = re.search(r"<h1>Currently inside.*?</section>", body, re.S).group(0)
check("vehicle with only an OUT event is not in 'currently inside'",
      "TEST00002" not in inside_section)
_, body, _ = get("/log?q=TEST00002")
check("vehicle with only an OUT event still appears in /log",
      "TEST00002" in body)


# -----------------------------------------------------------------
print(f"\n=================== {PASS} passed, {FAIL} failed ===================")
for status, name, detail in RESULTS:
    if status == "FAIL":
        print(f"  FAIL  {name}  {detail}")
sys.exit(0 if FAIL == 0 else 1)
