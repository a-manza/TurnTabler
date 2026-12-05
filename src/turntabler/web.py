"""
TurnTabler web controller.

Always-on FastAPI app behind the phone/tablet UI. It never touches audio itself:
streaming runs as a `turntabler stream` child process, started and stopped on
demand, so every session gets a fresh ALSA device, HTTP server and buffer.

The controller watches the running stream through the child's /level and
/snippet.wav endpoints to auto-stop on silence and identify the current song.
"""

import asyncio
import ipaddress
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import soco
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from shazamio import Shazam
from soco.exceptions import SoCoException

from turntabler.streaming_wav import RECENT_SECONDS

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # Polls every few seconds

STREAM_PORT = int(os.environ.get("TT_STREAM_PORT", "5901"))
# Extra `turntabler stream` args, e.g. "--device hw:CARD=CODEC,DEV=0" or "--synthetic".
STREAM_ARGS = shlex.split(os.environ.get("TT_STREAM_ARGS", ""))
# ponytail: silence threshold is a calibration knob; vinyl surface noise and
# interface gain vary, so tune it against the level meter in the UI. Measured on
# a UCA222-class interface: music never below -34, track gaps -39 to -49,
# needle up -86. Used both for auto-stop (1 s average) and for spotting gaps
# between tracks (quietest 250 ms of the last 5 s).
SILENCE_DBFS = float(os.environ.get("TT_SILENCE_DBFS", "-38"))
SILENCE_MINUTES = float(os.environ.get("TT_SILENCE_MINUTES", "10"))
WEB_DIST = Path(
    os.environ.get("TT_WEB_DIST", Path(__file__).resolve().parents[2] / "web" / "dist")
)

TICK_SECONDS = 5
# Seconds between lookups while a match holds: the worst-case lag on a song change.
RECOGNIZE_EVERY = float(os.environ.get("TT_RECOGNIZE_SECONDS", "20"))
RETRY_NO_MATCH = 10  # Seconds before retrying when Shazam found nothing
TRACK_GAP_SECONDS = 20  # Silence this long clears now-playing (side flip, lifted arm)
STARTUP_GRACE = 30  # Seconds before Sonos is expected to be playing our stream
FOREIGN_TICKS = 3  # Consecutive ticks Sonos plays something else before we stop

SONOS_ERRORS = (SoCoException, OSError)  # requests errors subclass OSError


@dataclass
class Controller:
    """All runtime state. One process, one event loop: no locking needed."""

    proc: subprocess.Popen | None = None
    speaker: dict | None = None  # {"ip", "name"} of the group coordinator
    started_at: float | None = None
    level: float | None = None
    silent_since: float | None = None
    now_playing: dict | None = None
    next_recognize_at: float = 0.0
    recognize_task: asyncio.Task | None = None
    foreign_ticks: int = 0
    gap_pending: bool = False  # A lookup is scheduled for after a track gap
    stop_reason: str | None = None
    speakers: list[dict] = field(default_factory=list)
    shazam: Shazam | None = None
    http: httpx.AsyncClient | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None


ctl = Controller()


def discover_speakers() -> list[dict]:
    """One entry per Sonos group, addressed by its coordinator (CLAUDE.md Pattern 1)."""
    groups = {}
    for zone in soco.discover(timeout=5) or []:
        coordinator = zone.group.coordinator
        if coordinator.ip_address in groups:
            continue
        members = sorted(m.player_name for m in zone.group.members if m.is_visible)
        groups[coordinator.ip_address] = {
            "ip": coordinator.ip_address,
            "name": " + ".join(members) or coordinator.player_name,
        }
    return sorted(groups.values(), key=lambda g: g["name"])


def read_volume(ip: str) -> dict:
    group = soco.SoCo(ip).group
    return {"volume": group.volume, "mute": group.mute}


def set_volume(ip: str, volume: int | None, mute: bool | None) -> dict:
    group = soco.SoCo(ip).group
    if volume is not None:
        group.volume = volume
    if mute is not None:
        group.mute = mute
    return {"volume": group.volume, "mute": group.mute}


def is_playing_our_stream(ip: str) -> bool:
    # Members report the group as x-rincon:<coordinator>; only the coordinator
    # reports the URI it is actually playing.
    coordinator = soco.SoCo(ip).group.coordinator
    uri = coordinator.get_current_track_info().get("uri", "")
    return uri.endswith(f":{STREAM_PORT}/stream.wav")


def parse_shazam(result: dict) -> dict | None:
    track = result.get("track")
    if not track:
        return None
    metadata = {
        m.get("title"): m.get("text")
        for section in track.get("sections", [])
        for m in section.get("metadata", []) or []
    }
    images = track.get("images", {})
    return {
        "title": track.get("title"),
        "artist": track.get("subtitle"),
        "album": metadata.get("Album"),
        "year": metadata.get("Released"),
        "art": images.get("coverarthq") or images.get("coverart"),
        "url": track.get("url"),
    }


def start_stream(speaker: dict) -> None:
    cmd = [sys.executable, "-m", "turntabler.cli", "stream"]
    cmd += ["--sonos-ip", speaker["ip"], "--port", str(STREAM_PORT), *STREAM_ARGS]
    logger.info("Starting stream: %s", shlex.join(cmd))
    # Own session: a Ctrl+C aimed at the controller must not reach the child.
    ctl.proc = subprocess.Popen(cmd, start_new_session=True)
    ctl.speaker = speaker
    ctl.started_at = time.monotonic()
    ctl.level = ctl.silent_since = ctl.now_playing = ctl.stop_reason = None
    ctl.next_recognize_at = 0.0
    ctl.gap_pending = False
    ctl.foreign_ticks = 0


async def stop_stream(reason: str, stop_sonos: bool = True) -> None:
    """
    Stop the child. SIGINT takes its KeyboardInterrupt path, which stops Sonos
    and closes ALSA. SIGTERM skips that cleanup, which is what we want when
    Sonos has moved on to another source we must not stop.
    """
    proc, ctl.proc = ctl.proc, None
    ctl.stop_reason = reason
    ctl.level = ctl.silent_since = ctl.now_playing = ctl.started_at = None
    if proc is None or proc.poll() is not None:
        return
    logger.info("Stopping stream: %s", reason)
    proc.send_signal(signal.SIGINT if stop_sonos else signal.SIGTERM)
    try:
        await asyncio.to_thread(proc.wait, 15)
    except subprocess.TimeoutExpired:
        logger.warning("Stream did not exit; killing it")
        proc.kill()
        await asyncio.to_thread(proc.wait)


async def recognize() -> None:
    try:
        resp = await ctl.http.get(f"http://127.0.0.1:{STREAM_PORT}/snippet.wav")
        resp.raise_for_status()
        match = parse_shazam(await ctl.shazam.recognize(resp.content))
    except Exception as e:  # noqa: BLE001 - unofficial API: any failure is "no match"
        logger.warning("Song recognition failed: %s", e)
        match = None
    if not ctl.running:
        return
    if match:
        if match["title"] != (ctl.now_playing or {}).get("title"):
            logger.info("Now playing: %s by %s", match["title"], match["artist"])
        ctl.now_playing = match
    ctl.next_recognize_at = time.monotonic() + (
        RECOGNIZE_EVERY if match else RETRY_NO_MATCH
    )


async def tick(now: float) -> None:
    """One pass of the watchdog: child health, silence, Sonos source, recognition."""
    if not ctl.running:
        return
    code = ctl.proc.poll()
    if code is not None:
        await stop_stream(f"Stream process exited (code {code})")
        return

    try:
        resp = await ctl.http.get(f"http://127.0.0.1:{STREAM_PORT}/level")
        data = resp.json()
        ctl.level, floor = data["dbfs"], data["floor_dbfs"]
    except (httpx.HTTPError, ValueError, KeyError):
        return  # Child still starting up

    uptime = now - ctl.started_at
    if uptime > STARTUP_GRACE:
        try:
            ours = await asyncio.to_thread(is_playing_our_stream, ctl.speaker["ip"])
        except SONOS_ERRORS:
            ours = True  # Unreachable speaker is not proof it switched source
        ctl.foreign_ticks = 0 if ours else ctl.foreign_ticks + 1
        if ctl.foreign_ticks >= FOREIGN_TICKS:
            await stop_stream("Sonos switched to another source", stop_sonos=False)
            return

    if ctl.level < SILENCE_DBFS:
        ctl.silent_since = ctl.silent_since or now
        silent_for = now - ctl.silent_since
        if silent_for >= SILENCE_MINUTES * 60:
            minutes = f"{SILENCE_MINUTES:g}"
            await stop_stream(f"Auto-stopped after {minutes} min of silence")
            return
        if silent_for >= TRACK_GAP_SECONDS:
            ctl.now_playing = None
        return

    ctl.silent_since = None
    if floor < SILENCE_DBFS and not ctl.gap_pending:
        # Sound after a gap: likely a new track. Look it up once the snippet
        # holds only new audio, not the previous song's tail and the gap.
        ctl.next_recognize_at = now + RECENT_SECONDS
        ctl.gap_pending = True
    idle = ctl.recognize_task is None or ctl.recognize_task.done()
    if now >= ctl.next_recognize_at and idle:
        ctl.gap_pending = False
        ctl.recognize_task = asyncio.create_task(recognize())


async def watchdog() -> None:
    while True:
        try:
            await tick(time.monotonic())
        except Exception:  # The watchdog must outlive any one bad tick
            logger.exception("Watchdog tick failed")
        await asyncio.sleep(TICK_SECONDS)


async def refresh_speakers() -> list[dict]:
    try:
        ctl.speakers = await asyncio.to_thread(discover_speakers)
    except SONOS_ERRORS as e:
        logger.warning("Sonos discovery failed: %s", e)
    return ctl.speakers


@asynccontextmanager
async def lifespan(app: FastAPI):
    ctl.http = httpx.AsyncClient(timeout=10)
    ctl.shazam = Shazam()
    tasks = [asyncio.create_task(watchdog()), asyncio.create_task(refresh_speakers())]
    yield
    for task in tasks:
        task.cancel()
    await stop_stream("Controller shut down")
    await ctl.http.aclose()


app = FastAPI(title="TurnTabler", lifespan=lifespan)


class StartRequest(BaseModel):
    ip: str


class VolumeRequest(BaseModel):
    ip: str
    volume: int | None = Field(None, ge=0, le=100)
    mute: bool | None = None


def validate_ip(ip: str) -> str:
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        raise HTTPException(422, f"Not an IP address: {ip}") from None


@app.get("/api/status")
async def status(ip: str | None = None) -> dict[str, Any]:
    now = time.monotonic()
    if not ctl.running:
        state = "idle"
    elif ctl.level is None or now - ctl.started_at < 10:
        state = "starting"
    else:
        state = "streaming"

    target = ip or (ctl.speaker or {}).get("ip")
    volume = None
    if target:
        try:
            volume = await asyncio.to_thread(read_volume, validate_ip(target))
        except SONOS_ERRORS as e:
            logger.debug("Volume read failed for %s: %s", target, e)

    return {
        "state": state,
        "speaker": ctl.speaker,
        "uptime": round(now - ctl.started_at) if ctl.started_at else None,
        "level": ctl.level,
        "silence_dbfs": SILENCE_DBFS,
        "silent_for": round(now - ctl.silent_since) if ctl.silent_since else None,
        "silence_minutes": SILENCE_MINUTES,
        "now_playing": ctl.now_playing,
        "recognizing": bool(ctl.recognize_task and not ctl.recognize_task.done()),
        "stop_reason": ctl.stop_reason,
        "volume": volume,
    }


@app.get("/api/speakers")
async def speakers(refresh: bool = False) -> list[dict]:
    if refresh or not ctl.speakers:
        return await refresh_speakers()
    return ctl.speakers


@app.post("/api/start")
async def start(req: StartRequest) -> dict:
    if ctl.running:
        raise HTTPException(409, "Already streaming")
    ip = validate_ip(req.ip)
    name = next((s["name"] for s in ctl.speakers if s["ip"] == ip), ip)
    start_stream({"ip": ip, "name": name})
    return {"ok": True}


@app.post("/api/stop")
async def stop() -> dict:
    await stop_stream("Stopped")
    return {"ok": True}


@app.post("/api/volume")
async def volume(req: VolumeRequest) -> dict:
    ip = validate_ip(req.ip)
    try:
        return await asyncio.to_thread(set_volume, ip, req.volume, req.mute)
    except SONOS_ERRORS as e:
        raise HTTPException(502, f"Sonos error: {e}") from None


# Built UI (`npm run build` in web/). In development, Vite serves it instead.
if WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="ui")
