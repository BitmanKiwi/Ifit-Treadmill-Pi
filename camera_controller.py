"""Optional GO Ultra camera worker. Never acquires the treadmill BLE lock."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

DEFAULTS = {"enabled": False, "clip_duration_s": 10, "interval_s": 300}


def validate_settings(data):
    if not isinstance(data, dict) or set(data) != set(DEFAULTS):
        raise ValueError("Expected enabled, clip_duration_s and interval_s")
    enabled, duration, interval = (data[k] for k in DEFAULTS)
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    if type(duration) is not int or not 1 <= duration <= 120:
        raise ValueError("Clip duration must be 1–120 seconds")
    if type(interval) is not int or not duration + 5 <= interval <= 86400:
        raise ValueError("Interval must be at least clip duration + 5 seconds, maximum 86400")
    return dict(data)


class BleCamera:
    """Use the proven GO Ultra driver and the existing authorised identity."""
    def __init__(self):
        self.client = self.remote = None

    @property
    def connected(self):
        return bool(self.client and self.client.is_connected)

    async def connect(self, report):
        from bleak import BleakClient
        from insta360_remote import CameraRemote, find_camera, auth_id, wrap_go
        path = Path(__file__).with_name("insta360_client_id.txt")
        if not path.is_file():
            raise RuntimeError("Missing authorised insta360_client_id.txt")
        identity = auth_id().encode("ascii")

        class QuietWakeRemote(CameraRemote):
            async def send_special(self, action):
                if action != "wake":
                    raise ValueError("Unexpected camera operation")
                await self.client.write_gatt_char(
                    self.writer, wrap_go(0x02, identity, flags=0x0c),
                    response="write" in self.writer.properties)

        report("connecting")
        target = os.environ.get("INSTA360_CAMERA_NAME", "8UYYF6-Find My")
        device, options = await find_camera(target, 120)
        self.client = BleakClient(device, timeout=20,
                                  **({"winrt": options} if sys.platform == "win32" else {}))
        await self.client.connect()
        self.remote = QuietWakeRemote(self.client)
        report("waking")
        await self.remote.inspect()
        await self.remote.ensure_ready()

    async def start(self):
        if self.remote.recording_event.is_set():
            raise RuntimeError("Camera already recording; check it before enabling clips")
        self.remote.filename = None
        if not await self.remote.command("start"):
            raise RuntimeError("Start not acknowledged")
        await asyncio.wait_for(self.remote.recording_event.wait(), 8)

    @property
    def owns_recording(self):
        return bool(self.remote and self.remote.may_be_recording)

    async def stop(self):
        if not await self.remote.command("stop"):
            raise RuntimeError("Stop not acknowledged")
        if not self.remote.filename:
            raise RuntimeError("No saved filename confirmed")
        return self.remote.filename

    async def disconnect(self):
        if self.remote and self.remote.sync_task and not self.remote.sync_task.done():
            self.remote.sync_task.cancel()
            await asyncio.gather(self.remote.sync_task, return_exceptions=True)
        if self.client:
            await self.client.disconnect()


class CameraController:
    """One asynchronous worker for all browsers and both treadmill pages.

    session() returns (treadmill_connected, session_active, running).
    """
    def __init__(self, settings_path, session, link_factory=BleCamera, *, prewarm_seconds=180):
        self.path = Path(settings_path)
        self.session = session
        self.link_factory = link_factory
        self.prewarm_seconds = prewarm_seconds
        self.settings = dict(DEFAULTS)
        self.state = "disabled"
        self.error = None
        self.last_file = None
        self.next_clip = None
        self.link = None
        self.task = None
        self.uncertain = False
        self.generation = 0
        self.manual_request = None
        self.clip_kind = None

    def request_manual_clip(self):
        if not self.task or self.task.done():
            raise RuntimeError("Camera worker unavailable")
        if self.uncertain:
            raise RuntimeError("Verify the camera manually before re-enabling camera control")
        if self.manual_request is not None or self.clip_kind is not None:
            raise RuntimeError("A camera clip is already pending or active")
        self.manual_request = self.settings["clip_duration_s"]
        self.error = None

    def cancel_manual_clip(self):
        # Never stop a scheduled workout clip or a recording started externally.
        self.manual_request = None

    def load(self):
        if self.path.exists():
            try:
                self.settings = validate_settings(json.loads(self.path.read_text()))
            except Exception:
                self.error = "Invalid camera settings; camera disabled"
                self.settings = dict(DEFAULTS)

    async def configure(self, data):
        new = validate_settings(data)
        # Atomic replacement; only commit in memory if persistence succeeds.
        temp = self.path.with_suffix(".tmp")
        def save():
            temp.write_text(json.dumps(new, indent=2) + "\n", encoding="utf-8")
            temp.replace(self.path)
        await asyncio.to_thread(save)
        if new["enabled"] != self.settings["enabled"]:
            self.generation += 1
        self.settings = new

    def report(self, state):
        self.state = state

    def status(self):
        return {"state": self.state, "connected": bool(self.link and self.link.connected),
                "enabled": self.settings["enabled"], "error": self.error,
                "last_file": self.last_file, "recording_uncertain": self.uncertain,
                "manual_pending": self.manual_request is not None,
                "clip_kind": self.clip_kind,
                "next_clip_s": (max(0, round(self.next_clip-time.monotonic()))
                                if self.next_clip is not None else None)}

    def start_worker(self):
        self.load()
        self.task = asyncio.create_task(self._run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _disconnect(self):
        if self.link:
            try:
                await asyncio.wait_for(self.link.disconnect(), 8)
            except Exception:
                pass
            self.link = None
        self.next_clip = None

    async def _clip(self, duration, *, manual=False):
        link = self.link
        generation = self.generation
        def wanted():
            if manual:
                return self.manual_request is not None
            return (self.settings["enabled"] and self.generation == generation
                    and self.session()[2])
        self.clip_kind = "manual" if manual else "automatic"
        try:
            if not wanted():
                return None
            self.report("starting")
            await asyncio.wait_for(link.start(), 15)
            started = time.monotonic()
            self.report("recording")
            while time.monotonic() < started + duration and wanted() and link.connected:
                await asyncio.sleep(0.15)
            return started
        finally:
            try:
                if link.owns_recording:
                    self.report("saving")
                    try:
                        if not link.connected:
                            raise RuntimeError("Camera link lost during recording")
                        self.last_file = await asyncio.wait_for(link.stop(), 12)
                    except Exception as exc:
                        self.uncertain = True
                        self.error = f"Check camera recording manually: {exc}"
                        raise
            finally:
                if manual:
                    self.manual_request = None
                self.clip_kind = None

    async def _run(self):
        previous_connected = previous_active = False
        generation = -1
        warm_until = 0
        retry_at = 0
        last_start = None
        pending = None
        try:
            while True:
                now = time.monotonic()
                connected, active, running = self.session()
                enabled = self.settings["enabled"]
                if generation != self.generation:
                    generation = self.generation
                    if enabled:
                        self.uncertain = False
                        self.error = None
                    elif not self.uncertain:
                        self.error = None
                    warm_until = now + self.prewarm_seconds
                    retry_at = 0
                if connected and not previous_connected:
                    warm_until = now + self.prewarm_seconds
                if active and not previous_active:
                    last_start = None
                if previous_active and not active:
                    warm_until = 0
                    last_start = None
                previous_connected, previous_active = connected, active
                auto_desired = enabled and connected and (active or now < warm_until)
                desired = not self.uncertain and (auto_desired or self.manual_request is not None)
                if not desired:
                    if pending:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        pending = None
                    await self._disconnect()
                    self.report("error" if self.error or self.uncertain else ("idle" if enabled else "disabled"))
                elif pending:
                    if pending.done():
                        try:
                            pending.result()
                            self.error = None
                            self.report("ready")
                        except Exception as exc:
                            self.error = str(exc) or "Camera connection timed out"
                            self.manual_request = None
                            self.report("error")
                            retry_at = now + 15
                            await self._disconnect()
                        pending = None
                elif not self.link or not self.link.connected:
                    await self._disconnect()
                    if now >= retry_at:
                        self.link = self.link_factory()
                        self.report("connecting")
                        pending = asyncio.create_task(asyncio.wait_for(self.link.connect(self.report), 200))
                else:
                    self.report("ready")
                    interval = self.settings["interval_s"]
                    self.next_clip = ((last_start + interval) if last_start is not None else now) if enabled and running else None
                    manual = self.manual_request is not None
                    if manual or (enabled and running and (last_start is None or now >= last_start + interval)):
                        self.next_clip = None
                        try:
                            duration = self.manual_request if manual else self.settings["clip_duration_s"]
                            started = await self._clip(duration, manual=manual)
                            if not manual or (enabled and running):
                                last_start = started or now
                            self.error = None
                        except Exception as exc:
                            self.error = self.error if self.uncertain else (str(exc) or "Camera clip timed out")
                            self.report("error")
                            retry_at = time.monotonic() + 15
                            await self._disconnect()
                            last_start = now
                await asyncio.sleep(0.2)
        finally:
            if pending:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await self._disconnect()
