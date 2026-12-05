# TurnTabler

**Stream vinyl records to Sonos speakers with lossless audio quality.**

![Status](https://img.shields.io/badge/status-production%20ready-brightgreen)
![Python](https://img.shields.io/badge/python-3.13%2B-blue)

Capture analog audio from a turntable and stream it to Sonos speakers via USB audio interface. Uses WAV streaming with infinite headers over native Sonos protocol for true lossless delivery (not AirPlay's lossy AAC-LC).

---

## Installation

### System Dependencies

**Ubuntu/Debian:**
```bash
sudo apt-get install -y libasound2-dev alsa-utils
sudo usermod -aG audio $USER   # then log out and back in
```

Without the `audio` group membership, `/dev/snd/*` device nodes are unreadable and USB audio interfaces will appear undetected (`arecord -l` / `turntabler list` report no soundcards found) even though the kernel driver sees the hardware — this is a permissions issue, not a missing driver.

### Python Package

Requires Python 3.13+ and `uv` package manager:

```bash
git clone https://github.com/yourusername/turntabler
cd turntabler
uv venv && source .venv/bin/activate
uv sync
```

### Firewall (UFW)

If UFW is enabled (`sudo ufw status`), its default-deny inbound policy blocks Sonos from reaching this machine, even though `libasound`/USB detection works fine — this shows up as "Sonos speaker not found" rather than a USB problem.

Two things need inbound access from your LAN:
- **The WAV streaming server** (default TCP port `5901`, see `--port`) — Sonos connects inbound to fetch `/stream.wav`. Always required.
- **SSDP discovery replies** (UDP) — required for plain `turntabler stream` (no `--sonos-ip`) to auto-discover your speaker. SoCo doesn't bind a fixed local port for this, so replies land on a random ephemeral port each run and can't be pinned to a single port rule — instead, allow the whole ephemeral range (check yours with `cat /proc/sys/net/ipv4/ip_local_port_range`).

**Recommended:** scope both rules to your LAN subnet instead of allowing the whole subnet unrestricted access to every port on the machine:

```bash
sudo ufw allow from 192.168.86.0/24 to any port 5901 proto tcp
sudo ufw allow from 192.168.86.0/24 to any port 32768:60999 proto udp
```

Replace `192.168.86.0/24` with your actual LAN subnet and `5901` with your `--port` value if overridden. This keeps auto-discovery working (no need to remember/hardcode speaker IPs) while leaving every other port on the machine (SSH, other dev services, etc.) still protected by UFW's default-deny from LAN devices you don't control.

**Tighter still:** if you don't mind hardcoding your speaker's IP, pass `--sonos-ip` explicitly — this bypasses SSDP discovery entirely (`streaming.py` calls `SoCo(sonos_ip)` directly), so you only need the TCP rule above and can skip the UDP one.

---

## CLI Usage

TurnTabler provides a simple CLI for streaming and testing.

### Main Commands

```bash
# Stream from USB to auto-discovered Sonos
turntabler stream

# Specify Sonos speaker IP
turntabler stream --sonos-ip 192.168.1.100

# Test with synthetic audio (no hardware needed)
turntabler stream --synthetic

# Quick connectivity test (~30s)
turntabler test quick

# Full validation test (~10 minutes)
turntabler test full

# List available USB audio devices
turntabler list

# Web remote for phone/iPad: start/stop, speaker, volume, now playing
turntabler web
```

### Examples

```bash
# Stream from USB with custom Sonos speaker
turntabler stream --sonos-ip 192.168.86.63

# Stream from WAV file for testing
turntabler stream --file tests/fixtures/test-loop.wav

# Run extended stability test (30 minutes)
turntabler test full --duration 1800
```

---

## Web Remote

`turntabler web` serves a mobile-first control page on `127.0.0.1:8080`. It is meant to stay up all the time (as a systemd user unit, exposed with `tailscale serve`; see the `apps/turntabler` deploy in acreserve). It offers:

- **Start / Stop**: runs `turntabler stream --sonos-ip <group coordinator>` as a child process, and stops it with SIGINT so Sonos is stopped and the USB device released.
- **Play on**: choose the Sonos group from discovered speakers.
- **Volume / mute**: group volume, applied to the coordinator.
- **Now playing**: every `TT_RECOGNIZE_SECONDS` (default 20), and 10 s after a gap between tracks (the quietest 250 ms of the last 5 s dips below `TT_SILENCE_DBFS`), the last 10 s of audio go to Shazam (via `shazamio`).
- **Auto-stop** in three cases:
  - after `TT_SILENCE_MINUTES` (default 10) below `TT_SILENCE_DBFS` (default -38)
  - when the Sonos group switches to another source; the other source keeps playing
  - when the controller shuts down

Environment knobs: `TT_SILENCE_DBFS`, `TT_SILENCE_MINUTES`, `TT_RECOGNIZE_SECONDS`, `TT_STREAM_ARGS` (extra `turntabler stream` args, e.g. `--device ...`), `TT_STREAM_PORT` (default 5901).

UI development (Svelte 5 + Tailwind v4 + shadcn-svelte):

```bash
turntabler web                 # API on :8080
cd web && npm install && npm run dev   # UI with hot reload, proxies /api to :8080
npm run build                  # web/dist, served by `turntabler web`
```

---

## How It Works

```
Turntable (Analog)
    ↓
USB Audio Interface (ALSA capture)
    ↓
TurnTabler (WAV stream server)
    ↓
HTTP GET /stream.wav
    ↓
Sonos Speaker (Native protocol)
    ↓
Lossless playback (48kHz/16-bit PCM)
```

**Key innovation:** WAV with infinite header (`data_size=0xFFFFFFFF`) signals continuous stream to Sonos, enabling lossless playback without special protocols.

**Critical:** When Sonos devices are grouped (e.g., Beam + Sub), commands route to group coordinator automatically. See `CLAUDE.md` for details.

---

## Documentation

- **[CLAUDE.md](CLAUDE.md)** - Complete architecture, design decisions, project instructions
- **[docs/hardware/usb-audio-interface-guide.md](docs/hardware/usb-audio-interface-guide.md)** - USB hardware research and selection
- **[docs/hardware/USB-HARDWARE-TESTING.md](docs/hardware/USB-HARDWARE-TESTING.md)** - Hardware testing guide
- **[docs/implementation/COMPLETE-ARCHITECTURE.md](docs/implementation/COMPLETE-ARCHITECTURE.md)** - Detailed system design

---

## Development

### Setup

```bash
# Install dependencies (use uv add, NOT uv pip install)
uv add <package>

# Run tests
uv run pytest tests/test_web.py   # controller + level/snippet tap (no Sonos needed)
turntabler test quick    # 30s validation
turntabler test full     # 10min validation

# Lint
uvx ruff check
```

### Key Rules

- **Dependencies:** Always use `uv add <package>` (updates pyproject.toml)
- **Never:** `uv pip install <package>` (missing from pyproject.toml)
- **Install:** `uv sync` installs dependencies and the `turntabler` command (editable)

---

## Hardware

**Tested & Recommended:** Behringer UCA222 (~$30-40)
- 16-bit/48kHz (matches Sonos maximum)
- Proven Linux/ALSA compatibility
- Budget-friendly alternative to proprietary solutions

Full hardware guide in `docs/hardware/usb-audio-interface-guide.md`

---

## Status

- ✅ WAV streaming server (production-ready)
- ✅ Sonos control via SoCo with group support
- ✅ CLI application (Typer-based)
- ✅ End-to-end test suite
- ✅ USB device detection (code ready for hardware)

---

**Built to stream vinyl with true lossless quality. No vendor lock-in. No compromises. 🎵**
