"""End-to-end video wall test. Run it with run.sh --wall, which starts the
stack: the backend built from this tree with 4 workers (as in production), its
own Postgres and Redis, a player container whose API_BASE_URL is that backend
and, when FRONTEND_DIR is set, a dashboard container for the phone (same API).
It builds one wall through the API and then, with E2E_PHONE=1, another the way
a person does: from a phone, through the dashboard (P1-P9 below).

Loopback mode. The TVs load the player from http://127.0.0.1:13022 and talk
to the API at http://127.0.0.1:18020 directly, WebSockets and video Range
requests included. Playwright's routing never sees WebSockets: a TV loaded
as https://play.khanshoof.com would open its wall socket to production.
Every request to a khanshoof.com host, or to a port production publishes on
this host's loopback (8000, 3000, 3001, 3003: the player and the dashboard
fall back to <page host>:8000 when API_BASE_URL is empty), is refused and
recorded instead, and the test fails if there was one.

Three TVs, each in its own browser context, with Date.now() shifted the way
a TV with a wrong clock would be:
  TV 1  1920x1080           -3000 ms
  TV 2   960x540 at DPR 2       0 ms   (a high-DPR TV reports CSS px)
  TV 3  1920x1080           +2000 ms
The 5760x1080 test video (shots/wall-test.mp4, made by run.sh) has red,
green and blue thirds with large black digits 1, 2, 3 and a white bar
sweeping across. The backend transcodes it to 3840x720.

Checks, in the order they run:
  1. TV 1's QR decodes to https://app.khanshoof.com/pair?code=<its code>
  2. the upload is transcoded to 3840x720 (the 3840 px cap), 20 s long
  3. POST /walls/free with TV 1's code, then POST /walls/{id}/tvs for TV 2
     and TV 3: each TV leaves its pairing screen and plays the wall video
  b. crop: with the boxes on the red, green and blue thirds, each TV's
     .wall-canvas transform is scale(screen / box) translate(-box), and its
     screenshot is mostly its own band's colour, with its digit in the
     middle and no black at the edges; each TV reported its screen size
  c. live move: a placement PUT reaches TV 2's transform in under 1 s, five
     times out of five. The tick loop's fallback takes up to 5 s, and with 4
     workers the PUT and TV 2's socket are usually on different ones, so
     this is the Redis path. Then one move onto the blue third: within 1 s
     the transform follows and TV 2's picture turns from green to blue
  d. highlight: "TV 2" shows while highlight=true and goes within 1 s of a
     highlight=false PUT (the same Redis path); TV 1 and TV 3 show none
  e. sync: the TVs' video.currentTime agree within 100 ms (median of 12
     samples, each 6 s or more into the loop), despite the shifted clocks
  f. DELETE TV 3's pairing: TV 3 shows a new pairing code; the wall keeps
     two cells, and TV 1 and TV 2 stay in wall mode
  a. every TV's WebSockets went to ws://127.0.0.1:18020/walls/<id>/ws, and
     no request went to a khanshoof.com host or to production's loopback ports
Screenshots: shots/wall-*.png (wall-fail-tv<n>.png when a check fails).

The phone part (E2E_PHONE=1; run.sh sets it when FRONTEND_DIR is given)
runs next. A Pixel 7 phone uses the dashboard at http://127.0.0.1:13023
(loopback too: route.fetch() would drop the video from the upload) to set up
a second wall, with three new TVs of the same sizes and clocks:
  P1. each TV's QR decodes to https://app.khanshoof.com/pair?code=<code>; the
      phone opens that path on the loopback dashboard (signing in the first
      time), and "What is this TV?" -> "Part of a video wall" (already chosen
      when the phone remembers a wall, else Its own screen) -> Continue
  P2. TV 1: New video wall, name prefilled "Video wall", the test video
      uploaded through the phone's file input, Create: TV 1 plays the wall
  P3. the upload is transcoded to 3840x720, the wall's canvas follows, and
      TV 1 and the phone's editor (muted, looping) play the transcoded file
  P4. each TV's first box is its third (TV 1's from POST /walls/free; TV 2
      and TV 3 flush right of the TV before them: green, then blue), and the
      phone draws every box there; one finger drags it away and back: the
      TV's crop changes while the finger is down and shows the box the server
      ends up with within 1 s of the finger stopping, and the box snaps back
      onto its third exactly; "TV n" outlines only that TV; Done clears the
      outline on the TV within 1 s (highlight=false rides the moves' Redis
      path) and in the database, and the phone says "TV n placed. Point
      your camera at the next TV's QR code." (the TV it has just added)
  P5. TV 2 and TV 3 join in two taps after the code: "What is this TV?"
      already says "Part of a video wall" and "Which wall?" preselects the
      wall this phone set up (both remembered for 30 minutes), so the phone
      taps Continue, then Add this TV
  P6. crop, as in b., on the wall the phone placed
  P7. sync, as in e.
  P8. a phone in Arabic adds a fourth TV and reaches the editor: the page is
      RTL, the editor an LTR island, so TV 1's box is still on the left
  P9. as in a., for all four TVs (no request to khanshoof.com or to
      production's loopback ports); and no page error or CSP refusal on
      either phone
Phone screenshots: shots/wall-phone-*.png (wall-phone-fail-<page>.png when a
check fails).

E2E_RATE_PASS=1 (run.sh: E2E_RATE_PASS=1 with FRONTEND_DIR) runs rate_pass
instead of all of the above, with the API's rate limits on: see there.
"""
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from urllib.parse import urlsplit

sys.path.insert(0, os.environ.get("E2E_PYLIB", "/w/.pylib"))
import zxingcpp  # noqa: E402
from PIL import Image  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

API = os.environ.get("E2E_API", "http://127.0.0.1:18020").rstrip("/")
LAN_PLAY = os.environ.get("E2E_PLAY_LAN", "http://127.0.0.1:13022").rstrip("/")
# The dashboard the phone uses (run.sh's e2e-wall-app), and whether to use it.
LAN_APP = os.environ.get("E2E_APP_LAN", "http://127.0.0.1:13023").rstrip("/")
PHONE = os.environ.get("E2E_PHONE", "0") == "1"
# The rate-limit pass (rate_pass) instead of the checks; run.sh turns the API's
# limits on for it. How long the 8 unpaired TVs sit on their QR codes first.
RATE_PASS = os.environ.get("E2E_RATE_PASS", "0") == "1"
RATE_IDLE_S = 130
if RATE_PASS:   # parsed only here: a bad value must not break the other --wall modes
    try:
        RATE_IDLE_S = int(os.environ.get("E2E_RATE_IDLE_S", "130"))
    except ValueError:
        raise SystemExit(f"E2E_RATE_IDLE_S={os.environ.get('E2E_RATE_IDLE_S')!r} is not an integer")
    if RATE_IDLE_S < 120:
        raise SystemExit(f"E2E_RATE_IDLE_S={RATE_IDLE_S} is too short: the pass needs at least "
                         "120 s so the pairing codes (2 min) expire and refresh while idle")
RATE_TVS = 8
OUT = os.environ.get("E2E_OUT", "/w/shots")
USER = os.environ.get("E2E_USER", "demo")
PASSWORD = os.environ.get("E2E_PASSWORD", "Khanshoof-Demo-2026")
VIDEO = os.environ.get("E2E_WALL_VIDEO", os.path.join(OUT, "wall-test.mp4"))
# What the TV's QR points at: the player container's APP_URL (run.sh). The
# test never loads it.
APP_URL = "https://app.khanshoof.com"
# Where every wall socket must go: the local API, http -> ws.
WS_PREFIX = "ws" + API[len("http"):] + "/walls/"

KHAN = re.compile(r"^(https?|wss?)://([^/]*\.)?khanshoof\.com(:\d+)?(/|$)")
# Production publishes its API, dashboard, player and landing page on this
# host's loopback. The player and the dashboard fall back to <page host>:8000
# when API_BASE_URL is empty, so a misconfigured container would reach
# production's API at 127.0.0.1:8000. Refused and recorded like KHAN.
PROD_LOCAL = re.compile(r"^(https?|wss?)://(127\.0\.0\.1|localhost|\[::1\]):(8000|3000|3001|3003)(/|$)")
FONTS = re.compile(r"^https://fonts\.(googleapis|gstatic)\.com/")
SKEW_JS = ("(() => { const off = %d; const real = Date.now; "
           "Date.now = function () { return real.call(Date) + off; }; })();")
BLOCKED = []   # khanshoof.com and production-loopback URLs some page asked for (all refused)

THIRD = 1.0 / 3.0
# Which channel is high and which two are low, per band.
BANDS = {"red": (0, 1, 2), "green": (1, 0, 2), "blue": (2, 0, 1)}
TVS = [
    {"n": 1, "size": (1920, 1080), "scale": 1, "skew_ms": -3000, "band": "red", "x": 0.0},
    {"n": 2, "size": (960, 540), "scale": 2, "skew_ms": 0, "band": "green", "x": THIRD},
    {"n": 3, "size": (1920, 1080), "scale": 1, "skew_ms": 2000, "band": "blue", "x": 2 * THIRD},
]

# page.evaluate, not wait_for_function: the latter evaluates a string, which
# the player's CSP (script-src 'self') refuses, and the CSP stays on.
TRANSFORM_JS = """() => {
  const c = document.querySelector('#content .wall-canvas');
  return c ? getComputedStyle(c).transform : null;
}"""
PLAYING_JS = """() => {
  const v = document.querySelector('#content .wall-canvas video');
  return v ? {src: v.currentSrc, ready: v.readyState, paused: v.paused} : null;
}"""
HIGHLIGHT_JS = """() => {
  const h = document.getElementById('wall-highlight');
  if (!h) return null;
  const label = document.getElementById('wall-highlight-label');
  return {shown: !h.classList.contains('hidden') && getComputedStyle(h).display !== 'none',
          label: label ? label.textContent.trim() : ''};
}"""
SAMPLE_JS = """() => {
  const v = document.querySelector('#content .wall-canvas video');
  if (!v) return null;
  return {t: v.currentTime, at: performance.timeOrigin + performance.now(),
          ok: !v.paused && !v.seeking && !v.ended && v.readyState >= 3,
          rate: v.playbackRate, dur: v.duration,
          // Diagnostics only: how far this TV is from where the player's own
          // drift corrector wants it (the player's globals), and dropped frames.
          lag: (typeof wallLastFrame !== 'undefined' && wallLastFrame && typeof effectiveNowMs === 'function')
            ? v.currentTime - (effectiveNowMs() - wallLastFrame.started_at_ms) / 1000 : null,
          dropped: v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality().droppedVideoFrames : null};
}"""
# This page's Date.now() against the real clock: the shift SKEW_JS applied.
SKEW_READ_JS = "() => Date.now() - (performance.timeOrigin + performance.now())"
MODE_JS = "() => (typeof mode === 'undefined' ? null : mode)"


def api(method, path, token=None, body=None, raw=None, content_type=None):
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if raw is not None:
        data, headers["Content-Type"] = raw, content_type
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise AssertionError(f"{method} {path} -> {e.code}: {e.read()[:500]!r}") from None


def multipart(field, filename, payload, mime):
    boundary = "----e2e-scan-to-pair"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n").encode()
    return head + payload + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def decode_qr(element, name):
    path = f"{OUT}/{name}"
    element.screenshot(path=path)
    found = zxingcpp.read_barcodes(Image.open(path))
    assert found, "no QR code found in the TV's pixels"
    return found[0].text


def wait_for_code(page, previous=None, timeout_s=20):
    """The pairing code the TV shows, once its pairing screen is up. With
    previous, waits for a different one: a TV sent back to pairing keeps
    its old code in the DOM until the new one arrives."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if page.is_visible("#pairing"):
            code = page.inner_text("#pairing-code").strip()
            if re.fullmatch(r"[A-Z2-9]{6}", code) and code != previous:
                page.wait_for_timeout(1200)   # fonts, QR image decode
                return code
        page.wait_for_timeout(250)
    raise AssertionError(f"TV never showed a {'new ' if previous else ''}pairing code")


def _refuse_khanshoof(route):
    BLOCKED.append(route.request.url)
    return route.abort()


def lan_context(browser, locale="en-US", size=(1920, 1080), scale=1, touch=False,
                skew_ms=0, device=None, block_fonts=True):
    """A context for loopback mode. Only requests to khanshoof.com and to
    production's loopback ports (PROD_LOCAL) are routed: refused and recorded
    in BLOCKED. The test's own loopback traffic goes straight to the
    containers. skew_ms shifts Date.now() from before the page's first
    script runs (add_init_script is not subject to the CSP) and survives
    the player's own reloads. block_fonts refuses Google Fonts: this host's
    DNS is unreliable, and a hung font stylesheet would hold up the page's
    load event for nothing the checks look at."""
    opts = dict(device) if device else {
        "viewport": {"width": size[0], "height": size[1]},
        "device_scale_factor": scale, "has_touch": touch}
    ctx = browser.new_context(locale=locale, service_workers="block", **opts)
    ctx.route(KHAN, _refuse_khanshoof)
    ctx.route(PROD_LOCAL, _refuse_khanshoof)
    if block_fonts:
        ctx.route(FONTS, lambda route: route.abort())
    if skew_ms:
        ctx.add_init_script(script=SKEW_JS % skew_ms)
    return ctx


def wait_eval(page, js, pred, timeout_s, what="the condition", interval_ms=100):
    """Polls page.evaluate(js) until pred(value) holds; returns the value."""
    deadline = time.monotonic() + timeout_s
    while True:
        value = page.evaluate(js)
        if pred(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout_s} s waiting for {what}; "
                                 f"last value: {value!r}")
        page.wait_for_timeout(interval_ms)


def _classify(px):
    for name, (hi, lo1, lo2) in BANDS.items():
        if px[hi] >= 150 and px[lo1] <= 100 and px[lo2] <= 100:
            return name
    if max(px[:3]) <= 60:
        return "dark"
    return "other"


def _grid_counts(path, box=(0.0, 0.0, 1.0, 1.0), cols=64, rows=36):
    """Classifies a cols x rows grid of points spread over box (fractions
    of the picture): red, green, blue, dark or other."""
    img = Image.open(path).convert("RGB")
    w, h = img.size
    x0, y0, x1, y1 = box
    counts = {}
    for j in range(rows):
        for i in range(cols):
            x = min(w - 1, int((x0 + (x1 - x0) * (i + 0.5) / cols) * w))
            y = min(h - 1, int((y0 + (y1 - y0) * (j + 0.5) / rows) * h))
            name = _classify(img.getpixel((x, y)))
            counts[name] = counts.get(name, 0) + 1
    return counts, cols * rows


def dominant_color(path):
    """The band colour most of a screenshot shows, and its share of the
    sample points. Thresholds, not exact values: pure green comes back as
    about (0, 216, 2) after yuv420. The black digit, the white bar and the
    highlight's outline count as no band."""
    counts, total = _grid_counts(path)
    bands = {k: v for k, v in counts.items() if k in BANDS}
    if not bands:
        return None, 0.0
    best = max(bands, key=bands.get)
    return best, bands[best] / total


def dark_share(path, box):
    """Share of near-black sample points in box (fractions of the picture)."""
    counts, total = _grid_counts(path, box, cols=32, rows=24)
    return counts.get("dark", 0) / total


def save_montage(paths, out):
    tiles = [Image.open(p).convert("RGB").resize((640, 360)) for p in paths]
    sheet = Image.new("RGB", (640 * len(tiles), 360))
    for i, tile in enumerate(tiles):
        sheet.paste(tile, (640 * i, 0))
    sheet.save(out)


def parse_matrix(value):
    """getComputedStyle(el).transform -> [a, b, c, d, e, f], or None."""
    m = re.fullmatch(r"matrix\(([^)]*)\)", (value or "").strip())
    return [float(v) for v in m.group(1).split(",")] if m else None


def expected_matrix(box, canvas, viewport):
    """The crop the player must set for box (fractions of the canvas):
    scale(vw / box_w_px, vh / box_h_px) translate(-box_x_px, -box_y_px)
    with transform-origin 0 0, which computes to
    matrix(sx, 0, 0, sy, -x_px * sx, -y_px * sy)."""
    cw, ch = canvas
    vw, vh = viewport
    sx = vw / (box["w"] * cw)
    sy = vh / (box["h"] * ch)
    return [sx, 0.0, 0.0, sy, -box["x"] * cw * sx + 0.0, -box["y"] * ch * sy + 0.0]   # + 0.0: no -0.0


def matrix_close(got, want):
    return got is not None and len(got) == 6 and all(
        abs(g - w) <= (0.002 if i < 4 else 1.0) for i, (g, w) in enumerate(zip(got, want)))


SYNC_TRACE = []   # per usable sample, in time order: [(adj_ms - first TV's, lag_ms, dropped) per TV]


def sample_sync_spread_ms(pages, samples=12, gap_ms=250, max_rounds=100, settle_s=6.0, end_s=1.0):
    """Median spread, in ms, of the pages' video.currentTime at one instant;
    returns (median, the spreads sorted). The spreads come back sorted, so
    their order says nothing about time: SYNC_TRACE keeps the samples in
    time order, per TV, for the failure message.

    Each round reads every page once, a few ms apart, and moves each reading
    back to the first page's instant along its own playback rate. The
    instants come from performance.timeOrigin + performance.now(), the real
    clock, which the Date.now() shift leaves alone. A round counts only while
    every video plays (not paused, seeking, ended or buffering) and is at
    least settle_s into its loop and end_s before its end. The one-item wall
    playlist restarts the video every slot with a seek, which leaves each TV
    up to a few hundred ms off until the drift corrector (every 2 s) has
    pulled it back within 50 ms; and a round straddling the restart would
    compare 19.9 s with 0.1 s.
    """
    spreads = []
    for _ in range(max_rounds):
        if len(spreads) >= samples:
            break
        s = [pg.evaluate(SAMPLE_JS) for pg in pages]
        if all(x and x["ok"] for x in s):
            ref = s[0]["at"]
            adj = [x["t"] - (x["at"] - ref) / 1000.0 * x["rate"] for x in s]
            dur = s[0]["dur"] or 20.0
            if all(settle_s <= t <= dur - end_s for t in adj):
                spreads.append((max(adj) - min(adj)) * 1000.0)
                SYNC_TRACE.append([(round((a - adj[0]) * 1000), None if x["lag"] is None else round(x["lag"] * 1000),
                                    x["dropped"]) for a, x in zip(adj, s)])
        pages[0].wait_for_timeout(gap_ms)
    assert len(spreads) >= samples, f"only {len(spreads)} usable sync samples in {max_rounds} rounds"
    spreads.sort()
    return spreads[len(spreads) // 2], spreads


def placement_path(wall_id, cell):
    return f"/walls/{wall_id}/cells/{cell['row_index']}/{cell['col_index']}/placement"


def box_body(x, highlight):
    return {"x": x, "y": 0.0, "w": THIRD, "h": 1.0, "highlight": highlight}


def wait_transcoded(auth, media_id, timeout_s=180):
    """The media row once transcode_video has swapped in the .opt.mp4. The
    same UPDATE stores the transcoded file's probed size and length."""
    deadline = time.monotonic() + timeout_s
    row = None
    while time.monotonic() < deadline:
        row = next((m for m in api("GET", "/media", auth) if m["id"] == media_id), None)
        if row and row["filename"].endswith(".opt.mp4"):
            return row
        time.sleep(1)
    raise AssertionError(f"media {media_id} was never transcoded: {row!r}")


def wait_playing(page, n, timeout_s=40):
    page.wait_for_selector("#pairing", state="hidden", timeout=timeout_s * 1000)
    return wait_eval(page, PLAYING_JS, lambda v: bool(v) and v["ready"] >= 3 and not v["paused"],
                     timeout_s, f"TV {n} to play the wall video")


def timed_move(page, auth, wall_id, tv, x, canvas, timeout_s=7.0):
    """PUTs the TV's box to x, highlight on (as the phone does while
    dragging), and returns the seconds until the TV's transform shows it.
    Waits past the tick loop's 5 s fallback, so a slow move is measured
    rather than lost."""
    want = expected_matrix({"x": x, "y": 0.0, "w": THIRD, "h": 1.0}, canvas, tv["size"])
    t0 = time.monotonic()
    api("PUT", placement_path(wall_id, tv["cell"]), auth, body=box_body(x, True))
    while True:
        got = page.evaluate(TRANSFORM_JS)
        dt = time.monotonic() - t0
        if matrix_close(parse_matrix(got), want):
            return dt
        if dt > timeout_s:
            raise AssertionError(f"TV {tv['n']} never moved to x={x:.4f}: "
                                 f"transform {got}, expected {want}")
        page.wait_for_timeout(50)


def timed_colour_move(page, auth, wall_id, tv, x, band, canvas, path, timeout_s=7.0):
    """Like timed_move, onto a box over another band: PUTs the TV's box to x
    (highlight on) and returns (seconds until the transform shows it, seconds
    until a screenshot of the TV is mostly band, that share). So the picture
    itself is checked, not only the matrix. The screenshots are at CSS scale
    (960x540 for TV 2), which is quicker; each one replaces path."""
    want = expected_matrix({"x": x, "y": 0.0, "w": THIRD, "h": 1.0}, canvas, tv["size"])
    t_matrix, got, share = None, None, 0.0
    t0 = time.monotonic()
    api("PUT", placement_path(wall_id, tv["cell"]), auth, body=box_body(x, True))
    while True:
        if t_matrix is None and matrix_close(parse_matrix(page.evaluate(TRANSFORM_JS)), want):
            t_matrix = time.monotonic() - t0
        if t_matrix is not None:
            page.screenshot(path=path, scale="css")
            got, share = dominant_color(path)
            # b.'s 75%. The outline and "TV n" are up while placing; with them
            # a blue third still measured 92% (96% without).
            if got == band and share >= 0.75:
                return t_matrix, time.monotonic() - t0, share
        if time.monotonic() - t0 > timeout_s:
            moved = "never" if t_matrix is None else f"after {t_matrix:.2f} s"
            raise AssertionError(f"TV {tv['n']} never showed {band} at x={x:.4f} within {timeout_s} s: "
                                 f"transform {moved}, picture {got} ({share:.0%})")
        page.wait_for_timeout(50)


def check_crop(tvs, canvas, prefix, step):
    """Each TV's box is the third of the canvas at tv["x"]: its .wall-canvas
    transform is scale(screen / box) translate(-box), and its screenshot
    ({OUT}/<prefix>-tv<n>.png) is mostly its own band's colour, with its
    digit in the middle and no black at the edges. Saves <prefix>-montage.png.
    step labels the printed lines ("b." for the API part)."""
    shots = []
    for tv in tvs:
        want = expected_matrix({"x": tv["x"], "y": 0.0, "w": THIRD, "h": 1.0}, canvas, tv["size"])
        got = wait_eval(tv["page"], TRANSFORM_JS,
                        lambda v, want=want: matrix_close(parse_matrix(v), want),
                        6, f"TV {tv['n']}'s crop matrix{tuple(round(v, 3) for v in want)}")
        tv["page"].wait_for_timeout(300)
        path = f"{OUT}/{prefix}-tv{tv['n']}.png"
        tv["page"].screenshot(path=path)
        shots.append(path)
        band, share = dominant_color(path)
        centre = dark_share(path, (0.35, 0.25, 0.65, 0.75))
        edges = max(dark_share(path, (0.0, 0.0, 0.2, 1.0)), dark_share(path, (0.0, 0.85, 1.0, 1.0)))
        assert band == tv["band"] and share >= 0.75, \
            f"TV {tv['n']} shows mostly {band} ({share:.0%}), expected {tv['band']}"
        assert centre >= 0.08, f"TV {tv['n']}: no digit in the middle (dark share {centre:.2f})"
        assert edges <= 0.02, \
            f"TV {tv['n']}: black at the edges ({edges:.2f}), so the slice does not fill the screen"
        print(f"{step} TV {tv['n']} ({tv['size'][0]}x{tv['size'][1]} @{tv['scale']}x): {got}; "
              f"{share:.0%} {band}, digit in the middle")
    save_montage(shots, f"{OUT}/{prefix}-montage.png")


def check_sync(tvs, t_all_playing, step):
    """The TVs' video.currentTime agree within 100 ms (median of 12 samples,
    each 6 s or more into the loop), despite their shifted clocks.
    t_all_playing: when the last of them started playing. Returns
    (median_ms, spreads)."""
    for tv in tvs:
        skew = tv["page"].evaluate(SKEW_READ_JS)
        assert abs(skew - tv["skew_ms"]) < 250, (tv["n"], skew, tv["skew_ms"])
    rest_s = 6.0 - (time.monotonic() - t_all_playing)
    if rest_s > 0:
        tvs[0]["page"].wait_for_timeout(int(rest_s * 1000))
    median_ms, spreads = sample_sync_spread_ms([tv["page"] for tv in tvs])
    assert median_ms < 100, (
        f"currentTime spread: median {median_ms:.0f} ms of {spreads} (sorted). In time order, per sample, "
        f"per TV (offset from TV 1 ms, lag behind the player's own expected time ms, dropped frames): "
        f"{SYNC_TRACE[-len(spreads):]}; load average {os.getloadavg()}")
    print(f"{step} sync: median spread {median_ms:.0f} ms over {len(spreads)} samples "
          f"(max {spreads[-1]:.0f} ms); TV clocks shifted -3000 / 0 / +2000 ms")
    lags = [abs(t[1]) for row in SYNC_TRACE[-len(spreads):] for t in row if t[1] is not None]
    print(f"{step} sync trace: worst lag behind the player's expected time {max(lags, default=0)} ms; "
          f"dropped frames per TV at the last sample {[t[2] for t in SYNC_TRACE[-1]]}; "
          f"load average {os.getloadavg()[0]:.1f}")
    return median_ms, spreads


def api_wall_checks(auth, media, tvs, timings, t_upload):
    tv1, tv2, tv3 = tvs

    # 1. TV 1's QR
    code1 = wait_for_code(tv1["page"])
    tv1["page"].screenshot(path=f"{OUT}/wall-tv1-pairing.png")
    qr = decode_qr(tv1["page"].locator("#pairing-qr"), "wall-tv1-qr.png")
    assert qr == f"{APP_URL}/pair?code={code1}", (qr, code1)
    print(f"1. TV 1 shows {code1}; its QR decodes to {qr}")

    # 2. The transcode caps the 5760x1080 upload at 3840 px.
    row = wait_transcoded(auth, media["id"])
    timings["upload_to_transcoded_s"] = round(time.monotonic() - t_upload, 1)
    assert (row["width_px"], row["height_px"]) == (3840, 720), row
    assert abs((row["duration_seconds"] or 0) - 20.0) < 0.2, row
    print(f"2. upload transcoded to {row['width_px']}x{row['height_px']}, "
          f"{row['duration_seconds']:.2f} s, {timings['upload_to_transcoded_s']} s after the upload")

    # 3. The wall, TV by TV.
    tv1["code"] = code1
    t0 = time.monotonic()
    wall = api("POST", "/walls/free", auth,
               body={"name": "E2E wall", "media_id": media["id"], "code": code1})
    wall_id = wall["id"]
    assert wall["layout"] == "free" and wall["mode"] == "spanned", wall
    canvas = (wall["canvas_width_px"], wall["canvas_height_px"])
    assert canvas == (3840, 720), canvas
    tv1["cell"] = next(c for c in wall["cells"] if c["col_index"] == 0)
    wait_playing(tv1["page"], 1)
    timings["tv1_claim_to_playing_s"] = round(time.monotonic() - t0, 1)
    for tv in (tv2, tv3):
        tv["code"] = wait_for_code(tv["page"])
        t0 = time.monotonic()
        tv["cell"] = api("POST", f"/walls/{wall_id}/tvs", auth, body={"code": tv["code"]})
        assert tv["cell"]["col_index"] == tv["n"] - 1, tv["cell"]
        wait_playing(tv["page"], tv["n"])
        timings[f"tv{tv['n']}_claim_to_playing_s"] = round(time.monotonic() - t0, 1)
    t_all_playing = time.monotonic()
    for tv in tvs:
        src = tv["page"].evaluate(PLAYING_JS)["src"]
        assert src == f"{API}/uploads/{row['filename']}", (tv["n"], src)
    print(f"3. wall {wall_id}: TV 1 joined by POST /walls/free, TV 2 and TV 3 by /tvs; "
          f"claim to playing {timings['tv1_claim_to_playing_s']} / "
          f"{timings['tv2_claim_to_playing_s']} / {timings['tv3_claim_to_playing_s']} s")

    # b. Crop: boxes on the red, green and blue thirds.
    for tv in tvs:
        api("PUT", placement_path(wall_id, tv["cell"]), auth, body=box_body(tv["x"], False))
    check_crop(tvs, canvas, "wall", "b.")
    want_sizes = {tv["cell"]["col_index"]: tv["size"] for tv in tvs}
    deadline = time.monotonic() + 10
    while True:
        cells = {c["col_index"]: c for c in api("GET", f"/walls/{wall_id}", auth)["cells"]}
        got_sizes = {k: (cells[k]["screen_w_px"], cells[k]["screen_h_px"])
                     for k in want_sizes if k in cells}
        if got_sizes == want_sizes:
            break
        assert time.monotonic() < deadline, \
            f"screen sizes the TVs reported: {got_sizes}, expected {want_sizes}"
        time.sleep(0.5)
    print(f"b. reported screen sizes (CSS px) by cell: {got_sizes}")
    # b. Decision 6: a box may hang off the video while 5% of it overlaps, and
    # the TV shows black where it is off. TV 1's box, half off the left edge:
    half_off = {"x": -THIRD / 2, "y": 0.0, "w": THIRD, "h": 1.0}
    api("PUT", placement_path(wall_id, tv1["cell"]), auth, body=dict(half_off, highlight=False))
    want_off = expected_matrix(half_off, canvas, tv1["size"])
    wait_eval(tv1["page"], TRANSFORM_JS, lambda v: matrix_close(parse_matrix(v), want_off), 6,
              f"TV 1's half-off crop matrix{tuple(round(v, 3) for v in want_off)}")
    tv1["page"].wait_for_timeout(300)
    half_path = f"{OUT}/wall-tv1-half-off.png"
    tv1["page"].screenshot(path=half_path)
    off = dark_share(half_path, (0.0, 0.0, 0.45, 1.0))
    assert off >= 0.95, f"TV 1: the part of its box off the video is not black ({off:.2f})"
    api("PUT", placement_path(wall_id, tv1["cell"]), auth, body=box_body(0.0, False))
    want_back = expected_matrix({"x": 0.0, "y": 0.0, "w": THIRD, "h": 1.0}, canvas, tv1["size"])
    wait_eval(tv1["page"], TRANSFORM_JS, lambda v: matrix_close(parse_matrix(v), want_back), 6,
              "TV 1's crop back on the red third")
    print(f"b. TV 1 with half its box off the video: {off:.0%} black on that side")

    # c. Live move: five placement PUTs for TV 2, one onto blue, then back onto green.
    moves = []
    for i in range(5):
        x = THIRD + (0.05 if i % 2 == 0 else -0.05)
        moves.append(timed_move(tv2["page"], auth, wall_id, tv2, x, canvas))
    median_move = sorted(moves)[len(moves) // 2]
    timings["live_moves_s"] = [round(m, 3) for m in moves]
    timings["live_move_median_s"] = round(median_move, 3)
    assert max(moves) < 1.0, \
        f"a move took {max(moves):.2f} s to reach TV 2 ({timings['live_moves_s']}): " \
        "the Redis path did not deliver it, the tick loop's fallback did"
    print(f"c. live move: PUT to TV 2's transform, median {median_move * 1000:.0f} ms "
          f"(all: {[round(m * 1000) for m in moves]} ms)")
    # Those moves keep TV 2 on green. Onto the blue third the picture itself
    # must change too, not only the matrix.
    t_matrix, t_colour, share = timed_colour_move(
        tv2["page"], auth, wall_id, tv2, 2 * THIRD, "blue", canvas, f"{OUT}/wall-tv2-moved-blue.png")
    timings["live_colour_move_s"] = round(t_colour, 3)
    assert t_colour < 1.0, \
        f"TV 2's picture turned blue {t_colour:.2f} s after its box moved there (transform after " \
        f"{t_matrix:.2f} s): the Redis path did not deliver it, or the picture did not repaint"
    print(f"c. live move onto blue: TV 2's transform after {t_matrix * 1000:.0f} ms, "
          f"picture {share:.0%} blue after {t_colour * 1000:.0f} ms")
    timed_move(tv2["page"], auth, wall_id, tv2, THIRD, canvas)

    # d. Highlight: on since the moves (highlight=true), off within 1 s of the
    # highlight=false PUT (the phone's Done), which rides the moves' Redis path.
    hl = wait_eval(tv2["page"], HIGHLIGHT_JS, lambda v: bool(v) and v["shown"], 3,
                   "TV 2's highlight")
    assert hl["label"] == "TV 2", hl
    for tv in (tv1, tv3):
        other = tv["page"].evaluate(HIGHLIGHT_JS)
        assert other is not None and not other["shown"], (tv["n"], other)
    tv2["page"].screenshot(path=f"{OUT}/wall-tv2-highlight.png")
    t0 = time.monotonic()
    api("PUT", placement_path(wall_id, tv2["cell"]), auth, body=box_body(THIRD, False))
    wait_eval(tv2["page"], HIGHLIGHT_JS, lambda v: bool(v) and not v["shown"], 6,
              "TV 2's highlight to go")
    off_s = time.monotonic() - t0
    timings["highlight_off_s"] = round(off_s, 2)
    # The 6 s wait is only a deadline, so a slow value is measured, not lost.
    assert off_s < 1.0, \
        f"TV 2's highlight went {off_s:.2f} s after highlight=false (bound 1 s): " \
        "the Redis path did not deliver it, the tick loop's fallback did"
    print(f"d. highlight '{hl['label']}' on TV 2 only; gone {timings['highlight_off_s']} s "
          "after highlight=false")

    # e. Sync, despite the shifted clocks.
    median_ms, _ = check_sync(tvs, t_all_playing, "e.")
    timings["sync_median_ms"] = round(median_ms, 1)

    # f. Remove TV 3: it goes back to a fresh pairing code.
    t0 = time.monotonic()
    api("DELETE", f"/walls/{wall_id}/cells/{tv3['cell']['row_index']}/"
                  f"{tv3['cell']['col_index']}/pairing", auth)
    new_code = wait_for_code(tv3["page"], previous=tv3["code"], timeout_s=30)
    timings["unpair_to_new_code_s"] = round(time.monotonic() - t0, 1)
    tv3["page"].screenshot(path=f"{OUT}/wall-tv3-unpaired.png")
    left = api("GET", f"/walls/{wall_id}", auth)
    assert sorted(c["col_index"] for c in left["cells"]) == [0, 1] and left["cols"] == 2, left
    for tv in (tv1, tv2):
        assert tv["page"].evaluate(MODE_JS) == "wall", (tv["n"], tv["page"].evaluate(MODE_JS))
    print(f"f. TV 3 removed: shows {new_code} {timings['unpair_to_new_code_s']} s later; "
          "the wall keeps TV 1 and TV 2")

    # a. Nothing reached production.
    for tv in tvs:
        assert tv["ws"], f"TV {tv['n']} opened no WebSocket"
        stray = [u for u in tv["ws"] if not u.startswith(f"{WS_PREFIX}{wall_id}/ws?")]
        assert not stray, (tv["n"], stray)
    assert not BLOCKED, f"pages asked for khanshoof.com or production's loopback ports (refused): {BLOCKED}"
    print(f"a. {sum(len(tv['ws']) for tv in tvs)} TV sockets, all to {WS_PREFIX}{wall_id}/ws; "
          "no request to khanshoof.com or production's loopback ports")


def api_wall(browser, auth):
    timings = {}
    # Upload first: the transcode (about 10 s) runs while the TVs start.
    with open(VIDEO, "rb") as f:
        raw, ctype = multipart("file", "wall-test.mp4", f.read(), "video/mp4")
    t_upload = time.monotonic()
    media = api("POST", "/media/upload", auth, raw=raw, content_type=ctype)

    tvs = []
    try:
        for spec in TVS:
            ctx = lan_context(browser, size=spec["size"], scale=spec["scale"],
                              skew_ms=spec["skew_ms"])
            tv = dict(spec, ctx=ctx, page=ctx.new_page(), ws=[])
            tv["page"].on("websocket", lambda w, urls=tv["ws"]: urls.append(w.url))
            tvs.append(tv)
            tv["page"].goto(LAN_PLAY + "/")
        api_wall_checks(auth, media, tvs, timings, t_upload)
    except Exception:
        for tv in tvs:
            try:
                tv["page"].screenshot(path=f"{OUT}/wall-fail-tv{tv['n']}.png")
            except Exception:
                pass
        raise
    finally:
        for tv in tvs:
            tv["ctx"].close()
    return timings


# ---- P1-P9: a wall set up from a phone (E2E_PHONE=1) ------------------------
#
# run.sh starts e2e-wall-app, the dashboard on 127.0.0.1:13023, when
# FRONTEND_DIR names one with the wall setup screens (the local merge of this
# branch with feature/phone-wall-setup-dashboard). Its API_BASE_URL is the
# local API, so the phone is in loopback mode like the TVs. It cannot be the
# routed https://app.khanshoof.com: route.fetch() drops the file part of a
# multipart body, so the phone's upload would arrive empty. The TV's QR still
# names https://app.khanshoof.com; the phone asserts that, then opens the same
# path on LAN_APP.

# The placement editor, as the dashboard's wall setup (PR 2, Task 14) draws
# it. The stage has the video's shape and holds the video (filling it) and one
# box per TV, positioned in % of the stage; the selected TV's box is .is-focus.
STAGE = "#wall-setup-editor .wall-setup-stage"
BOX = '#wall-setup-editor .wall-setup-box[data-col="%d"]'   # TV n's box; data-col = col_index = n - 1
DONE = "#wall-setup-view .wall-setup-done"
# Far past the 3% snap distance (about 11 px of a 380 px wide video).
DRAG_PX = 48
# Words the checks read, from the dashboard's en.json / ar.json.
PHONE_TEXT = {
    "en": {"kind": "What is this TV?", "continue": "Continue", "add": "Add this TV"},
    "ar": {"kind": "ما دور هذه الشاشة؟", "continue": "متابعة", "add": "أضف هذه الشاشة"},
}

ADDRESS_JS = "() => location.pathname + location.search"
CHOSEN_JS = """() => {
  const e = document.getElementById('wall-setup-chosen-name');
  return e ? e.textContent.trim() : null;
}"""
FORM_ERROR_JS = """() => {
  const e = document.getElementById('wall-setup-form-error');
  return e && !e.classList.contains('hidden') ? e.textContent.trim() : null;
}"""
CHECKED_WALL_JS = """() => [...document.querySelectorAll(
  '#wall-setup-choose input[name="wall-setup-wall"]:checked')].map(i => i.value)"""
PLACED_JS = """() => {
  const e = document.querySelector('#wall-setup-view .wall-setup-placed-text');
  return e ? e.textContent.trim() : null;
}"""
EDITOR_VIDEO_JS = """() => {
  const v = document.querySelector('#wall-setup-editor .wall-setup-stage video');
  return v ? {src: v.currentSrc, ready: v.readyState, paused: v.paused,
              muted: v.muted, loop: v.loop} : null;
}"""
# v: the stage, which has the video's shape (the video fills it).
BOX_JS = """([box, stage]) => {
  const b = document.querySelector(box), v = document.querySelector(stage);
  if (!b || !v) return null;
  const r = b.getBoundingClientRect(), s = v.getBoundingClientRect();
  return {left: r.left, top: r.top, width: r.width, height: r.height,
          vleft: s.left, vtop: s.top, vwidth: s.width, vheight: s.height};
}"""
HIT_JS = """([x, y, box]) => {
  const el = document.elementFromPoint(x, y), b = document.querySelector(box);
  return !!el && !!b && (el === b || b.contains(el));
}"""
SCROLL_JS = "(sel) => document.querySelector(sel).scrollIntoView({block: 'center', inline: 'nearest'})"
DIR_JS = """() => {
  const e = document.getElementById('wall-setup-editor');
  return {page: document.documentElement.dir, lang: document.documentElement.lang,
          editor: e ? e.getAttribute('dir') : null,
          computed: e ? getComputedStyle(e).direction : null};
}"""


def touch_drag(page, x0, y0, x1, y1, steps=12, step_ms=16, hold_ms=0, during=None):
    """One finger from (x0, y0) to (x1, y1), CSS px of page's viewport, as CDP
    touch events. Chromium turns them into pointer events with pointerType
    "touch" (and touch events), as on a phone; page.mouse would say "mouse"
    even in a touch context, and would hide a missing touch-action: none,
    which makes Chromium cancel the drag as a scroll. The finger stays down
    hold_ms at (x1, y1) before it lifts. during(), when given, runs after
    every move and every 50 ms of the hold. Returns time.monotonic() at the
    last move."""
    cdp = page.context.new_cdp_session(page)
    down = False
    try:
        cdp.send("Input.dispatchTouchEvent",
                 {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0, "id": 1}]})
        down = True
        t_last = time.monotonic()
        for i in range(1, steps + 1):
            f = i / steps
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                {"x": x0 + (x1 - x0) * f, "y": y0 + (y1 - y0) * f, "id": 1}]})
            t_last = time.monotonic()
            if during:
                during()
            page.wait_for_timeout(step_ms)
        hold_until = time.monotonic() + hold_ms / 1000.0
        while time.monotonic() < hold_until:
            if during:
                during()
            page.wait_for_timeout(50)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        down = False
        return t_last
    finally:
        if down:   # failed mid-drag: lift the finger, or the next drag adds a second one
            try:
                cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            except Exception:
                pass
        cdp.detach()


def third_box(x):
    return {"x": x, "y": 0.0, "w": THIRD, "h": 1.0}


def box_is(box, want, tol=1e-4):
    """Boxes are stored as Postgres REAL (4-byte floats): 1/3 comes back as
    0.33333334, so compare with a tolerance."""
    return all(abs(box[k] - want[k]) < tol for k in ("x", "y", "w", "h"))


def fmt_box(box):
    return "(" + ", ".join(f"{k}={box[k]:.4f}" for k in ("x", "y", "w", "h")) + ")"


def cell_of(wall, col):
    cell = next((c for c in wall["cells"] if c["col_index"] == col), None)
    assert cell is not None, f"wall {wall['id']} has no cell {col}: {wall['cells']}"
    return cell


def stored_box(cell):
    return {k: cell[f"place_{k}"] for k in ("x", "y", "w", "h")}


def phone_page(ctx, errors, label):
    """A page on a phone that records its uncaught errors and CSP refusals."""
    page = ctx.new_page()
    page.set_default_timeout(15000)
    page.on("pageerror", lambda e: errors.append(f"{label}: {e}"))
    page.on("console", lambda m: errors.append(f"{label}: {m.text}")
            if m.type == "error" and "Content Security Policy" in m.text else None)
    return page


def phone_error(ph):
    """What the wall setup steps say went wrong, if anything."""
    try:
        return ph.evaluate(FORM_ERROR_JS)
    except Exception:
        return None


def phone_box(ph, col):
    """TV col+1's box on the phone, scrolled to the middle of the screen (clear
    of the phone bar and the tab bar): its rect, the stage's rect (v*; CSS px
    of the viewport) and the box's centre."""
    ph.wait_for_selector(BOX % col, state="visible")
    ph.evaluate(SCROLL_JS, BOX % col)
    ph.wait_for_timeout(300)
    r = ph.evaluate(BOX_JS, [BOX % col, STAGE])
    assert r and r["vwidth"] > 0 and r["vheight"] > 0, \
        f"TV {col + 1}'s box over a laid-out video: {r}"
    r["cx"] = r["left"] + r["width"] / 2
    r["cy"] = r["top"] + r["height"] / 2
    return r


def assert_phone_box_at(r, box, n, tol_px=4.0):
    """The phone draws TV n's box where box (fractions of the canvas) puts it
    on the stage, the video's shape, within tol_px (boxes are border-box, so
    this is rounding room)."""
    want = (r["vleft"] + box["x"] * r["vwidth"], r["vtop"] + box["y"] * r["vheight"],
            box["w"] * r["vwidth"], box["h"] * r["vheight"])
    got = (r["left"], r["top"], r["width"], r["height"])
    assert all(abs(g - w) <= tol_px for g, w in zip(got, want)), (
        f"the phone draws TV {n}'s box at {tuple(round(v, 1) for v in got)} (left, top, width, "
        f"height), expected {tuple(round(v, 1) for v in want)} for {fmt_box(box)}")


def drag_and_follow(ph, tv, auth, wall_id, dx_px):
    """Drags TV n's box dx_px sideways with one finger on the phone, watching
    the TV the whole time. Returns (box, seconds, r): the box the server ends
    up with, how long after the finger's last move the TV showed it (0 when it
    already did), and the phone's rects from before the drag. Fails unless
    the TV's crop changed while the finger was still down."""
    n, col, page = tv["n"], tv["n"] - 1, tv["page"]
    r = phone_box(ph, col)
    assert ph.evaluate(HIT_JS, [r["cx"], r["cy"], BOX % col]), \
        f"a finger on TV {n}'s box ({r['cx']:.0f}, {r['cy']:.0f}) would touch something else"
    before = page.evaluate(TRANSFORM_JS)
    samples = []   # (time, the TV's transform)

    def watch():
        samples.append((time.monotonic(), page.evaluate(TRANSFORM_JS)))

    t_last = touch_drag(ph, r["cx"], r["cy"], r["cx"] + dx_px, r["cy"],
                        steps=16, step_ms=30, hold_ms=500, during=watch)
    moved_live = any(m != before for _, m in samples)
    # Past the tick loop's 5 s fallback, so a slow move is measured, not lost.
    deadline = t_last + 7.0
    last = None
    while True:
        wall = api("GET", f"/walls/{wall_id}", auth)
        box = stored_box(cell_of(wall, col))
        want = expected_matrix(box, (wall["canvas_width_px"], wall["canvas_height_px"]), tv["size"])
        for _ in range(5):
            watch()
            page.wait_for_timeout(40)
        if box == last and matrix_close(parse_matrix(samples[-1][1]), want):
            break   # the phone has stopped saving, and the TV shows that box
        assert time.monotonic() < deadline, (
            f"TV {n} never showed the box the drag left, {fmt_box(box)}: transform "
            f"{samples[-1][1]}, expected matrix{tuple(round(v, 3) for v in want)}")
        last = box
    # The first sample from which the TV kept showing the final box.
    t_match = samples[-1][0]
    for t, m in reversed(samples):
        if not matrix_close(parse_matrix(m), want):
            break
        t_match = t
    assert moved_live, (
        f"TV {n}'s crop stayed {before} while the finger was down: the phone saved the box "
        "only when the finger lifted, or the move took the tick loop's slow path")
    return box, max(0.0, t_match - t_last), r


def check_first_box(ph, tv, placed, auth, wall_id):
    """TV n's box before anyone moves it is its third: TV 1's from POST
    /walls/free (the left third: a 16:9 TV on a 16:3 video), TV 2's and TV
    3's flush right of the TV before them (POST /walls/{id}/tvs). The server
    has it, the phone draws it there next to the boxes placed before it, and
    the TV shows that band."""
    n, col = tv["n"], tv["n"] - 1
    deadline = time.monotonic() + 10
    while True:
        wall = api("GET", f"/walls/{wall_id}", auth)
        cell = cell_of(wall, col)
        if (cell["screen_w_px"], cell["screen_h_px"]) == tuple(tv["size"]):
            break
        assert time.monotonic() < deadline, f"TV {n} never reported its screen size: {cell}"
        time.sleep(0.5)
    ph.wait_for_timeout(3500)   # one of the editor's 3 s re-reads: it now has the TV's size
    box = stored_box(cell)
    assert box_is(box, third_box(tv["x"])), \
        f"TV {n}'s first box is {fmt_box(box)}, expected its third {fmt_box(third_box(tv['x']))}"
    for other in placed + [tv]:
        assert_phone_box_at(phone_box(ph, other["n"] - 1), third_box(other["x"]), other["n"])
    want = expected_matrix(box, (wall["canvas_width_px"], wall["canvas_height_px"]), tv["size"])
    wait_eval(tv["page"], TRANSFORM_JS, lambda v: matrix_close(parse_matrix(v), want), 6,
              f"TV {n} to crop its first box")
    tv["page"].wait_for_timeout(300)
    path = f"{OUT}/wall-phone-tv{n}-first-box.png"
    tv["page"].screenshot(path=path)
    band, share = dominant_color(path)
    # Its outline may be up, with the label in the middle: 60%, not 75%.
    assert band == tv["band"] and share >= 0.6, \
        f"TV {n}'s first box shows mostly {band} ({share:.0%}), expected {tv['band']}"
    where = "POST /walls/free" if n == 1 else f"flush right of TV {n - 1}"
    print(f"P4. TV {n}'s first box {fmt_box(box)} ({where}), drawn there on the phone; "
          f"TV {n} shows {share:.0%} {band}")


def place_tv(ph, tv, placed, auth, wall_id, direction, timings):
    """P4 for one TV on the phone's open editor: its first box, a drag away
    and back, its outline, Done. placed: the TVs placed before it."""
    n, col = tv["n"], tv["n"] - 1
    check_first_box(ph, tv, placed, auth, wall_id)
    dx = direction * DRAG_PX
    away, dt_away, r = drag_and_follow(ph, tv, auth, wall_id, dx)
    want_away = dict(third_box(tv["x"]), x=tv["x"] + dx / r["vwidth"])
    assert box_is(away, want_away, tol=0.01), \
        f"after a {dx:+d} px drag TV {n}'s box is {fmt_box(away)}, expected about {fmt_box(want_away)}"
    back, dt_back, _ = drag_and_follow(ph, tv, auth, wall_id, -dx)
    assert box_is(back, third_box(tv["x"])), \
        f"dragged back, TV {n}'s box did not snap onto its third: {fmt_box(back)}"
    assert_phone_box_at(phone_box(ph, col), back, n)
    timings["phone_moves_s"] += [round(dt_away, 3), round(dt_back, 3)]
    assert max(dt_away, dt_back) < 1.0, (
        f"TV {n} showed the dragged box {dt_away:.2f} s / {dt_back:.2f} s after the finger "
        "stopped: the Redis path did not deliver it, the tick loop's fallback did")
    hl = wait_eval(tv["page"], HIGHLIGHT_JS, lambda v: bool(v) and v["shown"], 3,
                   f"TV {n}'s outline while it is placed")
    assert hl["label"] == f"TV {n}", hl
    for other in placed:
        h = other["page"].evaluate(HIGHLIGHT_JS)
        assert h is not None and not h["shown"], (other["n"], h)
    tv["page"].screenshot(path=f"{OUT}/wall-phone-tv{n}-highlight.png")
    ph.screenshot(path=f"{OUT}/wall-phone-tv{n}-placing.png")
    print(f"P4. TV {n}: dragged {dx:+d} px to x={away['x']:.4f} and back, snapped to "
          f"x={back['x']:.4f}; the TV moved while the finger was down and showed each box "
          f"{dt_away * 1000:.0f} / {dt_back * 1000:.0f} ms after it stopped; outline '{hl['label']}'")
    t0 = time.monotonic()
    ph.tap(DONE)
    # The 6 s wait is only a deadline, so a slow value is measured, not lost.
    wait_eval(tv["page"], HIGHLIGHT_JS, lambda v: bool(v) and not v["shown"], 6,
              f"TV {n}'s outline to go after Done")
    off_s = time.monotonic() - t0
    assert off_s < 1.0, (
        f"TV {n}'s outline went {off_s:.2f} s after Done (highlight=false, bound 1 s): "
        "the Redis path did not deliver it, the tick loop's fallback did")
    deadline = time.monotonic() + 3
    while cell_of(api("GET", f"/walls/{wall_id}", auth), col)["highlight_until_ms"] is not None:
        assert time.monotonic() < deadline, f"Done left TV {n}'s highlight_until_ms set"
        time.sleep(0.2)
    wait_eval(ph, PLACED_JS,
              lambda v: v == f"TV {n} placed. Point your camera at the next TV's QR code.", 5,
              f"the phone to say TV {n} is placed")
    ph.screenshot(path=f"{OUT}/wall-phone-tv{n}-done.png")
    timings[f"phone_tv{n}_done_to_outline_off_s"] = round(off_s, 2)
    print(f"P4. TV {n}: Done; its outline went {off_s:.2f} s later (under 1 s), and the phone says "
          f"'TV {n} placed' and to scan the next TV's QR code")


def phone_scan(ph, tv, sign_in, lang="en", preselected=False):
    """P1: TV n shows its QR; the phone opens it on LAN_APP (signing in when
    sign_in) and chooses Part of a video wall. preselected: this phone set up
    or joined a wall in the last 30 minutes, so "What is this TV?" must open
    on Part of a video wall and the phone only taps Continue (R13); otherwise
    it opens on Its own screen. Returns the TV's code."""
    n = tv["n"]
    if not tv.get("loaded"):   # rate_pass loaded its TVs earlier, on purpose
        tv["page"].goto(LAN_PLAY + "/")   # now: a pairing code lives 300 s
    code = wait_for_code(tv["page"])
    qr = decode_qr(tv["page"].locator("#pairing-qr"), f"wall-phone-tv{n}-qr.png")
    assert qr == f"{APP_URL}/pair?code={code}", (qr, code)
    tv["code"] = code
    ph.goto(LAN_APP + qr[len(APP_URL):])
    if sign_in:
        ph.wait_for_selector("#login-form", state="visible")
        ph.wait_for_timeout(800)
        ph.fill("#login-username", USER)
        ph.fill("#login-password", PASSWORD)
        ph.click("#login-form button[type=submit]")
    ph.wait_for_selector("#pair-form", state="visible")
    assert ph.input_value("#pair-code-input") == code, (ph.input_value("#pair-code-input"), code)
    assert ph.evaluate("document.documentElement.lang") == lang, \
        ph.evaluate("document.documentElement.lang")
    assert ph.locator("#pair-kind-wall").count() == 1, (
        f"the dashboard at {LAN_APP} has no 'Part of a video wall' choice (#pair-kind-wall): "
        "FRONTEND_DIR must be the local merge with feature/phone-wall-setup-dashboard")
    ph.wait_for_selector("#pair-kind", state="visible")
    words = PHONE_TEXT[lang]
    assert ph.inner_text("#pair-kind legend").strip() == words["kind"], \
        ph.inner_text("#pair-kind legend")
    kind = {"wall": ph.is_checked("#pair-kind-wall"), "screen": ph.is_checked("#pair-kind-screen")}
    if preselected:
        assert kind == {"wall": True, "screen": False}, (
            f"TV {n}: this phone used a wall in the last 30 minutes, so 'What is this TV?' must "
            f"open on Part of a video wall (R13); checked: {kind}")
    else:
        assert kind == {"wall": False, "screen": True}, \
            f"TV {n}: a phone that used no wall opens 'What is this TV?' on Its own screen; checked: {kind}"
        ph.check("#pair-kind-wall")
    assert ph.inner_text("#pair-submit").strip() == words["continue"], ph.inner_text("#pair-submit")
    ph.screenshot(path=f"{OUT}/wall-phone-tv{n}-{lang}-what-is-this-tv.png")
    ph.click("#pair-submit")
    return code


def phone_join(ph, tv, wall_id, lang, remembered):
    """Which wall?: wall_id (preselected when this phone set it up, else
    picked), Add this TV, and the editor opens on that TV (the address names
    it: &tv=<n>)."""
    n = tv["n"]
    ph.wait_for_selector("#wall-setup-choose", state="visible")
    checked = ph.evaluate(CHECKED_WALL_JS)
    if remembered:
        assert checked == [str(wall_id)], \
            f"Which wall? preselects {checked}, not the wall this phone set up ({wall_id})"
    else:
        ph.check(f'#wall-setup-choose input[value="{wall_id}"]')
    assert ph.inner_text("#wall-setup-next").strip() == PHONE_TEXT[lang]["add"], \
        ph.inner_text("#wall-setup-next")
    ph.screenshot(path=f"{OUT}/wall-phone-tv{n}-{lang}-which-wall.png")
    ph.click("#wall-setup-next")
    try:
        wait_eval(ph, ADDRESS_JS, lambda v: v == f"/wall-setup?wall={wall_id}&tv={n}", 15,
                  f"the phone to open wall {wall_id} for TV {n}")
    except AssertionError as e:
        raise AssertionError(f"{e}; the phone says: {phone_error(ph)!r}") from None
    ph.wait_for_selector(BOX % (n - 1) + ".is-focus", state="visible")


def phone_first_tv(ph, tv, auth, timings):
    """P1-P4 for TV 1: a new wall, its video uploaded from the phone. Returns
    (wall id, the transcoded video's address)."""
    code = phone_scan(ph, tv, sign_in=True)
    print(f"P1. TV 1 shows {code}; the phone opened its QR's path on {LAN_APP}, signed in "
          "and chose Part of a video wall")
    ph.wait_for_selector("#wall-setup-choose, #wall-setup-new", state="visible")
    if ph.is_visible("#wall-setup-choose"):
        # The API part's "E2E wall" is listed; this phone has set up nothing yet.
        assert ph.evaluate(CHECKED_WALL_JS) == ["new"], ph.evaluate(CHECKED_WALL_JS)
        ph.click("#wall-setup-next")
    ph.wait_for_selector("#wall-setup-new", state="visible")
    assert ph.input_value("#wall-setup-name") == "Video wall", ph.input_value("#wall-setup-name")
    ph.screenshot(path=f"{OUT}/wall-phone-tv1-new-wall.png")
    t0 = time.monotonic()
    ph.set_input_files("#wall-setup-file", VIDEO)   # what "Upload from this phone" opens
    try:
        wait_eval(ph, CHOSEN_JS, lambda v: v == os.path.basename(VIDEO), 60, "the phone's upload")
    except AssertionError as e:
        raise AssertionError(f"{e}; the phone says: {phone_error(ph)!r}") from None
    timings["phone_upload_s"] = round(time.monotonic() - t0, 1)
    assert ph.is_enabled("#wall-setup-create")
    ph.screenshot(path=f"{OUT}/wall-phone-tv1-uploaded.png")
    t0 = time.monotonic()
    ph.click("#wall-setup-create")
    try:
        address = wait_eval(ph, ADDRESS_JS,
                            lambda v: bool(re.fullmatch(r"/wall-setup\?wall=[0-9]+&tv=1", v or "")),
                            15, "the phone to open the new wall on TV 1")
    except AssertionError as e:
        raise AssertionError(f"{e}; the phone says: {phone_error(ph)!r}") from None
    wall_id = int(re.search(r"wall=([0-9]+)", address).group(1))
    wall = api("GET", f"/walls/{wall_id}", auth)
    assert (wall["layout"], wall["mode"], wall["name"]) == ("free", "spanned", "Video wall"), wall
    assert [c["col_index"] for c in wall["cells"]] == [0], wall["cells"]
    created = (wall["canvas_width_px"], wall["canvas_height_px"])
    assert created in ((5760, 1080), (3840, 720)), created
    ph.wait_for_selector(BOX % 0 + ".is-focus", state="visible")
    wait_playing(tv["page"], 1)
    timings["phone_tv1_claim_to_playing_s"] = round(time.monotonic() - t0, 1)
    ph.screenshot(path=f"{OUT}/wall-phone-tv1-editor.png")
    print(f"P2. wall {wall_id} 'Video wall' created from the phone (upload "
          f"{timings['phone_upload_s']} s, canvas then {created[0]}x{created[1]}); TV 1 plays it "
          f"{timings['phone_tv1_claim_to_playing_s']} s after Create")

    # P3. The transcode (about 10 s) usually ends after Create: the canvas
    # follows it (D3), and the TV and the phone switch to the new file.
    row = wait_transcoded(auth, wall["video"]["media_id"])
    assert (row["width_px"], row["height_px"]) == (3840, 720), row
    deadline = time.monotonic() + 10
    while True:
        wall = api("GET", f"/walls/{wall_id}", auth)
        if (wall["canvas_width_px"], wall["canvas_height_px"]) == (3840, 720):
            break
        assert time.monotonic() < deadline, f"the wall's canvas never followed the transcode: {wall}"
        time.sleep(0.5)
    opt = f"{API}/uploads/{row['filename']}"
    wait_eval(tv["page"], PLAYING_JS,
              lambda v: bool(v) and v["src"] == opt and v["ready"] >= 3 and not v["paused"],
              40, "TV 1 to play the transcoded video")
    wait_eval(ph, EDITOR_VIDEO_JS,
              lambda v: bool(v) and v["src"] == opt and v["ready"] >= 2 and not v["paused"]
              and v["muted"] and v["loop"],
              15, "the phone's editor to play the transcoded video, muted and looping")
    print(f"P3. transcoded to 3840x720; the wall's canvas followed; TV 1 and the phone's editor "
          f"(muted, looping) play {row['filename']}")
    place_tv(ph, tv, [], auth, wall_id, 1, timings)
    return wall_id, opt


def phone_next_tv(ph, tv, placed, auth, wall_id, opt, timings):
    """P1, P5 and P4 for TV 2 or TV 3, with the phone that set up the wall:
    two taps after the code (Continue, Add this TV; R13)."""
    n = tv["n"]
    phone_scan(ph, tv, sign_in=False, preselected=True)
    t0 = time.monotonic()
    phone_join(ph, tv, wall_id, "en", remembered=True)
    wall = api("GET", f"/walls/{wall_id}", auth)
    assert sorted(c["col_index"] for c in wall["cells"]) == list(range(n)), wall["cells"]
    wait_playing(tv["page"], n)
    tv["t_playing"] = time.monotonic()
    secs = round(tv["t_playing"] - t0, 1)
    timings[f"phone_tv{n}_claim_to_playing_s"] = secs
    src = tv["page"].evaluate(PLAYING_JS)["src"]
    assert src == opt, (n, src)
    print(f"P5. TV {n} ({tv['code']}) joined wall {wall_id} in two taps (Continue, Add this TV): "
          f"Part of a video wall and the wall were preselected; playing {secs} s after Add this TV")
    # TV 3 is dragged left first, so its box stays on the video.
    place_tv(ph, tv, placed, auth, wall_id, -1 if n == 3 else 1, timings)


def phone_arabic(browser, device, auth, wall_id, contexts, pages, errors, timings):
    """P8: a phone in Arabic adds a fourth TV to the wall and reaches the
    editor. The page is right-to-left; the editor is an LTR island, so TV 1's
    box is still at the video's left (the video is physical)."""
    tv = {"n": 4, "size": (1920, 1080), "scale": 1, "skew_ms": 0, "ws": []}
    tv["ctx"] = lan_context(browser, size=tv["size"])
    contexts.append(tv["ctx"])
    tv["page"] = tv["ctx"].new_page()
    tv["page"].on("websocket", lambda w, urls=tv["ws"]: urls.append(w.url))
    pages.append(("tv4", tv["page"]))
    phone = lan_context(browser, locale="ar", device=device)
    contexts.append(phone)
    # The dashboard's language: the khanshoof_lang cookie (the person's own
    # choice) wins over the organization's, which is English for the demo
    # admin; the browser's language only counts before sign-in.
    phone.add_cookies([{"name": "khanshoof_lang", "value": "ar", "url": LAN_APP}])
    ph = phone_page(phone, errors, "ar-phone")
    pages.append(("ar-phone", ph))
    t0 = time.monotonic()
    code = phone_scan(ph, tv, sign_in=True, lang="ar")
    phone_join(ph, tv, wall_id, "ar", remembered=False)
    d = ph.evaluate(DIR_JS)
    assert d == {"page": "rtl", "lang": "ar", "editor": "ltr", "computed": "ltr"}, d
    boxes = [phone_box(ph, col) for col in range(3)]
    for col, r in enumerate(boxes):
        assert_phone_box_at(r, third_box(TVS[col]["x"]), col + 1)
    assert boxes[0]["left"] < boxes[1]["left"] < boxes[2]["left"], \
        f"in Arabic the boxes run {[round(b['left']) for b in boxes]} (TV 1, 2, 3 lefts)"
    wait_playing(tv["page"], 4)
    timings["phone_ar_scan_to_playing_s"] = round(time.monotonic() - t0, 1)
    ph.screenshot(path=f"{OUT}/wall-phone-ar-editor.png")
    print(f"P8. Arabic phone: TV 4 ({code}) joined wall {wall_id}; the page is RTL, the "
          f"editor LTR, TV 1-3's boxes left to right on their thirds; TV 4 plays "
          f"{timings['phone_ar_scan_to_playing_s']} s after its QR showed")
    return tv


def phone_wall(browser, auth, device):
    """P1-P9 (module docstring). Runs after api_wall: its "E2E wall" is in the
    same organization, so Which wall? has a list to choose from. Returns
    the timings."""
    timings = {"phone_moves_s": []}
    errors = []                 # page errors and CSP refusals on the phones
    contexts, pages = [], []    # closed at the end; screenshotted on a failure
    tvs = [dict(spec, ws=[]) for spec in TVS]
    try:
        for tv in tvs:
            tv["ctx"] = lan_context(browser, size=tv["size"], scale=tv["scale"],
                                    skew_ms=tv["skew_ms"])
            contexts.append(tv["ctx"])
            tv["page"] = tv["ctx"].new_page()
            tv["page"].on("websocket", lambda w, urls=tv["ws"]: urls.append(w.url))
            pages.append((f"tv{tv['n']}", tv["page"]))
        phone = lan_context(browser, device=device)
        contexts.append(phone)
        ph = phone_page(phone, errors, "phone")
        pages.append(("phone", ph))

        wall_id, opt = phone_first_tv(ph, tvs[0], auth, timings)
        for i in (1, 2):
            phone_next_tv(ph, tvs[i], tvs[:i], auth, wall_id, opt, timings)
        moves = timings["phone_moves_s"]
        timings["phone_move_max_s"] = max(moves)
        print(f"P4. finger stopped -> TV showed the box: max {max(moves) * 1000:.0f} ms over "
              f"{len(moves)} drags ({[round(m * 1000) for m in moves]} ms)")

        # P6. Crop, on the wall the phone placed.
        wall = api("GET", f"/walls/{wall_id}", auth)
        canvas = (wall["canvas_width_px"], wall["canvas_height_px"])
        assert canvas == (3840, 720), canvas
        for tv in tvs:
            assert tv["page"].evaluate(PLAYING_JS)["src"] == opt, tv["n"]
        check_crop(tvs, canvas, "wall-phone", "P6.")

        # P7. Sync, despite the shifted clocks.
        median_ms, _ = check_sync(tvs, tvs[2]["t_playing"], "P7.")
        timings["phone_sync_median_ms"] = round(median_ms, 1)

        # P8. Arabic.
        tv4 = phone_arabic(browser, device, auth, wall_id, contexts, pages, errors, timings)

        # P9. Nothing reached production, and the phones ran clean.
        for tv in tvs + [tv4]:
            assert tv["ws"], f"TV {tv['n']} opened no WebSocket"
            stray = [u for u in tv["ws"] if not u.startswith(f"{WS_PREFIX}{wall_id}/ws?")]
            assert not stray, (tv["n"], stray)
        assert not BLOCKED, \
            f"pages asked for khanshoof.com or production's loopback ports (refused): {BLOCKED}"
        assert not errors, f"the phones logged page errors or CSP refusals: {errors}"
        print(f"P9. {sum(len(tv['ws']) for tv in tvs + [tv4])} TV sockets, all to "
              f"{WS_PREFIX}{wall_id}/ws; no request to khanshoof.com or production's loopback "
              "ports; no page error or CSP refusal on either phone")
    except Exception:
        for label, page in pages:
            try:
                page.screenshot(path=f"{OUT}/wall-phone-fail-{label}.png")
            except Exception:
                pass
        if errors:
            print("phone page errors / CSP refusals:", errors)
        raise
    finally:
        for ctx in contexts:
            ctx.close()
    return timings


# ---- RATE: the per-IP limits with a realistic number of TVs (E2E_RATE_PASS=1) --
#
# The checks above run with the API's limits off. Here they are on (run.sh sets
# RATE_LIMITS_ENABLED=true), and RATE_TVS TV pages, the phone and this script
# all come from the one loopback IP, as a shop's TVs and phone would from one
# address. The limits that matter are the pairing poll (240/min), request_code
# (30/min), POST /walls/free and POST /walls/{id}/tvs (30/min each).

def rate_key(method, url):
    path = urlsplit(url).path
    path = re.sub(r"/poll/[A-Z2-9]+$", "/poll/{code}", path)
    path = re.sub(r"/walls/\d+", "/walls/{id}", path)
    path = re.sub(r"/cells/\d+/\d+", "/cells/{row}/{col}", path)
    return f"{method} {path}"


def rate_pass(browser, auth, device):
    """RATE_TVS TVs load at once, unpaired, and sit on their QR codes for
    RATE_IDLE_S seconds. Then the phone pairs TVs 1-3 into one wall (P1, P2,
    P5 and P4's drags). Counts every response from the API by who got it and
    endpoint; reports the 429s; fails when a TV shows no code or a TV or the
    phone cannot do its part."""
    counts = {}   # (who, "METHOD /path") -> [responses, 429s]
    contexts = []
    problems = []

    def watch(ctx, who):
        def on_response(resp):
            if not resp.url.startswith(API + "/"):
                return
            c = counts.setdefault((who, rate_key(resp.request.method, resp.url)), [0, 0])
            c[0] += 1
            if resp.status == 429:
                c[1] += 1
        ctx.on("response", on_response)

    tvs = [dict(spec, ws=[], loaded=True) for spec in TVS]
    tvs += [{"n": n, "size": (1920, 1080), "scale": 1, "skew_ms": 0, "ws": [], "loaded": True}
            for n in range(len(TVS) + 1, RATE_TVS + 1)]
    timings = {"phone_moves_s": []}
    errors = []
    try:
        for tv in tvs:
            tv["ctx"] = lan_context(browser, size=tv["size"], scale=tv["scale"], skew_ms=tv["skew_ms"])
            contexts.append(tv["ctx"])
            watch(tv["ctx"], f"tv{tv['n']}")
            tv["page"] = tv["ctx"].new_page()
            tv["page"].on("websocket", lambda w, urls=tv["ws"]: urls.append(w.url))
        t_load = time.monotonic()
        for tv in tvs:   # all of them within a few seconds
            tv["page"].goto(LAN_PLAY + "/")
        for tv in tvs:
            try:
                tv["first_code"] = wait_for_code(tv["page"])
            except AssertionError as e:
                tv["first_code"] = None
                problems.append(f"TV {tv['n']} showed no code after loading: {e}")
        print(f"RATE. {len(tvs)} TV pages loaded in {time.monotonic() - t_load:.1f} s; "
              f"codes: {[tv['first_code'] for tv in tvs]}")
        rest = RATE_IDLE_S - (time.monotonic() - t_load)
        if rest > 0:
            tvs[0]["page"].wait_for_timeout(int(rest * 1000))
        shown = 0
        for tv in tvs:
            try:
                tv["code_now"] = wait_for_code(tv["page"])
                qr = decode_qr(tv["page"].locator("#pairing-qr"), f"wall-rate-tv{tv['n']}-qr.png")
                assert qr == f"{APP_URL}/pair?code={tv['code_now']}", (qr, tv["code_now"])
                shown += 1
            except AssertionError as e:
                problems.append(f"TV {tv['n']} shows no usable code after {RATE_IDLE_S} s: {e}")
        print(f"RATE. after {time.monotonic() - t_load:.0f} s idle: {shown}/{len(tvs)} TVs show a "
              f"pairing code and a QR that decodes to it")

        phone = lan_context(browser, device=device)
        contexts.append(phone)
        watch(phone, "phone")
        ph = phone_page(phone, errors, "phone")
        try:
            wall_id, opt = phone_first_tv(ph, tvs[0], auth, timings)
            for i in (1, 2):
                phone_next_tv(ph, tvs[i], tvs[:i], auth, wall_id, opt, timings)
            print(f"RATE. the phone paired TVs 1-3 into wall {wall_id}")
        except Exception as e:   # reported with the 429 counts below
            problems.append(f"the phone could not pair TVs 1-3: {traceback.format_exc()[-1500:]}")
            try:
                ph.screenshot(path=f"{OUT}/wall-phone-fail-rate-phone.png")
            except Exception:
                pass
        # The other five stayed unpaired for the whole pass: still showing a code?
        for tv in tvs[3:]:
            try:
                wait_for_code(tv["page"])
            except AssertionError as e:
                problems.append(f"TV {tv['n']} lost its code by the end: {e}")
        total = {}
        for (who, key), (n, n429) in counts.items():
            t = total.setdefault(key, [0, 0, set()])
            t[0] += n
            t[1] += n429
            if n429:
                t[2].add(who)
        refused = {k: v for k, v in total.items() if v[1]}
        print("RATE. requests the pages made to the API (by endpoint: total, 429):")
        for key, (n, n429, _) in sorted(total.items()):
            if "request_code" in key or "poll" in key or "walls/free" in key or key.endswith("/tvs") \
                    or "pair" in key or "redeem" in key:
                print(f"RATE.   {key}: {n} requests, {n429} x 429")
        if refused:
            for key, (n, n429, who) in sorted(refused.items()):
                print(f"RATE. 429: {key} x{n429} to {sorted(who)}")
        else:
            print("RATE. no 429 to any TV or to the phone")
        timings["rate_429_total"] = sum(v[1] for v in total.values())
        timings["rate_429_by_endpoint"] = {k: v[1] for k, v in refused.items()}
        timings["rate_tvs_showing_code"] = shown
        assert not errors, f"the phone logged page errors or CSP refusals: {errors}"
        assert not problems, "rate pass: " + "; ".join(problems)

        # Nothing reached production.
        for tv in tvs:
            stray = [u for u in tv["ws"] if not u.startswith(f"{WS_PREFIX}{wall_id}/ws?")]
            assert not stray, (tv["n"], stray)
        assert not BLOCKED, \
            f"pages asked for khanshoof.com or production's loopback ports (refused): {BLOCKED}"
        print(f"RATE. {sum(len(tv['ws']) for tv in tvs)} TV sockets, all to {WS_PREFIX}{wall_id}/ws; "
              "no request to khanshoof.com or production's loopback ports")

        # The limiter is really on: this script (same loopback peer as the pages, so
        # the same client_ip key; no CF-Connecting-IP or X-Forwarded-For is sent by
        # either) asks for codes until the 30/min limit refuses one.
        got429 = None
        for i in range(1, 41):
            req = urllib.request.Request(API + "/screens/request_code", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=30).read()
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    got429 = i
                    break
                raise AssertionError(f"POST /screens/request_code -> {e.code}: {e.read()[:300]!r}") from None
        assert got429, "limiter check: 40 POST /screens/request_code from one IP and none got a 429, " \
                       "so the 0 x 429 above proves nothing (is RATE_LIMITS_ENABLED on?)"
        print(f"RATE. limiter is on: this script's request {got429} to POST /screens/request_code "
              "got 429 (limit 30/min per IP)")
        timings["rate_limiter_429_on_request"] = got429
    except Exception:
        for tv in tvs:
            try:
                tv["page"].screenshot(path=f"{OUT}/wall-phone-fail-rate-tv{tv['n']}.png")
            except Exception:
                pass
        print(traceback.format_exc())
        raise
    finally:
        for ctx in contexts:
            ctx.close()
    return timings


def main():
    os.makedirs(OUT, exist_ok=True)
    auth = api("POST", "/auth/login", body={"username": USER, "password": PASSWORD})["token"]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        if RATE_PASS:
            assert PHONE, "E2E_RATE_PASS=1 needs the phone's dashboard (FRONTEND_DIR)"
            timings = rate_pass(browser, auth, p.devices["Pixel 7"])
            browser.close()
            print("timings:", json.dumps(timings))
            print("E2E RATE PASS OK")
            return
        timings = api_wall(browser, auth)
        if PHONE:
            timings.update(phone_wall(browser, auth, p.devices["Pixel 7"]))
        browser.close()
    print("timings:", json.dumps(timings))
    if PHONE:
        print("E2E WALL PHONE OK")
    print("E2E WALL OK")


if __name__ == "__main__":
    main()
