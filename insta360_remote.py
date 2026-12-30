"""Experimental Insta360 BLE remote for Windows. No treadmill control."""
import argparse
import asyncio
import re
import sys
from pathlib import Path
from uuid import uuid4, UUID
from datetime import datetime
from bleak import BleakClient, BleakScanner

SERVICE = "0000be80-0000-1000-8000-00805f9b34fb"
WRITE = "0000be81-0000-1000-8000-00805f9b34fb"
NOTIFY = "0000be82-0000-1000-8000-00805f9b34fb"
RING_SERVICE = "0000ce80-0000-1000-8000-00805f9b34fb"
RING_NOTIFY = "0000ce82-0000-1000-8000-00805f9b34fb"
RING_INFO = "0000ce83-0000-1000-8000-00805f9b34fb"
COMMANDS = {"start": 4, "stop": 5}

def log(message):
    print(f"[{datetime.now().isoformat(timespec='milliseconds')}] {message}", flush=True)

def frame(command, seq):
    # Direct-control variant reported working on X4; GO Ultra not verified.
    if command not in COMMANDS or not 1 <= seq <= 254:
        raise ValueError("Invalid command or sequence")
    return bytes([16, 0, 0, 0, 4, 0, 0, COMMANDS[command], 0, 2, seq, 0, 0, 128, 0, 0])

def crc16(data):
    crc = 0xffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xa001 if crc & 1 else 0)
    return crc

def wrap_go(kind, inner, flags=7):
    packet = bytes([0xff, flags, kind]) + len(inner).to_bytes(2, "little") + inner
    return packet + crc16(packet).to_bytes(2, "little")

def auth_id():
    # Our own stable app identity, not a credential copied from another device.
    path = Path(__file__).with_name("insta360_client_id.txt")
    try:
        value = path.read_text(encoding="ascii").strip()
        return str(UUID(value))
    except FileNotFoundError:
        value = str(uuid4())
        path.write_text(value + "\n", encoding="ascii")
        return value

def go_message(code, seq, payload=b""):
    header = bytearray(frame("start", seq))
    header[:4] = (16 + len(payload)).to_bytes(4, "little")
    header[7:9] = code.to_bytes(2, "little")
    return wrap_go(0x40, bytes(header) + payload)

def advertisement_details(adv):
    # WinRT exposes the underlying advertisement (not just its scan response).
    try:
        raw = adv.platform_data[1].adv
        if raw is not None:
            connectable = raw.is_connectable
            return connectable, f"connectable={connectable} type={raw.advertisement_type} address_type={raw.bluetooth_address_type}"
    except (AttributeError, IndexError, TypeError):
        pass
    return None, "connectable=unknown"

async def scan(seconds, verbose=False):
    log(f"Scanning for BLE devices for {seconds:g} seconds...")
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    rows = sorted(found.values(), key=lambda pair: pair[1].rssi, reverse=True)
    for device, adv in rows:
        name = adv.local_name or device.name or "(unnamed)"
        services = ",".join(adv.service_uuids)
        flag = " [possible Insta360]" if (
            SERVICE in adv.service_uuids or re.search(r"insta360|go.?ultra|go.?3", name, re.I)
        ) else ""
        _, details = advertisement_details(adv)
        log(f"{device.address:20} {adv.rssi:4} dBm  {name}{flag}  {services}  {details}")
        if verbose:
            if adv.manufacturer_data:
                log("  Manufacturer: " + "; ".join(f"0x{k:04x}={bytes(v).hex(' ')}" for k, v in adv.manufacturer_data.items()))
            if adv.service_data:
                log("  Service data: " + "; ".join(f"{k}={bytes(v).hex(' ')}" for k, v in adv.service_data.items()))
            try:
                raw = adv.platform_data[1]
                for label, packet in (("advertisement", raw.adv), ("scan response", raw.scan)):
                    if packet is not None:
                        sections = [f"0x{s.data_type:02x}={bytes(s.data).hex(' ')}" for s in packet.advertisement.data_sections]
                        log(f"  {label}: {'; '.join(sections) or '(none)'}")
            except (AttributeError, IndexError, TypeError, ValueError) as exc:
                log(f"  Raw advertisement unavailable: {exc}")
    if not rows:
        log("No BLE devices found. Check Bluetooth and camera power.")
    return rows

async def find_camera(address, seconds):
    if address.upper() == "AA:BB:CC:DD:EE:FF":
        raise ValueError("That is an example address; use the actual address from scan.")
    log(f"Looking for {address} in a fresh BLE scan (up to {seconds:g}s)...")
    event = asyncio.Event()
    hits = []

    def detected(device, adv):
        name = adv.local_name or device.name or ""
        by_address = device.address.casefold() == address.casefold()
        by_name = name.casefold() == address.casefold() and SERVICE in adv.service_uuids
        if not (by_address or by_name):
            return
        connectable, details = advertisement_details(adv)
        hits.append((device, adv, connectable))
        if len(hits) == 1 or connectable is True:
            log(f"Found {device.address} {adv.local_name or device.name}  {details}")
        if connectable is not False:
            event.set()

    async with BleakScanner(detection_callback=detected):
        try:
            await asyncio.wait_for(event.wait(), seconds)
        except asyncio.TimeoutError:
            pass
    candidates = [item for item in hits if item[2] is not False]
    if not candidates:
        if hits:
            raise RuntimeError("Only non-connectable advertisements were received. Wake the camera, exit Find My pairing, and try again.")
        raise RuntimeError("Target did not advertise. Wake the camera or rescan for its current BLE address.")
    device, adv, _ = candidates[-1]
    options = {"use_cached_services": False}
    try:
        raw = adv.platform_data[1].adv
        if raw is not None:
            address_type = int(raw.bluetooth_address_type)
            if address_type in (0, 1):
                options["address_type"] = "random" if address_type == 1 else "public"
    except (AttributeError, IndexError, TypeError, ValueError):
        pass
    return device, options

async def watch_wake(seconds):
    """Log changing ring and iBeacon advertisements as they arrive."""
    seen = set()
    def detected(device, adv):
        name = adv.local_name or device.name or ""
        apple = adv.manufacturer_data.get(0x004c, b"")
        is_ring = device.address.upper() == "E6:49:AA:44:3E:5D" or "insta360 ring" in name.lower()
        is_beacon = apple.startswith(b"\x02\x15") or b"ORBIT" in apple
        if not (is_ring or is_beacon):
            return
        signature = (device.address, name, tuple((k, bytes(v)) for k,v in adv.manufacturer_data.items()))
        if signature in seen:
            return
        seen.add(signature)
        _, details = advertisement_details(adv)
        log(f"WAKE ADV {device.address} {name or '(unnamed)'} {details}")
        for key, value in adv.manufacturer_data.items():
            log(f"  manufacturer 0x{key:04x}: {value.hex(' ')}")
        if b"ORBIT" in apple:
            log("  ORBIT wake-beacon signature detected!")
    log(f"Watching for Ring Remote and iBeacon advertisements for {seconds:g}s. Press the remote wake button now.")
    async with BleakScanner(detection_callback=detected):
        await asyncio.sleep(seconds)

class CameraRemote:
    def __init__(self, client):
        self.client = client
        self.seq = 0
        self.writer = None
        self.pending = {}
        self.may_be_recording = False
        self.go_protocol = False
        self.sync_task = None
        self.rx_buffer = bytearray()
        self.sync_seen = asyncio.Event()
        self.ready_event = asyncio.Event()
        self.recording_event = asyncio.Event()
        self.wake_ack = None
        self.filename = None

    async def send_sync(self):
        self.go_protocol = True
        packet = wrap_go(0x41, bytes(7))
        log(f"TX GO sync response {packet.hex(' ')}")
        await self.client.write_gatt_char(self.writer, packet, response="write" in self.writer.properties)

    async def wait_sync(self):
        if self.sync_task:
            await self.sync_task

    async def ensure_ready(self):
        if not self.sync_seen.is_set():
            try:
                await asyncio.wait_for(self.sync_seen.wait(), 2)
            except asyncio.TimeoutError:
                log("No camera sync yet; sending authorised wake request.")
                self.wake_ack = asyncio.get_running_loop().create_future()
                await self.send_special("wake")
                result = await asyncio.wait_for(self.wake_ack, 5)
                if result != 1:
                    raise RuntimeError(f"Camera rejected wake request (status {result}); authorise while awake first.")
                await asyncio.wait_for(self.sync_seen.wait(), 25)
        await self.wait_sync()
        await asyncio.wait_for(self.ready_event.wait(), 25)
        log("Camera sync and observed ready notification complete.")

    async def send_special(self, action):
        identity = auth_id().encode("ascii")
        if action == "wake":
            packet = wrap_go(0x02, identity, flags=0x0c)
        else:
            if not self.go_protocol:
                log("Camera has not negotiated the GO protocol. Wake it manually first.")
                return
            await self.wait_sync()
            self.seq = self.seq % 254 + 1
            if action == "auth-check":
                payload = bytes([0x0a, len(identity)]) + identity + b"\x10\x02"
                packet = go_message(0x27, self.seq, payload)
            elif action == "auth-request":
                # Normal user-approved request, never force re-pair.
                packet = go_message(0x56, self.seq, b"\x08\x01")
            else:
                raise ValueError(action)
        log(f"TX {action}: {packet.hex(' ')}")
        await self.client.write_gatt_char(self.writer, packet, response="write" in self.writer.properties)
        log("Watch for camera notifications and any physical confirmation prompt.")

    async def inspect(self):
        for service in self.client.services:
            log(f"Service {service.uuid} ({service.description})")
            for char in service.characteristics:
                log(f"  {char.uuid} {', '.join(char.properties)}")
        service = self.client.services.get_service(SERVICE)
        if not service:
            raise RuntimeError("BE80 service absent; do not send direct commands.")
        self.writer = service.get_characteristic(WRITE)
        notifier = service.get_characteristic(NOTIFY)
        if not self.writer or not ({"write", "write-without-response"} & set(self.writer.properties)):
            raise RuntimeError("BE81 writable characteristic missing.")
        if notifier and ({"notify", "indicate"} & set(notifier.properties)):
            await self.client.start_notify(notifier, self.on_notify)
        else:
            log("No usable BE82 notifications. Verify recording on the camera itself.")

    def on_notify(self, sender, data):
        log(f"RX {bytes(data).hex(' ')}")
        if data[:1] == b"\xff" or self.rx_buffer:
            self.rx_buffer.extend(data)
            while len(self.rx_buffer) >= 5:
                size = int.from_bytes(self.rx_buffer[3:5], "little")
                if self.rx_buffer[0] != 0xff or size > 4096:
                    log("Unexpected GO framing; clearing receive buffer.")
                    self.rx_buffer.clear()
                    break
                total = size + 7
                if len(self.rx_buffer) < total:
                    break
                packet = bytes(self.rx_buffer[:total])
                del self.rx_buffer[:total]
                if crc16(packet[:-2]) != int.from_bytes(packet[-2:], "little"):
                    log("GO packet CRC mismatch; ignored.")
                    continue
                self.go_protocol = True
                kind = packet[2]
                inner = packet[5:-2]
                log(f"GO packet type=0x{kind:02x} length={len(inner)} CRC OK")
                if kind == 0x41 and inner.startswith(b"\xab\xba"):
                    if self.sync_task is None or self.sync_task.done():
                        self.sync_task = asyncio.create_task(self.send_sync())
                    self.sync_seen.set()
                elif kind == 0x40:
                    self.decode_inner(inner)
                else:
                    log(f"Special packet: flags=0x{packet[1]:02x} kind=0x{kind:02x} data={inner.hex(' ')}")
                    if packet[1] == 0x0d and kind == 0x03 and len(inner) == 1 and self.wake_ack and not self.wake_ack.done():
                        self.wake_ack.set_result(inner[0])
            return
        self.decode_inner(data)

    def decode_inner(self, data):
        if len(data) >= 16 and data[4] == 4 and data[9] == 2:
            code = int.from_bytes(data[7:9], "little")
            seq = data[10]
            log(f"Message code=0x{code:04x} seq={seq}")
            payload = bytes(data[16:])
            if code == 0x2017:
                self.ready_event.set()
            if code == 0x2010:
                if payload.startswith(b"\x08\x01"):
                    self.recording_event.set()
                elif payload.startswith(b"\x08\x00"):
                    self.recording_event.clear()
            if code == 200:
                match = re.search(rb"/DCIM/[^\x00-\x1f]+?\.mp4", payload, re.I)
                if match:
                    self.filename = match.group().decode("ascii", errors="replace")
                    log(f"Saved clip: {self.filename}")
            if code in (200, 400, 500, 501):
                log(f"Possible protocol response: code={code} seq={seq}")
                wait = self.pending.get(seq)
                if wait and not wait.done():
                    wait.set_result(code)

    async def command(self, command):
        await self.wait_sync()
        if not self.go_protocol:
            log("GO-series sync not detected; no recording command sent. Camera may be asleep.")
            return False
        self.seq = self.seq % 254 + 1
        sequence = self.seq
        packet = frame(command, sequence)
        if self.go_protocol:
            packet = wrap_go(0x40, packet)
        if command == "start":
            self.may_be_recording = True  # Even a lost acknowledgement may mean recording started.
        future = asyncio.get_running_loop().create_future()
        self.pending[sequence] = future
        log(f"TX {command.upper()}  {packet.hex(' ')}")
        try:
            await self.client.write_gatt_char(
                self.writer, packet, response="write" in self.writer.properties
            )
            try:
                code = await asyncio.wait_for(future, 5 if command == "stop" else 3)
            except asyncio.TimeoutError:
                log("No recognized acknowledgement; check camera recording indicator.")
                return False
            if code != 200:
                log(f"Camera reported possible error {code}; check camera.")
                return False
            log("Possible command acknowledgement (200); verify actual camera behavior.")
            if command == "stop":
                self.may_be_recording = False
            return True
        finally:
            self.pending.pop(sequence, None)

    async def clip(self, seconds):
        if not 1 <= seconds <= 120:
            raise ValueError("Clip duration must be between 1 and 120 seconds.")
        try:
            # Time from command initiation, not notification receipt.
            end = asyncio.get_running_loop().time() + seconds
            await self.command("start")
            await asyncio.sleep(max(0, end - asyncio.get_running_loop().time()))
        finally:
            if self.client.is_connected:
                await self.command("stop")

    async def auto_clip(self, seconds):
        if not 1 <= seconds <= 120:
            raise ValueError("Clip duration must be between 1 and 120 seconds.")
        await self.ensure_ready()
        if self.recording_event.is_set():
            raise RuntimeError("Camera already reports recording; no new clip started.")
        self.filename = None
        self.recording_event.clear()
        try:
            if not await self.command("start"):
                raise RuntimeError("Start was not acknowledged.")
            await asyncio.wait_for(self.recording_event.wait(), 8)
            log(f"Recording active; timing {seconds:g}s from the status notification.")
            await asyncio.sleep(seconds)
        finally:
            if self.client.is_connected and self.may_be_recording:
                await self.command("stop")
        if not self.filename:
            raise RuntimeError("No saved filename confirmed; inspect camera.")
        log(f"Automatic clip complete: {self.filename}")

async def session(address, action, seconds, pair, scan_seconds):
    device, options = await find_camera(address, scan_seconds)
    log(f"Connecting to {device.address} using WinRT options {options}. Keep camera awake.")
    async with BleakClient(device, timeout=20, pair=pair, winrt=options) as client:
        remote = CameraRemote(client)
        if action == "ring-listen":
            if not 1 <= seconds <= 120:
                raise ValueError("Listen duration must be between 1 and 120 seconds.")
            service = client.services.get_service(RING_SERVICE)
            if service is None:
                raise RuntimeError("Device lacks the remote CE80 service.")
            info = service.get_characteristic(RING_INFO)
            reporter = service.get_characteristic(RING_NOTIFY)
            if not reporter or "notify" not in reporter.properties:
                raise RuntimeError("Remote CE82 notification characteristic missing.")
            if info:
                try:
                    value = await client.read_gatt_char(info)
                    log(f"CE83 remote info: {value.hex(' ')}")
                except Exception as exc:
                    log(f"CE83 read failed: {exc}")
            await client.start_notify(reporter, lambda sender, data: log(f"CE82 RX {bytes(data).hex(' ')}"))
            log(f"Listening for {seconds:g}s. Press the Ring Remote button once, wait a few seconds, and press it again.")
            try:
                await asyncio.sleep(seconds)
            finally:
                if client.is_connected:
                    await client.stop_notify(reporter)
            return
        if action == "inspect":
            # List only, without opening notifications or writing commands.
            for s in client.services:
                log(f"Service {s.uuid}")
                for c in s.characteristics:
                    log(f"  {c.uuid} {', '.join(c.properties)}")
            return
        await remote.inspect()
        # The GO Ultra may initiate the sync exchange immediately after subscription.
        await asyncio.sleep(1)
        await remote.wait_sync()
        log("Experimental direct BLE control; this does not advertise as a Ring Remote.")
        try:
            if action == "auto-clip":
                await remote.auto_clip(seconds)
                return
            if action == "clip":
                await remote.clip(seconds)
                return
            if action in COMMANDS:
                await remote.command(action)
                # Explicit one-shot start intentionally leaves camera recording.
                return
            log("Commands: start, stop, clip 10, sync, auth-check, auth-request, wake, help, quit.")
            while client.is_connected:
                try:
                    line = (await asyncio.to_thread(input, "camera> ")).strip().lower().split()
                except EOFError:
                    break
                if not line:
                    continue
                if line[0] in ("quit", "exit"):
                    break
                if line[0] == "help":
                    log("start | stop | clip SECONDS (1-120) | sync | auth-check | auth-request | wake | quit")
                elif len(line) == 1 and line[0] == "sync":
                    await remote.wait_sync()
                    await remote.send_sync()
                elif len(line) == 1 and line[0] in ("auth-check", "auth-request", "wake"):
                    await remote.send_special(line[0])
                elif len(line) == 1 and line[0] in COMMANDS:
                    await remote.command(line[0])
                elif len(line) == 2 and line[0] == "clip":
                    try:
                        await remote.clip(float(line[1]))
                    except ValueError as exc:
                        log(str(exc))
                else:
                    log("Unknown command. Try help.")
        finally:
            if action in ("shell", "clip", "auto-clip") and remote.may_be_recording:
                log("Recording may still be active; check camera and stop manually if needed.")

def selftest():
    assert frame("start", 12).hex() == "100000000400000400020c0000800000"
    assert frame("stop", 1).hex() == "10000000040000050002010000800000"
    observed_sync = bytes.fromhex("ff 06 41 0a 00 ab ba ab ba ab ba ab ba ab ba 4e e2")
    observed_event = bytes.fromhex("ff 06 40 10 00 10 00 00 00 04 00 00 17 20 02 ff 8a 43 f4 00 00 76 fa")
    assert crc16(observed_sync[:-2]) == int.from_bytes(observed_sync[-2:], "little")
    assert crc16(observed_event[:-2]) == int.from_bytes(observed_event[-2:], "little")
    log("Packet construction tests passed (not a hardware test).")

async def check_adapter():
    from winrt.windows.devices.bluetooth import BluetoothAdapter
    adapter = await BluetoothAdapter.get_default_async()
    if adapter is None:
        raise RuntimeError("Windows could not locate a Bluetooth adapter.")
    for feature in ("is_low_energy_supported", "is_central_role_supported", "is_peripheral_role_supported", "is_extended_advertising_supported"):
        log(f"{feature}: {getattr(adapter, feature, 'unknown')}")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["scan", "inspect", "shell", "start", "stop", "clip", "auto-clip", "selftest", "adapter", "ring-listen", "wake-watch"])
    parser.add_argument("address", nargs="?", help="Exact BLE address or exact BE80-advertising device name from scan")
    parser.add_argument("--seconds", type=float, default=10, help="Scan, clip, or ring monitoring duration")
    parser.add_argument("--pair", action="store_true", help="Request Windows BLE pairing (only if needed)")
    parser.add_argument("--scan-seconds", type=float, default=12, help="Target discovery timeout before connecting")
    parser.add_argument("--verbose", action="store_true", help="Show raw advertisement and manufacturer data when scanning")
    args = parser.parse_args()
    try:
        if args.action == "selftest":
            selftest()
        elif args.action == "adapter":
            asyncio.run(check_adapter())
        elif args.action == "wake-watch":
            if not 1 <= args.seconds <= 120:
                parser.error("--seconds must be 1-120")
            asyncio.run(watch_wake(args.seconds))
        elif args.action == "scan":
            if not 1 <= args.seconds <= 120:
                parser.error("--seconds must be 1-120")
            asyncio.run(scan(args.seconds, args.verbose))
        elif not args.address:
            parser.error("Run scan first and supply the camera's exact BLE address.")
        else:
            if not 1 <= args.scan_seconds <= 120:
                parser.error("--scan-seconds must be 1-120")
            asyncio.run(session(args.address, args.action, args.seconds, args.pair, args.scan_seconds))
    except KeyboardInterrupt:
        log("Interrupted. Check camera recording state.")
        return 130
    except Exception as exc:
        log(f"{type(exc).__name__}: {exc}")
        if "scanner" in str(exc).lower():
            log("Check Windows Bluetooth is on; try from your own PowerShell window.")
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())

