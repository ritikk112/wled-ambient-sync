# Ambient LED Sync — Build Your Own

Turn any LED strip into ambient lighting that mirrors your screen and dances to your
music. This is the full recipe: WLED firmware on an ESP32 doing the lights, plus a
custom engine on your Mac doing the brains.

What makes this setup different from stock ambilight tools:
- **Whites become a warm glow, colors dominate** — a white webpage doesn't blind you;
  the colorful parts of the screen drive the lights.
- **Any strip shape works** — around the monitor, diagonal across a wall, a zigzag —
  you calibrate once and each LED mirrors the part of the screen it actually sits near.
- **Music mode** — spectrum, bass pulses, and beat flashes from any microphone.
- **A clean phone dashboard** — mode switching, mic picker, sensitivity, live VU meter.

> Tip: if you use Claude Code, open `CLAUDE_GUIDE.md` in this folder and ask it to walk
> you through everything — including the interactive calibration. That's the easy path.

## Shopping list (~$25–40)

| Item | Notes |
|------|-------|
| ESP32 dev board | Any common one (WROOM-32 etc.), 4 MB flash, ~$8 |
| WS2812B LED strip | 30 or 60 LEDs/m; count what your layout needs |
| 5V power supply | Budget ~50 mA per LED at moderate brightness. 100 LEDs → 5 A is comfy |
| Wires + USB cable | Data wire ESP32 → strip; USB for first flash |

A Mac is required for the sync engine (screen capture and the app bundle are macOS-specific).

## Part 1 — The lights (ESP32 + WLED)

1. **Wire it:** strip 5V → PSU 5V, strip GND → PSU GND **and** ESP32 GND (shared ground!),
   strip DATA → ESP32 **GPIO 4**.
2. **Flash WLED:** plug the ESP32 into your Mac, open https://install.wled.me in Chrome,
   click Install. No toolchain needed.
3. **WiFi:** join the `WLED-AP` hotspot it creates (password `wled1234`), enter your
   home WiFi credentials. The device reboots onto your network.
4. **Find it:** `dns-sd -B _wled._tcp local.` in a terminal shows its name
   (e.g. `wled-a1b2c3`). Open `http://wled-a1b2c3.local` — that's its control panel.
5. **Configure:** Settings → LED Preferences → set your real LED count, GPIO 4, and a
   power limit matching your PSU (e.g. 850 mA for a small supply). Save.
6. Sanity check: pick any effect in the WLED UI. If the strip lights up, part 1 is done.

## Part 2 — The brains (Mac engine)

1. **Get the files** (this folder) into `~/wled-screen-sync/`, then:
   ```sh
   cd ~/wled-screen-sync
   python3 -m venv .venv
   .venv/bin/pip install mss numpy sounddevice pyobjc-framework-Quartz
   ```
2. **Point it at your device:** edit the constants at the top of `sync.py`:
   - `WLED_HOST` — your device's mDNS name (e.g. `wled-a1b2c3.local`)
   - `WLED_FALLBACK_IP` — its current IP (shown in the WLED UI under Info)
   - `NUM_LEDS` — your LED count
3. **Describe your layout** — this is the magic step. `build_zones()` maps every LED to
   the region of the screen it should mirror, as `(x0, x1, y0, y1)` fractions
   (x: 0=left edge, 1=right edge; y: 0=top, 1=bottom). Examples:
   - LED behind the top edge, halfway across: `(0.45, 0.55, 0.0, 0.3)`
   - LED low on the left side: `(0.0, 0.3, 0.7, 0.8)`
   Write one rect per LED, in strip order (LED 0 = the one nearest the ESP32 wire).
   **Don't guess which LED is where** — calibrate: light blocks of LEDs in distinct
   colors and look at the wall:
   ```sh
   curl -X POST http://<wled>/json/state -H "Content-Type: application/json" -d \
   '{"on":true,"bri":128,"seg":[{"id":0,"start":0,"stop":25,"col":[[255,0,0]],"fx":0},
   {"id":1,"start":25,"stop":50,"col":[[0,0,255]],"fx":0}]}'
   ```
   Where does red end? Where does blue start? Note the index of every corner/bend,
   then write `build_zones()` to match. (Claude Code automates this whole dance.)
4. **Build the app** (so macOS scopes screen/mic permissions to it, not your terminal):
   edit the two absolute paths in `launcher.c` to your folder, then:
   ```sh
   APP="/Applications/WLED Sync.app"
   mkdir -p "$APP/Contents/MacOS"
   cp Info.plist "$APP/Contents/"
   clang -o "$APP/Contents/MacOS/wled-sync" launcher.c
   codesign --force --deep -s - "$APP"
   open "$APP"
   ```
5. **Grant permissions:** macOS will prompt for Screen Recording (and Microphone the
   first time you use music mode) — grant, then relaunch the app.
   ⚠️ If you ever re-run `codesign`, the grants silently die — remove the app from the
   permission lists and re-grant fresh.
6. **Open the dashboard:** `http://<your-mac-name>.local:8800` from any device on your
   WiFi. Pick a mode. Done.

## Verifying it actually works

- Dashboard status shows `streaming 25 fps → <ip>` and the page glows with your strip's colors.
- `curl -s localhost:8800/status` → `frame_change` must be **> 0** while things move
  on screen. Stuck at 0.0 with motion = frozen capture = permission problem (macOS
  serves a frozen frame instead of erroring — sneaky).
- `curl -s http://<wled>/json/info` → `"live": true` means the device is receiving.

## Daily use

- Launch "WLED Sync" from Spotlight when you want it; quit it (or press *off* on the
  dashboard) when you don't. Off = zero capture, zero compute.
- WLED returns to its own effects ~2.5 s after the stream stops — the strip is never
  held hostage.
- Settings (mode, mic, sensitivity) persist across restarts.

## Tuning cheatsheet (constants at the top of `sync.py`)

| Knob | Default | What it does |
|------|---------|--------------|
| `WARM_LEVEL` | 0.30 | Brightness of the warm glow for white screen areas |
| `FULL_COLOR_FRAC` | 0.20 | How little color on screen it takes to fully drive a zone |
| `CHROMA_MIN` | 25 | How colorful a pixel must be to count as "color" (lower = pastels count) |
| `SAT_GAIN` | 1.6 | Saturation boost on the final colors |
| `SMOOTH_ALPHA` | 0.30 | Reaction speed in screen mode (lower = dreamier) |
| `FPS` | 25 | Capture/stream rate |
