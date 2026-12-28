#!/usr/bin/env python3
"""Generate a narrated (Hindi) screen-recorded tutorial for Gatekeeper.

Pipeline:  storyboard.yaml → Polly TTS per step → Playwright recording
           (local demo server, paced by narration length) → ffmpeg mux.

Usage (from tutorial/):
    .venv/bin/python make_video.py storyboards/guard.yaml
    .venv/bin/python make_video.py storyboards/guard.yaml --voice Kajal --engine neural

Outputs land in tutorial/out/<name>.mp4 (+ .srt). Always runs against a
throwaway local server on 127.0.0.1 with a temp SQLite DB — never prod.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
CACHE = HERE / "cache" / "tts"
OUT = HERE / "out"
HOOK_SECRET = "tutorial-hook-secret"  # local demo server only

# --------------------------------------------------------------------------
# Visual overlay injected into every page: a fake cursor + click ripple +
# element highlight. Playwright recordings don't show a pointer otherwise.
# --------------------------------------------------------------------------
OVERLAY_JS = r"""
(() => {
  if (window.__gkOverlay) return; window.__gkOverlay = true;
  const css = `
    #__gk_cursor{position:fixed;left:0;top:0;width:22px;height:22px;margin:-11px 0 0 -11px;
      border-radius:50%;background:rgba(239,68,68,.55);border:2px solid #fff;
      box-shadow:0 1px 6px rgba(0,0,0,.35);z-index:2147483647;pointer-events:none;
      transition:transform .12s}
    #__gk_cursor.down{transform:scale(.7)}
    .__gk_ripple{position:fixed;width:16px;height:16px;margin:-8px 0 0 -8px;border-radius:50%;
      border:3px solid rgba(239,68,68,.85);z-index:2147483646;pointer-events:none;
      animation:__gkr .6s ease-out forwards}
    @keyframes __gkr{to{transform:scale(4.5);opacity:0}}
    .__gk_hl{outline:3px solid #f59e0b !important;outline-offset:3px !important;
      border-radius:6px;animation:__gkp 1s ease-in-out infinite}
    @keyframes __gkp{50%{outline-color:rgba(245,158,11,.35)}}`;
  const add = () => {
    const s = document.createElement('style'); s.textContent = css; document.head.appendChild(s);
    const c = document.createElement('div'); c.id = '__gk_cursor';
    c.style.left = (window.__gkX ?? innerWidth/2) + 'px';
    c.style.top  = (window.__gkY ?? innerHeight*0.6) + 'px';
    document.body.appendChild(c);
  };
  if (document.body) add(); else document.addEventListener('DOMContentLoaded', add);
  window.addEventListener('mousemove', e => {
    const c = document.getElementById('__gk_cursor'); if (!c) return;
    c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px';
  }, true);
  window.__gkRipple = (x, y) => {
    const r = document.createElement('div'); r.className = '__gk_ripple';
    r.style.left = x + 'px'; r.style.top = y + 'px'; document.body.appendChild(r);
    setTimeout(() => r.remove(), 700);
    const c = document.getElementById('__gk_cursor');
    if (c) { c.classList.add('down'); setTimeout(() => c.classList.remove('down'), 150); }
  };
  window.__gkSms = (text, ms) => {  // fake Android "new message" banner
    const b = document.createElement('div');
    b.style.cssText = 'position:fixed;left:10px;right:10px;top:10px;z-index:2147483645;' +
      'background:#fff;border-radius:16px;padding:12px 14px;font:15px/1.35 system-ui,sans-serif;' +
      'box-shadow:0 8px 28px rgba(0,0,0,.35);transform:translateY(-130%);transition:transform .35s';
    b.innerHTML = '<div style="font-size:12px;color:#6b7280;margin-bottom:3px">💬 Messages · now</div>' +
      '<div style="font-weight:600;color:#111">' + text + '</div>';
    document.body.appendChild(b);
    requestAnimationFrame(() => { b.style.transform = 'translateY(0)'; });
    setTimeout(() => { b.style.transform = 'translateY(-130%)'; setTimeout(() => b.remove(), 400); }, ms);
  };
  window.__gkHighlight = (sel, ms) => {
    const el = document.querySelector(sel); if (!el) return false;
    el.classList.add('__gk_hl'); setTimeout(() => el.classList.remove('__gk_hl'), ms);
    return true;
  };
})();
"""


# --------------------------------------------------------------------------
# TTS (Amazon Polly), cached by (voice, engine, text)
# --------------------------------------------------------------------------
def tts(text, voice, engine, profile):
    CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{voice}|{engine}|{text}".encode()).hexdigest()[:16]
    path = CACHE / f"{key}.mp3"
    if not path.exists():
        import boto3
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        polly = session.client("polly", region_name="us-east-1")
        resp = polly.synthesize_speech(
            Text=text, VoiceId=voice, Engine=engine,
            LanguageCode="hi-IN", OutputFormat="mp3", SampleRate="24000",
        )
        path.write_bytes(resp["AudioStream"].read())
    return path, probe_duration(path)


def probe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


# --------------------------------------------------------------------------
# Throwaway demo server + seed data (local only)
# --------------------------------------------------------------------------
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fake_plate_reader(plate):
    """Local stand-in for Gemini: every plate photo reads as `plate`. Returns its base URL."""
    import http.server
    import threading
    reply = json.dumps({"candidates": [{"content": {"parts": [{"text": plate}]}}]}).encode()

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def fake_camera_file(image):
    """Chromium's fake webcam plays a .y4m file; make one from a still image."""
    src = HERE / image
    y4m = CACHE.parent / f"{src.stem}.y4m"
    if not y4m.exists() or y4m.stat().st_mtime < src.stat().st_mtime:
        y4m.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(src), "-t", "2", "-r", "15",
                        "-pix_fmt", "yuv420p", "-vf", "scale=640:360", str(y4m)], check=True)
    return y4m


def start_server(db_path, port, log_path, extra_env=None):
    env = dict(os.environ, GK_DB=str(db_path), ADMIN_PASSWORD="admin",
               GUARD_PASSWORD="guard", GK_SECRET="tutorial-demo-secret", TZ="Asia/Kolkata",
               # Code-by-SMS flow: the "phone" is simulated by the sms action, so the
               # wake-up ping goes to a closed local port.
               GK_SMS_HOOK_SECRET=HOOK_SECRET, GK_PHONE_WEBHOOK_URL="http://127.0.0.1:9/")
    env.pop("GK_PIN_REQUEST_NUMBER", None)
    for k in ("GK_GEMINI_API_KEY", "GK_GEMINI_URL", "GK_PHOTOS_DIR"):   # never a real key / prod photos
        env.pop(k, None)
    env.update(extra_env or {})
    gunicorn = REPO / ".venv" / "bin" / "gunicorn"
    proc = subprocess.Popen(
        [str(gunicorn), "--workers", "1", "--threads", "4",
         "--bind", f"127.0.0.1:{port}", "app:app"],
        cwd=REPO, env=env, stdout=open(log_path, "w"), stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            urllib.request.urlopen(base + "/login", timeout=1)
            return proc, base
        except Exception:
            if proc.poll() is not None:
                sys.exit(f"demo server died — see {log_path}")
            time.sleep(0.25)
    proc.kill()
    sys.exit(f"demo server didn't come up — see {log_path}")


def seed(db_path, fixtures):
    """Random demo data from seed_demo.build_dataset() + storyboard fixtures.
    Written straight into the local SQLite file — seed_demo.main() is never
    called because its default path writes to prod over flyctl."""
    sys.path.insert(0, str(REPO))
    import seed_demo  # noqa: E402  (module import only runs random.seed(42))
    houses, house_plates, movements = seed_demo.build_dataset()

    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    house_ids, plate_to_vid, plate_to_hid = {}, {}, {}
    for i, (num, fl, owner, phone) in enumerate(houses):
        cur = c.execute("INSERT INTO houses (number, owner_name, phone, floor) VALUES (?,?,?,?)",
                        (num, owner, phone, fl))
        house_ids[i] = cur.lastrowid
        for p in house_plates[i]:
            vid = c.execute("INSERT INTO vehicles (house_id, plate) VALUES (?,?)",
                            (cur.lastrowid, p)).lastrowid
            plate_to_vid[p], plate_to_hid[p] = vid, cur.lastrowid
    first_hid_by_num = {}
    for i, (num, *_rest) in enumerate(houses):
        first_hid_by_num.setdefault(num, house_ids[i])
    for plate, kind, direction, num, ts in movements:
        c.execute("INSERT INTO movements (house_id, vehicle_id, plate, kind, direction, ts) "
                  "VALUES (?,?,?,?,?,?)",
                  (plate_to_hid.get(plate, first_hid_by_num.get(num)), plate_to_vid.get(plate),
                   plate, kind, direction, seed_demo.fmt_ts(ts)))

    # Fixtures: fixed houses/plates the narration refers to. Remove anything in
    # the random data that would collide (same unit, or same last-4 digits) so
    # on-camera searches return exactly one result.
    reserved_last4 = set(fixtures.get("reserved_last4", []))
    for h in fixtures.get("houses", []):
        reserved_last4.update(p[-4:] for p in h["plates"])
    for last4 in reserved_last4:
        c.execute("DELETE FROM movements WHERE plate LIKE ?", (f"%{last4}",))
        c.execute("DELETE FROM vehicles WHERE plate LIKE ?", (f"%{last4}",))
    for part in fixtures.get("reserved_contains", []):  # keep partial searches clean
        c.execute("DELETE FROM movements WHERE plate LIKE ?", (f"%{part}%",))
        c.execute("DELETE FROM vehicles WHERE plate LIKE ?", (f"%{part}%",))
    for num in fixtures.get("reserved_houses", []):  # house searches show only the fixture owners
        for old in c.execute("SELECT id FROM houses WHERE number=?", (str(num),)).fetchall():
            c.execute("DELETE FROM movements WHERE house_id=?", (old["id"],))
            c.execute("DELETE FROM vehicles WHERE house_id=?", (old["id"],))
            c.execute("DELETE FROM houses WHERE id=?", (old["id"],))
    for h in fixtures.get("houses", []):
        h.setdefault("floor", None)
        old = c.execute("SELECT id FROM houses WHERE number=? AND floor IS ?",
                        (h["number"], h["floor"])).fetchone()
        if old:
            c.execute("DELETE FROM movements WHERE house_id=?", (old["id"],))
            c.execute("DELETE FROM vehicles WHERE house_id=?", (old["id"],))
            c.execute("DELETE FROM houses WHERE id=?", (old["id"],))
        hid = c.execute("INSERT INTO houses (number, owner_name, phone, floor) VALUES (?,?,?,?)",
                        (h["number"], h["owner"], h["phone"], h["floor"])).lastrowid
        for p in h["plates"]:
            c.execute("INSERT INTO vehicles (house_id, plate) VALUES (?,?)", (hid, p))
    # Visitor gate entries: {plate, house, minutes_ago, photo: assets/x.jpg}
    import datetime as _dt
    photos = Path(db_path).parent / "photos"   # the app's default PHOTOS_DIR (next to the DB)
    for v in fixtures.get("visitors", []):
        c.execute("DELETE FROM movements WHERE plate LIKE ?", (f"%{v['plate'][-4:]}",))
        c.execute("DELETE FROM vehicles WHERE plate LIKE ?", (f"%{v['plate'][-4:]}",))
        ts = _dt.datetime.now() - _dt.timedelta(minutes=v.get("minutes_ago", 60))
        rel = None
        if v.get("photo"):
            rel = f"{ts:%Y-%m}/{ts:%Y-%m-%d}-demo{Path(v['photo']).suffix}"
            (photos / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(HERE / v["photo"], photos / rel)
        c.execute("INSERT INTO movements (plate, kind, direction, ts, visitor_house, photo, plate_read) "
                  "VALUES (?, 'visitor', 'in', ?, ?, ?, ?)",
                  (v["plate"], seed_demo.fmt_ts(ts), str(v["house"]), rel, 1 if rel else None))
    c.commit()
    c.close()


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
class Director:
    def __init__(self, page, base):
        self.page, self.base = page, base
        w, h = page.evaluate("[innerWidth, innerHeight]")
        self.x, self.y = w / 2, h * 0.6
        self.code = ""

    def _sync_cursor(self):
        self.page.evaluate(f"window.__gkX={self.x}; window.__gkY={self.y}")

    def move_to(self, locator):
        # Live-refreshing tables (Recent activity) can replace the element
        # mid-action; locators re-resolve on each call, so just retry.
        for attempt in range(10):
            try:
                locator.scroll_into_view_if_needed(timeout=2000)
                box = locator.bounding_box(timeout=2000)
                if box:
                    break
            except Exception:
                if attempt == 9:
                    raise
            self.page.wait_for_timeout(1000 * (0.2))
        tx, ty = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        steps = 18
        for i in range(1, steps + 1):
            f = i / steps
            f = f * f * (3 - 2 * f)  # smoothstep easing
            self.page.mouse.move(self.x + (tx - self.x) * f, self.y + (ty - self.y) * f)
            self.page.wait_for_timeout(1000 * (0.025))
        self.x, self.y = tx, ty
        self._sync_cursor()

    def tap(self, locator):
        self.move_to(locator)
        self.page.wait_for_timeout(1000 * (0.15))
        self.page.evaluate(f"window.__gkRipple({self.x},{self.y})")
        self.page.mouse.click(self.x, self.y)

    def _loc(self, sel):
        loc = self.page.locator(sel).first
        loc.wait_for(state="visible", timeout=8000)
        return loc

    def run(self, action):
        (kind, arg), = action.items()
        p = self.page
        if kind == "goto":
            p.goto(self.base + arg)
            p.wait_for_load_state("networkidle")
        elif kind == "wait":
            self.page.wait_for_timeout(1000 * (float(arg)))
        elif kind == "click":
            loc = self._loc(arg)
            for _ in range(40):  # buttons may render disabled until async state settles
                if loc.is_enabled():
                    break
                self.page.wait_for_timeout(1000 * (0.1))
            url_before = p.url
            self.tap(loc)
            self.page.wait_for_timeout(1000 * (0.3))
            if p.url != url_before:
                p.wait_for_load_state("networkidle")
                p.mouse.move(self.x, self.y)  # re-place the overlay cursor on the new page
            else:
                try:
                    p.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
        elif kind == "sms":
            # Play the admin's phone: fetch the queued SMS from the local server
            # and show it as an incoming-message banner. {code} in later `type`
            # actions is replaced by the 6 digits.
            def call(path):
                req = urllib.request.Request(self.base + path, headers={"X-Hook-Token": HOOK_SECRET})
                return urllib.request.urlopen(req, timeout=5).read().decode()
            text, m = "", None
            for _ in range(30):  # the form POST may still be in flight
                to = call("/hooks/outbox/next")
                if to:
                    text = call("/hooks/outbox/text?to=" + urllib.parse.quote(to.strip()))
                    m = re.search(r"\d{6}", text)
                    break
                p.wait_for_timeout(300)  # not time.sleep: lets the route handler forward the POST
            if not m:
                p.screenshot(path=str(OUT / "sms_debug.png"))
                raise RuntimeError(f"no code queued for the demo phone (got {text!r}); see out/sms_debug.png")
            self.code = m.group(0)
            p.evaluate("([t, ms]) => window.__gkSms(t, ms)", [text, int(float(arg) * 1000)])
            self.page.wait_for_timeout(1000 * (float(arg)))
        elif kind == "type":
            sel, text = arg
            text = str(text).replace("{code}", self.code)
            loc = self._loc(sel)
            self.tap(loc)
            loc.fill("")
            p.keyboard.type(str(text), delay=140)
            self.page.wait_for_timeout(1000 * (0.5))  # let live search / lookup respond
        elif kind == "photo":
            # Tap a button that opens the camera / file picker and hand it a picture.
            sel, image = arg
            loc = self._loc(sel)
            with p.expect_file_chooser() as fc:
                self.tap(loc)
            fc.value.set_files(str(HERE / image))
            self.page.wait_for_timeout(1000 * (0.8))
        elif kind == "select":
            sel, value = arg
            loc = self._loc(sel)
            self.move_to(loc)
            p.evaluate(f"window.__gkRipple({self.x},{self.y})")
            self.page.wait_for_timeout(1000 * (0.2))
            loc.select_option(value)
            self.page.wait_for_timeout(1000 * (0.5))
        elif kind == "highlight":
            loc = self._loc(arg)
            self.move_to(loc)
            p.evaluate("([s, ms]) => window.__gkHighlight(s, ms)", [arg, 3500])
        elif kind == "scroll":
            if arg == "top":
                p.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
            else:
                p.evaluate("s => document.querySelector(s)?.scrollIntoView({behavior:'smooth', block:'center'})", arg)
            self.page.wait_for_timeout(1000 * (0.9))
        else:
            raise ValueError(f"unknown action {kind!r}")


def record(board, audio, base, raw_dir, headed):
    from playwright.sync_api import sync_playwright

    vp = board.get("viewport", {"width": 390, "height": 844})
    scale = 2
    timeline = []  # (step_index, offset_seconds)
    with sync_playwright() as pw:
        launch_args = []
        if board.get("fake_camera"):   # the camera page sees this picture as the phone camera
            launch_args = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                           f"--use-file-for-fake-video-capture={fake_camera_file(board['fake_camera'])}"]
        browser = pw.chromium.launch(headless=not headed, args=launch_args)
        # Render the phone layout at 2x natively: the window is 2x the phone
        # size and the page's viewport meta is rewritten to the phone width,
        # so Chromium lays out at 390 CSS px and paints at 780 device px.
        # (device_scale_factor alone doesn't help — Playwright's recorder
        # captures CSS-pixel frames and pads them into record_video_size.)
        size = {"width": vp["width"] * scale, "height": vp["height"] * scale}
        ctx = browser.new_context(
            viewport=size, is_mobile=True, device_scale_factor=1,
            locale="en-IN", timezone_id="Asia/Kolkata",
            record_video_dir=str(raw_dir), record_video_size=size,
            permissions=["camera"] if board.get("fake_camera") else [],
        )

        def force_phone_viewport(route):
            # max_redirects=0: hand 302s to the browser so its URL follows the
            # redirect (forms without action= post back to the current URL).
            resp = route.fetch(max_redirects=0)
            if not 200 <= resp.status < 300:
                route.fulfill(response=resp)
                return
            if "text/html" not in resp.headers.get("content-type", ""):
                route.fulfill(response=resp)      # images etc.: pass the bytes through untouched
                return
            body = re.sub(r'(<meta name="viewport" content=")[^"]*"',
                          rf'\g<1>width={vp["width"]}"', resp.text())
            route.fulfill(response=resp, body=body)

        ctx.route(lambda url: "/static/" not in url, force_phone_viewport)
        ctx.add_init_script(OVERLAY_JS)
        if board.get("init_script"):   # e.g. pre-dismiss a first-visit banner, off camera
            ctx.add_init_script(board["init_script"])
        # Pages reached through a redirect skip the route handler, so also fix
        # the viewport meta the moment the parser inserts it.
        ctx.add_init_script("""(() => {
          const fix = () => { const m = document.querySelector('meta[name=viewport]');
            if (m && m.content !== 'width=%d') { m.content = 'width=%d'; } return !!m; };
          if (fix()) return;
          const ob = new MutationObserver(() => { if (fix()) ob.disconnect(); });
          ob.observe(document, {childList: true, subtree: true});
        })();""" % (vp["width"], vp["width"]))
        page = ctx.new_page()
        page.on("dialog", lambda dlg: dlg.accept())   # "Remove …?" confirms: answer OK
        t0 = time.monotonic()  # the recording starts with the page; frames up to `trim` are cut
        if board.get("login") in ("guard", "admin"):   # signed in off camera (inside the cut)
            page.goto(base + ("/admin/login" if board["login"] == "admin" else "/g/login"))
            page.fill("input[name=password]", board["login"])
            with page.expect_navigation():
                page.press("input[name=password]", "Enter")
        page.goto(base + board.get("start_url", "/"))
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1000 * (0.4))
        trim = time.monotonic() - t0  # cut the blank pre-load frames

        d = Director(page, base)
        busy = []
        for i, step in enumerate(board["steps"]):
            dur = audio[i][1] if audio[i] else 0.0
            timing = step.get("timing", "during")
            start = time.monotonic()
            if timing == "after":
                timeline.append((i, start - t0 - trim))
                page.wait_for_timeout(1000 * (dur))
                for a in step.get("do", []):
                    d.run(a)
                busy.append(time.monotonic() - start)
            else:
                timeline.append((i, start - t0 - trim))
                for a in step.get("do", []):
                    try:
                        d.run(a)
                    except Exception:
                        page.screenshot(path=str(OUT / "fail_debug.png"))
                        print(f"  failed in step {i + 1} on {page.url}; see out/fail_debug.png")
                        raise
                busy.append(time.monotonic() - start)  # how long the screen actions took
                remaining = dur - (time.monotonic() - start)
                if remaining > 0:
                    page.wait_for_timeout(1000 * (remaining))
            page.wait_for_timeout(1000 * (float(step.get("pause", 0.6))))
            print(f"  step {i + 1:2d}/{len(board['steps'])} @ {timeline[-1][1]:6.2f}s "
                  f"(narration {dur:.1f}s)")
        page.wait_for_timeout(1000 * (1.0))
        video = page.video
        ctx.close()
        browser.close()
        return Path(video.path()), trim, timeline, busy


# --------------------------------------------------------------------------
# Mux
# --------------------------------------------------------------------------
def srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(board, audio, timeline, path):
    lines, n = [], 0
    for i, off in timeline:
        if not audio[i]:
            continue
        n += 1
        lines += [str(n), f"{srt_time(off)} --> {srt_time(off + audio[i][1])}",
                  board["steps"][i]["say"], ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def mux(raw_video, trim, audio, timeline, srt, out_path):
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{trim:.3f}", "-i", str(raw_video)]
    filters, labels, n_in = [], [], 1
    for i, off in timeline:
        if not audio[i]:
            continue
        cmd += ["-i", str(audio[i][0])]
        ms = max(0, int(off * 1000))
        filters.append(f"[{n_in}:a]adelay={ms}:all=1[a{n_in}]")
        labels.append(f"[a{n_in}]")
        n_in += 1
    filters.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=longest[aout]")
    cmd += ["-i", str(srt)]
    cmd += ["-filter_complex", ";".join(filters),
            "-map", "0:v", "-map", "[aout]", "-map", f"{n_in}:s",
            "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "160k",
            "-c:s", "mov_text", "-metadata:s:s:0", "language=hin",
            "-movflags", "+faststart", str(out_path)]
    subprocess.run(cmd, check=True)


# --------------------------------------------------------------------------
# Per-step screen pieces + stitching
# --------------------------------------------------------------------------
# A full render saves out/<name>_parts/NN.mp4: the silent screen recording of
# step NN, plus manifest.json with how long each step's actions took. To swap a
# voice clip, `--restitch` re-times only the pieces whose clip length changed
# (trim the idle end, or hold the last frame) and stitches everything again.
def _do_hash(step):
    return hashlib.sha1(json.dumps(step.get("do", []), sort_keys=True).encode()).hexdigest()[:12]


def _enc_v():
    return ["-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30"]


def cut_parts(board, name, raw, trim, timeline, busy):
    parts = OUT / f"{name}_parts"
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True)
    raw_len = probe_duration(raw)
    starts = [off + trim for _, off in timeline] + [raw_len]
    steps = []
    for k, (i, _) in enumerate(timeline):
        a, b = starts[k], starts[k + 1]
        piece = parts / f"{i + 1:02d}.mp4"
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw),
                        "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-an", *_enc_v(), str(piece)], check=True)
        step = board["steps"][i]
        steps.append({"piece": piece.name, "length": probe_duration(piece), "busy": busy[k],
                      "pause": float(step.get("pause", 0.6)), "timing": step.get("timing", "during"),
                      "do_hash": _do_hash(step)})
    (parts / "manifest.json").write_text(json.dumps({"steps": steps}, indent=1))


def stitch(board, name, audio):
    parts = OUT / f"{name}_parts"
    mf = parts / "manifest.json"
    if not mf.exists():
        sys.exit(f"no screen pieces in {parts}: run a full render first")
    steps = json.loads(mf.read_text())["steps"]
    if len(steps) != len(board["steps"]):
        sys.exit("the storyboard's steps changed since the recording: run a full render")
    changed = [k + 1 for k, (m, st) in enumerate(zip(steps, board["steps"])) if m["do_hash"] != _do_hash(st)]
    if changed:
        sys.exit(f"screen actions changed in step(s) {changed}: run a full render (no --restitch)")
    work = parts / "_render"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    pieces, offsets, t = [], [], 0.0
    for k, m in enumerate(steps):
        clip = audio[k]
        dur = clip[1] if clip else 0.0
        if m["timing"] == "after":
            need = m["busy"] + m["pause"]       # busy already includes the narration
        else:
            need = max(m["busy"], dur) + m["pause"]
        if k == len(steps) - 1:
            need += 1.0                         # short tail at the very end
        vf = f"tpad=stop_mode=clone:stop_duration={max(0.0, need - m['length']) + 0.1:.3f}"
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(parts / m["piece"])]
        if clip and clip[0]:
            cmd += ["-i", str(clip[0])]
            af = ["-filter_complex", f"[1:a]aresample=48000,apad[a]", "-map", "0:v", "-map", "[a]"]
        else:
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            af = ["-map", "0:v", "-map", "1:a"]
        out_piece = work / m["piece"]
        subprocess.run(cmd + ["-vf", vf + ",setpts=PTS-STARTPTS", *af, "-t", f"{need:.3f}", *_enc_v(),
                              "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000", str(out_piece)], check=True)
        pieces.append(out_piece)
        offsets.append((k, t))
        t += probe_duration(out_piece)
    lst = work / "list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in pieces))
    srt = OUT / f"{name}.srt"
    write_srt(board, audio, offsets, srt)
    out = OUT / f"{name}.mp4"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", str(lst), "-i", str(srt), "-map", "0:v", "-map", "0:a", "-map", "1:s",
                    # Re-encode on the join: copying keeps per-piece timestamp offsets, and the
                    # video then starts a few ms in, so players and thumbnails show black.
                    *_enc_v(), "-c:a", "aac", "-b:a", "160k", "-c:s", "mov_text", "-metadata:s:s:0", "language=hin",
                    "-movflags", "+faststart", str(out)], check=True)
    shutil.rmtree(work, ignore_errors=True)
    return out


# --------------------------------------------------------------------------
def backup_outputs(name):
    """Never lose a render: copy this video's existing files (mp4s, srt, raw
    recording, per-step pieces) to out/_backup/<name>-<time>/ before writing."""
    existing = [p for p in OUT.iterdir()
                if p.name == f"{name}_parts" or (p.is_file() and p.name.split(".")[0] == name)]
    if not existing:
        return
    dest = OUT / "_backup" / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
    dest.mkdir(parents=True)
    for p in existing:
        (shutil.copytree if p.is_dir() else shutil.copy2)(p, dest / p.name)
    print(f"      backed up {len(existing)} existing output(s) → {dest.relative_to(HERE)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("storyboard")
    ap.add_argument("--voice", default="Kajal")
    ap.add_argument("--engine", default="generative", choices=["generative", "neural", "standard"])
    ap.add_argument("--profile", default=None, help="AWS profile for Polly (default chain if unset)")
    ap.add_argument("--headed", action="store_true", help="show the browser while recording")
    ap.add_argument("--dry", action="store_true",
                    help="no TTS: 2.5s per step, keep only the silent recording (checks the actions)")
    ap.add_argument("--silent", action="store_true",
                    help="no voice yet: time each step from its text, save the screen pieces + a silent "
                         "preview; add audio/<video>/NN.mp3 later and run --restitch")
    ap.add_argument("--restitch", action="store_true",
                    help="no re-recording: re-time the saved screen pieces to the current voice clips "
                         "(use after replacing audio/<video>/NN.mp3)")
    args = ap.parse_args()

    board = yaml.safe_load(Path(args.storyboard).read_text(encoding="utf-8"))
    name = board.get("output") or Path(args.storyboard).stem
    OUT.mkdir(exist_ok=True)
    backup_outputs(name)

    print("[1/4] silent: timing from the text" if args.silent else f"[1/4] TTS ({args.voice}/{args.engine})")
    audio = []
    # audio_dir: use pre-recorded clips (NN.mp3 = Nth spoken step) instead of Polly.
    audio_dir = (HERE / board["audio_dir"]) if board.get("audio_dir") else None
    spoken = 0
    for step in board["steps"]:
        if args.silent:
            # Hindi read at ElevenLabs speed 1.2 ≈ 2.6 words/s.
            audio.append((None, 0.6 + len(step["say"].split()) / 2.6) if step.get("say") else None)
        elif audio_dir and step.get("say"):
            spoken += 1
            clip = audio_dir / f"{spoken:02d}.mp3"
            if not clip.exists():
                sys.exit(f"missing voice clip {clip}")
            audio.append((clip, 2.5 if args.dry else probe_duration(clip)))
        elif args.dry:
            audio.append((None, 2.5) if step.get("say") else None)
        else:
            audio.append(tts(step["say"], args.voice, args.engine, args.profile) if step.get("say") else None)
    total = sum(a[1] for a in audio if a)
    print(f"      {sum(1 for a in audio if a)} clips, {total:.1f}s narration")
    if args.restitch:
        out = stitch(board, name, audio)
        print(f"done (re-stitched, no re-recording) → {out}  ({probe_duration(out):.1f}s)")
        return

    work = Path(tempfile.mkdtemp(prefix="gk_tutorial_"))
    db = work / "demo.db"
    print(f"[2/4] demo server (temp DB {db})")
    extra = {}
    if board.get("fake_plate_read"):
        extra = {"GK_GEMINI_API_KEY": "tutorial-fake", "GK_GEMINI_URL": fake_plate_reader(board["fake_plate_read"])}
    proc, base = start_server(db, free_port(), OUT / f"{name}.server.log", extra)
    try:
        assert base.startswith("http://127.0.0.1:"), "refusing to record against a non-local server"
        seed(db, board.get("fixtures", {}))
        print(f"[3/4] recording {base}")
        raw, trim, timeline, busy = record(board, audio, base, work / "raw", args.headed)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    if args.dry:
        shutil.copy(raw, OUT / f"{name}.dry.webm")
        shutil.rmtree(work, ignore_errors=True)
        print(f"dry run ok → {OUT / (name + '.dry.webm')}")
        return
    print("[4/4] cut into one screen piece per step, then stitch")
    cut_parts(board, name, raw, trim, timeline, busy)
    shutil.copy(raw, OUT / f"{name}.raw.webm")
    shutil.rmtree(work, ignore_errors=True)
    out = stitch(board, name, audio)
    if args.silent:
        silent = out.with_name(f"{name}.silent.mp4")
        out.rename(silent)
        out = silent
    print(f"done → {out}  ({probe_duration(out):.1f}s)")


if __name__ == "__main__":
    main()
