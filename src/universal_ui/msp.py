"""Minimal MSP v1 client, only what ESC passthrough needs.

Frame: '$' 'M' '<' size cmd payload... xor_checksum
Reply: '$' 'M' '>' size cmd payload... xor_checksum
"""

MSP_API_VERSION = 1
MSP_FC_VARIANT = 2
MSP_FC_VERSION = 3
MSP_BOARD_INFO = 4
MSP_BUILD_INFO = 5
MSP_SET_4WAY_IF = 245

import time

from .crc import crc16_xmodem


class MspError(Exception):
    pass


def build_frame(cmd: int, payload: bytes = b"") -> bytes:
    body = bytes([len(payload), cmd]) + payload
    chk = 0
    for b in body:
        chk ^= b
    return b"$M<" + body + bytes([chk])


class MspClient:
    def __init__(self, transport, log=lambda msg: None):
        self.t = transport
        self.log = log

    def request(self, cmd: int, payload: bytes = b"", timeout: float = 2.0) -> bytes:
        self.t.reset_input()
        self.t.write(build_frame(cmd, payload))
        buf = bytearray()
        deadline = time.monotonic() + timeout
        # Read until a complete, checksum-valid reply for cmd arrives.
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MspError(f"MSP cmd {cmd}: no reply (timeout)")
            chunk = self.t.read(64, remaining)
            if not chunk:
                raise MspError(f"MSP cmd {cmd}: no reply (timeout)")
            buf += chunk
            parsed = self._try_parse(buf, cmd)
            if parsed is not None:
                return parsed
            if len(buf) > 4096:
                raise MspError(f"MSP cmd {cmd}: garbage reply {bytes(buf[:32]).hex()}")

    @staticmethod
    def _try_parse(buf: bytearray, want_cmd: int):
        # Find '$M>' or '$M!' (error) header, tolerate leading garbage.
        for i in range(len(buf) - 4):
            if buf[i:i + 2] == b"$M" and buf[i + 2] in (0x3E, 0x21):  # '>' '!'
                size = buf[i + 3]
                cmd = buf[i + 4]
                end = i + 5 + size
                if len(buf) < end + 1:
                    return None  # incomplete, wait for more
                chk = 0
                for b in buf[i + 3:end]:
                    chk ^= b
                if chk != buf[end]:
                    continue  # bad checksum, keep scanning
                if buf[i + 2] == 0x21:
                    raise MspError(f"MSP cmd {cmd}: FC returned error")
                if cmd == want_cmd:
                    return bytes(buf[i + 5:end])
        return None

    def _api_version_with_recovery(self) -> bytes:
        """First MSP request, with retries.

        A timeout here usually means one of: the FC had not settled after
        the port opened, or a previous configurator session left the FC in
        BLHeli 4-way passthrough (MSP frames are then ignored). Retry, and
        between attempts send a 4-way INTERFACE_EXIT frame so a FC stuck in
        passthrough returns to MSP; a FC already in MSP mode ignores the
        non-MSP bytes.
        """
        last = None
        for attempt in range(3):
            try:
                return self.request(MSP_API_VERSION, timeout=1.0)
            except MspError as e:
                last = e
                if attempt == 2:
                    break
                self.log(f"MSP no reply (attempt {attempt + 1}/3); "
                         "sending 4-way exit and retrying...")
                frame = bytes([0x2F, 0x34, 0, 0, 0])  # INTERFACE_EXIT
                crc = crc16_xmodem(frame)
                try:
                    self.t.reset_input()
                    self.t.write(frame + bytes([crc >> 8, crc & 0xFF]))
                except Exception:
                    pass
                time.sleep(0.5)
        raise MspError(
            f"{last}. Check: correct COM port for the FC, FC powered, "
            "no other configurator/serial monitor holding the port; "
            "if it persists, power-cycle the FC and reconnect.")

    def identify(self) -> dict:
        """FC identity over MSP; leaves the link in MSP mode."""
        info = {}
        api = self._api_version_with_recovery()
        if len(api) >= 3:
            info["msp_api"] = f"{api[1]}.{api[2]}"
        variant = self.request(MSP_FC_VARIANT)
        info["fc_variant"] = variant.decode("ascii", "replace")
        ver = self.request(MSP_FC_VERSION)
        if len(ver) >= 3:
            info["fc_version"] = f"{ver[0]}.{ver[1]}.{ver[2]}"
        try:
            board = self.request(MSP_BOARD_INFO)
            info["board"] = board[:4].decode("ascii", "replace")
        except MspError:
            pass
        return info

    def enter_passthrough(self, passthrough_delay: float = 2.0) -> int:
        """MSP -> 4-way ESC passthrough; returns ESC count.

        After this call the serial link speaks 4-way frames, not MSP.
        """
        reply = self.request(MSP_SET_4WAY_IF)
        esc_count = reply[0] if reply else 0
        # Official configurator waits 2 s after MSP_SET_PASSTHROUGH
        # before the first 4-way frame (SerialDevice.vue). The FC
        # reconfigures its motor outputs as the one-wire ESC link in
        # that window; an InitFlash sent immediately can be dropped
        # or half-parsed, after which every channel reports
        # "no response" (bench 2026-12-26). Connect first, then
        # power-cycle the ESC and Read, so this delay does not eat
        # the ESC bootloader window.
        if passthrough_delay > 0:
            time.sleep(passthrough_delay)
        return esc_count

    def exit_passthrough(self, settle_delay: float = 0.5):
        """4-way ESC passthrough -> MSP (for the Motors tab).

        Sends the 4-way INTERFACE_EXIT frame, then verifies the FC
        answers MSP again. Raises MspError if it does not.
        """
        frame = bytes([0x2F, 0x34, 0, 0, 0])  # INTERFACE_EXIT
        crc = crc16_xmodem(frame)
        self.t.reset_input()
        self.t.write(frame + bytes([crc >> 8, crc & 0xFF]))
        if settle_delay > 0:
            time.sleep(settle_delay)
        self.request(MSP_API_VERSION, timeout=1.0)

    def handshake(self, passthrough_delay: float = 2.0) -> dict:
        """Identify the FC, then switch it into 4-way ESC passthrough.

        Returns dict with fc info and esc_count from MSP_SET_4WAY_IF.
        After this call the serial link speaks 4-way frames, not MSP.
        """
        info = self.identify()
        info["esc_count"] = self.enter_passthrough(passthrough_delay)
        self.log(f"FC {info.get('fc_variant')} {info.get('fc_version')} "
                 f"board={info.get('board')} ESC count={info['esc_count']}")
        return info
