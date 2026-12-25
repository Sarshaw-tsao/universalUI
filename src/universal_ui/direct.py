"""Direct single-wire ESC bootloader client (USB-UART adapter -> ESC
signal wire, 19200 baud, idle high). Same commands the FC's 4-way
interface relays, spoken directly. Verified against AM32 bootloader
main.c and the 2026-12-24 FRDM-MCXA174 bench session.

Commands (CRC = bootloader CRC16, little-endian, see crc.py):
  BootInit: 12x0x00 0x0D 'B' 'L' 'H' 'e' 'l' 'i' 0xF4 0x7D
            -> deviceInfo 9 bytes ending 0x30
  SET_ADDRESS 0xFF 0x00 addr_hi addr_lo crc -> ACK 0x30 / BAD 0xC1
  READ        0x03 len crc -> data crc_lo crc_hi 0x30   (len 0 = 256)
  SET_BUFFER  0xFE 0x00 hi len crc   (no ACK; hi=1 means 256)
  payload     data... crc -> ACK 0x30
  PROG_FLASH  0x01 0x00 crc -> ACK 0x30 (writes buffered payload)
  ERASE_FLASH 0x02 0x00 crc -> ACK 0x30
  RUN         0x00 0x00 0x00 0x00    (start app, no reply)
Magic SET_ADDRESS values: 0x20 EEPROM, 0x21 file name, 0x22 continue,
0x23 devinfo struct.
"""

from .crc import crc16_bootloader

ACK = 0x30
BAD_ACK = 0xC1
BAD_CRC_ACK = 0xC2

BOOTINIT = b"\x00" * 12 + bytes([0x0D]) + b"BLHeli" + bytes([0xF4, 0x7D])


class DirectError(Exception):
    pass


def _with_crc(body: bytes) -> bytes:
    crc = crc16_bootloader(body)
    return body + bytes([crc & 0xFF, crc >> 8])


class DirectClient:
    def __init__(self, transport, log=lambda msg: None):
        self.t = transport
        self.log = log

    def _read_exact(self, n: int, timeout: float) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.t.read(n - len(buf), timeout)
            if not chunk:
                raise TimeoutError(f"direct: wanted {n} bytes, got {len(buf)}")
            buf += chunk
        return bytes(buf)

    def _expect_ack(self, what: str, timeout: float = 3.0):
        b = self._read_exact(1, timeout)[0]
        if b == ACK:
            return
        raise DirectError(f"{what}: bootloader replied 0x{b:02X} "
                          f"({'BAD_ACK' if b == BAD_ACK else 'BAD_CRC' if b == BAD_CRC_ACK else '?'})")

    def init_flash(self, esc: int = 0) -> bytes:
        self.t.reset_input()
        self.t.write(BOOTINIT)
        data = self._read_exact(9, 3.0)
        if data[:3] != b"471" or data[8] != ACK:
            raise DirectError(f"BootInit: unexpected deviceInfo {data.hex()}")
        return data

    def set_address(self, address: int):
        body = bytes([0xFF, 0x00, (address >> 8) & 0xFF, address & 0xFF])
        self.t.reset_input()
        self.t.write(_with_crc(body))
        self._expect_ack("SET_ADDRESS")

    def read(self, address: int, length: int) -> bytes:
        if not 1 <= length <= 256:
            raise ValueError("read length 1..256")
        self.set_address(address)
        self.t.write(_with_crc(bytes([0x03, length & 0xFF])))
        data = self._read_exact(length + 3, 3.0)
        payload, crc_lo, crc_hi, ack = data[:length], data[length], data[length + 1], data[length + 2]
        if ack != ACK:
            raise DirectError(f"READ: trailing byte 0x{ack:02X}, expected ACK")
        if crc16_bootloader(payload) != (crc_lo | (crc_hi << 8)):
            raise DirectError("READ: CRC mismatch")
        return payload

    def write(self, address: int, data: bytes):
        if not 1 <= len(data) <= 256:
            raise ValueError("write length 1..256")
        self.set_address(address)
        # SET_BUFFER (no ACK), then payload+CRC -> ACK, then PROG -> ACK.
        hi = 1 if len(data) == 256 else 0
        self.t.write(_with_crc(bytes([0xFE, 0x00, hi, len(data) & 0xFF])))
        self.t.write(_with_crc(data))
        self._expect_ack("payload")
        self.t.write(_with_crc(bytes([0x01, 0x00])))
        self._expect_ack("PROG_FLASH", timeout=5.0)

    def erase(self, address: int):
        self.set_address(address)
        self.t.write(_with_crc(bytes([0x02, 0x00])))
        self._expect_ack("ERASE_FLASH")

    def run_app(self):
        self.t.write(bytes([0x00, 0x00, 0x00, 0x00]))

    def exit(self):
        self.run_app()
