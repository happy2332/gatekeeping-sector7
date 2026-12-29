import csv
import gzip
import time
import hashlib
import hmac
import json
import io
import os
import re
import secrets
import sqlite3
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import (
    Flask, Response, g, render_template, request, redirect, session,
    url_for, jsonify, flash, send_file, abort,
)
import base64
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_str():
    """Current wall time in IST, formatted to match SQLite's stored format."""
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def now_ist():
    """Naive datetime in IST wall time (no tz attached, matches stored format)."""
    return datetime.now(IST).replace(tzinfo=None)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("GK_DB") or os.path.join(APP_DIR, "gatekeeping.db")
# Number-plate photos from the gate. Next to the DB (on the Fly volume), never under static/.
PHOTOS_DIR = os.environ.get("GK_PHOTOS_DIR") or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "photos")
PHOTO_KEEP_DAYS = 30
VISITOR_KEEP_DAYS = 90                 # visitor gate entries are deleted after this; resident data stays
PHOTO_MAX_BYTES = 6 * 1024 * 1024      # the gate page shrinks photos to ~150 KB first
# Gemini reads the plate. Free tier (per the user's AI Studio page, 2026-12-27):
# 3.5 Flash-Lite 500/day + 15/min, 3.8 Flash 20/day as a backup. Unset key = no reading.
GEMINI_API_KEY = os.environ.get("GK_GEMINI_API_KEY", "")
GEMINI_URL = os.environ.get("GK_GEMINI_URL", "https://generativelanguage.googleapis.com/v1beta")
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("GK_SECRET") or secrets.token_hex(16)
app.config["MAX_CONTENT_LENGTH"] = PHOTO_MAX_BYTES + 64 * 1024
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
GUARD_PASSWORD = os.environ.get("GUARD_PASSWORD", "guard")

# Session cookie hardening. GK_COOKIE_SECURE=1 on Fly (HTTPS); left off for
# plain-http local dev so the cookie still works on 127.0.0.1.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("GK_COOKIE_SECURE", "").lower() in ("1", "true", "yes"),
)

# ---- Resident profiles: phone number + PIN ---------------------------------
# A profile is a phone number; it owns every house whose `phone` matches.
# Every sign-in is phone + PIN. Only to set a first PIN (or reset a forgotten
# one) does the resident prove the number is theirs: they tap "Send me a code"
# and a one-time code is SMSed *from the admin's Android phone* to that number.
# How it gets there: the site pings PHONE_WEBHOOK_URL (MacroDroid's
# "Webhook (URL)" trigger, carries no data); the macro then fetches the number
# (/hooks/outbox/next) and the message (/hooks/outbox/text) from the site with
# the X-Hook-Token secret and sends the SMS from the admin's SIM.
# PIN_REQUEST_NUMBER (digits with country code) is only shown as "the code
# comes from". All of this is kept out of the repo; unset = switched off.
PIN_REQUEST_NUMBER = re.sub(r"\D", "", os.environ.get("GK_PIN_REQUEST_NUMBER", ""))
PHONE_WEBHOOK_URL = os.environ.get("GK_PHONE_WEBHOOK_URL", "")
RESIDENT_SESSION_DAYS = 90
app.permanent_session_lifetime = timedelta(days=RESIDENT_SESSION_DAYS)
PIN_MAX_FAILS = 3                     # wrong PINs in a row → PIN must be reset by SMS code (no lock)
DEFAULT_PIN = "0000"                  # what the admin's "Reset PIN" sets; must be changed at next sign-in
STAFF_LOGIN_MAX_FAILS = 3             # wrong staff passwords per device (IP) per 24h → "contact the admin"
FIND_PARTIAL_MIN_DIGITS = 4           # partial Find needs at least the last 4 digits (stops listing everyone)
# Shown as "contact the admin" when someone is stuck. Fly secret, not in the repo.
ADMIN_CONTACT = re.sub(r"\D", "", os.environ.get("GK_ADMIN_CONTACT", "")) or PIN_REQUEST_NUMBER
OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5                  # wrong guesses before a code is burned
OTP_COOLDOWN_SECONDS = 60             # one code per number per minute
OTPS_PER_PHONE_PER_DAY = 3
OTPS_PER_IP_PER_DAY = 10
OTP_SMS_PER_DAY = 90                  # global cap on SMS sent from the admin's phone
OTP_CLAIM_SECONDS = 120               # a fetched-but-unconfirmed SMS can be fetched again after this
OTP_SET_PIN_WINDOW_MINUTES = 15       # after a correct code, this long to choose a PIN
# /hooks/outbox/* auth: X-Hook-Token header = this secret. Unset = endpoints off.
SMS_HOOK_SECRET = os.environ.get("GK_SMS_HOOK_SECRET", "")
CHECKIN_REPEAT_MINUTES = 2            # ignore a second check-in of the same plate this soon
SMS_HOOK_MAX_AGE_HOURS = 24           # ignore forwarded SMS older than this (replays)

# Feature flag: when False, the per-house "Hide phone from residents" toggle
# is hidden from forms and ignored on save, and every role sees every phone
# number. Flip to True (or set env var GK_PHONE_MASKING=1) to re-enable. The
# schema column phone_masked is preserved either way so the data isn't lost.
PHONE_MASKING_ENABLED = os.environ.get("GK_PHONE_MASKING", "").lower() in ("1", "true", "yes")

# House numbers are integers 100..999. Floors are one of a fixed list.
HOUSE_NUMBER_MIN = 100
HOUSE_NUMBER_MAX = 999
ALL_FLOORS = ("ground", "first", "second", "third", "fourth")
FLOOR_LABELS = {"ground": "Ground", "first": "First", "second": "Second",
                "third": "Third", "fourth": "Fourth"}


def validate_house_number(raw):
    s = (raw or "").strip()
    if not s.isdigit():
        return None
    n = int(s)
    return str(n) if HOUSE_NUMBER_MIN <= n <= HOUSE_NUMBER_MAX else None


def validate_floor(raw):
    s = (raw or "").strip().lower()
    return s if s in ALL_FLOORS else None


def normalize_phone(raw):
    """Indian mobile → '+91XXXXXXXXXX', else None. Accepts '98100 00512',
    '+91-98100-00512', '09810000512', '919810000512'."""
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) == 10 and d[0] in "6789":
        return "+91" + d
    return None


PHONE_ERROR = "Enter a valid 10-digit mobile number"


@app.template_filter("plate_html")
def filter_plate_html(plate):
    """'HR26AB1234' -> 'HR 26 AB <b>1234</b>' (same as the new search cards)."""
    p = plate or ""
    m = re.fullmatch(r"([A-Z]{2})(\d{1,2})([A-Z]{0,3})(\d{1,4})", p)
    s = " ".join(x for x in m.groups() if x) if m else p
    m = re.fullmatch(r"(.*?)(\d{1,4})", s)
    return Markup(f"{escape(m.group(1))}<b>{escape(m.group(2))}</b>") if m else escape(s)


@app.template_filter("phone_masked")
def filter_phone_masked(value):
    """'+919810000513' -> '+91 98••• ••513' (enough to recognise, not to call)."""
    v = re.sub(r"\D", "", value or "")[-10:]
    return f"+91 {v[:2]}••• ••{v[-3:]}" if len(v) == 10 else ""


@app.template_filter("phone")
def filter_phone(value):
    """'+919810000512' → '+91 98100 00512'; anything else unchanged."""
    v = value or ""
    if re.fullmatch(r"\+91\d{10}", v):
        return f"+91 {v[3:8]} {v[8:]}"
    return v


def current_role():
    return session.get("role", "resident")


def role_at_least(min_role):
    rank = {"resident": 0, "guard": 1, "admin": 2}
    return rank.get(current_role(), 0) >= rank[min_role]


def guard_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not role_at_least("guard"):
            return redirect(url_for("guard_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not role_at_least("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
       "form-action 'self'; object-src 'none'")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")  # camera: gate page
    if app.config.get("SESSION_COOKIE_SECURE"):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


# ---- Usage log ---------------------------------------------------------------------
# Events are collected in g.events during a request and written after it (see
# _flush_events), so logging can never break a page or commit half a change.
EVENT_KEEP_DAYS = 90
ARCHIVE_DIR = os.environ.get("GK_ARCHIVE_DIR") or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "archive")
VISITOR_COOKIE = "gk_vid"
SLOW_REQUEST_MS = 2000
# What the pages may report from the browser (anything else is ignored).
CLIENT_EVENTS = {"call", "whatsapp", "ask_group_photo", "ask_group_text", "send_group", "send_group_fallback",
                 "install_shown", "install_save", "install_dismiss", "abc", "tab", "profile_click",
                 "guard_call", "photo_open"}
CLIENT_EVENTS_PER_HOUR = 300
_last_prune = {"day": None}


def _ui_of(path):
    if path.startswith("/old"):
        return "old"
    if path.startswith(("/g/", "/gate", "/api/guard", "/api/checkin-photo", "/movements")) or path == "/g":
        return "guard"
    if path.startswith(("/admin", "/log", "/vehicles", "/houses", "/inside", "/hooks")):
        return "admin"
    return "resident"


def _device(ua):
    ua = ua or ""
    device = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua
              else "Windows" if "Windows" in ua else "Mac" if "Macintosh" in ua else "Linux" if "Linux" in ua
              else "other")
    browser = ("Samsung" if "SamsungBrowser" in ua else "Edge" if "Edg/" in ua else "Firefox" if "Firefox" in ua
               else "Chrome" if ("Chrome" in ua or "CriOS" in ua) else "Safari" if "Safari" in ua else "other")
    if "; wv)" in ua:
        browser += " (in-app)"     # e.g. a link opened inside WhatsApp
    return device, browser


def log_event(kind, name, /, **detail):
    """Queue one usage event for this request (written after the response)."""
    try:
        g.setdefault("events", []).append((now_ist_str(), kind, name, detail))
    except RuntimeError:          # outside a request (background thread): skip
        pass


@app.before_request
def _start_request():
    g.t0 = time.monotonic()
    g.visitor = request.cookies.get(VISITOR_COOKIE) or ""
    if not re.fullmatch(r"[0-9a-f]{16}", g.visitor):
        g.visitor, g.new_visitor = secrets.token_hex(8), True


@app.after_request
def _usage_after(resp):
    ms = int((time.monotonic() - g.get("t0", time.monotonic())) * 1000)
    if (request.method == "GET" and resp.status_code == 200 and resp.mimetype == "text/html"):
        log_event("view", "page", status=resp.status_code, ms=ms)
    if ms > SLOW_REQUEST_MS:
        log_event("problem", "slow", ms=ms, status=resp.status_code)
    if g.get("new_visitor"):
        resp.set_cookie(VISITOR_COOKIE, g.visitor, max_age=2 * 365 * 86400, httponly=True, samesite="Lax",
                        secure=bool(app.config.get("SESSION_COOKIE_SECURE")))
    return resp


@app.errorhandler(500)
def _server_error(e):
    orig = getattr(e, "original_exception", None) or e
    log_event("problem", "error", error=type(orig).__name__, message=str(orig)[:300])
    return "Something went wrong. Please try again.", 500


def _archive_old_events(db):
    """Once a day: copy events older than EVENT_KEEP_DAYS to archive/events-YYYY-MM.jsonl.gz,
    and only after the copy is safely on disk, delete them from the live table."""
    today = now_ist().strftime("%Y-%m-%d")
    if _last_prune["day"] == today:
        return
    _last_prune["day"] = today
    cutoff = _ts_plus(days=-EVENT_KEEP_DAYS)
    rows = db.execute("SELECT * FROM events WHERE ts < ? ORDER BY id", (cutoff,)).fetchall()
    if not rows:
        return
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    by_month = {}
    for r in rows:
        by_month.setdefault(r["ts"][:7], []).append(dict(r))
    for month, items in by_month.items():
        path = os.path.join(ARCHIVE_DIR, f"events-{month}.jsonl.gz")
        with gzip.open(path, "at", encoding="utf-8") as f:      # appending = a new gzip member; still one valid file
            for item in items:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    db.execute("DELETE FROM events WHERE ts < ? AND id <= ?", (cutoff, rows[-1]["id"]))


def _flush_events(exc):
    events = g.pop("events", None)
    if not events:
        return
    try:
        db = get_db()
        if exc is not None:
            db.rollback()          # the page failed: don't save its half-done work, only the log
        device, browser = _device(request.headers.get("User-Agent"))
        ref = request.referrer or ""
        ref = "" if ref.startswith(request.host_url) else ref[:200]
        common = (_ui_of(request.path), request.full_path.rstrip("?")[:300], g.get("visitor"),
                  current_resident_phone(), current_role(), device, browser,
                  1 if request.cookies.get("gk_sa") == "1" else 0, ref, _sha256("ip:" + client_ip())[:16])
        db.executemany(
            "INSERT INTO events (ts, kind, name, ui, path, visitor, resident, role, device, browser, standalone, "
            "referrer, ip_hash, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(ts, kind, name, *common, json.dumps(detail, ensure_ascii=False) if detail else None)
             for ts, kind, name, detail in events])
        _archive_old_events(db)
        db.commit()
    except Exception as e:      # the log must never take a page down
        app.logger.warning("usage log failed: %s", e)


def _result_rows(items):
    """What a search showed: plate(s), name, house, floor, phone (admin-only log)."""
    out = []
    for r in items:
        row = {k: r.get(k) for k in ("plate", "plates", "name", "house", "floor", "phone", "kind", "when") if r.get(k)}
        out.append(row)
    return out


@app.post("/api/event")
def api_event():
    """Clicks reported by the pages (Call, WhatsApp, Ask Group…). Only known names,
    short values, and at most CLIENT_EVENTS_PER_HOUR per device."""
    data = request.get_json(force=True, silent=True) or {}
    data = data if isinstance(data, dict) else {}
    name = str(data.get("name", ""))
    if name not in CLIENT_EVENTS:
        return "", 204
    recent = get_db().execute("SELECT COUNT(*) c FROM events WHERE kind = 'click' AND ip_hash = ? AND ts >= ?",
                              (_sha256("ip:" + client_ip())[:16], _ts_plus(hours=-1))).fetchone()["c"]
    if recent >= CLIENT_EVENTS_PER_HOUR:
        return "", 204
    detail = {k: str(data[k])[:60] for k in ("plate", "house", "q", "by", "to", "page") if data.get(k) is not None}
    log_event("click", name, **detail)
    return "", 204


@app.context_processor
def inject_role():
    role = current_role()
    return {
        "role": role,
        "is_resident": role == "resident",
        "is_guard": role_at_least("guard"),
        "is_admin": role_at_least("admin"),
        "resident_phone": current_resident_phone(),
        "admin_contact": filter_phone("+" + ADMIN_CONTACT) if len(ADMIN_CONTACT) == 12 else None,
        "admin_contact_tel": "+" + ADMIN_CONTACT if len(ADMIN_CONTACT) == 12 else None,
        "admin_contact_wa": ADMIN_CONTACT if len(ADMIN_CONTACT) == 12 else None,
        "old_ui": not _new_ui(),
    }


def role_home_url():
    """Where to send a user after a successful POST. Admin sees the vehicles
    list; guards land on the gate; residents go back to the search page."""
    if role_at_least("admin"):
        return url_for("vehicles_list")
    if role_at_least("guard"):
        return url_for("gate")
    return url_for("index")


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


@app.template_filter("as_date")
def filter_as_date(value):
    dt = _parse_ts(value)
    return dt.strftime("%d %b %Y") if dt else (value or "")


@app.template_filter("as_time12")
def filter_as_time12(value):
    dt = _parse_ts(value)
    if not dt:
        return value or ""
    return dt.strftime("%I:%M %p").lstrip("0")


@app.context_processor
def inject_house_constants():
    return {
        "house_number_min": HOUSE_NUMBER_MIN,
        "house_number_max": HOUSE_NUMBER_MAX,
        "all_floors": ALL_FLOORS,
        "floor_labels": FLOOR_LABELS,
    }


@app.context_processor
def inject_phone_helper():
    def phone_visible(house):
        if not PHONE_MASKING_ENABLED:
            return True
        try:
            masked = house["phone_masked"]
        except (KeyError, IndexError):
            masked = 0
        return not masked or role_at_least("guard")
    return {
        "phone_visible": phone_visible,
        "phone_masking_enabled": PHONE_MASKING_ENABLED,
    }


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_request
def _write_usage_log(exc):
    """Runs while the request is still readable (teardown_appcontext is too late)."""
    _flush_events(exc)


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _migrate_houses(db):
    """Older databases: floor was required and (number, floor) unique. Rebuild
    the table (same ids, so vehicles/movements keep pointing at it)."""
    sql = (db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='houses'").fetchone() or [""])[0]
    if not sql or "UNIQUE(number, floor)" not in sql:
        return
    db.execute("PRAGMA foreign_keys = OFF")
    db.executescript("""
        BEGIN;
        CREATE TABLE houses_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT NOT NULL CHECK(CAST(number AS INTEGER) BETWEEN 100 AND 999),
            owner_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            floor TEXT CHECK(floor IS NULL OR LOWER(floor) IN ('ground','first','second','third','fourth')),
            phone_masked INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO houses_new (id, number, owner_name, phone, floor, phone_masked)
            SELECT id, number, owner_name, phone, floor, phone_masked FROM houses;
        DROP TABLE houses;
        ALTER TABLE houses_new RENAME TO houses;
        COMMIT;
    """)
    db.execute("PRAGMA foreign_keys = ON")


def init_db():
    db = sqlite3.connect(DB_PATH)
    _migrate_houses(db)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS houses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT NOT NULL CHECK(CAST(number AS INTEGER) BETWEEN 100 AND 999),
            owner_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            floor TEXT CHECK(floor IS NULL OR LOWER(floor) IN ('ground','first','second','third','fourth')),
            phone_masked INTEGER NOT NULL DEFAULT 0
        );
        -- One row per resident profile (phone); several profiles can share a house.
        CREATE INDEX IF NOT EXISTS idx_houses_unit ON houses(number, floor);
        CREATE INDEX IF NOT EXISTS idx_houses_phone ON houses(phone);

        CREATE TABLE IF NOT EXISTS vehicles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            house_id INTEGER NOT NULL REFERENCES houses(id) ON DELETE CASCADE,
            plate TEXT NOT NULL,
            make_model TEXT,
            colour TEXT,
            UNIQUE(plate)
        );

        CREATE TABLE IF NOT EXISTS movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            house_id INTEGER REFERENCES houses(id),
            vehicle_id INTEGER REFERENCES vehicles(id),
            plate TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('resident', 'visitor', 'unknown')),
            direction TEXT NOT NULL CHECK(direction IN ('in', 'out')),
            visitor_name TEXT,
            visitor_phone TEXT,
            note TEXT,
            visitor_house TEXT,
            ts TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_movements_ts ON movements(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_movements_plate ON movements(plate);
        CREATE INDEX IF NOT EXISTS idx_vehicles_house ON vehicles(house_id);

        -- One row per resident profile (phone). Created when a PIN is first set.
        CREATE TABLE IF NOT EXISTS residents (
            phone TEXT PRIMARY KEY,            -- normalised '+91XXXXXXXXXX'
            pin_hash TEXT,                     -- werkzeug scrypt hash; NULL = no PIN
            pin_version TEXT,                  -- rotates on every PIN change → old sessions die
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until TEXT,
            created_at TEXT NOT NULL,
            pin_set_at TEXT
        );

        -- Legacy (request-code flow, no longer used). Kept so old rows stay readable.
        CREATE TABLE IF NOT EXISTS pin_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            code TEXT NOT NULL,
            token_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','used')),
            ip TEXT,
            created_at TEXT NOT NULL,
            decided_at TEXT,
            used_at TEXT
        );

        -- One-time codes for setting / resetting a PIN, issued by /hooks/sms.
        CREATE TABLE IF NOT EXISTS otp_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,               -- the SMS sender, normalised
            code_hash TEXT NOT NULL,           -- HMAC(secret key, phone:code)
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used_at TEXT                       -- set when used, burned or replaced
        );
        CREATE INDEX IF NOT EXISTS idx_otp_codes_phone ON otp_codes(phone, created_at);

        -- Every call to /hooks/sms, so the admin can see the phone is reaching us.
        -- Usage log (admin → Usage). Rows older than EVENT_KEEP_DAYS are first
        -- appended to archive/events-YYYY-MM.jsonl.gz, then deleted.
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,      -- view / search / click / auth / profile / guard / admin / problem
            name TEXT NOT NULL,      -- e.g. call, pin_set, vehicle_add, gemini_fail
            ui TEXT,                 -- resident / old / guard / admin
            path TEXT,
            visitor TEXT,            -- random id from the gk_vid cookie (anonymous)
            resident TEXT,           -- signed-in resident's phone, if any
            role TEXT,
            device TEXT, browser TEXT, standalone INTEGER, referrer TEXT,
            ip_hash TEXT,
            detail TEXT              -- JSON
        );
        CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
        CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, name);

        CREATE TABLE IF NOT EXISTS hook_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            result TEXT NOT NULL,
            sender_last4 TEXT,
            code TEXT
        );

        -- Wrong-PIN log for the 24-hour guess cap.
        CREATE TABLE IF NOT EXISTS pin_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            ts TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pin_failures_phone ON pin_failures(phone, ts);

        -- Wrong staff (guard/admin) passwords, per device IP, for the 3-tries rule.
        CREATE TABLE IF NOT EXISTS staff_login_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip TEXT NOT NULL,
            ts TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_staff_fail_ip ON staff_login_failures(ip, ts);
        """
    )
    # otp_codes columns for the phone-sends-the-SMS outbox.
    cols = {row[1] for row in db.execute("PRAGMA table_info(otp_codes)").fetchall()}
    for col in ("ip TEXT", "sms_text TEXT", "claimed_at TEXT", "sent_at TEXT"):
        if col.split()[0] not in cols:
            db.execute(f"ALTER TABLE otp_codes ADD COLUMN {col}")   # sms_text: cleared once sent
    # Normalise legacy house phones so they match resident profiles.
    for row in db.execute("SELECT id, phone FROM houses").fetchall():
        norm = normalize_phone(row[1])
        if norm and norm != row[1]:
            db.execute("UPDATE houses SET phone = ? WHERE id = ?", (norm, row[0]))
    # must_reset = 1 after 3 wrong PINs: the PIN stops working until a new one is
    # set with an SMS code. Already signed-in devices stay signed in.
    cols = {row[1] for row in db.execute("PRAGMA table_info(residents)").fetchall()}
    if "must_reset" not in cols:
        db.execute("ALTER TABLE residents ADD COLUMN must_reset INTEGER NOT NULL DEFAULT 0")
    # pin_default = 1 after the admin resets the PIN to DEFAULT_PIN: the next
    # sign-in goes straight to Change PIN.
    if "pin_default" not in cols:
        db.execute("ALTER TABLE residents ADD COLUMN pin_default INTEGER NOT NULL DEFAULT 0")
    # Backfill the visitor_house column on older databases.
    cols = {row[1] for row in db.execute("PRAGMA table_info(movements)").fetchall()}
    if "visitor_house" not in cols:
        db.execute("ALTER TABLE movements ADD COLUMN visitor_house TEXT")
    # photo: file name under PHOTOS_DIR (NULL once deleted after PHOTO_KEEP_DAYS).
    # plate_read: 1 = read from the photo, 0 = photo but number not read, NULL = typed.
    for col in ("photo TEXT", "plate_read INTEGER"):
        if col.split()[0] not in cols:
            db.execute(f"ALTER TABLE movements ADD COLUMN {col}")
    db.commit()
    db.close()


def normalise_plate(plate: str) -> str:
    return "".join(ch for ch in (plate or "").upper() if ch.isalnum())


def plate_like(q):
    """LIKE pattern for plate searches: 'hr 26-fm' matches HR26FM…"""
    return f"%{normalise_plate(q) or q.upper()}%"


@app.route("/old")
def index():
    """Public landing — exact match shows a card; otherwise show partial matches."""
    db = get_db()
    q_raw = request.args.get("q", "").strip()
    q_norm = normalise_plate(q_raw)
    found = None
    partial_matches = []
    not_found = False
    too_short = False
    house_q = None
    house_owners = []

    if re.fullmatch(r"\d{3}", q_norm):
        # 3 digits = a house number (car searches need at least 4 digits).
        house_q = q_norm
        for h in db.execute(
                "SELECT id, number, floor, owner_name, phone, phone_masked FROM houses WHERE number = ? "
                "ORDER BY CASE LOWER(COALESCE(floor, '')) WHEN 'ground' THEN 1 WHEN 'first' THEN 2 "
                "WHEN 'second' THEN 3 WHEN 'third' THEN 4 WHEN 'fourth' THEN 5 ELSE 0 END, id",
                (house_q,)):
            plates = [r["plate"] for r in db.execute(
                "SELECT plate FROM vehicles WHERE house_id = ? ORDER BY plate", (h["id"],))]
            house_owners.append({**dict(h), "plates": plates})
    elif q_norm:
        # 1) Exact match in registered (resident) vehicles.
        found = db.execute(
            """
            SELECT v.plate AS plate,
                   h.number AS house_number, h.floor AS house_floor,
                   h.owner_name, h.phone, h.phone_masked,
                   'resident' AS kind,
                   (
                     SELECT direction FROM movements
                     WHERE UPPER(plate) = UPPER(v.plate)
                     ORDER BY id DESC LIMIT 1
                   ) AS last_direction
            FROM vehicles v JOIN houses h ON h.id = v.house_id
            WHERE UPPER(v.plate) = ?
            """,
            (q_norm,),
        ).fetchone()

        # 2) Exact match in visitor movements (plates not in the vehicles table).
        # If house_id is set, owner+phone come from the registered houses row.
        # If house_id is NULL, the guard typed visitor_name/visitor_phone/
        # visitor_house onto the movement itself.
        if not found:
            found = db.execute(
                """
                SELECT m.plate AS plate,
                       h.number AS house_number,
                       h.floor AS house_floor,
                       COALESCE(h.owner_name, m.visitor_name) AS owner_name,
                       COALESCE(h.phone, m.visitor_phone) AS phone,
                       h.phone_masked AS phone_masked,
                       m.visitor_house AS unregistered_house,
                       'visitor' AS kind,
                       m2.direction AS last_direction
                FROM movements m
                LEFT JOIN houses h ON h.id = m.house_id
                JOIN movements m2 ON m2.id = (
                    SELECT MAX(id) FROM movements
                    WHERE UPPER(plate) = ?
                )
                WHERE UPPER(m.plate) = ?
                ORDER BY m.id DESC
                LIMIT 1
                """,
                (q_norm, q_norm),
            ).fetchone()

        # 3) No exact hit — show partial matches (vehicles + visitor plates),
        # but only for at least the last 4 digits, so nobody can list everyone.
        # Also run with an exact hit: a guard in a hurry may log just "8872",
        # and searching "8872" must still list HR26FM8872 etc. under it.
        if not found and len(re.sub(r"\D", "", q_norm)) < FIND_PARTIAL_MIN_DIGITS:
            too_short = True
        elif len(re.sub(r"\D", "", q_norm)) >= FIND_PARTIAL_MIN_DIGITS:
            like = f"%{q_norm}%"
            # Registered vehicles
            res_rows = db.execute(
                """
                SELECT v.plate AS plate,
                       h.number AS house_number, h.floor AS house_floor,
                       h.owner_name,
                       'resident' AS kind,
                       (
                         SELECT direction FROM movements
                         WHERE UPPER(plate) = UPPER(v.plate)
                         ORDER BY id DESC LIMIT 1
                       ) AS last_direction
                FROM vehicles v JOIN houses h ON h.id = v.house_id
                WHERE UPPER(v.plate) LIKE ?
                ORDER BY v.plate
                LIMIT 25
                """,
                (like,),
            ).fetchall()
            seen = {r["plate"] for r in res_rows}
            # Visitor plates from movement log (latest row per plate, not already in vehicles).
            vis_rows = db.execute(
                """
                SELECT m.plate AS plate,
                       h.number AS house_number, h.floor AS house_floor,
                       COALESCE(h.owner_name, m.visitor_name) AS owner_name,
                       m.visitor_house AS unregistered_house,
                       'visitor' AS kind,
                       m.direction AS last_direction
                FROM movements m
                LEFT JOIN houses h ON h.id = m.house_id
                WHERE m.id IN (SELECT MAX(id) FROM movements GROUP BY plate)
                  AND UPPER(m.plate) LIKE ?
                ORDER BY m.plate
                LIMIT 25
                """,
                (like,),
            ).fetchall()
            partial_matches = list(res_rows)
            for r in vis_rows:
                if r["plate"] not in seen:
                    partial_matches.append(r)
                    seen.add(r["plate"])
            if found:
                partial_matches = [r for r in partial_matches if r["plate"] != found["plate"]]
            partial_matches.sort(key=lambda r: r["plate"])
            not_found = not partial_matches and not found

    if q_raw:
        shown = ([dict(r) for r in house_owners] if house_q else
                 ([dict(found)] if found else []) + [dict(r) for r in partial_matches])
        log_event("search", "find_old", by="house" if house_q else "vehicle", q=q_raw, n=len(shown),
                  results=[{k: r.get(k) for k in ("plate", "plates", "owner_name", "house_number", "number",
                                                  "floor", "house_floor", "phone") if r.get(k)} for r in shown])
    return render_template(
        "search_landing.html",
        q=q_raw, found=found, partial_matches=partial_matches, not_found=not_found,
        too_short=too_short, min_digits=FIND_PARTIAL_MIN_DIGITS,
        house_q=house_q, house_owners=house_owners,
    )


@app.route("/inside")
@admin_required
def inside_view():
    """Old 'Today' page: now the Log, which opens on today's entries."""
    return redirect(url_for("log_view"))


@app.route("/vehicles")
@admin_required
def vehicles_list():
    db = get_db()
    q = request.args.get("q", "").strip()
    vehicles_total = db.execute("SELECT COUNT(*) AS c FROM vehicles").fetchone()["c"]
    houses_total = db.execute("SELECT COUNT(*) AS c FROM houses").fetchone()["c"]

    base_select = """
        SELECT v.id AS vehicle_id, v.plate,
               h.id AS house_id, h.number AS house_number, h.floor AS house_floor,
               h.owner_name, h.phone, h.phone_masked
        FROM vehicles v JOIN houses h ON h.id = v.house_id
    """
    if q:
        like = f"%{q.upper()}%"
        rows = db.execute(
            base_select +
            """
            WHERE UPPER(v.plate) LIKE ?
               OR UPPER(h.number) LIKE ?
               OR UPPER(h.owner_name) LIKE ?
            ORDER BY v.plate
            """,
            (plate_like(q), like, like),
        ).fetchall()
    else:
        rows = db.execute(base_select + " ORDER BY v.plate").fetchall()

    return render_template("vehicles.html", vehicles=rows, q=q,
                           vehicles_total=vehicles_total, houses_total=houses_total)


@app.route("/houses/new", methods=["POST"])
@admin_required
def house_create():
    number = validate_house_number(request.form.get("number", ""))
    if number is None:
        flash(f"House number must be between {HOUSE_NUMBER_MIN} and {HOUSE_NUMBER_MAX}", "error")
        return redirect(role_home_url())
    floor = validate_floor(request.form.get("floor", ""))
    if floor is None:
        flash("Please pick a floor", "error")
        return redirect(role_home_url())
    # Owner / phone are validated *only* on the new-house path. The existing-house
    # path doesn't need them — owner+phone are taken from the existing record.
    owner_name = request.form.get("owner_name", "").strip()
    phone = request.form.get("phone", "").strip()
    db = get_db()

    # Collect and normalise vehicle entries (form sends them as plate[] inputs).
    raw_plates = request.form.getlist("plate")
    plates = []  # list of (raw, normalised)
    for raw in raw_plates:
        norm = normalise_plate(raw)
        if norm:
            plates.append((raw.strip(), norm))

    # Detect duplicates within the same submitted form.
    seen = {}
    self_dups = []
    for raw, norm in plates:
        if norm in seen and seen[norm] != raw:
            self_dups.append(f"{raw} duplicates {seen[norm]} in this form")
        else:
            seen[norm] = raw
    if self_dups:
        flash("Duplicate vehicles in form: " + "; ".join(self_dups), "error")
        return redirect(role_home_url())

    # Detect plates that already belong to other houses.
    conflicts = []
    if plates:
        norms = [n for _, n in plates]
        placeholders = ",".join("?" * len(norms))
        rows = db.execute(
            f"""
            SELECT v.plate AS plate, h.number AS h_num, h.floor AS h_floor,
                   h.owner_name AS h_owner
            FROM vehicles v JOIN houses h ON h.id = v.house_id
            WHERE UPPER(v.plate) IN ({placeholders})
            """,
            norms,
        ).fetchall()
        for r in rows:
            f_label = FLOOR_LABELS.get(r["h_floor"], r["h_floor"]) if r["h_floor"] else ""
            host = f"{r['h_num']} ({f_label})" if f_label else r["h_num"]
            owner = r["h_owner"] or "(no owner)"
            conflicts.append(f"{r['plate']} is already registered to {host} — {owner}")
    if conflicts:
        flash("Vehicle conflict: " + "; ".join(conflicts), "error")
        return redirect(role_home_url())

    # Look up whether this (number, floor) already exists.
    same_unit = db.execute(
        "SELECT id, floor, owner_name FROM houses WHERE number = ? AND floor = ?",
        (number, floor),
    ).fetchone()

    floor_label = FLOOR_LABELS.get(floor, floor)
    label = f"{number} ({floor_label})"

    # Path A: house exists. Just attach the vehicles, ignore owner/phone fields.
    if same_unit:
        if not plates:
            owner = same_unit["owner_name"]
            flash(f"House {label} is already registered to {owner}. Add at least one vehicle to attach.", "error")
            return redirect(role_home_url())
        try:
            for _, norm in plates:
                db.execute(
                    "INSERT INTO vehicles (house_id, plate) VALUES (?, ?)",
                    (same_unit["id"], norm),
                )
            db.commit()
        except sqlite3.IntegrityError as e:
            db.rollback()
            flash(f"Could not attach vehicles: {e}", "error")
            return redirect(role_home_url())
        flash(f"Added {len(plates)} vehicle{'s' if len(plates) != 1 else ''} to house {label}", "ok")
        return redirect(role_home_url())

    # Path B: brand-new house. Owner + phone are required here.
    if not owner_name:
        flash("Owner name is required", "error")
        return redirect(role_home_url())
    if not phone:
        flash("Phone number is required", "error")
        return redirect(role_home_url())
    phone = normalize_phone(phone)
    if not phone:
        flash(PHONE_ERROR, "error")
        return redirect(role_home_url())

    try:
        cur = db.execute(
            "INSERT INTO houses (number, owner_name, phone, floor, phone_masked) VALUES (?, ?, ?, ?, ?)",
            (
                number,
                owner_name,
                phone,
                floor,
                1 if (PHONE_MASKING_ENABLED and request.form.get("phone_masked")) else 0,
            ),
        )
        new_house_id = cur.lastrowid
        for _, norm in plates:
            db.execute(
                "INSERT INTO vehicles (house_id, plate) VALUES (?, ?)",
                (new_house_id, norm),
            )
        db.commit()
    except sqlite3.IntegrityError as e:
        db.rollback()
        flash(f"Could not save house: {e}", "error")
        return redirect(role_home_url())

    extra = f" with {len(plates)} vehicle{'s' if len(plates) != 1 else ''}" if plates else ""
    flash(f"Registered house {label}{extra}", "ok")
    return redirect(role_home_url())


# ---- Guard app: /g home (two big buttons) → blue Find, green Entry ----
@app.route("/g")
@guard_required
def guard_home():
    return render_template("guard_home.html")


@app.route("/g/find")
@guard_required
def guard_find():
    return render_template("guard_find.html")


@app.get("/api/guard/find")
@guard_required
def api_guard_find():
    """Cars whose number ends in the guard's 4 digits: residents first, then visitors' last entry."""
    db = get_db()
    house = request.args.get("house", "")
    if house:
        # 3-digit house number → every owner of that house (one card per floor), with their cars.
        if not re.fullmatch(r"\d{3}", house):
            return jsonify({"error": "3 digits"}), 400
        out = []
        for h in db.execute(
                "SELECT id, number, floor, owner_name, phone FROM houses WHERE number = ? "
                "ORDER BY CASE LOWER(COALESCE(floor, '')) WHEN 'ground' THEN 1 WHEN 'first' THEN 2 "
                "WHEN 'second' THEN 3 WHEN 'third' THEN 4 WHEN 'fourth' THEN 5 ELSE 0 END, id", (house,)):
            plates = [r["plate"] for r in db.execute(
                "SELECT plate FROM vehicles WHERE house_id = ? ORDER BY plate", (h["id"],))]
            out.append({"kind": "resident", "plate": " · ".join(plates), "house": h["number"],
                        "floor": FLOOR_LABELS.get(h["floor"], h["floor"]) if h["floor"] else "",
                        "name": h["owner_name"] or "", "phone": h["phone"] or ""})
        log_event("search", "guard_find", by="house", q=house, n=len(out), results=_result_rows(out))
        return jsonify(out)
    last4 = request.args.get("last4", "")
    if not re.fullmatch(r"\d{4}", last4):
        return jsonify({"error": "4 digits"}), 400
    out = []
    for r in db.execute(
            "SELECT v.plate, h.number, h.floor, h.owner_name, h.phone FROM vehicles v "
            "JOIN houses h ON h.id = v.house_id WHERE UPPER(v.plate) LIKE ? ORDER BY v.plate LIMIT 10",
            (f"%{last4}",)):
        out.append({"kind": "resident", "plate": r["plate"], "house": r["number"],
                    "floor": FLOOR_LABELS.get(r["floor"], r["floor"]) if r["floor"] else "",
                    "name": r["owner_name"] or "", "phone": r["phone"] or ""})
    seen = {o["plate"] for o in out}
    for r in db.execute(
            "SELECT m.id, m.plate, m.ts, m.photo, COALESCE(h.number, m.visitor_house) AS house "
            "FROM movements m LEFT JOIN houses h ON h.id = m.house_id "
            "WHERE m.id IN (SELECT MAX(id) FROM movements WHERE UPPER(plate) LIKE ? GROUP BY UPPER(plate)) "
            "ORDER BY m.id DESC LIMIT 10", (f"%{last4}",)):
        if r["plate"] in seen:
            continue
        ts = _parse_ts(r["ts"])
        out.append({"kind": "visitor", "plate": r["plate"], "house": (r["house"] or "").split(" ")[0],
                    "when": ts.strftime("%d %b, %I:%M %p").replace(" 0", " ") if ts else "",
                    "photo": url_for("movement_photo", movement_id=r["id"]) if r["photo"] else None})
    log_event("search", "guard_find", by="vehicle", q=last4, n=len(out), results=_result_rows(out))
    return jsonify(out)


@app.get("/manifest.webmanifest")
def manifest():
    """Lets Chrome 'Add to Home screen' install the guard app full-screen."""
    return app.response_class(json.dumps({
        "name": "Gatekeeper Gate", "short_name": "Gate", "start_url": "/g", "scope": "/",
        "display": "standalone", "orientation": "portrait",
        "background_color": "#0f172a", "theme_color": "#0f172a",
        "icons": [{"src": url_for("static", filename="icon-192.png"), "sizes": "192x192", "type": "image/png"},
                  {"src": url_for("static", filename="icon-512.png"), "sizes": "512x512", "type": "image/png",
                   "purpose": "any maskable"}],
    }), mimetype="application/manifest+json")


@app.route("/gate")
@guard_required
def gate():
    db = get_db()
    houses = db.execute(
        "SELECT id, number, owner_name, floor FROM houses ORDER BY number, floor"
    ).fetchall()
    return render_template("gate.html", houses=houses)


@app.get("/api/houses/lookup")
@guard_required
def api_house_lookup():
    """Used by the resident registration form: as they type the house number
    (and optionally floor), tell them whether it already exists so the form can
    auto-fill owner+phone and turn the submit into 'add vehicle to this house'.
    """
    number = request.args.get("number", "").strip().upper()
    floor = request.args.get("floor", "").strip()
    if not number:
        return jsonify({"matches": []})
    db = get_db()
    if floor:
        rows = db.execute(
            "SELECT id, number, floor, owner_name, phone FROM houses "
            "WHERE number = ? AND floor = ?",
            (number, floor),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, number, floor, owner_name, phone FROM houses "
            "WHERE number = ? ORDER BY floor",
            (number,),
        ).fetchall()
    return jsonify({"matches": [
        {
            "id": r["id"],
            "number": r["number"],
            "floor": r["floor"],
            "owner_name": r["owner_name"],
            "phone": r["phone"],
        } for r in rows
    ]})


@app.route("/api/vehicles/search")
@guard_required
def api_vehicle_search():
    q = normalise_plate(request.args.get("q", ""))
    if len(q) < 2:
        return jsonify([])
    db = get_db()

    # Registered (resident) vehicles — primary source.
    registered = db.execute(
        """
        SELECT v.id AS vehicle_id, v.plate, h.id AS house_id,
               h.number AS house_number, h.floor, h.owner_name,
               'resident' AS kind
        FROM vehicles v JOIN houses h ON h.id = v.house_id
        WHERE UPPER(v.plate) LIKE ?
        ORDER BY (CASE WHEN UPPER(v.plate) LIKE ? THEN 0 ELSE 1 END), v.plate
        LIMIT 10
        """,
        (f"%{q}%", f"%{q}"),
    ).fetchall()
    seen_plates = {r["plate"] for r in registered}

    # Visitor plates seen in recent movements (not in vehicles table).
    visitor_rows = db.execute(
        """
        SELECT m.plate,
               h.id AS house_id, h.number AS house_number, h.floor, h.owner_name,
               m.kind
        FROM movements m
        LEFT JOIN houses h ON h.id = m.house_id
        WHERE m.kind = 'visitor'
          AND UPPER(m.plate) LIKE ?
          AND m.id IN (SELECT MAX(id) FROM movements GROUP BY plate)
        ORDER BY (CASE WHEN UPPER(m.plate) LIKE ? THEN 0 ELSE 1 END), m.id DESC
        LIMIT 10
        """,
        (f"%{q}%", f"%{q}"),
    ).fetchall()

    rows = list(registered)
    for r in visitor_rows:
        if r["plate"] in seen_plates:
            continue
        seen_plates.add(r["plate"])
        rows.append(r)
        if len(rows) >= 10:
            break

    out = []
    for r in rows:
        last = db.execute(
            "SELECT direction FROM movements WHERE plate = ? ORDER BY id DESC LIMIT 1",
            (r["plate"],),
        ).fetchone()
        out.append({
            "vehicle_id": r["vehicle_id"] if "vehicle_id" in r.keys() else None,
            "plate": r["plate"],
            "house_id": r["house_id"],
            "house_number": r["house_number"],
            "floor": r["floor"],
            "owner_name": r["owner_name"],
            "kind": r["kind"],
            "currently_inside": bool(last and last["direction"] == "in"),
            "never_logged": last is None,   # status unknown: allow either button
        })
    return jsonify(out)


@app.route("/api/house/<int:house_id>")
@guard_required
def api_house(house_id):
    db = get_db()
    house = db.execute("SELECT * FROM houses WHERE id = ?", (house_id,)).fetchone()
    if not house:
        return jsonify({"error": "not found"}), 404
    vehicles = db.execute(
        "SELECT id, plate, make_model, colour FROM vehicles WHERE house_id = ? ORDER BY plate",
        (house_id,),
    ).fetchall()
    last_status = {}
    for v in vehicles:
        row = db.execute(
            "SELECT direction FROM movements WHERE plate = ? ORDER BY id DESC LIMIT 1",
            (v["plate"],),
        ).fetchone()
        last_status[v["plate"]] = row["direction"] if row else "out"
    return jsonify(
        {
            "id": house["id"],
            "number": house["number"],
            "floor": house["floor"],
            "owner_name": house["owner_name"],
            "phone": house["phone"],
            "vehicles": [
                {
                    "id": v["id"],
                    "plate": v["plate"],
                    "make_model": v["make_model"],
                    "colour": v["colour"],
                    "currently_inside": last_status[v["plate"]] == "in",
                }
                for v in vehicles
            ],
        }
    )


@app.get("/api/recent-movements")
@guard_required
def api_recent_movements():
    """Last N movements for the gate-tab live table."""
    try:
        limit = int(request.args.get("limit", "10"))
    except ValueError:
        limit = 10
    limit = max(1, min(50, limit))
    db = get_db()
    rows = db.execute(
        """
        SELECT m.id, m.plate, m.kind, m.direction, m.ts, m.photo, m.plate_read,
               h.number AS house_number, h.floor AS house_floor,
               m.visitor_house AS unregistered_house
        FROM movements m
        LEFT JOIN houses h ON h.id = m.house_id
        ORDER BY m.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        if r["house_number"]:
            host = r["house_number"]
            if r["house_floor"]:
                host += f" · {FLOOR_LABELS.get(r['house_floor'], r['house_floor'])} Floor"
        elif r["unregistered_house"]:
            parts = (r["unregistered_house"] or "").split(" ", 1)
            host = parts[0]
            if len(parts) > 1:
                host += f" · {FLOOR_LABELS.get(parts[1], parts[1])} Floor"
        else:
            host = "—"
        ts_dt = _parse_ts(r["ts"])
        out.append({
            "id": r["id"],
            "plate": r["plate"],
            "kind": r["kind"],
            "direction": r["direction"],
            "host": host,
            "photo": url_for("movement_photo", movement_id=r["id"]) if r["photo"] else None,
            "read": r["plate_read"] != 0,
            "time": ts_dt.strftime("%I:%M %p").lstrip("0") if ts_dt else "",
            "date": ts_dt.strftime("%d %b") if ts_dt else "",
        })
    return jsonify(out)


def _image_type(data):
    """MIME type from the file's first bytes; None if it isn't a photo we accept."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypheif"):
        return "image/heic"
    return None


PLATE_PROMPT = (
    "This photo was taken at a housing society gate in India and should show a vehicle's "
    "number plate. Reply with only the registration number, letters and digits, no spaces "
    "(for example HR26FM8872). If you cannot clearly read a number plate, reply NONE."
)


def _read_plate(data, mime):
    """Ask Gemini for the plate. Returns the plate (A-Z/0-9 only) or None.
    The reply is untrusted: only letters and digits are kept."""
    if not GEMINI_API_KEY:
        return None
    body = json.dumps({
        "contents": [{"parts": [
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}},
            {"text": PLATE_PROMPT},
        ]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 256},
    }).encode()
    for model in GEMINI_MODELS:
        req = urllib.request.Request(f"{GEMINI_URL}/models/{model}:generateContent", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                reply = json.loads(resp.read().decode())
        except Exception as e:   # quota (429), outage, timeout: try the next model
            app.logger.warning("plate reader %s failed: %s", model, getattr(e, "code", e))
            log_event("problem", "gemini_fail", model=model, error=str(getattr(e, "code", type(e).__name__)))
            continue
        text = "".join(part.get("text", "") for cand in reply.get("candidates", [])[:1]
                       for part in cand.get("content", {}).get("parts", []))
        plate = normalise_plate(text)
        if plate == "NONE" or not (4 <= len(plate) <= 12) or not re.search(r"\d", plate):
            return None
        return plate
    return None


def _delete_old_visitor_entries(db):
    """Visitor gate entries older than VISITOR_KEEP_DAYS go (with any photo left)."""
    cutoff = _ts_plus(days=-VISITOR_KEEP_DAYS)
    for r in db.execute("SELECT photo FROM movements WHERE kind = 'visitor' AND ts < ? AND photo IS NOT NULL",
                        (cutoff,)).fetchall():
        try:
            os.remove(os.path.join(PHOTOS_DIR, r["photo"]))
        except FileNotFoundError:
            pass
    db.execute("DELETE FROM movements WHERE kind = 'visitor' AND ts < ?", (cutoff,))


def _delete_old_photos(db):
    _delete_old_visitor_entries(db)
    cutoff = _ts_plus(days=-PHOTO_KEEP_DAYS)
    for r in db.execute("SELECT id, photo FROM movements WHERE photo IS NOT NULL AND ts < ?", (cutoff,)).fetchall():
        try:
            os.remove(os.path.join(PHOTOS_DIR, r["photo"]))
        except FileNotFoundError:
            pass
        db.execute("UPDATE movements SET photo = NULL WHERE id = ?", (r["id"],))


@app.post("/api/checkin-photo")
@guard_required
def api_checkin_photo():
    """Gate visitor check-in: photo of the number plate + last 4 digits + house number.
    The guard's 4 digits are always kept; if Gemini reads the plate and it ends in
    those digits, the full number (HR26FM8872) is saved instead."""
    last4 = request.form.get("last4", "").strip()
    if not re.fullmatch(r"\d{4}", last4):
        return jsonify({"error": "Type the last 4 digits of the vehicle number"}), 400
    number = validate_house_number(request.form.get("house_number", ""))
    if number is None:
        return jsonify({"error": f"Enter the house number ({HOUSE_NUMBER_MIN}–{HOUSE_NUMBER_MAX})"}), 400
    f = request.files.get("photo")
    data = f.read(PHOTO_MAX_BYTES + 1) if f else b""
    if not data:
        return jsonify({"error": "Take a photo of the number plate first"}), 400
    if len(data) > PHOTO_MAX_BYTES:
        return jsonify({"error": "That photo is too big. Take it again."}), 400
    mime = _image_type(data)
    if not mime:
        return jsonify({"error": "That isn't a photo. Take a photo of the number plate."}), 400

    read = _read_plate(data, mime)
    full = bool(read and read.endswith(last4))
    plate = read if full else last4
    db = get_db()
    now = now_ist_str()
    last = db.execute("SELECT ts FROM movements WHERE plate = ? AND ts >= ? ORDER BY id DESC LIMIT 1",
                      (plate, _ts_plus(minutes=-CHECKIN_REPEAT_MINUTES))).fetchone()
    if last:
        at = _parse_ts(last["ts"]).strftime("%I:%M %p").lstrip("0")
        log_event("guard", "checkin_duplicate", plate=plate, house=number)
        return jsonify({"error": f"{plate} was already checked in at {at}"}), 409

    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic"}[mime]
    sub = now[:7]                                    # YYYY-MM
    os.makedirs(os.path.join(PHOTOS_DIR, sub), exist_ok=True)
    name = f"{sub}/{now[:10]}-{secrets.token_hex(8)}.{ext}"
    with open(os.path.join(PHOTOS_DIR, name), "wb") as out:
        out.write(data)

    # A resident car without a sticker: link it to the owner's house.
    veh = db.execute("SELECT id, house_id FROM vehicles WHERE UPPER(plate) = ?", (plate,)).fetchone() if full else None
    kind = "resident" if veh else "visitor"
    cur = db.execute(
        "INSERT INTO movements (house_id, vehicle_id, plate, kind, direction, visitor_house, photo, plate_read, ts) "
        "VALUES (?, ?, ?, ?, 'in', ?, ?, ?, ?)",
        (veh["house_id"] if veh else None, veh["id"] if veh else None, plate, kind,
         None if veh else str(number), name, 1 if full else 0, now))
    _delete_old_photos(db)
    db.commit()
    log_event("guard", "checkin", plate=plate, last4=last4, gemini_read=read, read=full, house=number, kind=kind)
    return jsonify({"id": cur.lastrowid, "plate": plate, "read": full, "house": number, "kind": kind})


@app.get("/movements/<int:movement_id>/photo")
@guard_required
def movement_photo(movement_id):
    row = get_db().execute("SELECT photo FROM movements WHERE id = ?", (movement_id,)).fetchone()
    if not row or not row["photo"]:
        abort(404)
    path = os.path.join(PHOTOS_DIR, row["photo"])
    if not os.path.isfile(path):
        abort(404)
    resp = send_file(path, mimetype=_image_type(open(path, "rb").read(16)) or "application/octet-stream")
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.post("/admin/movements/<int:movement_id>/plate")
@admin_required
def admin_fix_plate(movement_id):
    plate = normalise_plate(request.form.get("plate", ""))
    if not plate:
        flash("Type the vehicle number", "error")
    else:
        db = get_db()
        veh = db.execute("SELECT id, house_id FROM vehicles WHERE UPPER(plate) = ?", (plate,)).fetchone()
        if veh:
            db.execute("UPDATE movements SET plate = ?, plate_read = NULL, kind = 'resident', house_id = ?, "
                       "vehicle_id = ? WHERE id = ?", (plate, veh["house_id"], veh["id"], movement_id))
        else:
            db.execute("UPDATE movements SET plate = ?, plate_read = NULL WHERE id = ?", (plate, movement_id))
        db.commit()
        log_event("admin", "plate_fixed", movement=movement_id, plate=plate)
        flash(f"Saved {plate}", "ok")
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("log_view"))


@app.post("/api/log")
@guard_required
def api_log():
    data = request.get_json(force=True)
    plate = normalise_plate(data.get("plate", ""))
    direction = data.get("direction")
    kind = data.get("kind")
    if direction not in ("in", "out") or kind not in ("resident", "visitor") or not plate:
        return jsonify({"error": "bad request"}), 400

    db = get_db()
    # Check-in only (no check-out). Guard against a double tap: the same
    # plate can't be checked in twice within CHECKIN_REPEAT_MINUTES.
    if direction != "in":
        return jsonify({"error": "Only check-in is recorded"}), 400
    recent = db.execute(
        "SELECT ts FROM movements WHERE plate = ? AND ts >= ? ORDER BY id DESC LIMIT 1",
        (plate, _ts_plus(minutes=-CHECKIN_REPEAT_MINUTES)),
    ).fetchone()
    if recent:
        at = _parse_ts(recent["ts"]).strftime("%I:%M %p").lstrip("0")
        return jsonify({"error": f"{plate} was already checked in at {at}"}), 409

    house_id = data.get("house_id")
    house_number_raw = data.get("house_number")
    house_floor_raw = data.get("house_floor")

    # Visitor metadata for an unregistered house (kept on the movement row;
    # NEVER auto-creates a houses row — that's owner-driven only).
    visitor_house_label = None
    visitor_name_for_movement = None
    visitor_phone_for_movement = None

    if not house_id and house_number_raw:
        # Gate "Log visitor vehicle" form: house number required, floor optional,
        # visitor's phone required. Several profiles can share a house, so link
        # the movement to a profile only on an exact number + floor match.
        number = validate_house_number(house_number_raw)
        if number is None:
            return jsonify({
                "error": f"House number must be between {HOUSE_NUMBER_MIN} and {HOUSE_NUMBER_MAX}"
            }), 400
        floor = None
        if house_floor_raw:
            floor = validate_floor(house_floor_raw)
            if floor is None:
                return jsonify({"error": "Pick a floor from the list"}), 400
        if kind == "visitor" and direction == "in":
            visitor_phone_for_movement = normalize_phone(data.get("phone") or "")
            if not visitor_phone_for_movement:
                return jsonify({"error": "Enter the visitor's 10-digit mobile number"}), 400
        existing = db.execute(
            "SELECT id FROM houses WHERE number = ? AND floor = ? ORDER BY id LIMIT 1",
            (number, floor),
        ).fetchone() if floor else None
        if existing:
            house_id = existing["id"]
        else:
            visitor_house_label = f"{number} {floor}" if floor else str(number)

    vehicle_id = None
    if kind == "resident":
        v = db.execute("SELECT id, house_id FROM vehicles WHERE plate = ?", (plate,)).fetchone()
        if v:
            vehicle_id = v["id"]
            house_id = house_id or v["house_id"]

    if not house_id and not visitor_house_label and kind == "visitor":
        # Check-out (or re-check-in) from a search result: carry over the
        # house and phone from this plate's last entry.
        prev = db.execute(
            "SELECT house_id, visitor_house, visitor_phone, visitor_name FROM movements "
            "WHERE plate = ? AND (house_id IS NOT NULL OR visitor_house IS NOT NULL) "
            "ORDER BY id DESC LIMIT 1", (plate,)).fetchone()
        if prev:
            house_id = prev["house_id"]
            visitor_house_label = prev["visitor_house"]
            visitor_phone_for_movement = visitor_phone_for_movement or prev["visitor_phone"]
            visitor_name_for_movement = prev["visitor_name"]
    if not house_id and not visitor_house_label:
        return jsonify({"error": "House is required for every log entry"}), 400

    db.execute(
        """
        INSERT INTO movements (
            house_id, vehicle_id, plate, kind, direction,
            visitor_name, visitor_phone, visitor_house, note, ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            house_id,
            vehicle_id,
            plate,
            kind,
            direction,
            visitor_name_for_movement,
            visitor_phone_for_movement,
            visitor_house_label,
            (data.get("note") or "").strip() or None,
            now_ist_str(),
        ),
    )
    db.commit()
    return jsonify({"ok": True})


LOG_PERIODS = {"today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "all": "All"}


def _log_since(period):
    if period == "today":
        return now_ist().strftime("%Y-%m-%d 00:00:00")
    if period in ("7d", "30d"):
        days = 7 if period == "7d" else 30
        return (now_ist() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    return None


@app.route("/log")
@admin_required
def log_view():
    db = get_db()
    q = request.args.get("q", "").strip()
    kind_filter = request.args.get("kind", "").strip().lower()
    if kind_filter not in ("resident", "visitor", "unread"):
        kind_filter = ""
    # Period: opens on today; a search with no period picked looks at everything.
    period = request.args.get("period", "").strip().lower()
    if period not in LOG_PERIODS:
        period = "all" if q else "today"
    params = []
    clauses = []
    since = _log_since(period)
    if since:
        clauses.append("m.ts >= ?")
        params.append(since)
    if q:
        like = f"%{q.upper()}%"
        clauses.append(
            "(UPPER(m.plate) LIKE ?"
            " OR UPPER(h.number) LIKE ?"
            " OR UPPER(h.owner_name) LIKE ?"
            " OR UPPER(m.visitor_name) LIKE ?"
            " OR UPPER(m.visitor_house) LIKE ?)"
        )
        params += [plate_like(q), like, like, like, like]
    if kind_filter == "unread":
        clauses.append("m.plate_read = 0")
    elif kind_filter:
        clauses.append("m.kind = ?")
        params.append(kind_filter)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"""
        SELECT m.*, h.number AS house_number, h.floor AS house_floor,
               COALESCE(h.owner_name, m.visitor_name) AS house_owner,
               COALESCE(h.phone, m.visitor_phone) AS house_phone,
               h.phone_masked AS house_phone_masked,
               m.visitor_house AS unregistered_house
        FROM movements m LEFT JOIN houses h ON h.id = m.house_id
        {where}
        ORDER BY m.id DESC
        LIMIT 200
        """,
        params,
    ).fetchall()
    return render_template("log.html", rows=rows, q=q, kind_filter=kind_filter,
                           period=period, periods=LOG_PERIODS)


# ---------------------------------------------------------------------------
# Resident profiles (phone + PIN)
# ---------------------------------------------------------------------------
def _ts_plus(**delta):
    return (now_ist() + timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


def client_ip():
    # Fly's proxy sets Fly-Client-IP; fall back to the socket peer locally.
    return request.headers.get("Fly-Client-IP") or request.remote_addr or ""


def current_resident_phone():
    """Phone of the signed-in resident, or None. A session is only valid while
    its pin_version matches the stored one, so resetting a PIN signs out
    every other device."""
    if "resident_checked" in g:
        return g.resident_phone
    g.resident_checked = True
    g.resident_phone = None
    phone = session.get("resident_phone")
    if phone:
        row = get_db().execute(
            "SELECT pin_version FROM residents WHERE phone = ? AND pin_hash IS NOT NULL",
            (phone,),
        ).fetchone()
        if row and secrets.compare_digest(row["pin_version"] or "", session.get("resident_pin_ver", "")):
            g.resident_phone = phone
        else:
            session.pop("resident_phone", None)
            session.pop("resident_pin_ver", None)
    return g.resident_phone


# ---- Two resident UIs side by side --------------------------------------------
# The same views serve the new design (/, /me…, templates/new/) and the old
# one under /old/… : only the template folder and the links differ, so
# the PIN / SMS-code / profile rules are shared and can't drift apart.
OLD_UI_PREFIX = "/old"


def _new_ui():
    return not (request.path == OLD_UI_PREFIX or request.path.startswith(OLD_UI_PREFIX + "/"))


def _tpl(name):
    return f"new/{name}" if _new_ui() else name


def _url(endpoint, **kw):
    return url_for(("new_" + endpoint) if _new_ui() else endpoint, **kw)


def resident_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        phone = current_resident_phone()
        if not phone:
            return redirect(_url("resident_login", next=request.path))
        if view.__name__ != "change_pin" and get_db().execute(
                "SELECT pin_default FROM residents WHERE phone = ?", (phone,)).fetchone()["pin_default"]:
            flash(f"{DEFAULT_PIN} is a temporary PIN set by the admin. Please choose your own PIN now.", "error")
            return redirect(_url("change_pin"))
        return view(*args, **kwargs)
    return wrapped


def _otp_hash(phone, code):
    return hmac.new(app.secret_key.encode(),
                    f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


OTP_LIMIT_MSG = "No more codes can be sent today. Please contact the admin directly."


def _otp_status(db, phone):
    """(seconds until another code may be requested, codes left today) for `phone`."""
    last = db.execute("SELECT MAX(created_at) m FROM otp_codes WHERE phone = ?", (phone,)).fetchone()["m"]
    wait = 0
    if last:
        wait = max(0, OTP_COOLDOWN_SECONDS - int((now_ist() - _parse_ts(last)).total_seconds()))
    used = db.execute("SELECT COUNT(*) c FROM otp_codes WHERE phone = ? AND created_at >= ?",
                      (phone, _ts_plus(days=-1))).fetchone()["c"]
    return wait, max(0, OTPS_PER_PHONE_PER_DAY - used)


def _issue_otp(db, phone, ip):
    """Queue a new 6-digit code SMS for `phone`. Returns an error message, or
    None on success. Any earlier unused code for the phone stops working."""
    day_ago = _ts_plus(days=-1)
    last = db.execute("SELECT MAX(created_at) m FROM otp_codes WHERE phone = ?", (phone,)).fetchone()["m"]
    if last and last >= _ts_plus(seconds=-OTP_COOLDOWN_SECONDS):
        return "A code was just sent. Wait a minute before asking again."
    n_phone = db.execute("SELECT COUNT(*) c FROM otp_codes WHERE phone = ? AND created_at >= ?",
                         (phone, day_ago)).fetchone()["c"]
    n_ip = db.execute("SELECT COUNT(*) c FROM otp_codes WHERE ip = ? AND created_at >= ?",
                      (ip, day_ago)).fetchone()["c"]
    if n_phone >= OTPS_PER_PHONE_PER_DAY or n_ip >= OTPS_PER_IP_PER_DAY:
        return OTP_LIMIT_MSG
    n_all = db.execute("SELECT COUNT(*) c FROM otp_codes WHERE created_at >= ?", (day_ago,)).fetchone()["c"]
    if n_all >= OTP_SMS_PER_DAY:
        return OTP_LIMIT_MSG
    now = now_ist_str()
    code = f"{secrets.randbelow(10**6):06d}"
    # Kept deliberately bare: Indian operators silently block person-to-person
    # SMS that look like OTPs ("code", "valid", "don't share"). This exact
    # wording was tested to go through.
    text = f"Gatekeeper PIN {code}"
    db.execute("UPDATE otp_codes SET used_at = ?, sms_text = NULL WHERE phone = ? AND used_at IS NULL",
               (now, phone))
    db.execute("INSERT INTO otp_codes (phone, code_hash, created_at, expires_at, ip, sms_text) "
               "VALUES (?, ?, ?, ?, ?, ?)",
               (phone, _otp_hash(phone, code), now, _ts_plus(minutes=OTP_TTL_MINUTES), ip, text))
    db.commit()
    _ping_phone()
    return None


def _ping_phone():
    """Wake the admin's phone. No data in the ping; the phone fetches the SMS
    from us over an authenticated call. Fire-and-forget in the background."""
    if not PHONE_WEBHOOK_URL:
        return

    def go():
        try:
            urllib.request.urlopen(PHONE_WEBHOOK_URL, timeout=10).close()
        except Exception as exc:  # phone wake-up is best effort; logged for the admin
            app.logger.warning("phone webhook failed: %s", type(exc).__name__)
    threading.Thread(target=go, daemon=True).start()


def _check_otp(db, phone, code):
    """True if `code` is the live code for `phone`; uses it up. Wrong guesses count
    against the code and burn it after OTP_MAX_ATTEMPTS."""
    row = db.execute(
        "SELECT * FROM otp_codes WHERE phone = ? AND used_at IS NULL AND expires_at > ? "
        "ORDER BY id DESC LIMIT 1", (phone, now_ist_str())).fetchone()
    if not row:
        return False
    now = now_ist_str()
    if re.fullmatch(r"\d{6}", code or "") and hmac.compare_digest(row["code_hash"], _otp_hash(phone, code)):
        db.execute("UPDATE otp_codes SET used_at = ? WHERE id = ?", (now, row["id"]))
        db.commit()
        return True
    attempts = row["attempts"] + 1
    db.execute("UPDATE otp_codes SET attempts = ?, used_at = ? WHERE id = ?",
               (attempts, now if attempts >= OTP_MAX_ATTEMPTS else None, row["id"]))
    db.commit()
    return False


def _otp_verified_phone():
    """Phone whose code this browser entered correctly in the last few minutes."""
    phone, at = session.get("otp_phone"), session.get("otp_verified_at", "")
    if phone and at >= _ts_plus(minutes=-OTP_SET_PIN_WINDOW_MINUTES):
        return phone
    return None




def _pin_problem(pin, pin2):
    if not re.fullmatch(r"\d{4}", pin or ""):
        return "PIN must be exactly 4 digits"
    if pin != pin2:
        return "The two PINs don't match"
    return None


@app.route("/old/me")
@resident_required
def me():
    return _profile_page(get_db(), current_resident_phone(), request.args.get("edit") == "1")


RESET_NEEDED_MSG = ("3 wrong PINs, so this PIN no longer works. "
                    "Tap “Get my PIN” to get an SMS code and set a new PIN.")


@app.route("/old/me/login", methods=["GET", "POST"])
def resident_login():
    if current_resident_phone():
        return redirect(_url("me"))
    if request.method == "POST":
        phone = normalize_phone(request.form.get("phone", ""))
        pin = request.form.get("pin", "")
        db = get_db()
        row = db.execute("SELECT * FROM residents WHERE phone = ?", (phone,)).fetchone() if phone else None
        wrong = "Phone number or PIN is wrong. New here or forgot your PIN? Use “Get my PIN”."
        if row and row["pin_hash"] and row["must_reset"]:
            check_password_hash(generate_password_hash("x"), pin)
            log_event("auth", "login_needs_reset", phone=phone)
            flash(RESET_NEEDED_MSG, "error")
            return render_template(_tpl("me_login.html"), phone=request.form.get("phone", ""), reset_needed=True)
        if not row or not row["pin_hash"]:
            # Same work + same message whether or not the phone exists.
            check_password_hash(generate_password_hash("x"), pin)
            log_event("auth", "login_unknown", phone=phone or request.form.get("phone", "")[:20])
            flash(wrong, "error")
            return render_template(_tpl("me_login.html"), phone=request.form.get("phone", ""))
        if not check_password_hash(row["pin_hash"], pin):
            fails = row["failed_attempts"] + 1
            if fails >= PIN_MAX_FAILS:
                db.execute("UPDATE residents SET failed_attempts = 0, must_reset = 1 WHERE phone = ?", (phone,))
                db.commit()
                log_event("auth", "login_locked_reset", phone=phone)
                flash(RESET_NEEDED_MSG, "error")
                return render_template(_tpl("me_login.html"), phone=request.form.get("phone", ""), reset_needed=True)
            db.execute("UPDATE residents SET failed_attempts = ? WHERE phone = ?", (fails, phone))
            db.commit()
            log_event("auth", "login_wrong_pin", phone=phone, attempt=fails)
            left = PIN_MAX_FAILS - fails
            flash(f"Wrong PIN. {left} {'try' if left == 1 else 'tries'} left, then you'll need to set a new PIN "
                  "with an SMS code.", "error")
            return render_template(_tpl("me_login.html"), phone=request.form.get("phone", ""))
        db.execute("UPDATE residents SET failed_attempts = 0 WHERE phone = ?", (phone,))
        db.commit()
        session.permanent = True
        session["resident_phone"] = phone
        session["resident_pin_ver"] = row["pin_version"]
        log_event("auth", "login", phone=phone)
        if row["pin_default"]:
            flash(f"{DEFAULT_PIN} is a temporary PIN set by the admin. Please choose your own PIN now.", "error")
            return redirect(_url("change_pin"))
        return redirect(_safe_next() or _url("me"))
    return render_template(_tpl("me_login.html"), phone="")


@app.post("/old/me/logout")
def resident_logout():
    log_event("auth", "logout", phone=session.get("resident_phone"))
    session.pop("resident_phone", None)
    session.pop("resident_pin_ver", None)
    flash("Signed out", "ok")
    return redirect(_url("index"))


@app.route("/old/me/get-pin", methods=["GET", "POST"])
def get_pin():
    enabled = bool(SMS_HOOK_SECRET and PHONE_WEBHOOK_URL)
    ctx = dict(enabled=enabled, admin_number=PIN_REQUEST_NUMBER, ttl=OTP_TTL_MINUTES,
               per_day=OTPS_PER_PHONE_PER_DAY, wait_seconds=0, codes_left=None)
    if request.method == "POST" and enabled:
        raw_phone = request.form.get("phone", "")
        phone = normalize_phone(raw_phone)
        if not phone:
            flash(PHONE_ERROR, "error")
            return render_template(_tpl("me_get_pin.html"), phone=raw_phone, sent=False, **ctx)
        if request.form.get("action") == "send":
            db = get_db()
            problem = _issue_otp(db, phone, client_ip())
            if problem:
                log_event("auth", "code_refused", phone=phone, reason=problem[:80])
                flash(problem, "error")
            else:
                log_event("auth", "code_sent", phone=phone)
                flash(f"Code sent by SMS to {filter_phone(phone)}. It can take a minute.", "ok")
            ctx["wait_seconds"], ctx["codes_left"] = _otp_status(db, phone)
            # A "wait a minute" refusal still means a code is on its way: keep the code box.
            on_its_way = not problem or problem.startswith("A code was just sent")
            return render_template(_tpl("me_get_pin.html"), phone=raw_phone, sent=on_its_way,
                                   limit_reached=problem == OTP_LIMIT_MSG, **ctx)
        code = re.sub(r"\s", "", request.form.get("code", ""))
        if not _check_otp(get_db(), phone, code):
            log_event("auth", "code_wrong", phone=phone)
            flash("That code is wrong or has expired. Tap “Send again” for a new one.", "error")
            ctx["wait_seconds"], ctx["codes_left"] = _otp_status(get_db(), phone)
            return render_template(_tpl("me_get_pin.html"), phone=raw_phone, sent=True, **ctx)
        session["otp_phone"] = phone
        session["otp_verified_at"] = now_ist_str()
        log_event("auth", "code_ok", phone=phone)
        return redirect(_url("set_pin"))
    return render_template(_tpl("me_get_pin.html"), phone="", sent=False, **ctx)


@app.route("/old/me/set-pin", methods=["GET", "POST"])
def set_pin():
    phone = _otp_verified_phone()
    if not phone:
        flash("First get a code by SMS and enter it here.", "error")
        return redirect(_url("get_pin"))
    if request.method == "POST":
        pin, pin2 = request.form.get("pin", ""), request.form.get("pin2", "")
        problem = _pin_problem(pin, pin2)
        if problem:
            flash(problem, "error")
            return render_template(_tpl("me_set_pin.html"), phone=phone)
        db = get_db()
        now, version = now_ist_str(), secrets.token_hex(8)
        db.execute(
            """INSERT INTO residents (phone, pin_hash, pin_version, failed_attempts, locked_until, created_at, pin_set_at)
               VALUES (?, ?, ?, 0, NULL, ?, ?)
               ON CONFLICT(phone) DO UPDATE SET pin_hash = excluded.pin_hash,
                   pin_version = excluded.pin_version, failed_attempts = 0,
                   locked_until = NULL, must_reset = 0, pin_default = 0, pin_set_at = excluded.pin_set_at""",
            (phone, generate_password_hash(pin), version, now, now),
        )
        db.execute("DELETE FROM pin_failures WHERE phone = ?", (phone,))
        db.commit()
        session.pop("otp_phone", None)
        session.pop("otp_verified_at", None)
        session.permanent = True
        session["resident_phone"] = phone
        session["resident_pin_ver"] = version
        log_event("auth", "pin_set", phone=phone)
        flash("PIN set. You're signed in on this phone for 90 days.", "ok")
        return redirect(_url("me"))
    return render_template(_tpl("me_set_pin.html"), phone=phone)


@app.route("/old/me/change-pin", methods=["GET", "POST"])
@resident_required
def change_pin():
    phone = current_resident_phone()
    if request.method == "POST":
        db = get_db()
        row = db.execute("SELECT * FROM residents WHERE phone = ?", (phone,)).fetchone()
        if not check_password_hash(row["pin_hash"], request.form.get("current", "")):
            fails = row["failed_attempts"] + 1
            if fails >= PIN_MAX_FAILS:
                db.execute("UPDATE residents SET failed_attempts = 0, must_reset = 1 WHERE phone = ?", (phone,))
                db.commit()
                flash("3 wrong PINs. To change it now, use “Get my PIN” to get an SMS code.", "error")
                return redirect(_url("get_pin"))
            db.execute("UPDATE residents SET failed_attempts = ? WHERE phone = ?", (fails, phone))
            db.commit()
            left = PIN_MAX_FAILS - fails
            flash(f"Current PIN is wrong. {left} {'try' if left == 1 else 'tries'} left.", "error")
            return render_template(_tpl("me_change_pin.html"))
        problem = _pin_problem(request.form.get("pin", ""), request.form.get("pin2", ""))
        if not problem and check_password_hash(row["pin_hash"], request.form.get("pin", "")):
            problem = "The new PIN must be different from your current PIN"
        if problem:
            flash(problem, "error")
            return render_template(_tpl("me_change_pin.html"))
        version = secrets.token_hex(8)
        db.execute("UPDATE residents SET pin_hash = ?, pin_version = ?, failed_attempts = 0, must_reset = 0, "
                   "pin_default = 0, pin_set_at = ? WHERE phone = ?",
                   (generate_password_hash(request.form["pin"]), version, now_ist_str(), phone))
        db.commit()
        session["resident_pin_ver"] = version   # stay signed in here; other devices are signed out
        log_event("auth", "pin_changed", phone=phone)
        flash("PIN changed.", "ok")
        return redirect(_url("me"))
    return render_template(_tpl("me_change_pin.html"))


def _clean_plates(raw_list):
    out = []
    for raw in raw_list:
        norm = normalise_plate(raw)
        if norm and norm not in out:
            out.append(norm)
    return out


def _plate_owner(db, plate, own_house_id=None):
    """Who already has this plate registered (other than this profile), or None."""
    return db.execute(
        "SELECT v.plate, h.number, h.floor, h.owner_name, h.phone FROM vehicles v "
        "JOIN houses h ON h.id = v.house_id WHERE UPPER(v.plate) = ? AND h.id IS NOT ?",
        (plate, own_house_id)).fetchone()


def _profile(db, phone):
    return db.execute("SELECT * FROM houses WHERE phone = ? ORDER BY id LIMIT 1", (phone,)).fetchone()


def _profile_page(db, phone, edit, form=None, conflicts=None):
    prof = _profile(db, phone)
    plates = [r["plate"] for r in db.execute(
        "SELECT plate FROM vehicles WHERE house_id = ? ORDER BY id", (prof["id"],))] if prof else []
    if form is None:
        form = {"owner_name": prof["owner_name"] if prof else "",
                "number": prof["number"] if prof else "",
                "floor": (prof["floor"] or "") if prof else "",
                "plates": plates or [""]}
    vehicles = db.execute("SELECT id, plate FROM vehicles WHERE house_id = ? ORDER BY id",
                          (prof["id"],)).fetchall() if prof else []
    return render_template(_tpl("me.html"), phone=phone, prof=prof, plates=plates, vehicles=vehicles,
                           edit=edit or prof is None, form=form, conflicts=conflicts or [],
                           adding=request.args.get("add") == "1")


def _read_profile_form():
    return {"owner_name": request.form.get("owner_name", "").strip(),
            "number": request.form.get("number", "").strip(),
            "floor": request.form.get("floor", "").strip(),
            "plates": [p for p in request.form.getlist("plate")] or [""]}


def _save_profile(db, phone, form):
    """Validate + save a profile (resident's own, or admin on their behalf).
    Returns (problem, conflicts); both empty on success."""
    prof = _profile(db, phone)
    number = validate_house_number(form["number"])
    floor = validate_floor(form["floor"]) if form["floor"] else None
    plates = _clean_plates(form["plates"])
    if not form["owner_name"]:
        return "Please enter the name", []
    if number is None:
        return f"House number must be between {HOUSE_NUMBER_MIN} and {HOUSE_NUMBER_MAX}", []
    if form["floor"] and floor is None:
        return "Please pick a floor from the list", []
    if not plates:
        return "Please enter at least one vehicle number", []
    conflicts = [r for r in (_plate_owner(db, p, prof["id"] if prof else None) for p in plates) if r]
    if conflicts:
        return None, conflicts
    before = ({"name": prof["owner_name"], "house": prof["number"], "floor": prof["floor"],
               "plates": [r["plate"] for r in db.execute("SELECT plate FROM vehicles WHERE house_id = ?", (prof["id"],))]}
              if prof else None)
    after = {"name": form["owner_name"], "house": str(number), "floor": floor, "plates": plates}
    log_event("profile", "profile_saved" if prof else "profile_created", phone=phone,
              by=current_role(), before=before, after=after)
    if prof:
        hid = prof["id"]
        db.execute("UPDATE houses SET owner_name = ?, number = ?, floor = ? WHERE id = ?",
                   (form["owner_name"], number, floor, hid))
        for r in db.execute("SELECT id, plate FROM vehicles WHERE house_id = ?", (hid,)).fetchall():
            if r["plate"].upper() not in plates:
                db.execute("UPDATE movements SET vehicle_id = NULL WHERE vehicle_id = ?", (r["id"],))
                db.execute("DELETE FROM vehicles WHERE id = ?", (r["id"],))
        have = {r["plate"].upper() for r in db.execute("SELECT plate FROM vehicles WHERE house_id = ?", (hid,))}
    else:
        hid = db.execute("INSERT INTO houses (number, owner_name, phone, floor) VALUES (?, ?, ?, ?)",
                         (number, form["owner_name"], phone, floor)).lastrowid
        have = set()
    for p in plates:
        if p not in have:
            db.execute("INSERT INTO vehicles (house_id, plate) VALUES (?, ?)", (hid, p))
    db.commit()
    return None, []


@app.post("/old/me")
@resident_required
def me_save():
    db, phone = get_db(), current_resident_phone()
    form = _read_profile_form()
    problem, conflicts = _save_profile(db, phone, form)
    if problem or conflicts:
        if problem:
            flash(problem, "error")
        return _profile_page(db, phone, True, form, conflicts)
    flash("Profile saved", "ok")
    return redirect(_url("me"))


# ---- Admin: add / edit a user (profile) by phone number --------------------
@app.route("/vehicles/new")
@admin_required
def vehicle_new():
    """Step 1 of Add: type the phone number. Existing user -> offer Edit;
    new number -> straight to the (empty) profile form."""
    raw = request.args.get("phone", "").strip()
    existing = None
    if raw:
        phone = normalize_phone(raw)
        if not phone:
            flash(PHONE_ERROR, "error")
        else:
            existing = _profile(get_db(), phone)
            if not existing:
                return redirect(url_for("admin_profile", phone=phone[3:]))
    return render_template("admin_add.html", raw=raw, existing=existing)


@app.route("/admin/profiles/<phone>", methods=["GET", "POST"])
@admin_required
def admin_profile(phone):
    phone = normalize_phone(phone)
    if not phone:
        flash(PHONE_ERROR, "error")
        return redirect(url_for("vehicle_new"))
    db = get_db()
    prof = _profile(db, phone)
    conflicts = []
    if request.method == "POST":
        form = _read_profile_form()
        problem, conflicts = _save_profile(db, phone, form)
        if not problem and not conflicts:
            flash(f"Saved {form['owner_name']} ({filter_phone(phone)})", "ok")
            return redirect(url_for("vehicles_list", q=normalise_plate(_clean_plates(form["plates"])[0])))
        if problem:
            flash(problem, "error")
    else:
        plates = [r["plate"] for r in db.execute(
            "SELECT plate FROM vehicles WHERE house_id = ? ORDER BY id", (prof["id"],))] if prof else []
        form = {"owner_name": prof["owner_name"] if prof else "", "number": prof["number"] if prof else "",
                "floor": (prof["floor"] or "") if prof else "", "plates": plates or [""]}
    pin_row = db.execute("SELECT pin_hash, pin_default, must_reset FROM residents WHERE phone = ?",
                         (phone,)).fetchone()
    return render_template("admin_profile.html", phone=phone, prof=prof, form=form, conflicts=conflicts,
                           pin_row=pin_row, default_pin=DEFAULT_PIN)


@app.post("/admin/profiles/<phone>/reset-pin")
@admin_required
def admin_reset_pin(phone):
    phone = normalize_phone(phone)
    if not phone:
        flash(PHONE_ERROR, "error")
        return redirect(url_for("vehicle_new"))
    db = get_db()
    now = now_ist_str()
    db.execute(
        """INSERT INTO residents (phone, pin_hash, pin_version, failed_attempts, created_at, pin_set_at, pin_default)
           VALUES (?, ?, ?, 0, ?, ?, 1)
           ON CONFLICT(phone) DO UPDATE SET pin_hash = excluded.pin_hash, pin_version = excluded.pin_version,
               failed_attempts = 0, locked_until = NULL, must_reset = 0, pin_default = 1,
               pin_set_at = excluded.pin_set_at""",
        (phone, generate_password_hash(DEFAULT_PIN), secrets.token_hex(8), now, now))
    # Fresh start: their SMS-code count for today and any old wrong-PIN log.
    db.execute("DELETE FROM otp_codes WHERE phone = ?", (phone,))
    db.execute("DELETE FROM pin_failures WHERE phone = ?", (phone,))
    db.commit()
    log_event("admin", "pin_reset", phone=phone)
    flash(f"PIN for {filter_phone(phone)} reset to {DEFAULT_PIN}, and their code and PIN-try limits are cleared. "
          "They'll be asked to choose their own PIN when they sign in. Their other devices are signed out.", "ok")
    return redirect(url_for("admin_profile", phone=phone[3:]))


def _hook_authorised():
    token = request.headers.get("X-Hook-Token", "").strip()
    return bool(SMS_HOOK_SECRET) and bool(token) and hmac.compare_digest(
        SMS_HOOK_SECRET.encode(), token.encode())


def _hook_log(result, phone=None):
    db = get_db()
    db.execute("INSERT INTO hook_events (ts, result, sender_last4, code) VALUES (?, ?, ?, NULL)",
               (now_ist_str(), result[:60], phone[-4:] if phone else None))
    db.execute("DELETE FROM hook_events WHERE id NOT IN (SELECT id FROM hook_events ORDER BY id DESC LIMIT 50)")
    db.commit()


def _plain(text, status=200):
    resp = app.response_class(text, status=status, mimetype="text/plain")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/hooks/outbox/next", methods=["GET", "POST"])
def outbox_next():
    """Admin's phone asks: who should I text? -> '+91XXXXXXXXXX' or empty."""
    if not SMS_HOOK_SECRET:
        return _plain("", 404)
    if not _hook_authorised():
        _hook_log("bad token")
        return _plain("", 401)
    db = get_db()
    now = now_ist_str()
    row = db.execute(
        "SELECT * FROM otp_codes WHERE sms_text IS NOT NULL AND sent_at IS NULL AND used_at IS NULL "
        "AND expires_at > ? AND (claimed_at IS NULL OR claimed_at < ?) ORDER BY id LIMIT 1",
        (now, _ts_plus(seconds=-OTP_CLAIM_SECONDS))).fetchone()
    if not row:
        _hook_log("nothing to send")
        return _plain("")
    db.execute("UPDATE otp_codes SET claimed_at = ? WHERE id = ?", (now, row["id"]))
    db.commit()
    _hook_log("number fetched", row["phone"])
    return _plain(row["phone"])


@app.route("/hooks/outbox/text", methods=["GET", "POST"])
def outbox_text():
    """Admin's phone asks: what do I text to ?to=…? -> message (then forgotten) or empty."""
    if not SMS_HOOK_SECRET:
        return _plain("", 404)
    if not _hook_authorised():
        _hook_log("bad token")
        return _plain("", 401)
    phone = normalize_phone(request.values.get("to", ""))
    db = get_db()
    row = db.execute(
        "SELECT * FROM otp_codes WHERE phone = ? AND sms_text IS NOT NULL AND sent_at IS NULL "
        "AND used_at IS NULL AND claimed_at IS NOT NULL AND expires_at > ? ORDER BY id DESC LIMIT 1",
        (phone, now_ist_str())).fetchone() if phone else None
    if not row:
        _hook_log("no message for that number", phone)
        return _plain("")
    db.execute("UPDATE otp_codes SET sent_at = ?, sms_text = NULL WHERE id = ?", (now_ist_str(), row["id"]))
    db.commit()
    _hook_log("code sent", phone)
    return _plain(row["sms_text"])


def _safe_next():
    """Only same-site paths: '/gate' yes, '//evil.com' or 'https://…' no."""
    nxt = request.args.get("next", "")
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else None


def _staff_fails(db, ip):
    return db.execute("SELECT COUNT(*) c FROM staff_login_failures WHERE ip = ? AND ts >= ?",
                      (ip, _ts_plus(days=-1))).fetchone()["c"]


def _staff_login(role):
    """Sign-in for one role: /g/login takes only the guard password, /admin/login
    only the admin one. 3 wrong passwords per device per 24 h across both pages."""
    db, ip = get_db(), client_ip()
    if _staff_fails(db, ip) >= STAFF_LOGIN_MAX_FAILS:
        # No more tries from this device for 24 hours, right or wrong.
        return render_template("login.html", blocked=True, role=role)
    if request.method == "POST":
        password = request.form.get("password", "")
        if secrets.compare_digest(password, ADMIN_PASSWORD if role == "admin" else GUARD_PASSWORD):
            db.execute("DELETE FROM staff_login_failures WHERE ip = ?", (ip,))
            db.commit()
            session["role"] = role
            log_event("auth", "staff_login", staff=role)
            if role == "admin":
                flash("Logged in as admin", "ok")
                return redirect(_safe_next() or url_for("admin"))
            session.permanent = True        # the guard's phone stays signed in (90 days)
            return redirect(_safe_next() or url_for("guard_home"))
        log_event("auth", "staff_login_wrong", staff=role)
        db.execute("INSERT INTO staff_login_failures (ip, ts) VALUES (?, ?)", (ip, now_ist_str()))
        db.execute("DELETE FROM staff_login_failures WHERE ts < ?", (_ts_plus(days=-2),))
        db.commit()
        left = STAFF_LOGIN_MAX_FAILS - _staff_fails(db, ip)
        if left <= 0:
            return render_template("login.html", blocked=True, role=role)
        flash(f"Incorrect password. {left} {'try' if left == 1 else 'tries'} left.", "error")
    return render_template("login.html", blocked=False, role=role)


@app.route("/g/login", methods=["GET", "POST"])
def guard_login():
    return _staff_login("guard")


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    return _staff_login("admin")


@app.route("/login", methods=["GET", "POST"])
def login():
    """Old shared sign-in address: send people to the right page."""
    nxt = _safe_next()
    target = "guard_login" if nxt and (nxt.startswith("/g") or nxt.startswith("/gate")) else "admin_login"
    return redirect(url_for(target, next=nxt), code=303 if request.method == "POST" else 302)


@app.post("/logout")
def logout():
    role = session.pop("role", None)
    flash("Logged out", "ok")
    return redirect(url_for("guard_login" if role == "guard" else "admin_login"))


# Back-compat redirect for the old admin URL
@app.post("/admin/logout")
def admin_logout_redirect():
    return logout()


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    _delete_old_photos(db)      # also runs on every gate check-in; this covers quiet days
    db.commit()
    stats = {
        "houses": db.execute("SELECT COUNT(*) c FROM houses").fetchone()["c"],
        "vehicles": db.execute("SELECT COUNT(*) c FROM vehicles").fetchone()["c"],
        "movements": db.execute("SELECT COUNT(*) c FROM movements").fetchone()["c"],
        "today": db.execute("SELECT COUNT(*) c FROM movements WHERE ts >= ?",
                            (now_ist().strftime("%Y-%m-%d 00:00:00"),)).fetchone()["c"],
    }
    hook_events = db.execute("SELECT * FROM hook_events ORDER BY id DESC LIMIT 8").fetchall()
    blocked_devices = db.execute(
        "SELECT COUNT(*) c FROM (SELECT ip FROM staff_login_failures WHERE ts >= ? GROUP BY ip HAVING COUNT(*) >= ?)",
        (_ts_plus(days=-1), STAFF_LOGIN_MAX_FAILS)).fetchone()["c"]
    return render_template("admin.html", stats=stats, hook_events=hook_events, blocked_devices=blocked_devices,
                           sms_hook_enabled=bool(SMS_HOOK_SECRET),
                           phone_webhook_enabled=bool(PHONE_WEBHOOK_URL))


@app.get("/admin/usage")
@admin_required
def admin_usage():
    """Usage dashboard: visitors, searches, clicks, sign-ups, profile changes, problems."""
    db = get_db()
    day0 = now_ist().strftime("%Y-%m-%d 00:00:00")
    week0 = _ts_plus(days=-7)

    def one(sql, *a):
        return db.execute(sql, a).fetchone()[0]

    first_seen = "SELECT visitor, MIN(ts) f FROM events WHERE visitor IS NOT NULL GROUP BY visitor"
    totals = {
        "visitors_today": one("SELECT COUNT(DISTINCT visitor) FROM events WHERE ts >= ?", day0),
        "visitors_week": one("SELECT COUNT(DISTINCT visitor) FROM events WHERE ts >= ?", week0),
        "visitors_all": one("SELECT COUNT(DISTINCT visitor) FROM events"),
        "new_today": one(f"SELECT COUNT(*) FROM ({first_seen}) WHERE f >= ?", day0),
        "searches_today": one("SELECT COUNT(*) FROM events WHERE kind='search' AND ts >= ? AND detail NOT LIKE '%\"short\": true%'", day0),
        "installed": one("SELECT COUNT(DISTINCT visitor) FROM events WHERE standalone = 1"),
    }
    days = db.execute(f"""
        SELECT substr(ts, 1, 10) d,
               COUNT(DISTINCT visitor) visitors,
               SUM(kind='view') views,
               SUM(kind='search' AND detail NOT LIKE '%"short": true%') searches,
               SUM(kind='search' AND detail LIKE '%"n": 0%') not_found,
               SUM(kind='click' AND name='call') calls,
               SUM(kind='click' AND name='whatsapp') whatsapps,
               SUM(kind='click' AND name IN ('ask_group_photo','ask_group_text','send_group')) group_asks,
               SUM(kind='auth' AND name='pin_set') pins,
               (SELECT COUNT(*) FROM ({first_seen}) WHERE substr(f, 1, 10) = substr(e.ts, 1, 10)) new_visitors
        FROM events e WHERE ts >= ? GROUP BY d ORDER BY d DESC""", (_ts_plus(days=-14),)).fetchall()
    not_found = db.execute("""
        SELECT json_extract(detail, '$.q') q, json_extract(detail, '$.by') by, COUNT(*) n, MAX(ts) last
        FROM events WHERE kind='search' AND json_extract(detail, '$.n') = 0
        GROUP BY UPPER(json_extract(detail, '$.q')), by ORDER BY n DESC, last DESC LIMIT 25""").fetchall()
    hours = db.execute("""SELECT CAST(substr(ts, 12, 2) AS INTEGER) h, COUNT(*) n FROM events
                          WHERE kind='search' GROUP BY h ORDER BY h""").fetchall()
    signups = db.execute("""
        SELECT r.phone, r.created_at, r.pin_set_at, r.must_reset, r.pin_default,
               (SELECT GROUP_CONCAT(h.number || COALESCE(' ' || h.floor, '') || ' · ' || h.owner_name, '; ')
                  FROM houses h WHERE h.phone = r.phone) AS profile,
               (SELECT COUNT(*) FROM vehicles v JOIN houses h ON h.id = v.house_id WHERE h.phone = r.phone) AS vehicles,
               (SELECT MAX(ts) FROM events WHERE kind='auth' AND name IN ('login', 'pin_set')
                  AND json_extract(detail, '$.phone') = r.phone) AS last_login
        FROM residents r WHERE r.pin_hash IS NOT NULL ORDER BY r.created_at DESC""").fetchall()
    changes = db.execute("""SELECT ts, name, detail FROM events WHERE kind IN ('profile', 'admin')
                            ORDER BY id DESC LIMIT 60""").fetchall()
    problems = db.execute("""SELECT ts, name, path, detail FROM events WHERE kind='problem'
                             ORDER BY id DESC LIMIT 30""").fetchall()
    kind = request.args.get("kind", "")
    recent = db.execute("SELECT * FROM events WHERE (? = '' OR kind = ?) AND kind != 'view' ORDER BY id DESC LIMIT 200"
                        if kind != "view" else "SELECT * FROM events WHERE kind = ? OR ? = '' ORDER BY id DESC LIMIT 200",
                        (kind, kind)).fetchall()
    archives = sorted(os.listdir(ARCHIVE_DIR), reverse=True) if os.path.isdir(ARCHIVE_DIR) else []
    return render_template("admin_usage.html", totals=totals, days=days, not_found=not_found, hours=hours,
                           signups=signups, changes=changes, problems=problems, recent=recent, kind=kind,
                           archives=[a for a in archives if re.fullmatch(r"events-\d{4}-\d{2}\.jsonl\.gz", a)],
                           keep_days=EVENT_KEEP_DAYS, json=json)


@app.get("/admin/usage.csv")
@admin_required
def admin_usage_csv():
    """Everything in the live usage log (last EVENT_KEEP_DAYS days), for a laptop backup."""
    rows = get_db().execute("SELECT * FROM events ORDER BY id").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = rows[0].keys() if rows else ["id", "ts", "kind", "name"]
    w.writerow(cols)
    for r in rows:
        w.writerow([_csv_safe(r[c]) for c in cols])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=gatekeeper-usage-{now_ist():%Y-%m-%d}.csv"})


@app.get("/admin/usage/archive/<name>")
@admin_required
def admin_usage_archive(name):
    if not re.fullmatch(r"events-\d{4}-\d{2}\.jsonl\.gz", name):
        abort(404)
    path = os.path.join(ARCHIVE_DIR, name)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype="application/gzip", as_attachment=True, download_name=name)


@app.route("/admin/vehicles/<int:vehicle_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_vehicle(vehicle_id):
    db = get_db()
    row = db.execute(
        """
        SELECT v.id AS vehicle_id, v.plate, v.house_id,
               h.number AS house_number, h.floor AS house_floor,
               h.owner_name, h.phone
        FROM vehicles v JOIN houses h ON h.id = v.house_id
        WHERE v.id = ?
        """,
        (vehicle_id,),
    ).fetchone()
    if not row:
        flash("Vehicle not found", "error")
        return redirect(url_for("vehicles_list"))

    if request.method == "POST":
        new_plate = normalise_plate(request.form.get("plate", ""))
        new_owner = request.form.get("owner_name", "").strip()
        new_phone = request.form.get("phone", "").strip()
        new_number = validate_house_number(request.form.get("number", ""))
        new_floor = validate_floor(request.form.get("floor", ""))

        # Validations
        if not new_plate:
            flash("Vehicle number is required", "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))

        if not new_owner:
            flash("Owner name is required", "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))
        if not new_phone:
            flash("Phone number is required", "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))
        new_phone = normalize_phone(new_phone)
        if not new_phone:
            flash(PHONE_ERROR, "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))
        if new_number is None:
            flash(f"House number must be between {HOUSE_NUMBER_MIN} and {HOUSE_NUMBER_MAX}", "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))
        if new_floor is None:
            flash("Please pick a floor", "error")
            return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))

        # Plate uniqueness (skip self)
        if new_plate != row["plate"]:
            clash = db.execute(
                "SELECT v.plate, h.number, h.floor FROM vehicles v "
                "JOIN houses h ON h.id = v.house_id "
                "WHERE UPPER(v.plate) = UPPER(?) AND v.id != ?",
                (new_plate, vehicle_id),
            ).fetchone()
            if clash:
                fl = FLOOR_LABELS.get(clash["floor"], clash["floor"]) if clash["floor"] else ""
                host = f"{clash['number']} ({fl})" if fl else clash["number"]
                flash(f"Vehicle {new_plate} is already registered to {host}", "error")
                return redirect(url_for("admin_edit_vehicle", vehicle_id=vehicle_id))

        # Resolve target house: existing (number, floor) → reuse; else create new.
        # Several profiles can share a house, so match on the phone too.
        target_house = db.execute(
            "SELECT id FROM houses WHERE number = ? AND floor IS ? AND phone = ? ORDER BY id LIMIT 1",
            (new_number, new_floor, new_phone),
        ).fetchone()
        old_house_id = row["house_id"]
        if target_house:
            target_house_id = target_house["id"]
            db.execute("UPDATE houses SET owner_name = ? WHERE id = ?", (new_owner, target_house_id))
        else:
            cur = db.execute(
                "INSERT INTO houses (number, owner_name, phone, floor) VALUES (?, ?, ?, ?)",
                (new_number, new_owner, new_phone, new_floor),
            )
            target_house_id = cur.lastrowid

        # Move + rename the vehicle.
        db.execute(
            "UPDATE vehicles SET house_id = ?, plate = ? WHERE id = ?",
            (target_house_id, new_plate, vehicle_id),
        )

        # If the vehicle was renamed, sync any movement-log rows so the log
        # still searches and displays the new plate.
        if new_plate != row["plate"]:
            db.execute(
                "UPDATE movements SET plate = ? WHERE plate = ?",
                (new_plate, row["plate"]),
            )

        # Movement rows still point at old_house_id (kept as-is, history fact).
        # If old house has no remaining vehicles, drop it.
        if old_house_id != target_house_id:
            remaining = db.execute(
                "SELECT COUNT(*) c FROM vehicles WHERE house_id = ?",
                (old_house_id,),
            ).fetchone()["c"]
            if remaining == 0:
                db.execute("DELETE FROM houses WHERE id = ?", (old_house_id,))

        db.commit()
        flash(f"Updated vehicle {new_plate}", "ok")
        return redirect(url_for("vehicles_list"))

    return render_template("vehicle_edit.html", v=row)


@app.post("/admin/vehicles/<int:vehicle_id>/delete")
@admin_required
def admin_delete_vehicle(vehicle_id):
    db = get_db()
    row = db.execute(
        "SELECT v.plate, h.id AS house_id, h.number AS house_number "
        "FROM vehicles v JOIN houses h ON h.id = v.house_id "
        "WHERE v.id = ?",
        (vehicle_id,),
    ).fetchone()
    if not row:
        flash("Vehicle not found", "error")
        return redirect(url_for("vehicles_list"))
    db.execute("DELETE FROM vehicles WHERE id = ?", (vehicle_id,))
    # If this was the house's last vehicle, drop the house too — fully
    # vehicle-centric model: a house only exists while it has vehicles.
    remaining = db.execute(
        "SELECT COUNT(*) c FROM vehicles WHERE house_id = ?",
        (row["house_id"],),
    ).fetchone()["c"]
    if remaining == 0:
        db.execute("DELETE FROM houses WHERE id = ?", (row["house_id"],))
        db.commit()
        flash(f"Removed vehicle {row['plate']} (house {row['house_number']} had no other vehicles, also deleted)", "ok")
    else:
        db.commit()
        flash(f"Removed vehicle {row['plate']} from house {row['house_number']}", "ok")
    return redirect(url_for("vehicles_list"))


@app.post("/admin/staff-blocks/clear")
@admin_required
def admin_clear_staff_blocks():
    db = get_db()
    db.execute("DELETE FROM staff_login_failures")
    db.commit()
    flash("Staff sign-in unblocked on all devices.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/logs/clear")
@admin_required
def admin_clear_logs():
    confirm = request.form.get("confirm", "")
    if confirm != "CLEAR":
        flash("Type CLEAR to confirm clearing all logs", "error")
        return redirect(url_for("admin"))
    db = get_db()
    n = db.execute("SELECT COUNT(*) c FROM movements").fetchone()["c"]
    db.execute("DELETE FROM movements")
    db.commit()
    flash(f"Cleared {n} log entries", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/logs/clear-older")
@admin_required
def admin_clear_older():
    try:
        days = int(request.form.get("days", "30"))
    except ValueError:
        flash("Days must be a number", "error")
        return redirect(url_for("admin"))
    if days < 1:
        flash("Days must be at least 1", "error")
        return redirect(url_for("admin"))
    cutoff = (now_ist() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    db = get_db()
    cur = db.execute("DELETE FROM movements WHERE ts < ?", (cutoff,))
    db.commit()
    flash(f"Deleted {cur.rowcount} log entries older than {days} day(s)", "ok")
    return redirect(url_for("admin"))


def _csv_safe(value):
    """Stop spreadsheet apps running typed text as a formula (=, +, -, @, tab, CR).
    Phone numbers like '+91…' are left alone; they're digits, not formulas."""
    v = "" if value is None else str(value)
    if v and v[0] in "=+-@\t\r" and not re.fullmatch(r"\+?\d[\d ]*", v):
        return "'" + v
    return v


@app.route("/admin/logs/export.csv")
@admin_required
def admin_export_csv():
    db = get_db()
    rows = db.execute(
        """
        SELECT m.ts, m.plate, m.direction, m.kind,
               h.number AS house_number, h.floor,
               m.visitor_name, m.visitor_phone, m.note
        FROM movements m LEFT JOIN houses h ON h.id = m.house_id
        ORDER BY m.id DESC
        """
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["timestamp", "vehicle", "direction", "type",
                "house", "floor", "visitor_name", "visitor_phone", "note"])
    for r in rows:
        w.writerow([_csv_safe(v) for v in (
            r["ts"], r["plate"], r["direction"], r["kind"],
            r["house_number"] or "", r["floor"] or "",
            r["visitor_name"] or "", r["visitor_phone"] or "", r["note"] or "")])
    stamp = now_ist().strftime("%Y%m%d-%H%M%S")
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="gatekeeping-logs-{stamp}.csv"'},
    )


@app.cli.command("init-db")
def init_db_cmd():
    init_db()
    print(f"Initialised {DB_PATH}")


@app.cli.command("seed")
def seed_cmd():
    init_db()
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    seed = [
        ("A-101", "Sharma",    "9876500001", [("DL3CAB1234", "Maruti Swift", "White")]),
        ("A-102", "Kapoor",    "9876500002", [("DL8CAF7788", "Honda City", "Silver")]),
        ("A-103", "Verma",     "9876500003", []),
        ("B-201", "Iyer",      "9876500004", [("DL12CK4321", "Hyundai Creta", "Black"),
                                                ("DL12CB9090", "Activa", "Grey")]),
        ("B-202", "Banerjee",  "9876500005", [("HR26DK5566", "Toyota Innova", "White")]),
        ("C-301", "Khan",      "9876500006", [("DL5CN1212", "Nissan Magnite", "Red")]),
    ]
    for number, owner, phone, vehicles in seed:
        cur = db.execute(
            "INSERT OR IGNORE INTO houses (number, owner_name, phone) VALUES (?, ?, ?)",
            (number, owner, phone),
        )
        if cur.rowcount == 0:
            hid = db.execute("SELECT id FROM houses WHERE number = ?", (number,)).fetchone()["id"]
        else:
            hid = cur.lastrowid
        for plate, mm, colour in vehicles:
            db.execute(
                "INSERT OR IGNORE INTO vehicles (house_id, plate, make_model, colour) VALUES (?, ?, ?, ?)",
                (hid, plate, mm, colour),
            )
    db.commit()
    db.close()
    print("Seeded 6 houses with sample vehicles.")


# ---- New resident UI (the default; old one at /old) -----------------------------------------------------
# Same database and the same PIN / SMS-code views as the old pages; see _new_ui().
def _wa_number(phone):
    d = re.sub(r"\D", "", phone or "")
    return "91" + d if len(d) == 10 else d


def _phone_public(row):
    if not PHONE_MASKING_ENABLED:
        return True
    return not row["phone_masked"] or role_at_least("guard")


@app.get("/")
def new_index():
    return render_template("new/home.html")


@app.get("/api/find")
def new_api_find():
    """Live search. by=vehicle: at least 4 digits of the number (or the full number);
    by=house: a 3-digit house number → every owner of that house."""
    db = get_db()
    by, q = request.args.get("by", "vehicle"), normalise_plate(request.args.get("q", ""))
    out = {"residents": [], "visitors": []}
    if by == "house":
        if not re.fullmatch(r"\d{3}", q):
            log_event("search", "find", by="house", q=request.args.get("q", ""), n=None, short=True)
            return jsonify({**out, "need": "house"})
        rows = db.execute(
            "SELECT h.*, (SELECT GROUP_CONCAT(plate, ' ') FROM vehicles WHERE house_id = h.id) AS plates "
            "FROM houses h WHERE h.number = ? ORDER BY CASE LOWER(COALESCE(h.floor, '')) WHEN 'ground' THEN 1 "
            "WHEN 'first' THEN 2 WHEN 'second' THEN 3 WHEN 'third' THEN 4 WHEN 'fourth' THEN 5 ELSE 0 END, h.id",
            (q,)).fetchall()
        for h in rows:
            show = _phone_public(h)
            out["residents"].append({
                "plates": (h["plates"] or "").split(), "name": h["owner_name"] or "", "house": h["number"],
                "floor": FLOOR_LABELS.get(h["floor"], h["floor"]) if h["floor"] else "",
                "phone": h["phone"] if show else "", "wa": _wa_number(h["phone"]) if show else ""})
        log_event("search", "find", by="house", q=request.args.get("q", ""), n=len(out["residents"]),
                  results=_result_rows(out["residents"]))
        return jsonify(out)
    if len(re.sub(r"\D", "", q)) < FIND_PARTIAL_MIN_DIGITS:
        log_event("search", "find", by="vehicle", q=request.args.get("q", ""), n=None, short=True)
        return jsonify({**out, "need": "vehicle"})
    like = f"%{q}%"
    seen = set()
    for r in db.execute(
            "SELECT v.plate, h.number, h.floor, h.owner_name, h.phone, h.phone_masked "
            "FROM vehicles v JOIN houses h ON h.id = v.house_id WHERE UPPER(v.plate) LIKE ? "
            "ORDER BY UPPER(v.plate) = ? DESC, v.plate LIMIT 20", (like, q)):
        show = _phone_public(r)
        seen.add(r["plate"].upper())
        out["residents"].append({
            "plate": r["plate"], "name": r["owner_name"] or "", "house": r["number"],
            "floor": FLOOR_LABELS.get(r["floor"], r["floor"]) if r["floor"] else "",
            "phone": r["phone"] if show else "", "wa": _wa_number(r["phone"]) if show else ""})
    for r in db.execute(
            "SELECT m.plate, m.ts, COALESCE(h.number, m.visitor_house) AS house FROM movements m "
            "LEFT JOIN houses h ON h.id = m.house_id WHERE m.id IN "
            "(SELECT MAX(id) FROM movements WHERE UPPER(plate) LIKE ? GROUP BY UPPER(plate)) "
            "ORDER BY m.id DESC LIMIT 10", (like,)):
        if r["plate"].upper() in seen:
            continue
        ts = _parse_ts(r["ts"])
        out["visitors"].append({"plate": r["plate"], "house": (r["house"] or "").split(" ")[0],
                                "when": ts.strftime("%d %b, %I:%M %p").replace(" 0", " ") if ts else ""})
    log_event("search", "find", by="vehicle", q=request.args.get("q", ""), n=len(out["residents"]),
              visitors=len(out["visitors"]), results=_result_rows(out["residents"] + out["visitors"]))
    return jsonify(out)


@app.get("/app.webmanifest")
def new_manifest():
    data = {"name": "Gatekeeper · Sector 7 Pocket C", "short_name": "Gatekeeper",
            "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#ffffff", "theme_color": "#1e3a8a",
            "icons": [{"src": url_for("static", filename="icon-192.png"), "sizes": "192x192", "type": "image/png"},
                      {"src": url_for("static", filename="icon-512.png"), "sizes": "512x512", "type": "image/png"}]}
    resp = app.response_class(json.dumps(data), mimetype="application/manifest+json")
    return resp


@app.post("/me/setup")
@resident_required
def new_me_setup():
    """First visit: name, house, floor and the first vehicle in one go."""
    db, phone = get_db(), current_resident_phone()
    if _profile(db, phone):
        return redirect(url_for("new_me"))
    name = request.form.get("owner_name", "").strip()
    number = validate_house_number(request.form.get("number", ""))
    floor_raw = request.form.get("floor", "").strip()
    floor = validate_floor(floor_raw) if floor_raw else None
    plate = normalise_plate(request.form.get("plate", ""))
    problem = None
    if not name:
        problem = "Please enter your name · अपना नाम लिखें"
    elif number is None:
        problem = f"House number {HOUSE_NUMBER_MIN}–{HOUSE_NUMBER_MAX} · मकान नंबर"
    elif floor_raw and floor is None:
        problem = "Please pick a floor"
    elif not plate:
        problem = "Please enter your vehicle number · गाड़ी नंबर लिखें"
    else:
        owner = _plate_owner(db, plate)
        if owner:
            log_event("profile", "plate_taken", phone=phone, plate=plate, owner_house=owner["number"])
            problem = (f"{plate} is already registered to {owner['owner_name']} (house {owner['number']}, "
                       f"{filter_phone(owner['phone'])}). Ask them or the admin to remove it first.")
    if problem:
        flash(problem, "error")
        return render_template("new/me.html", prof=None, vehicles=[], phone=phone, form=request.form)
    hid = db.execute("INSERT INTO houses (number, owner_name, phone, floor) VALUES (?, ?, ?, ?)",
                     (number, name, phone, floor)).lastrowid
    db.execute("INSERT INTO vehicles (house_id, plate) VALUES (?, ?)", (hid, plate))
    db.commit()
    log_event("profile", "profile_created", phone=phone, by="resident",
              after={"name": name, "house": str(number), "floor": floor, "plates": [plate]})
    flash("Saved · सेव हो गया", "ok")
    return redirect(url_for("new_me"))


@app.post("/me/details")
@resident_required
def new_me_details():
    db, phone = get_db(), current_resident_phone()
    prof = _profile(db, phone)
    if not prof:
        return redirect(url_for("new_me"))
    name = request.form.get("owner_name", "").strip()
    number = validate_house_number(request.form.get("number", ""))
    floor_raw = request.form.get("floor", "").strip()
    floor = validate_floor(floor_raw) if floor_raw else None
    if not name or number is None or (floor_raw and floor is None):
        flash("Please fill name and house number (" + f"{HOUSE_NUMBER_MIN}–{HOUSE_NUMBER_MAX})", "error")
        return redirect(url_for("new_me", edit=1))
    db.execute("UPDATE houses SET owner_name = ?, number = ?, floor = ? WHERE id = ?",
               (name, number, floor, prof["id"]))
    db.commit()
    log_event("profile", "details_changed", phone=phone, by="resident",
              before={"name": prof["owner_name"], "house": prof["number"], "floor": prof["floor"]},
              after={"name": name, "house": str(number), "floor": floor})
    flash("Saved · सेव हो गया", "ok")
    return redirect(url_for("new_me"))


@app.post("/me/vehicles")
@resident_required
def new_me_vehicle_add():
    db, phone = get_db(), current_resident_phone()
    prof = _profile(db, phone)
    if not prof:
        return redirect(url_for("new_me"))
    plate = normalise_plate(request.form.get("plate", ""))
    if not plate:
        flash("Please enter the vehicle number · गाड़ी नंबर लिखें", "error")
        return redirect(url_for("new_me", add=1))
    if db.execute("SELECT 1 FROM vehicles WHERE house_id = ? AND UPPER(plate) = ?", (prof["id"], plate)).fetchone():
        flash(f"{plate} is already in your list", "ok")
        return redirect(url_for("new_me"))
    owner = _plate_owner(db, plate, prof["id"])
    if owner:
        log_event("profile", "plate_taken", phone=phone, plate=plate, owner_house=owner["number"])
        flash(f"{plate} is already registered to {owner['owner_name']} (house {owner['number']}, "
              f"{filter_phone(owner['phone'])}). Ask them or the admin to remove it first.", "error")
        return redirect(url_for("new_me", add=1))
    db.execute("INSERT INTO vehicles (house_id, plate) VALUES (?, ?)", (prof["id"], plate))
    db.commit()
    log_event("profile", "vehicle_added", phone=phone, by="resident", plate=plate, house=prof["number"])
    flash(f"{plate} added · जुड़ गई", "ok")
    return redirect(url_for("new_me"))


@app.post("/me/vehicles/<int:vehicle_id>/remove")
@resident_required
def new_me_vehicle_remove(vehicle_id):
    db, phone = get_db(), current_resident_phone()
    prof = _profile(db, phone)
    row = db.execute("SELECT id, plate FROM vehicles WHERE id = ? AND house_id = ?",
                     (vehicle_id, prof["id"] if prof else -1)).fetchone()
    if not row:          # not this resident's vehicle
        abort(404)
    db.execute("UPDATE movements SET vehicle_id = NULL WHERE vehicle_id = ?", (row["id"],))
    db.execute("DELETE FROM vehicles WHERE id = ?", (row["id"],))
    db.commit()
    log_event("profile", "vehicle_removed", phone=phone, by="resident", plate=row["plate"], house=prof["number"])
    flash(f"{row['plate']} removed · हटा दी", "ok")
    return redirect(url_for("new_me"))


# The shared resident views, served at /me… with the new templates.
for _path, _view, _methods in (
        ("/me", me, ["GET"]),
        ("/me/login", resident_login, ["GET", "POST"]),
        ("/me/logout", resident_logout, ["POST"]),
        ("/me/get-pin", get_pin, ["GET", "POST"]),
        ("/me/set-pin", set_pin, ["GET", "POST"]),
        ("/me/change-pin", change_pin, ["GET", "POST"])):
    app.add_url_rule(_path, "new_" + _view.__name__, _view, methods=_methods)


@app.route("/new", methods=["GET", "POST"])
@app.route("/new/<path:rest>", methods=["GET", "POST"])
def new_ui_moved(rest=""):
    """The new design was tried at /new; saved home-screen icons and links still work."""
    qs = request.query_string.decode()
    return redirect("/" + rest + ("?" + qs if qs else ""), code=308)


# Make sure the schema exists when the module is imported by gunicorn or Flask.
init_db()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5057))
    # Loopback by default: Flask's debugger allows code execution, so never
    # expose it to the LAN. To test from a phone on your Wi-Fi, set
    # GK_HOST=0.0.0.0 deliberately (and keep GK_DEBUG off).
    app.run(host=os.environ.get("GK_HOST", "127.0.0.1"), port=port,
            debug=os.environ.get("GK_DEBUG", "").lower() in ("1", "true", "yes"))
