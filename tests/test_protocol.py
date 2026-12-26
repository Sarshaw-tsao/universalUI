"""Protocol tests with a simulated FC (MSP + 4-way) and ESC bootloader.
No hardware needed: python -m unittest discover -s tests
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from universal_ui import esc as esc_mod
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


if __name__ == "__main__":
    unittest.main()


class TestReconnectRecovery(unittest.TestCase):
    def test_msp_recovers_after_4way_exit(self):
        # FC stuck in 4-way passthrough: ignores MSP until INTERFACE_EXIT.
        state = {"in_4way": True}

        def handler(data):
            if data[:2] == bytes([0x2F, 0x34]):  # INTERFACE_EXIT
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
