# CLAUDE_GUIDE.md — Ambient LED Sync Setup Playbook

You are a Claude Code instance helping a user set up screen + music reactive ambient
lighting: WLED on an ESP32 driving an addressable LED strip, plus the custom Python
engine in this folder (`sync.py`) running on their Mac. The user's strip can be ANY
shape in ANY position — your job includes discovering its geometry interactively.

This playbook was distilled from a real build (an asymmetric `/‾‾‾\` strip around a
monitor). Follow the phases in order. Verify each phase before moving on — several
failure modes here are SILENT.

## Phase 0 — Inventory

Ask/establish: Is WLED already flashed? Strip type (WS2812B?), LED count (approx ok),
data GPIO, PSU rating, and the Mac's role (engine host). If WLED isn't flashed yet,
send the user to https://install.wled.me (Chrome, ESP32 over USB), then WLED's
`WLED-AP` hotspot flow for WiFi.

## Phase 1 — Find the device

```sh
timeout 5 dns-sd -B _wled._tcp local.        # instance name, e.g. wled-a1b2c3
timeout 5 dns-sd -G v4 wled-a1b2c3.local     # resolve IP
curl -s http://<ip>/json/info                 # version, LED count, "live" flag
```
Also note the serial port (`ls /dev/cu.*`) — only needed for flash backups.

Key WLED facts:
- Full config: `GET /json/cfg`. State control: `POST /json/state`.
- Realtime UDP receive is ON by default (DNRGB protocol, port 21324). When a stream
  stops, WLED resumes its own effects after the timeout (~2.5 s). Nothing to install
  on the device — stock WLED is the receiver.
- Config gotchas seen in the wild: `hw.led.ins[0].skip` (first N LEDs deliberately
  dark), and a configured `total` that doesn't match physical reality. Verify both.

## Phase 2 — Calibrate the physical layout (the secret sauce)

NEVER trust the user's verbal description of LED counts/positions — humans are off by
2x routinely (ours said "roughly 60"; reality was 116). Instead, run this protocol:

1. **Coarse bands:** light alternating 25-LED blocks of red/blue across the whole
   configured range:
   ```json
   POST /json/state
   {"on":true,"bri":128,"seg":[
     {"id":0,"start":0,"stop":25,"col":[[255,0,0]],"fx":0,"on":true},
     {"id":1,"start":25,"stop":50,"col":[[0,0,255]],"fx":0,"on":true}, ...]}
   ```
   Ask the user: where do colors change relative to physical landmarks (corners,
   bends, ends)? Which color is the very last lit LED, and is anything dark?
2. **Fine bands:** around each uncertain landmark, re-light with 5-LED blocks of
   distinct colors (green/magenta/yellow/cyan). Counting ≤5 LEDs is easy for users;
   counting 20 is not. Ask "which color sits exactly at the corner, and how many LEDs
   of it are past the corner?"
3. **Verification:** light each deduced section in its own solid color (red/green/
   blue/...) and ask the user to confirm every boundary lands exactly on a physical
   landmark. Iterate until confirmed.
4. **Fix WLED config** to match reality: set `total`/`len` to the true count; usually
   set `skip` to 0. POST to `/json/cfg` requires the FULL `ins[0]` object (arrays
   replace wholesale, not merge).
5. **Clean up segments** when done: redefine seg 0 across the full range and delete
   the rest with `{"id":N,"stop":0}` — leftover calibration segments persist otherwise.

Record the result as: ordered sections, each with LED index range, physical position,
and direction (e.g. "LEDs 0-43 climb the left side bottom→top").

## Phase 3 — Write the geometry into sync.py

Edit the constants: `WLED_HOST` (mDNS name — NOT a hardcoded IP; the engine re-resolves
on errors so DHCP changes self-heal), `WLED_FALLBACK_IP`, `NUM_LEDS`.

Rewrite `build_zones()`: one `(x0, x1, y0, y1)` screen rect per LED, in strip order,
unit coords with y=0 at the TOP of the screen. Principles learned:
- Each LED should watch the screen region it physically sits beside ("immersion").
- Give thin sections some depth (a pillar gets ~30% of screen width, not 5%) and pad
  per-LED slices a little (±0.04) so neighbors blend instead of flickering.
- Sections far from the display edges can watch deep columns/rows — ask the user what
  they want each section to "feel". Offer: local mirroring (immersive) vs deep
  sampling (reacts to overall scene). Iterate after they see it live.
- Mind the DIRECTION of every section (bottom→top vs top→bottom bugs are invisible in
  code review and obvious on the wall).

The color pipeline (`zone_color`) is shape-agnostic: dominant colored hue per zone,
white/neutral pixels excluded from voting and rendered as a dim warm glow instead.
Tuning knobs are documented in SETUP_GUIDE.md's cheatsheet.

## Phase 4 — App bundle + permissions (macOS TCC minefield)

Build "WLED Sync.app" per SETUP_GUIDE.md Part 2 step 4 (edit paths in `launcher.c`,
compile with clang, ad-hoc codesign). Hard-won rules:

- The bundle's main executable MUST be a compiled Mach-O — modern macOS silently
  refuses to launch script-only bundles (`open` exits 0, nothing happens).
- Screen Recording permission attributes to the app bundle. Without it, capture DOES
  NOT FAIL — macOS serves a FROZEN FRAME forever. The only reliable detector is the
  engine's own `frame_change` stat (see Phase 5).
- **Re-running `codesign` invalidates existing TCC grants silently.** After any
  re-sign: have the user REMOVE the app from Screen Recording (− button, not just
  toggle — stale entries can claim "granted" while serving frozen frames), relaunch
  to trigger a fresh prompt, re-grant.
- Microphone needs `NSMicrophoneUsageDescription` in Info.plist (already present).
- Editing `sync.py` does NOT touch the signature — iterate on it freely. Only
  touching the bundle (launcher binary, Info.plist) forces the re-sign dance.

## Phase 5 — Verify end-to-end (do not skip; failures are silent)

```sh
curl -s localhost:8800/status   # engine alive?
```
1. **Capture liveness:** poll `frame_change` while FORCING screen motion (open a
   browser window with `open <url>`, or `osascript -e 'display notification ...'`).
   It must spike above 0. A still screen legitimately reads 0.0 — distinguish "static"
   from "frozen" before declaring success, and never declare success without this test.
2. **Device receiving:** `curl http://<wled>/json/info` → `"live": true` and fps ≈ 25.
3. **Geometry:** user drags a bright red window to each region of the screen; the
   matching strip section (and only it) should go red.
4. **Music mode:** switch via `POST /mode/music`, check `audio_device` is the intended
   mic and `audio_norm` moves with sound. List inputs via `GET /devices`. macOS
   default input may be a useless virtual device (phone-webcam apps etc.) — surface
   the list to the user.

## Engine API (port 8800)

`GET /` dashboard · `GET /status` live stats · `GET /devices` audio inputs ·
`POST /mode/{screen,music,off}` · `POST /device {"device": name|null}` ·
`POST /sensitivity {"value": 0.2-3.0}`

## Pitfalls index (every one of these actually happened)

- Frozen capture after codesign → Phase 4/5. The engine "works", LEDs follow a ghost.
- `skip` config hiding LEDs; configured count ≠ physical count → Phase 2.
- Serial flash backup (`esptool read-flash`) corrupts at high baud on cheap adapters →
  use 115200; a full 4 MB clone (`read-flash 0 0x400000`) is a great "burn to any
  identical board" backup but CONTAINS WIFI CREDENTIALS.
- Two senders fight: never run two engines/HyperHDR simultaneously at one device.
- numpy scalars (`float32`) in JSON responses crash the API thread silently —
  cast with `float()`/`int()`, and keep `default=float` in `json.dumps`.
- Serve HTML with `charset=utf-8` and `Cache-Control: no-store`, or users get mojibake
  and stale UIs after updates.
- A transient `sendto` failure (WiFi blip) must not kill the loop — the engine's
  try/except recovery exists because it once did.
- An ESP32 cannot capture HDMI/screen content — for consoles the user needs an HDMI
  splitter + USB capture stick + HyperHDR; the engine here is Mac-screen-only.

## Working style that fit this project

Calibrate → implement → let the user LOOK at the wall → iterate. Small steps, commit
each working state to git before big changes, and report failures honestly — the user
can see the lights; they'll know.
