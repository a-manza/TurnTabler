"""
Tests for the web controller and the stream's /level + /snippet.wav tap.

Unit tests drive `tick()` with a fake child process and mocked HTTP. The e2e
test runs the real controller and a synthetic child on spare ports, pointed at
127.0.0.1 so no Sonos speaker is touched.
"""

import asyncio
import io
import os
import signal
import socket
import subprocess
import sys
import time
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from turntabler import web
from turntabler.audio_source import AudioFormat, SyntheticAudioSource
from turntabler.streaming_wav import WAVStreamingServer


class ChunkSource:
    """Audio source that returns given chunks, then None (exhausted)."""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def read_chunk(self, num_frames):
        return self.chunks.pop(0) if self.chunks else None

    def close(self):
        pass


def run_producer(chunks) -> WAVStreamingServer:
    server = WAVStreamingServer(ChunkSource(chunks))
    server.start_producer()
    server._producer_thread.join(timeout=5)
    return server


def test_level_and_snippet():
    fmt = AudioFormat()
    tone = SyntheticAudioSource(fmt, amplitude=0.5).read_chunk(fmt.sample_rate)
    server = run_producer([b"\x00" * len(tone), tone])

    # 0.5 amplitude sine: RMS = 0.5/sqrt(2) = -9.03 dBFS
    assert server.level_dbfs(1.0) == pytest.approx(-9.03, abs=0.05)

    with wave.open(io.BytesIO(server_snippet(server)), "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (48000, 2, 2)
        assert w.getnframes() == 2 * fmt.sample_rate  # silence + tone


def server_snippet(server: WAVStreamingServer) -> bytes:
    return TestClient(server.app).get("/snippet.wav").content


def test_silence_level_and_recent_is_bounded():
    fmt = AudioFormat()
    second = b"\x00" * fmt.byte_rate
    server = run_producer([second] * 25)
    assert server.level_dbfs() == -120.0
    assert server._recent_bytes == 10 * fmt.byte_rate


def test_parse_shazam():
    result = {
        "track": {
            "title": "So What",
            "subtitle": "Miles Davis",
            "url": "https://shazam.example/t/1",
            "images": {"coverart": "small.jpg", "coverarthq": "big.jpg"},
            "sections": [
                {"metadata": [{"title": "Album", "text": "Kind of Blue"}]},
                {"type": "LYRICS"},
            ],
        }
    }
    assert web.parse_shazam(result) == {
        "title": "So What",
        "artist": "Miles Davis",
        "album": "Kind of Blue",
        "year": None,
        "art": "big.jpg",
        "url": "https://shazam.example/t/1",
    }
    assert web.parse_shazam({"matches": []}) is None


class FakeProc:
    def __init__(self):
        self.signals = []
        self.code = None

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.signals.append(sig)
        self.code = 0

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def running(monkeypatch):
    """Controller with a fake child, a scripted /level, and stubbed Sonos/Shazam."""
    levels = []
    recognized = []
    sonos_ours = [True]

    def handler(request):
        return httpx.Response(200, json={"dbfs": levels[0], "floor_dbfs": levels[1]})

    async def fake_recognize():
        recognized.append(time.monotonic())
        web.ctl.now_playing = {"title": "Track"}
        web.ctl.next_recognize_at = time.monotonic() + web.RECOGNIZE_EVERY

    monkeypatch.setattr(web, "recognize", fake_recognize)
    monkeypatch.setattr(web, "is_playing_our_stream", lambda ip: sonos_ours[0])
    monkeypatch.setattr(web, "ctl", web.Controller())
    web.ctl.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    web.ctl.proc = proc = FakeProc()
    web.ctl.speaker = {"ip": "10.0.0.2", "name": "Living Room"}
    web.ctl.started_at = 0.0

    async def step(now, dbfs, floor=None):
        levels[:] = [dbfs, dbfs if floor is None else floor]
        await web.tick(now)
        if web.ctl.recognize_task:
            await web.ctl.recognize_task

    return proc, step, recognized, sonos_ours


def test_auto_stop_after_silence(running):
    proc, step, _, _ = running

    async def scenario():
        await step(1, -20)  # music
        assert web.ctl.now_playing == {"title": "Track"}
        await step(100, -70)  # record ends
        await step(100 + web.TRACK_GAP_SECONDS, -70)
        assert web.ctl.now_playing is None
        await step(100 + web.SILENCE_MINUTES * 60 - 1, -70)
        assert web.ctl.running
        await step(100 + web.SILENCE_MINUTES * 60, -70)

    asyncio.run(scenario())
    assert not web.ctl.running
    assert proc.signals == [signal.SIGINT]  # SIGINT: child stops Sonos and ALSA
    assert "silence" in web.ctl.stop_reason


def test_new_track_after_gap_triggers_recognition(running):
    _, step, recognized, _ = running

    async def scenario():
        await step(1, -20)
        await step(6, -20)  # within RECOGNIZE_EVERY: no new lookup
        assert len(recognized) == 1
        await step(8, -18, floor=-55)  # a 250 ms dip: gap between tracks
        await step(13, -18, floor=-55)  # same gap still in view: no re-schedule
        assert len(recognized) == 1  # snippet still holds the gap
        await step(8 + web.RECENT_SECONDS, -18)  # snippet is all new track
        assert len(recognized) == 2

    asyncio.run(scenario())


def test_floor_catches_short_gap():
    fmt = AudioFormat()
    tone = SyntheticAudioSource(fmt, amplitude=0.5).read_chunk(fmt.sample_rate * 2)
    gap = b"\x00" * (fmt.byte_rate // 4)
    server = run_producer([tone, gap, tone])
    assert server.level_dbfs(1.0) == pytest.approx(-9.03, abs=0.05)  # 1 s avg misses it
    assert server.floor_dbfs(5.0) == -120.0


def test_sonos_switching_source_stops_without_stopping_sonos(running):
    proc, step, _, sonos_ours = running
    sonos_ours[0] = False

    async def scenario():
        for i in range(web.FOREIGN_TICKS):
            await step(web.STARTUP_GRACE + 1 + i * 5, -20)

    asyncio.run(scenario())
    assert not web.ctl.running
    assert proc.signals == [signal.SIGTERM]  # Must not stop the other source


def test_child_exit_is_reported(running):
    proc, step, _, _ = running
    proc.code = 2
    asyncio.run(step(5, -20))
    assert not web.ctl.running
    assert web.ctl.stop_reason == "Stream process exited (code 2)"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.5)
    raise AssertionError("timed out")


def test_e2e_start_stop_synthetic():
    web_port, stream_port = free_port(), free_port()
    env = os.environ | {
        "TT_STREAM_PORT": str(stream_port),
        "TT_STREAM_ARGS": "--synthetic",
    }
    cmd = [sys.executable, "-m", "turntabler.cli", "web", "--port", str(web_port)]
    controller = subprocess.Popen(cmd, env=env)
    base = f"http://127.0.0.1:{web_port}"
    try:

        def status():
            try:
                return httpx.get(f"{base}/api/status", timeout=5).json()
            except httpx.HTTPError:
                return None

        assert wait_for(status, 15)["state"] == "idle"
        # 127.0.0.1 is no Sonos: the child streams with "server only".
        r = httpx.post(f"{base}/api/start", json={"ip": "127.0.0.1"}, timeout=5)
        assert r.status_code == 200
        conflict = httpx.post(f"{base}/api/start", json={"ip": "127.0.0.1"})
        assert conflict.status_code == 409

        s = wait_for(lambda: (s := status()) and s["state"] == "streaming" and s, 40)
        assert s["level"] == pytest.approx(-9.0, abs=0.5)
        snippet = httpx.get(f"http://127.0.0.1:{stream_port}/snippet.wav").content
        assert snippet[:4] == b"RIFF" and len(snippet) > 44

        assert httpx.post(f"{base}/api/stop", timeout=30).status_code == 200
        assert status()["state"] == "idle"
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{stream_port}/level")
    finally:
        controller.send_signal(signal.SIGINT)
        controller.wait(30)
