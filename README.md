# wled-ambient-sync

Screen + music reactive ambient lighting for any WLED strip, in any shape — with a
dominant-color engine that refuses to blind you with white.

```
Mac screen / microphone
        │
   sync.py  ── per-zone dominant color · FFT beat effects · warm-white floor
        │
   UDP (DNRGB, 25 fps, ~350 bytes/frame)
        │
   ESP32 + stock WLED ──> LED strip
```

## Why another ambilight?

Stock tools average screen regions — a white webpage makes your wall a floodlight,
and a mostly-white scene washes every color out. This engine works differently:

- **White pixels don't vote.** Each LED zone shows the *dominant colored hue* of its
  screen region; whites/grays render as a dim warm (2700K) glow that colors melt into.
- **Any strip geometry.** Each LED maps to the screen rect it physically sits beside —
  works for strips around the monitor, diagonals across a wall, or weirder. The setup
  includes an interactive calibration protocol to discover what you actually mounted.
- **Music mode.** Spectrum bars, center-out bass pulses, beat flashes — auto-gained so
  quiet and loud rooms both fill the range. Any microphone or input device.
- **A dashboard you'll actually use.** One page from any phone on your WiFi: mode
  switching, mic picker, sensitivity, a truthful VU meter, and an ambient page glow
  that mirrors your strip in real time.
- **Polite by design.** Stop the stream (or the Mac sleeps) and WLED hands the strip
  back to its own effects within ~2.5 s. Off mode = zero capture, zero compute.
  Permissions are scoped to a tiny app bundle, not your terminal.

Measured overhead on an Apple Silicon Mac mini: ~5–7% of one core in screen mode,
~100 MB RAM, ~9 KB/s of UDP.

## Getting started

Two paths:

1. **Human path:** follow [SETUP_GUIDE.md](SETUP_GUIDE.md) — shopping list, wiring,
   WLED flash, engine install, calibration, permissions.
2. **Claude path (recommended):** open this folder in [Claude Code](https://claude.com/claude-code)
   and say *"read CLAUDE_GUIDE.md and help me set up my strip."*
   [CLAUDE_GUIDE.md](CLAUDE_GUIDE.md) is a full playbook — Claude will discover your
   device, run the interactive LED calibration with you, write your geometry, and
   verify the pipeline end to end.

Requirements: an ESP32 + WS2812B-class strip (~$25), and a Mac for the engine
(screen capture and the permission model are macOS-specific).

## The fun parts of the codebase

- `zone_color()` — hue-histogram dominant color with chroma gating and a warm-white
  blend floor. The whole "colorful, never white" philosophy lives in ~30 lines.
- `build_zones()` — your strip's physical reality, expressed as one screen rect per LED.
- `render_music()` — geometry-aware audio effects driven by an auto-gained FFT analyzer.
- The dashboard — a single embedded page: monospace, one accent color, and a 60 fps
  eased ambient wash painted from 15 live sample points along the strip.

## Status / roadmap

Born as a weekend quality-of-life project and genuinely daily-driven. Ideas welcome:
- Console/HDMI sources via capture stick + HyperHDR handoff
- Linux/Windows capture backends
- WLED audio-sync (ESP32 + I2S mic) integration notes

MIT licensed. PRs and weird strip shapes welcome.
