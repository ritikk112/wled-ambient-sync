#!/usr/bin/env python3
"""Screen/Music -> WLED ambient sync.

Modes (dashboard at http://<mac>:8800, or POST /mode/<name>):
  screen — per-zone dominant screen color; whites become a dim warm glow
  music  — FFT of the default audio input drives geometry-aware effects
  off    — stop streaming; WLED falls back to its own effects in ~2.5s

Screen mode: pixels split into "colored" (enough chroma) and "neutral";
the LED shows the dominant colored hue blended with a warm-white floor.

Music mode (mic by default): auto-gained bass/mid/treble envelopes + beat
detection. Left riser = spectrum bars (bass at the bottom), middle run =
bass pulse expanding from the center, right riser = treble meter climbing
toward the top-right. Hue drifts slowly and kicks on every beat.
"""

import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mss
import numpy as np

WLED_HOST = "wled-206c88.local"   # mDNS name — survives DHCP/WiFi-restart IP changes
WLED_FALLBACK_IP = "192.168.1.2"  # used only if mDNS resolution fails
WLED_UDP_PORT = 21324
RESOLVE_EVERY = 300               # re-resolve the name every 5 minutes
HTTP_PORT = 8800

NUM_LEDS = 116
FPS = 25

# --- screen mode tuning ---
GRID_W = 160                 # frame is downscaled to ~this many columns
CHROMA_MIN = 25              # min (max-min) channel spread to count as "colored"
VALUE_MIN = 45               # min brightness to count as "colored"
SAT_GAIN = 1.6               # post-pick saturation boost
HUE_BINS = 12
SMOOTH_ALPHA = 0.30          # EMA per frame; ~0.3 @ 25fps ≈ 120ms response

WARM_WHITE = np.array([255.0, 166.0, 87.0]) / 255.0   # ~2700K tone for neutral areas
WARM_LEVEL = 0.30            # warm glow brightness = neutral brightness * this
FULL_COLOR_FRAC = 0.20       # zones with >=20% colored pixels show pure color

# --- music mode tuning ---
DEVICE_FILE = "audio_device.json"   # remembers the chosen input across restarts
SPEC_LO, SPEC_HI = 50, 5000  # Hz range mapped onto the left riser, log-spaced
BASS_BAND = (40, 160)
MID_BAND = (160, 2000)
TREBLE_BAND = (2000, 8000)
BEAT_SENS = 1.6              # bass must exceed its average by this factor
DECAY = 0.86                 # per-frame falloff of music levels (snappy but smooth)

mode = "screen"              # screen | music | off
selected_device = None       # input device name (string) or None = system default
sensitivity = 1.0            # music reaction strength, 0.2 .. 3.0
stats = {"mode": mode, "fps": 0.0, "colored_zones": 0, "frames": 0,
         "frame_change": 0.0, "audio_device": None, "audio_level": 0.0,
         "sensitivity": sensitivity, "wled_ip": WLED_FALLBACK_IP, "audio_norm": 0.0}


def _device_path():
    import os
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), DEVICE_FILE)


def load_device_choice():
    global selected_device, sensitivity
    try:
        with open(_device_path()) as f:
            saved = json.load(f)
        selected_device = saved.get("device")
        sensitivity = float(saved.get("sensitivity", 1.0))
        stats["sensitivity"] = sensitivity
    except OSError:
        pass


def save_device_choice():
    with open(_device_path(), "w") as f:
        json.dump({"device": selected_device, "sensitivity": sensitivity}, f)


def list_input_devices():
    import sounddevice as sd
    out = []
    for d in sd.query_devices():
        if d["max_input_channels"] > 0:
            out.append(d["name"])
    return out


def ensure_capture_access():
    try:
        import Quartz
    except ImportError:
        return
    if not Quartz.CGPreflightScreenCaptureAccess():
        print("no screen capture access — requesting (macOS prompt)", flush=True)
        Quartz.CGRequestScreenCaptureAccess()


def build_zones():
    """LED index -> screen rect in unit coords (x0, x1, y0, y1).

    Physical layout (y=0 is screen top):
      LEDs 0-43   rise from bottom-left up to the 30%-from-bottom line (y 1.0 -> 0.70)
      LEDs 44-105 run horizontally at 30% from the bottom (y = 0.70), left -> right
      LEDs 106-115 climb the right side from that line to 10% below the top (y 0.70 -> 0.10)
    Each LED watches the screen area it physically sits beside, padded for stability.
    """
    PAD = 0.04
    zones = []
    n = 44
    for i in range(n):
        y0 = 1.0 - 0.30 * (i + 1) / n
        y1 = 1.0 - 0.30 * i / n
        zones.append((0.0, 0.30, max(0.0, y0 - PAD), min(1.0, y1 + PAD)))
    n = 62
    for i in range(n):
        zones.append((i / n, (i + 1) / n, 0.30, 1.0))  # bottom up to 70% height
    n = 10
    for i in range(n):
        y0 = 0.70 - 0.60 * (i + 1) / n
        y1 = 0.70 - 0.60 * i / n
        zones.append((0.70, 1.0, max(0.0, y0 - PAD), min(1.0, y1 + PAD)))
    assert len(zones) == NUM_LEDS
    return zones


def zone_color(px):
    """Blend of dominant colored hue and a warm-white floor for neutral pixels."""
    mx = px.max(axis=1)
    mn = px.min(axis=1)
    chroma = mx - mn
    colored = (chroma >= CHROMA_MIN) & (mx >= VALUE_MIN)
    n_col = int(colored.sum())

    neutral_v = float(mx[~colored].mean()) if n_col < len(px) else 0.0
    warm = WARM_WHITE * (neutral_v * WARM_LEVEL)

    if n_col < 4:
        return warm, False

    cp = px[colored]
    c = chroma[colored]
    r, g, b = cp[:, 0], cp[:, 1], cp[:, 2]
    m = mx[colored]
    hue = np.where(
        m == r, ((g - b) / c) % 6.0,
        np.where(m == g, (b - r) / c + 2.0, (r - g) / c + 4.0),
    )
    bins = ((hue * 2).astype(np.int32)) % HUE_BINS    # hue in [0,6) -> 12 half-step bins
    votes = np.bincount(bins, weights=c, minlength=HUE_BINS)
    win = int(votes.argmax())
    sel = bins == win
    w = c[sel]
    color = (cp[sel] * w[:, None]).sum(axis=0) / w.sum()

    gray = color.mean()
    color = np.clip(gray + (color - gray) * SAT_GAIN, 0, 255)

    cw = min(1.0, (n_col / len(px)) / FULL_COLOR_FRAC)
    return color * cw + warm * (1.0 - cw), True


def hsv_to_rgb(h, s, v):
    """Vectorized HSV (each in 0..1) -> RGB array (N,3) in 0..255."""
    h = (np.asarray(h, dtype=np.float32) % 1.0) * 6.0
    s = np.asarray(s, dtype=np.float32)
    v = np.asarray(v, dtype=np.float32)
    i = h.astype(np.int32) % 6
    f = h - np.floor(h)
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    table = np.stack([
        np.stack([v, t, p], -1), np.stack([q, v, p], -1), np.stack([p, v, t], -1),
        np.stack([p, q, v], -1), np.stack([t, p, v], -1), np.stack([v, p, q], -1),
    ])
    return table[i, np.arange(len(i))] * 255.0


class AudioAnalyzer:
    """Listens on the default input; keeps auto-gained levels for the renderer."""

    def __init__(self):
        self.stream = None
        self.spec = np.zeros(44, dtype=np.float32)    # left-riser spectrum, 0..1
        self.bass = self.mids = self.treble = 0.0
        self.level = 0.0
        self.beat_time = 0.0
        self.beat_count = 0
        self._bass_avg = 1e-6
        self._peaks = np.full(4, 1e-6, dtype=np.float32)  # autogain: spec, bass, mids, treble
        self._edges = None

    def start(self):
        if self.stream:
            return True
        try:
            import sounddevice as sd
            dev = sd.query_devices(selected_device, kind="input")
            sr = int(dev["default_samplerate"])
            self._freqs = np.fft.rfftfreq(2048, 1 / sr)
            self._edges = np.geomspace(SPEC_LO, SPEC_HI, 45)
            self._window = np.hanning(2048).astype(np.float32)
            self.stream = sd.InputStream(
                device=selected_device, channels=1, samplerate=sr,
                blocksize=2048, dtype="float32", callback=self._cb,
            )
            self.stream.start()
            stats["audio_device"] = dev["name"]
            print(f"audio input: {dev['name']} @ {sr}Hz", flush=True)
            return True
        except Exception as e:
            print(f"audio start failed: {e}", flush=True)
            stats["audio_device"] = f"error: {e}"
            self.stream = None
            return False

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
            stats["audio_device"] = None

    def _band(self, mag, lo, hi):
        sel = (self._freqs >= lo) & (self._freqs < hi)
        return float(mag[sel].mean()) if sel.any() else 0.0

    def _norm(self, val, slot):
        # rolling-peak autogain so quiet rooms and loud rooms both fill 0..1
        self._peaks[slot] = max(val, self._peaks[slot] * 0.9995, 1e-6)
        return min(1.0, val / self._peaks[slot])

    def _cb(self, indata, frames, t, status):
        try:
            self._cb_inner(indata)
        except Exception as e:
            print(f"audio callback error (ignored): {e}", flush=True)

    def _cb_inner(self, indata):
        x = indata[:, 0]
        if len(x) < 2048:
            return
        mag = np.abs(np.fft.rfft(x * self._window))
        self.level = float(np.sqrt((x ** 2).mean()))

        spec = np.array([self._band(mag, self._edges[i], self._edges[i + 1])
                         for i in range(44)], dtype=np.float32)
        self._peaks[0] = max(float(spec.max()), self._peaks[0] * 0.9995, 1e-6)
        spec = np.minimum(1.0, spec / self._peaks[0])
        self.spec = np.maximum(spec, self.spec * DECAY)

        bass = self._band(mag, *BASS_BAND)
        self.bass = max(self._norm(bass, 1), self.bass * DECAY)
        self.mids = max(self._norm(self._band(mag, *MID_BAND), 2), self.mids * DECAY)
        self.treble = max(self._norm(self._band(mag, *TREBLE_BAND), 3), self.treble * DECAY)

        now = time.time()
        if bass > BEAT_SENS * self._bass_avg and now - self.beat_time > 0.25:
            self.beat_time = now
            self.beat_count += 1
        self._bass_avg = 0.95 * self._bass_avg + 0.05 * bass


def render_music(az, now):
    """Geometry-aware music frame: spectrum riser, bass pulse run, treble climb."""
    frame = np.zeros((NUM_LEDS, 3), dtype=np.float32)
    s = sensitivity
    beat = np.exp(-(now - az.beat_time) * 8.0)            # ~120ms flash after each beat
    hue0 = (now * 0.02 + az.beat_count * 0.045) % 1.0     # drifts; kicks ahead on beats

    # left riser: spectrum bars, bass at the bottom (LED 0) -> highs at the top
    hues = (hue0 + np.linspace(0.0, 0.45, 44)) % 1.0
    vals = np.clip(az.spec * s * (1.0 + 0.3 * beat), 0, 1)
    frame[0:44] = hsv_to_rgb(hues, np.ones(44), vals)

    # middle run: bass pulse expanding from the center
    half = az.bass * s * 31.0 * (1.0 + 0.25 * beat)
    d = np.abs(np.arange(62, dtype=np.float32) - 30.5)
    vals = np.clip((half - d) / 3.0 + 1.0, 0, 1) * np.clip(az.bass * s * 1.5, 0, 1)
    hues = np.full(62, (hue0 + 0.5) % 1.0)
    sats = np.full(62, 1.0 - 0.5 * beat)                  # beats flash toward white
    frame[44:106] = hsv_to_rgb(hues, sats, vals)

    # right riser: treble meter climbing toward the top-right
    lvl = az.treble * s * 10.0
    vals = np.clip(lvl - np.arange(10, dtype=np.float32), 0, 1)
    frame[106:116] = hsv_to_rgb(np.full(10, (hue0 + 0.78) % 1.0), np.full(10, 0.7), vals)

    return frame


class Engine:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ema = np.zeros((NUM_LEDS, 3), dtype=np.float32)
        self.audio = AudioAnalyzer()
        self.wled_addr = (WLED_FALLBACK_IP, WLED_UDP_PORT)
        self.last_resolve = 0.0

    def resolve_wled(self):
        self.last_resolve = time.time()
        try:
            info = socket.getaddrinfo(WLED_HOST, WLED_UDP_PORT,
                                      socket.AF_INET, socket.SOCK_DGRAM)
            addr = info[0][4]
            if addr != self.wled_addr:
                print(f"wled at {addr[0]} (via {WLED_HOST})", flush=True)
            self.wled_addr = addr
            stats["wled_ip"] = addr[0]
        except OSError as e:
            print(f"mDNS resolve failed ({e}); keeping {self.wled_addr[0]}", flush=True)

    def send(self, colors):
        # DNRGB: [4, timeout_s, start_hi, start_lo, r,g,b ...]
        payload = np.clip(colors, 0, 255).astype(np.uint8).tobytes()
        pkt = bytes([4, 2]) + struct.pack(">H", 0) + payload
        self.sock.sendto(pkt, self.wled_addr)

    def run(self):
        """Main loop. Survives anything: a transient failure (WiFi blip, display
        sleep, device unplug) logs, recovers, and streaming resumes."""
        zones_unit = build_zones()
        frame_budget = 1.0 / FPS
        last_report = time.time()
        frames_since = 0
        prev_small = None
        sct = mss.mss()
        slices = None
        grid_shape = None
        self.resolve_wled()
        while True:
            try:
                m = mode
                stats["mode"] = m
                if time.time() - self.last_resolve > RESOLVE_EVERY:
                    self.resolve_wled()

                if m == "music" and not self.audio.stream:
                    if not self.audio.start():
                        time.sleep(1.0)
                        continue
                elif m != "music" and self.audio.stream:
                    self.audio.stop()

                if m == "off":
                    time.sleep(0.2)
                    continue

                t0 = time.time()
                if m == "music":
                    targets = render_music(self.audio, t0)
                    stats["audio_level"] = round(self.audio.level, 4)
                    stats["audio_norm"] = round(float(min(1.0, max(
                        self.audio.bass, self.audio.mids, self.audio.treble)
                        * sensitivity)), 3)  # what the effects actually see
                    self.ema += 0.55 * (targets - self.ema)   # snappier than screen mode
                else:
                    shot = sct.grab(sct.monitors[1])
                    arr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(
                        shot.height, shot.width, 4
                    )
                    step = max(1, shot.width // GRID_W)
                    small = arr[::step, ::step, 2::-1].astype(np.float32)  # BGRA -> RGB
                    if prev_small is not None and prev_small.shape == small.shape:
                        stats["frame_change"] = round(float(np.abs(small - prev_small).mean()), 3)
                    prev_small = small
                    if small.shape[:2] != grid_shape:     # first frame or resolution change
                        grid_shape = small.shape[:2]
                        h, w = grid_shape
                        slices = []
                        for x0, x1, y0, y1 in zones_unit:
                            xa, xb = int(x0 * w), max(int(x0 * w) + 1, int(x1 * w))
                            ya, yb = int(y0 * h), max(int(y0 * h) + 1, int(y1 * h))
                            slices.append((ya, yb, xa, xb))

                    colored_zones = 0
                    targets = np.empty((NUM_LEDS, 3), dtype=np.float32)
                    for i, (ya, yb, xa, xb) in enumerate(slices):
                        color, is_colored = zone_color(
                            small[ya:yb, xa:xb].reshape(-1, 3)
                        )
                        targets[i] = color
                        colored_zones += is_colored
                    stats["colored_zones"] = colored_zones
                    self.ema += SMOOTH_ALPHA * (targets - self.ema)

                self.send(self.ema)
                stats["avg_color"] = [int(c) for c in self.ema.mean(axis=0)]
                stats["strip_colors"] = [[int(v) for v in led] for led in self.ema[::8]]

                frames_since += 1
                stats["frames"] += 1
                now = time.time()
                if now - last_report >= 5:
                    stats["fps"] = round(frames_since / (now - last_report), 1)
                    last_report, frames_since = now, 0
                    print(f"mode={m} fps={stats['fps']}", flush=True)

                time.sleep(max(0.0, frame_budget - (time.time() - t0)))

            except Exception as e:
                print(f"engine error (recovering): {type(e).__name__}: {e}", flush=True)
                self.resolve_wled()        # WiFi blips often mean a new IP
                try:
                    sct.close()
                except Exception:
                    pass
                try:
                    sct = mss.mss()                     # fresh capture context
                except Exception as e2:
                    print(f"capture reinit failed: {e2}", flush=True)
                slices = None
                grid_shape = None
                prev_small = None
                time.sleep(1.0)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>wled sync</title><style>
:root{color-scheme:dark}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;min-height:100vh;display:flex;justify-content:center;
background:#161311;color:#d6cfc4;
font:15px/1.45 ui-monospace,"SF Mono",Menlo,monospace}
main{width:min(92vw,360px);padding:48px 0 32px}
header{display:flex;align-items:baseline;gap:10px;margin-bottom:6px}
header .blk{width:11px;height:11px;background:#e8a849;flex:none;align-self:center}
h1{font-size:1em;font-weight:700;letter-spacing:.18em;margin:0}
.sub{color:#6e675e;font-size:.8em;margin:0 0 28px}
hr{border:none;border-top:1px solid #2a2622;margin:0 0 18px}
.opt{display:flex;align-items:flex-start;gap:13px;width:100%;padding:13px 14px;
background:none;border:1px solid #2a2622;border-radius:8px;color:#9a9288;
cursor:pointer;font:inherit;text-align:left;transition:border-color .15s,color .15s}
.opt+.opt{margin-top:8px}
.opt .box{width:9px;height:9px;border:1.5px solid #544d44;border-radius:2px;
flex:none;margin-top:5px;transition:all .15s}
.opt b{display:block;font-weight:700;color:inherit}
.opt small{color:#6e675e;font-size:.82em}
.opt.active{color:#f0e9dd;border-color:#4a4239}
.opt.active .box{background:#e8a849;border-color:#e8a849}
#musicCtl{overflow:hidden;max-height:0;opacity:0;margin:0 0 0 15px;
padding-left:16px;border-left:1px solid #2a2622;
transition:max-height .3s ease,opacity .25s,margin .3s}
#musicCtl.show{max-height:280px;opacity:1;margin-top:16px}
.fld{color:#6e675e;font-size:.8em;margin:14px 0 6px}
.fld:first-child{margin-top:2px}
.fld b{color:#e8a849;font-weight:400;float:right}
select{width:100%;padding:9px 34px 9px 10px;border-radius:6px;font:inherit;font-size:.9em;
color:#d6cfc4;border:1px solid #2a2622;outline:none;
appearance:none;-webkit-appearance:none;background-color:#1d1916;
background-image:linear-gradient(45deg,transparent 50%,#6e675e 50%),
linear-gradient(135deg,#6e675e 50%,transparent 50%);
background-position:calc(100% - 19px) 55%,calc(100% - 14px) 55%;
background-size:5px 5px;background-repeat:no-repeat}
input[type=range]{width:100%;accent-color:#e8a849;height:24px;margin:0}
.meter{display:flex;gap:3px;margin-top:12px}
.meter span{width:8px;height:13px;background:#2a2622;border-radius:1px}
.meter span.on{background:#e8a849}
.status{margin-top:26px;color:#6e675e;font-size:.85em}
.status em{font-style:normal;color:#e8a849}
details{margin-top:18px;border:1px solid #2a2622;border-radius:8px;padding:11px 14px}
summary{cursor:pointer;color:#6e675e;font-size:.85em;list-style:none}
summary::before{content:"+ ";color:#e8a849}
details[open] summary::before{content:"- "}
details pre{color:#9a9288;font-size:.78em;line-height:1.5;margin:12px 0 4px;overflow-x:auto}
details p{color:#6e675e;font-size:.78em;margin:8px 0 0}
#tint{position:fixed;inset:0;pointer-events:none}
main{position:relative}
</style></head><body><div id="tint"></div><main>
<header><span class="blk"></span><h1>WLED SYNC</h1></header>
<p class="sub">wled-206c88.local &middot; 116 leds &middot; udp 21324</p>
<hr>
<button class="opt" id="screen" onclick="setMode('screen')"><span class="box"></span>
<span><b>screen</b><small>mirror what the display is showing</small></span></button>
<button class="opt" id="music" onclick="setMode('music')"><span class="box"></span>
<span><b>music</b><small>listen to the room and follow the sound</small></span></button>
<button class="opt" id="off" onclick="setMode('off')"><span class="box"></span>
<span><b>off</b><small>hand the strip back to wled's own effects</small></span></button>
<div id="musicCtl">
<div class="fld">input</div>
<select id="dev" onchange="setDev(this.value)"></select>
<div class="fld">sensitivity <b id="sv">1.0</b></div>
<input id="sens" type="range" min="0.2" max="3" step="0.1"
oninput="document.getElementById('sv').textContent=(+this.value).toFixed(1)"
onchange="setSens(this.value)">
<div class="meter" id="meter"></div>
</div>
<details><summary>strip map</summary>
<pre>
                          . 115 (ends ~10% below top-right)
                        /
                       /   right pillar
                      /    10 leds &middot; 106-115
  44 --------------- 105
  straight line &middot; 62 leds &middot; 44-105
  |    (sits at ~30% screen height)
  |
  |  left pillar
  |  44 leds &middot; 0-43
  0  (bottom-left &middot; wire from esp32)
</pre>
<p>116 leds total &middot; ws2812b on gpio 4 &middot; power cap 850 mA</p>
</details>
<p class="status" id="s"></p>
</main>
<script>
const meter=document.getElementById('meter');
for(let i=0;i<22;i++)meter.appendChild(document.createElement('span'));
function u(j){for(const m of ['screen','music','off'])
document.getElementById(m).classList.toggle('active',j.mode===m);
document.getElementById('musicCtl').classList.toggle('show',j.mode==='music');
const sl=document.getElementById('sens');
if(document.activeElement!==sl){sl.value=j.sensitivity;
document.getElementById('sv').textContent=(+j.sensitivity).toFixed(1)}
const on=Math.min(22,Math.round((j.audio_norm||0)*22));
[...meter.children].forEach((t,i)=>t.classList.toggle('on',i<on));
// ambient wash: 5 region colors from the strip, eased at 60fps between polls
if(j.strip_colors&&j.mode!=='off'){
const G=[[0,3],[3,6],[6,10],[10,13],[13,15]];   // sample groups -> regions
tintTarget=G.map(([a,b])=>{let r=0,g=0,bl=0;
for(let i=a;i<b;i++){r+=j.strip_colors[i][0];g+=j.strip_colors[i][1];bl+=j.strip_colors[i][2]}
const n=b-a;return[r/n,g/n,bl/n]})}
else tintTarget=null;
let t;
if(j.mode==='off')t='idle &mdash; wled is on its own';
else{t='streaming <em>'+j.fps+' fps</em> &rarr; '+(j.wled_ip||'wled');
if(j.mode==='music'&&j.audio_device)t+=' &middot; hearing '+j.audio_device;}
document.getElementById('s').innerHTML=t}
function setMode(m){fetch('/mode/'+m,{method:'POST'}).then(r=>r.json()).then(u)}
function setDev(d){fetch('/device',{method:'POST',body:JSON.stringify({device:d||null})})}
function setSens(v){fetch('/sensitivity',{method:'POST',body:JSON.stringify({value:+v})})}
function loadDevs(){fetch('/devices').then(r=>r.json()).then(j=>{
const s=document.getElementById('dev');s.innerHTML='';
s.add(new Option('system default',''));
for(const d of j.devices)s.add(new Option(d,d));
s.value=j.selected||''})}
let timer=null,tintTarget=null,tintCur=null;
const tintEl=document.getElementById('tint');
const POS=[[0,95],[14,62],[50,88],[86,40],[102,6]];
const SIZ=[[80,62],[70,55],[90,62],[70,55],[68,55]];
function drawTint(){
if(!tintCur){tintEl.style.background='none';return}
const blobs=[];
tintCur.forEach((c,i)=>{
const v=Math.max(c[0],c[1],c[2]);
if(v<2)return;
const g=215/v,a=(0.08+(v/255)*0.22).toFixed(3);
blobs.push('radial-gradient('+SIZ[i][0]+'% '+SIZ[i][1]+'% at '+POS[i][0]+'% '+POS[i][1]+
'%, rgba('+Math.round(c[0]*g)+','+Math.round(c[1]*g)+','+Math.round(c[2]*g)+','+a+'), transparent 70%)')});
tintEl.style.background=blobs.length?blobs.join(','):'none'}
function tintAnim(){
if(tintTarget){
if(!tintCur)tintCur=tintTarget.map(c=>c.slice());
tintCur.forEach((c,i)=>{for(let k=0;k<3;k++)c[k]+=(tintTarget[i][k]-c[k])*0.055});
drawTint()}
else if(tintCur){tintCur=null;drawTint()}
requestAnimationFrame(tintAnim)}
tintAnim();
function poll(){fetch('/status').then(r=>r.json()).then(j=>{u(j);
clearTimeout(timer);timer=setTimeout(poll,j.mode==='music'?400:2000)})
.catch(()=>{timer=setTimeout(poll,3000)})}
poll();loadDevs();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _json(self):
        # report live globals, never the engine loop's (possibly stale) snapshot
        body = json.dumps({"running": mode != "off", **stats,
                           "mode": mode, "sensitivity": sensitivity},
                          default=float).encode()   # tolerate stray numpy scalars
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            return self._json()
        if self.path == "/devices":
            try:
                devices = list_input_devices()
            except Exception as e:
                devices = []
                print(f"device list failed: {e}", flush=True)
            body = json.dumps({"devices": devices, "selected": selected_device}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(PAGE.encode())

    def do_POST(self):
        global mode, selected_device, sensitivity
        if self.path.startswith("/mode/"):
            want = self.path.split("/")[-1]
            if want in ("screen", "music", "off"):
                mode = want
        elif self.path == "/device":
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length)) if length else {}
            selected_device = req.get("device") or None
            save_device_choice()
            ENGINE.audio.stop()      # music mode reopens the stream on the new device
        elif self.path == "/sensitivity":
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length)) if length else {}
            sensitivity = min(3.0, max(0.2, float(req.get("value", 1.0))))
            stats["sensitivity"] = sensitivity
            save_device_choice()
        elif self.path == "/toggle":
            mode = "off" if mode != "off" else "screen"
        elif self.path == "/on":
            mode = "screen"
        elif self.path == "/off":
            mode = "off"
        self._json()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    import os
    import sys
    if not sys.stdout.isatty():          # launched from the app bundle: log to file
        log = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync.log"), "a", buffering=1)
        sys.stdout = sys.stderr = log
    ensure_capture_access()
    load_device_choice()
    ENGINE = Engine()
    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"dashboard on http://0.0.0.0:{HTTP_PORT}", flush=True)
    ENGINE.run()
