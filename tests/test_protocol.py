"""Protocol tests with a simulated FC (MSP + 4-way) and ESC bootloader.
No hardware needed: python -m unittest discover -s tests
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from universal_ui import esc as esc_mod
from universal_ui import motors as motors_mod
from universal_ui.crc import crc16_bootloader, crc16_xmodem
from universal_ui.direct import DirectClient
from universal_ui.fourway import FourWayClient, build_frame as fw_frame
from universal_ui.hexfile import load_firmware_segments, parse_intel_hex
from universal_ui.msp import MspClient, build_frame as msp_frame


class FakeTransport:
    """Scripted request/response transport."""

    def __init__(self, handler):
        self.handler = handler
        self.rx = bytearray()
        self.sent = []

    def write(self, data):
        self.sent.append(bytes(data))
        self.rx += self.handler(bytes(data))

    def read(self, n, timeout):
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def reset_input(self):
        self.rx.clear()


def msp_reply(cmd, payload):
    body = bytes([len(payload), cmd]) + payload
    chk = 0
    for b in body:
        chk ^= b
    return b"$M>" + body + bytes([chk])


def fourway_reply(cmd, address, params, ack=0):
    frame = bytes([0x2E, cmd, address >> 8, address & 0xFF,
                   len(params) & 0xFF]) + params + bytes([ack])
    crc = crc16_xmodem(frame)
    return frame + bytes([crc >> 8, crc & 0xFF])


class FakeEsc:
    """64K-layout AM32 ESC behind a fake FC."""

    def __init__(self):
        self.flash = bytearray([0xFF] * 0x10000)
        devinfo = struct.pack("<II", esc_mod.DEVINFO_MAGIC1, esc_mod.DEVINFO_MAGIC2)
        devinfo += bytes([0x34, 0x37, 0x31, 0x16, 0x15, 0x06, 0x06, 0x03, 0x30])
        devinfo += bytes([27, 0]) + struct.pack("<HHHH", 0x4000, 0xDFE0, 0xE000, 0xE030)
        self.devinfo = devinfo
        self.flash[0xDFE0:0xDFE0 + 8] = b"FRDM_A174"[:8]
        self.continue_addr = 0

    def resolve(self, address):
        return {0x20: 0xE000, 0x21: 0xDFE0, 0x22: self.continue_addr}.get(address, address)

    def handle_4way(self, frame):
        assert frame[0] == 0x2F
        cmd, address, plen = frame[1], (frame[2] << 8) | frame[3], frame[4] or 256
        params = frame[5:5 + plen]
        crc = (frame[5 + plen] << 8) | frame[6 + plen]
        assert crc16_xmodem(frame[:5 + plen]) == crc
        if cmd == 0x3F:  # InterfaceSetMode
            return fourway_reply(cmd, 0, b"\x00")
        if cmd == 0x37:  # InitFlash; only channel 0 has an ESC
            if params[0] != 0:
                return fourway_reply(cmd, 0, b"", ack=0x0F)
            # Real FC reply is condensed: sig_lo, sig_hi, pin,
            # interface_mode -- not the 9-byte '471...' form.
            return fourway_reply(cmd, 0, bytes([0x06, 0x15, 0x16, 0x04]))
        if cmd == 0x3A:  # Read
            length = params[0] or 256
            if address == 0x23:
                data = (self.devinfo + bytes(64))[:length]
            else:
                real = self.resolve(address)
                data = bytes(self.flash[real:real + length])
                self.continue_addr = real + length
            return fourway_reply(cmd, address, data)
        if cmd == 0x3B:  # Write
            real = self.resolve(address)
            self.flash[real:real + len(params)] = params
            return fourway_reply(cmd, address, b"")
        return fourway_reply(cmd, address, b"", ack=0x0F)


class TestCrc(unittest.TestCase):
    def test_xmodem_known(self):
        self.assertEqual(crc16_xmodem(b"123456789"), 0x31C3)

    def test_bootloader_roundtrip(self):
        body = bytes([0xFF, 0x00, 0x40, 0x00])
        crc = crc16_bootloader(body)
        self.assertEqual(crc16_bootloader(body), crc)
        self.assertNotEqual(crc, crc16_xmodem(body))


class TestParseDeviceInfo(unittest.TestCase):
    def test_fourway_condensed_form_bench_bytes(self):
        # Bench 2026-12-26: STM32C5 ESC answered InitFlash with
        # 06150f04 and universalUI rejected it as not AM32.
        # 4-way reply = sig_lo, sig_hi, pin, interface_mode.
        info = esc_mod.parse_device_info(bytes.fromhex("06150f04"))
        self.assertEqual(info["signature"], 0x1506)
        self.assertEqual(info["pin_code"], 0x0F)
        self.assertEqual(info["flash_size_code"], 0x15)
        self.assertEqual(info["interface_mode"], 4)
        self.assertIsNone(info["protocol_version"])

    def test_direct_full_form(self):
        info = esc_mod.parse_device_info(
            bytes([0x34, 0x37, 0x31, 0x0F, 0x15, 0x06, 0x06, 0x03, 0x30]))
        self.assertEqual(info["signature"], 0x1506)
        self.assertEqual(info["pin_code"], 0x0F)
        self.assertEqual(info["protocol_version"], 3)


class TestMspAndFourWay(unittest.TestCase):
    def test_handshake_and_flash(self):
        esc = FakeEsc()
        state = {"4way": False}

        def handler(data):
            if data.startswith(b"$M<"):
                cmd = data[4]
                if cmd == 1:
                    return msp_reply(cmd, bytes([0, 1, 46]))
                if cmd == 2:
                    return msp_reply(cmd, b"BTFL")
                if cmd == 3:
                    return msp_reply(cmd, bytes([4, 5, 0]))
                if cmd == 4:
                    return msp_reply(cmd, b"TEST" + bytes(8))
                if cmd == 245:
                    state["4way"] = True
                    return msp_reply(cmd, bytes([4]))
            if state["4way"]:
                return esc.handle_4way(data)
            return b""

        t = FakeTransport(handler)
        info = MspClient(t).handshake(passthrough_delay=0)
        self.assertEqual(info["esc_count"], 4)
        client = FourWayClient(t)
        data = client.init_flash(0)
        self.assertEqual(esc_mod.parse_device_info(data)["signature"], 0x1506)
        layout = esc_mod.read_devinfo(client)
        self.assertEqual(layout["firmware_start"], 0x4000)
        self.assertEqual(layout["eeprom_start"], 0xE000)
        self.assertEqual(esc_mod.read_file_name(client), "FRDM_A17")
        fw = bytes(range(256)) * 2
        esc_mod.flash_firmware(client, 0x4000, fw, layout, verify=True)
        self.assertEqual(bytes(esc.flash[0x4000:0x4200]), fw)
        with self.assertRaises(esc_mod.EscError):
            esc_mod.flash_firmware(client, 0x0000, fw, layout)


class TestDirect(unittest.TestCase):
    def test_bootinit_read_write(self):
        flash = bytearray([0xFF] * 0x10000)
        state = {"addr": 0, "buf": b"", "expect_payload": None}

        def ack():
            return bytes([0x30])

        def handler(data):
            if data.endswith(bytes([0xF4, 0x7D])):
                return bytes([0x34, 0x37, 0x31, 0x16, 0x15, 0x06, 0x06, 0x03, 0x30])
            if state["expect_payload"] is not None:
                n = state["expect_payload"]
                state["expect_payload"] = None
                assert crc16_bootloader(data[:n]) == data[n] | (data[n + 1] << 8)
                state["buf"] = data[:n]
                return ack()
            cmd = data[0]
            if cmd == 0xFF:
                state["addr"] = (data[2] << 8) | data[3]
                if state["addr"] == 0x20:
                    state["addr"] = 0xE000
                return ack()
            if cmd == 0x03:
                length = data[1] or 256
                payload = bytes(flash[state["addr"]:state["addr"] + length])
                crc = crc16_bootloader(payload)
                return payload + bytes([crc & 0xFF, crc >> 8, 0x30])
            if cmd == 0xFE:
                state["expect_payload"] = 256 if data[2] == 1 else data[3]
                return b""
            if cmd == 0x01:
                flash[state["addr"]:state["addr"] + len(state["buf"])] = state["buf"]
                return ack()
            return bytes([0xC1])

        client = DirectClient(FakeTransport(handler))
        self.assertEqual(client.init_flash()[3], 0x16)
        client.write(0x4000, b"hello am32")
        self.assertEqual(client.read(0x4000, 10), b"hello am32")


class TestHex(unittest.TestCase):
    def test_parse(self):
        # :04 4000 00 DEADBEEF checksum
        rec = bytes([4, 0x40, 0x00, 0x00, 0xDE, 0xAD, 0xBE, 0xEF])
        line = ":" + rec.hex().upper() + f"{(-sum(rec)) & 0xFF:02X}"
        img = parse_intel_hex(line + "\n:00000001FF\n")
        self.assertEqual(img[0x4000], 0xDE)
        self.assertEqual(img[0x4003], 0xEF)


def hex_record(address, data):
    rec = bytes([len(data), address >> 8, address & 0xFF, 0x00]) + data
    return ":" + rec.hex().upper() + f"{(-sum(rec)) & 0xFF:02X}"


class TestFlashSegments(unittest.TestCase):
    def test_app_plus_file_name_record_flashes(self):
        # Bench 2026-12-26: STM32C5 app.hex (app at 0x4000 +
        # 32-byte .file_name at 0xDFE0) was merged into one image
        # ending 0xE000 and rejected "past file-name/EEPROM area
        # 0xDFE0" before any write. Segments must flash separately,
        # gap untouched, EEPROM untouched.
        import os
        import tempfile
        app = bytes(range(256)) * 2
        name = b"STM32C5" + bytes(25)
        lines = [hex_record(0x4000 + i, app[i:i + 16])
                 for i in range(0, len(app), 16)]
        lines += [hex_record(0xDFE0 + i, name[i:i + 16])
                  for i in range(0, 32, 16)]
        lines.append(":00000001FF")
        with tempfile.NamedTemporaryFile(
                "w", suffix=".hex", delete=False) as f:
            f.write("\n".join(lines))
            path = f.name
        try:
            segments = load_firmware_segments(path)
        finally:
            os.unlink(path)
        self.assertEqual([(s, len(d)) for s, d in segments],
                         [(0x4000, 512), (0xDFE0, 32)])

        esc = FakeEsc()
        esc.flash[0xE000:0xE010] = b"SETTINGSKEEPME!!"
        client = FourWayClient(FakeTransport(
            lambda data: esc.handle_4way(data)))
        client.init_flash(0)
        layout = esc_mod.read_devinfo(client)
        progress = []
        esc_mod.flash_segments(
            client, segments, layout, verify=True,
            progress=lambda d, t: progress.append((d, t)))
        self.assertEqual(bytes(esc.flash[0x4000:0x4200]), app)
        self.assertEqual(bytes(esc.flash[0xDFE0:0xE000]), name)
        # Gap between app and file-name record not written.
        self.assertEqual(bytes(esc.flash[0x4200:0xDFE0]),
                         b"\xFF" * (0xDFE0 - 0x4200))
        self.assertEqual(bytes(esc.flash[0xE000:0xE010]),
                         b"SETTINGSKEEPME!!")
        self.assertEqual(progress[-1], (544, 544))

    def test_segment_safety_checks(self):
        esc = FakeEsc()
        client = FourWayClient(FakeTransport(
            lambda data: esc.handle_4way(data)))
        client.init_flash(0)
        layout = esc_mod.read_devinfo(client)
        # Into EEPROM/settings: refused.
        with self.assertRaises(esc_mod.EscError):
            esc_mod.flash_segments(client, [(0xDFE0, bytes(64))], layout)
        # Contiguous image straddling file-name area: refused.
        with self.assertRaises(esc_mod.EscError):
            esc_mod.flash_firmware(client, 0x4000, bytes(0xA000), layout)
        # Below app start (bootloader): refused.
        with self.assertRaises(esc_mod.EscError):
            esc_mod.flash_segments(client, [(0x3F00, bytes(16))], layout)




class RecordingClient:
    """Records writes; serves reads from a sparse dict."""

    def __init__(self, devinfo_raw=None):
        self.writes = []
        self.mem = {}
        self.devinfo_raw = devinfo_raw

    def write(self, address, data):
        self.writes.append((address, bytes(data)))
        self.mem.setdefault("_chunks", []).append((address, bytes(data)))

    def read(self, address, length):
        if address == esc_mod.MAGIC_DEVINFO:
            if self.devinfo_raw is None:
                raise Exception("no devinfo")
            return (self.devinfo_raw + bytes(64))[:length]
        # reconstruct from recorded chunks (protocol addressing)
        out = bytearray([0xFF] * length)
        for addr, data in self.mem.get("_chunks", []):
            # chunk covers protocol addr..addr+len/4; byte offset
            # of this read start inside the chunk:
            off = (address - addr) * 4
            for i, b in enumerate(data):
                pos = i - off
                if 0 <= pos < length:
                    out[pos] = b
        return bytes(out)


class TestMcxa153(unittest.TestCase):
    """FRDM-MCXA153: signature 0x1806, 128K, EEPROM 0x1C000, shift 2."""

    def test_parse_device_info_1806_both_forms(self):
        info = esc_mod.parse_device_info(
            bytes([0x34, 0x37, 0x31, 0x12, 0x18, 0x06, 0x06, 0x03, 0x30]))
        self.assertEqual(info["signature"], 0x1806)
        self.assertEqual(info["pin_code"], 0x12)
        info = esc_mod.parse_device_info(bytes([0x06, 0x18, 0x12, 0x04]))
        self.assertEqual(info["signature"], 0x1806)

    def test_layout_fallback_by_signature(self):
        layout = esc_mod.read_devinfo(RecordingClient(), 0x1806)
        self.assertEqual(layout["eeprom_start"], 0x1C000)
        self.assertEqual(layout["filename_start"], 0x1BFE0)
        self.assertEqual(layout["firmware_start"], 0x4000)
        self.assertEqual(layout["address_shift"], 2)
        self.assertEqual(layout["flash_size"], 128 * 1024)
        # Unknown signature keeps the 64K default.
        layout = esc_mod.read_devinfo(RecordingClient(), 0x1506)
        self.assertEqual(layout["eeprom_start"], 0xE000)

    def test_write_region_shifted_chunk_addresses(self):
        client = RecordingClient()
        esc_mod.write_region(client, 0x7000, bytes(192), address_shift=2)
        # 128 + 64 byte chunks; protocol address advances 32, not 128.
        self.assertEqual([(a, len(d)) for a, d in client.writes],
                         [(0x7000, 128), (0x7020, 64)])

    def test_flash_segments_shifted(self):
        layout = esc_mod.layout_for_signature(0x1806)
        client = RecordingClient()
        app = bytes(range(256)) * 2
        name = b"FRDM_A153" + bytes(23)
        esc_mod.flash_segments(
            client, [(0x1000, app), (0x6FF8, name)], layout,
            verify=False)
        self.assertEqual(
            [(a, len(d)) for a, d in client.writes],
            [(0x1000, 128), (0x1020, 128), (0x1040, 128),
             (0x1060, 128), (0x6FF8, 32)])
        # Real (unshifted) filename address must be refused.
        with self.assertRaises(esc_mod.EscError):
            esc_mod.flash_segments(
                RecordingClient(), [(0x1BFE0, name)], layout)

    def test_hex_segments_converted_by_shift(self):
        import os
        import tempfile
        app = bytes(range(64))
        name = b"FRDM_A153" + bytes(23)
        # hex_record only encodes 16-bit addresses; 0x1BFE0 needs
        # an extended linear address record.
        lines = []
        def rec(addr, data):
            return hex_record(addr & 0xFFFF, data)
        lines += [rec(0x4000 + i, app[i:i + 16])
                  for i in range(0, len(app), 16)]
        ela = bytes([2, 0, 0, 4, 0, 1])
        lines.append(":" + ela.hex().upper()
                     + f"{(-sum(ela)) & 0xFF:02X}")
        lines += [rec(0xBFE0 + i, name[i:i + 16])
                  for i in range(0, 32, 16)]
        lines.append(":00000001FF")
        with tempfile.NamedTemporaryFile(
                "w", suffix=".hex", delete=False) as f:
            f.write("\n".join(lines))
            path = f.name
        try:
            segments = load_firmware_segments(path, address_shift=2)
        finally:
            os.unlink(path)
        self.assertEqual([(s, len(d)) for s, d in segments],
                         [(0x1000, 64), (0x6FF8, 32)])


if __name__ == "__main__":
    unittest.main()


class TestReconnectRecovery(unittest.TestCase):
    def test_msp_recovers_after_4way_exit(self):
        # FC stuck in 4-way passthrough: ignores MSP until INTERFACE_EXIT.
        state = {"in_4way": True}

        def handler(data):
            # Exact spec frame: param_len 1 + dummy 0x00. A
            # param_len-0 frame means 256 params to a real FC and
            # the exit never executes (bench 2026-12-26).
            if data == bytes.fromhex("2f340000010046d2"):
                state["in_4way"] = False
                return b""
            if state["in_4way"]:
                return b""
            if data.startswith(b"$M<"):
                cmd = data[4]
                if cmd == 1:
                    return msp_reply(cmd, bytes([0, 1, 46]))
                if cmd == 2:
                    return msp_reply(cmd, b"BTFL")
                if cmd == 3:
                    return msp_reply(cmd, bytes([4, 5, 0]))
                if cmd == 4:
                    return msp_reply(cmd, b"TEST" + bytes(8))
                if cmd == 245:
                    return msp_reply(cmd, bytes([4]))
            return b""

        info = MspClient(FakeTransport(handler)).handshake(passthrough_delay=0)
        self.assertEqual(info["esc_count"], 4)

    def test_transport_close_idempotent_and_permission_hint(self):
        import types
        from unittest import mock
        from universal_ui.transport import SerialTransport

        fake_ser = mock.Mock()
        fake_serial = types.SimpleNamespace(
            Serial=mock.Mock(return_value=fake_ser))
        with mock.patch.dict(sys.modules, {"serial": fake_serial}):
            t = SerialTransport("COM17", 115200)
            t.close()
            t.close()  # second close must not raise / re-close
        fake_ser.close.assert_called_once()

        fake_serial.Serial = mock.Mock(
            side_effect=PermissionError(13, "Access is denied"))
        with mock.patch.dict(sys.modules, {"serial": fake_serial}):
            with self.assertRaises(RuntimeError) as ctx:
                SerialTransport("COM17", 115200)
        self.assertIn("COM17", str(ctx.exception))


class TestInitFlashScan(unittest.TestCase):
    def test_scan_finds_channel0_when_preferred_wrong(self):
        # Bench 2026-12-26: GUI showed ESC 1 but sent channel 1;
        # board on motor output 1 answers channel 0 only -> ACK_D.
        esc = FakeEsc()
        t = FakeTransport(lambda data: esc.handle_4way(data))
        client = FourWayClient(t)
        idx, data = esc_mod.init_flash_scan(client, preferred=1, count=4,
                                            wait_seconds=0)
        self.assertEqual(idx, 0)
        self.assertEqual(esc_mod.parse_device_info(data)["signature"], 0x1506)

    def test_scan_all_fail_raises_with_hint(self):
        t = FakeTransport(lambda data: fourway_reply(0x37, 0, b"", ack=0x0F))
        client = FourWayClient(t)
        with self.assertRaises(esc_mod.EscError) as ctx:
            esc_mod.init_flash_scan(client, preferred=0, count=2,
                                    wait_seconds=0)
        self.assertIn("no ESC answered", str(ctx.exception))

    def test_scan_no_interface_set_mode_and_waits_for_power_cycle(self):
        # Bench 2026-12-26: every probe ACK_D in [0.0s] and the
        # power-cycle prompt scrolled away under one log line per
        # probe; official configurator found the STM32C5 board.
        # Official sequence never sends cmd_InterfaceSetMode --
        # match it exactly (autodetect), and keep wait-probe
        # logging quiet so the prompt stays visible.
        esc = FakeEsc()
        t = FakeTransport(lambda data: esc.handle_4way(data))
        client = FourWayClient(t)
        idx, _data = esc_mod.init_flash_scan(client, preferred=0, count=1,
                                             wait_seconds=0)
        self.assertEqual(idx, 0)
        mode_frames = [f for f in t.sent if len(f) > 5 and f[1] == 0x3F]
        self.assertEqual(mode_frames, [])

        calls = {"n": 0}

        class LateEsc:
            def init_flash(self, idx):
                calls["n"] += 1
                if calls["n"] < 4:  # first attempt + 2 wait attempts
                    raise Exception("4-way cmd 0x37 failed: "
                                    "ACK_D_GENERAL_ERROR (0x0F)")
                return bytes([0x06, 0x15, 0x0F, 0x04])

        logs = []
        idx, data = esc_mod.init_flash_scan(
            LateEsc(), preferred=0, count=1, log=logs.append,
            wait_seconds=5)
        self.assertEqual(idx, 0)
        self.assertEqual(esc_mod.parse_device_info(data)["pin_code"], 0x0F)
        self.assertTrue(any("power-cycle the ESC now" in m for m in logs))
        # Wait probes must not flood: first failure + prompt +
        # answered only, no per-probe "no answer" lines.
        self.assertEqual(
            len([m for m in logs if "no answer" in m]), 1)

    def test_wait_probe_cadence_dense_and_varying(self):
        # Bench 2026-12-26: fixed 250 ms sleep + ~40 ms probe
        # (~290 ms period) ACK_D'd every probe at 40-45 ms through
        # a power-cycle during the wait, after one earlier success
        # at the same cadence; official configurator still found
        # the board. ~290 ms is near-commensurate with the STM32C5
        # bootloader's ~302 ms idle loop (300 ms RX timeout +
        # autojump sampling), so bursts phase-lock instead of
        # sweeping, and a 3 s window gets only ~10 bursts. Wait
        # probing must be dense and varying; each probe waits for
        # the FC's ACK_D, so density cannot queue frames.
        from unittest import mock
        calls = {"n": 0}

        class LateEsc:
            def init_flash(self, idx):
                calls["n"] += 1
                if calls["n"] < 10:
                    raise Exception("ACK_D_GENERAL_ERROR (0x0F)")
                return bytes([0x06, 0x15, 0x0F, 0x04])

        sleeps = []
        with mock.patch.object(esc_mod.time, "sleep",
                               side_effect=sleeps.append):
            idx, _ = esc_mod.init_flash_scan(
                LateEsc(), preferred=0, count=1, wait_seconds=30)
        self.assertEqual(idx, 0)
        self.assertTrue(sleeps)
        self.assertTrue(all(s < 0.25 for s in sleeps))
        self.assertGreater(len(set(sleeps)), 1)

    def test_scan_aborts_on_disconnect(self):
        # Bench 2026-12-26: Disconnect during scan closed the port;
        # remaining channels reported NoneType reset_input_buffer.
        class DeadClient:
            def init_flash(self, idx):
                raise ConnectionError("disconnected: serial port was closed")
        with self.assertRaises(esc_mod.EscError) as ctx:
            esc_mod.init_flash_scan(DeadClient(), preferred=0, count=4)
        self.assertIn("disconnected", str(ctx.exception))
        self.assertNotIn("no ESC answered", str(ctx.exception))

    def test_closed_transport_raises_clean_error(self):
        import types
        from unittest import mock
        from universal_ui.transport import SerialTransport, TransportClosed
        fake_serial = types.SimpleNamespace(
            Serial=mock.Mock(return_value=mock.Mock()))
        with mock.patch.dict(sys.modules, {"serial": fake_serial}):
            t = SerialTransport("COM17", 115200)
            t.close()
            for op in (lambda: t.reset_input(),
                       lambda: t.write(b"x"),
                       lambda: t.read(1, 0.1)):
                with self.assertRaises(TransportClosed):
                    op()


    def test_wait_probes_preferred_before_other_channels(self):
        # Bench 2026-12-26: scanning all channels with 2 s retries
        # queued probe frames in the FC; signature bursts lagged
        # seconds behind and missed the STM32C5 3 s bootloader
        # window even power-cycling during the wait. Wait must
        # probe only the preferred channel, single attempt each,
        # and scan other channels only after the wait.
        probed = []

        class CountingEsc:
            def init_flash(self, idx):
                probed.append(idx)
                if len(probed) < 4:
                    raise Exception("ACK_D_GENERAL_ERROR (0x0F)")
                return bytes([0x06, 0x15, 0x0F, 0x04])

        idx, _ = esc_mod.init_flash_scan(
            CountingEsc(), preferred=0, count=4, wait_seconds=5)
        self.assertEqual(idx, 0)
        self.assertEqual(probed, [0, 0, 0, 0])


class TestInitFlashTiming(unittest.TestCase):
    def test_late_reply_accepted_on_retry(self):
        # Bench 2026-12-26: FC answer arrived after the attempt
        # timeout; reset_input() before the retry discarded it, so
        # every channel reported "no response" while the official
        # configurator (no flush, cmd+address check) found the ESC.
        esc = FakeEsc()
        state = {"writes": 0}

        class LateTransport(FakeTransport):
            def write(self, data):
                self.sent.append(bytes(data))
                state["writes"] += 1
                if state["writes"] == 2:
                    # Reply to attempt 1 lands only now, after the
                    # retry frame was sent; attempt 2's own reply
                    # follows it in the same buffer.
                    self.rx += esc.handle_4way(data)
                    self.rx += esc.handle_4way(data)

        t = LateTransport(lambda data: b"")
        client = FourWayClient(t)
        data = client.init_flash(0, timeout=0.05, retries=1)
        self.assertEqual(esc_mod.parse_device_info(data)["signature"], 0x1506)
        self.assertEqual(state["writes"], 2)

    def test_stale_address_reply_discarded(self):
        esc = FakeEsc()

        def handler(data):
            # Stale reply for another address, then the real one.
            return (fourway_reply(0x3A, 0x9999, b"stale!") +
                    esc.handle_4way(data))

        client = FourWayClient(FakeTransport(handler))
        data = client.read(0x23, 64)
        self.assertEqual(data[:4], struct.pack("<I", esc_mod.DEVINFO_MAGIC1))

    def test_passthrough_delay_after_set_4way(self):
        # Official configurator waits 2 s after MSP_SET_PASSTHROUGH
        # before the first 4-way frame.
        from unittest import mock
        from universal_ui import msp as msp_mod

        def handler(data):
            cmd = data[4]
            if cmd == 1:
                return msp_reply(cmd, bytes([0, 1, 46]))
            if cmd == 2:
                return msp_reply(cmd, b"BTFL")
            if cmd == 3:
                return msp_reply(cmd, bytes([4, 5, 0]))
            if cmd == 4:
                return msp_reply(cmd, b"TEST" + bytes(8))
            if cmd == 245:
                return msp_reply(cmd, bytes([4]))
            return b""

        with mock.patch.object(msp_mod.time, "sleep") as sleep:
            info = MspClient(FakeTransport(handler)).handshake()
        self.assertEqual(info["esc_count"], 4)
        sleep.assert_called_once_with(2.0)


from universal_ui import settings as settings_mod


def sample_settings():
    buf = bytearray([0xFF] * 192)
    buf[0] = 1            # boot byte
    buf[1] = 4            # layout revision
    buf[2] = 13           # bootloader revision
    buf[3], buf[4] = 2, 22
    for key, raw in settings_mod.DEFAULT_RAW.items():
        buf[settings_mod.LAYOUT[key][0]] = raw
    buf[0x30:0xB0] = settings_mod.rtttl_to_melody(
        "Tune:d=4,o=5,b=120:c,e,g")
    buf[0xB0:0xC0] = bytes(range(16))  # CAN block
    return bytes(buf)


class TestSettings(unittest.TestCase):
    def test_specs_cover_all_official_fields(self):
        specs = settings_mod.field_specs(4, (2, 22))
        keys = {s.key for s in specs}
        official = set(settings_mod.LAYOUT) - set(settings_mod.HEADER_KEYS) \
            - {"STARTUP_MELODY", "CAN_SETTINGS"}
        self.assertEqual(keys, official)

    def test_version_gating(self):
        old = {s.key for s in settings_mod.field_specs(2, (2, 17))}
        self.assertNotIn("MAX_RAMP", old)
        self.assertNotIn("DEMAG_COMPENSATION", old)
        self.assertNotIn("BRAKE_ON_ZERO_THROTTLE", old)
        new = {s.key for s in settings_mod.field_specs(4, (2, 22))}
        self.assertIn("DEMAG_COMPENSATION", new)

    def test_parse_sanitize_and_display(self):
        buf = bytearray(sample_settings())
        buf[settings_mod.LAYOUT["SINE_MODE_RANGE"][0]] = 99
        buf[settings_mod.LAYOUT["TEMPERATURE_LIMIT"][0]] = 200
        values = settings_mod.parse_settings(bytes(buf))
        self.assertEqual(values["SINE_MODE_RANGE"], 5)
        self.assertEqual(values["TEMPERATURE_LIMIT"], 255)
        self.assertEqual(values["LAYOUT_REVISION"], 4)
        specs = {s.key: s for s in settings_mod.field_specs(4, (2, 22))}
        kv = specs["MOTOR_KV"]
        self.assertEqual(kv.to_display(49), 1980)
        self.assertEqual(kv.to_raw(1980), 49)
        timing = specs["TIMING_ADVANCE"]
        # Display value is real degrees: raw 26 = 15, raw 27 =
        # 15.9375 (exact 0.9375 step, not rounded to 15.94).
        self.assertEqual(timing.to_display(26), 15)
        self.assertEqual(timing.format_display(15), "15 °")
        self.assertEqual(timing.format_value(timing.to_display(27)),
                         "15.9375")
        self.assertEqual(timing.to_raw(15.9375), 27)
        servo = specs["SERVO_LOW_THRESHOLD"]
        self.assertEqual(servo.to_display(125), 1000)
        self.assertEqual(servo.to_raw(1000), 125)

    def test_decimal_fields_faithful_display(self):
        # Every field whose real value has decimals must display
        # and round-trip at its exact resolution.
        specs = {s.key: s for s in settings_mod.field_specs(4, (2, 22))}
        cases = [
            # key, raw, editor text (fixed), summary text
            ("MAX_RAMP", 160, "16.0", "16 % duty cycle per ms"),
            ("MAX_RAMP", 161, "16.1", "16.1 % duty cycle per ms"),
            ("MINIMUM_DUTY_CYCLE", 1, "0.5", "0.5 %"),
            ("LOW_VOLTAGE_THRESHOLD", 55, "3.05", "3.05 V per cell"),
            ("LOW_VOLTAGE_THRESHOLD", 50, "3.00", "3 V per cell"),
            ("ABSOLUTE_VOLTAGE_CUTOFF", 11, "5.5", "5.5 V"),
            ("ACTIVE_BRAKE_POWER", 5, "2.5", "2.5 % duty cycle"),
            ("TIMING_ADVANCE", 27, "15.9375", "15.9375 °"),
        ]
        for key, raw, editor, summary in cases:
            spec = specs[key]
            display = spec.to_display(raw)
            self.assertEqual(spec.format_value(display, fixed=True),
                             editor, key)
            self.assertEqual(spec.format_display(display), summary, key)
            self.assertEqual(spec.to_raw(display), raw, key)
            self.assertAlmostEqual(
                spec.step, spec.to_display(raw + 1) - display, msg=key)

    def test_encode_only_changed_preserves_can_and_header(self):
        original = sample_settings()
        out = settings_mod.encode_settings(
            original, {"MOTOR_DIRECTION": 1, "MOTOR_KV": 50})
        self.assertEqual(out[settings_mod.LAYOUT["MOTOR_DIRECTION"][0]], 1)
        self.assertEqual(out[0xB0:0xC0], bytes(range(16)))
        self.assertEqual(out[:5], original[:5])
        diff = [i for i in range(192) if out[i] != original[i]]
        self.assertEqual(diff, sorted([
            settings_mod.LAYOUT["MOTOR_DIRECTION"][0],
            settings_mod.LAYOUT["MOTOR_KV"][0]]))

    def test_rtttl_known_vector_and_roundtrip(self):
        # bluejay-rtttl-parse README example, first bytes.
        data = settings_mod.rtttl_to_melody(
            "Back to the Future:d=16,o=5,b=200:4g.,p,4c.,p,2f#.,p,g.")
        self.assertEqual(list(data[:12]),
                         [0, 200, 5, 16, 255, 35, 98, 35, 75, 0, 235, 61])
        tune = "Tune:d=4,o=5,b=120:c,e,g,c6"
        back = settings_mod.melody_to_rtttl(
            settings_mod.rtttl_to_melody(tune))
        self.assertIn("b=120", back)
        self.assertIn("c", back)
        # Re-encoding the decoded text yields the same melody bytes.
        self.assertEqual(settings_mod.rtttl_to_melody(back),
                         settings_mod.rtttl_to_melody(tune))

    def test_tune_clear_and_errors(self):
        self.assertEqual(settings_mod.rtttl_to_melody(""),
                         bytes([0xFF]) * 128)
        self.assertEqual(
            settings_mod.melody_to_rtttl(bytes([0xFF]) * 128), "")
        with self.assertRaises(settings_mod.SettingsError):
            settings_mod.rtttl_to_melody("not a tune")
        with self.assertRaises(settings_mod.SettingsError):
            settings_mod.rtttl_to_melody(
                "Long:d=32,o=5,b=25:" + ",".join(["c"] * 200))

    def test_write_settings_verify_excludes_bootloader_rev(self):
        esc = FakeEsc()
        esc.flash[0xE000:0xE000 + 192] = sample_settings()
        transport = FakeTransport(esc.handle_4way)
        client = FourWayClient(transport, lambda m: None)
        client.init_flash(0)
        layout = esc_mod.read_devinfo(client)
        new = settings_mod.encode_settings(
            sample_settings(), {"MOTOR_DIRECTION": 1})
        # Simulate STM32C5 bootloader overwriting byte 2 on write.
        orig_write = esc.handle_4way

        def handle(frame):
            reply = orig_write(frame)
            if frame[1] == 0x3B:
                esc.flash[0xE002] = 99
            return reply

        transport.handler = handle
        back = esc_mod.write_settings(client, new, layout=layout)
        self.assertEqual(back[2], 99)
        self.assertEqual(
            esc.flash[0xE000 + settings_mod.LAYOUT["MOTOR_DIRECTION"][0]], 1)


class FakeMotorFc:
    """Betaflight FC in MSP mode with motor test endpoints."""

    def __init__(self, armed=False, telemetry=True):
        self.armed = armed
        self.telemetry = telemetry
        self.set_motor_payloads = []
        self.requests = []

    def handler(self, data):
        assert data.startswith(b"$M<"), data.hex()
        cmd, size = data[4], data[3]
        payload = data[5:5 + size]
        self.requests.append(cmd)
        if cmd == 1:    # MSP_API_VERSION
            return msp_reply(cmd, bytes([0, 1, 46]))
        if cmd == 101:  # MSP_STATUS
            flags = 1 if self.armed else 0
            return msp_reply(cmd, struct.pack("<HHHIBH",
                                              100, 0, 0xFF, flags, 0, 12))
        if cmd == 104:  # MSP_MOTOR
            values = [1000] * 8
            if self.set_motor_payloads:
                values = list(struct.unpack(
                    "<8H", self.set_motor_payloads[-1]))
            return msp_reply(cmd, struct.pack("<8H", *values))
        if cmd == 110:  # MSP_ANALOG: 16.8V, 250mAh, rssi, 1.23A, 16.80V
            return msp_reply(cmd, struct.pack("<BHHhH", 168, 250, 900,
                                              123, 1680))
        if cmd == 131:  # MSP_MOTOR_CONFIG
            return msp_reply(cmd, struct.pack("<HHHBBBB", 1070, 2000,
                                              1000, 4, 14, 1, 0))
        if cmd == 139:  # MSP_MOTOR_TELEMETRY
            if not self.telemetry:
                body = bytes([0, cmd])
                chk = body[0] ^ body[1]
                return b"$M!" + body + bytes([chk])
            out = bytes([4])
            for i in range(4):
                out += struct.pack("<IHBHHH", 12000 + i, 25, 40,
                                   1680, 150, 250)
            return msp_reply(cmd, out)
        if cmd == 214:  # MSP_SET_MOTOR
            self.set_motor_payloads.append(payload)
            return msp_reply(cmd, b"")
        return b""


class TestMotors(unittest.TestCase):
    def test_set_motor_payload_clamps_and_pads(self):
        payload = motors_mod.build_set_motor_payload([900, 1500, 2500])
        self.assertEqual(struct.unpack("<8H", payload),
                         (1000, 1500, 2000, 1000, 1000, 1000, 1000, 1000))

    def test_parse_config_status_telemetry_analog(self):
        cfg = motors_mod.parse_motor_config(
            struct.pack("<HHHBBBB", 1070, 2000, 1000, 4, 14, 1, 0))
        self.assertEqual(cfg["motor_count"], 4)
        self.assertEqual(cfg["min_throttle"], 1070)
        self.assertTrue(cfg["dshot_telemetry"])
        status = motors_mod.parse_status(
            struct.pack("<HHHIBH", 100, 0, 0xFF, 1, 0, 12))
        self.assertTrue(status["armed"])
        self.assertEqual(status["cpu_load"], 12)
        telemetry = motors_mod.parse_motor_telemetry(
            bytes([2]) + struct.pack("<IHBHHH", 12000, 25, 40, 1680,
                                     150, 250)
            + struct.pack("<IHBHHH", 0, 10000, 0, 0, 0, 0))
        self.assertEqual(telemetry[0]["rpm"], 12000)
        self.assertEqual(telemetry[0]["invalid_percent"], 0.25)
        self.assertEqual(telemetry[1]["invalid_percent"], 100.0)
        analog = motors_mod.parse_analog(
            struct.pack("<BHHhH", 168, 250, 900, 123, 1680))
        self.assertEqual(analog["voltage"], 16.8)
        self.assertEqual(analog["current"], 1.23)

    def test_safety_switch_gates_values_and_stop_sends(self):
        fc = FakeMotorFc()
        session = motors_mod.MotorSession(
            MspClient(FakeTransport(fc.handler)), 4)
        # Safety off: sliders cannot raise values, tick sends nothing.
        self.assertFalse(session.set_value(0, 1500))
        self.assertFalse(session.set_master(1500))
        session.tick()
        self.assertEqual(fc.set_motor_payloads, [])
        self.assertEqual(session.telemetry[0]["rpm"], 12000)
        self.assertEqual(session.battery["voltage"], 16.8)
        # Safety on: values go out on tick, master sets all motors.
        self.assertTrue(session.set_safety(True))
        self.assertTrue(session.set_master(1300))
        session.tick()
        self.assertEqual(struct.unpack("<8H", fc.set_motor_payloads[-1]),
                         (1300, 1300, 1300, 1300, 1000, 1000, 1000, 1000))
        self.assertEqual(session.outputs[:4], [1300] * 4)
        # Safety off: immediate stop frame, values reset.
        session.set_safety(False)
        self.assertEqual(struct.unpack("<8H", fc.set_motor_payloads[-1]),
                         (1000,) * 8)
        self.assertEqual(session.values, [1000] * 8)

    def test_armed_forces_safety_off_and_refuses_enable(self):
        fc = FakeMotorFc()
        session = motors_mod.MotorSession(
            MspClient(FakeTransport(fc.handler)), 4)
        session.set_safety(True)
        session.set_value(0, 1800)
        fc.armed = True
        session.tick()
        self.assertFalse(session.safety)
        self.assertEqual(session.values, [1000] * 8)
        # No raised value was sent in the armed tick.
        for payload in fc.set_motor_payloads:
            self.assertEqual(struct.unpack("<8H", payload)[0], 1000)
        self.assertFalse(session.set_safety(True))

    def test_telemetry_unsupported_tolerated_once(self):
        fc = FakeMotorFc(telemetry=False)
        session = motors_mod.MotorSession(
            MspClient(FakeTransport(fc.handler)), 4)
        session.tick()
        session.tick()
        self.assertEqual(session.telemetry, [])
        self.assertEqual(fc.requests.count(139), 1)

    def test_passthrough_msp_roundtrip_for_motor_mode(self):
        # Connect enters passthrough; Motors tab exits to MSP and can
        # re-enter passthrough afterwards on the same transport.
        esc = FakeEsc()
        fc = FakeMotorFc()
        state = {"4way": False}

        def handler(data):
            if data.startswith(b"$M<"):
                cmd = data[4]
                if cmd == 2:
                    return msp_reply(cmd, b"BTFL")
                if cmd == 3:
                    return msp_reply(cmd, bytes([4, 5, 0]))
                if cmd == 4:
                    return msp_reply(cmd, b"TEST" + bytes(8))
                if cmd == 245:
                    state["4way"] = True
                    return msp_reply(cmd, bytes([4]))
                return fc.handler(data)
            if data == bytes.fromhex("2f340000010046d2"):
                state["4way"] = False
                return fourway_reply(0x34, 0, b"\x00")
            if state["4way"]:
                return esc.handle_4way(data)
            return b""

        transport = FakeTransport(handler)
        msp = MspClient(transport)
        info = msp.handshake(passthrough_delay=0)
        self.assertEqual(info["esc_count"], 4)
        self.assertTrue(state["4way"])
        msp.exit_passthrough(settle_delay=0)
        self.assertFalse(state["4way"])
        self.assertIn(bytes.fromhex("2f340000010046d2"), transport.sent)
        session = motors_mod.MotorSession(msp, 4)
        session.set_safety(True)
        session.set_value(1, 1200)
        session.tick()
        self.assertEqual(struct.unpack("<8H", fc.set_motor_payloads[-1])[1],
                         1200)
        session.set_safety(False)
        self.assertEqual(msp.enter_passthrough(passthrough_delay=0), 4)
        self.assertTrue(state["4way"])
