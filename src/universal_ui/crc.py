"""CRC helpers.

Two different CRC16s are used in this stack, do not mix them up:

* FC <-> PC 4-way frames: CRC-16/XMODEM (poly 0x1021, init 0),
  transmitted big-endian (hi byte first).
* ESC bootloader single-wire commands: CRC-16/MODBUS variant with
  init 0 (poly reflected 0xA001), transmitted little-endian.
  Verified against AM32 bootloader main.c crc16() (2026-12-24 bench).
"""


def crc16_xmodem(data: bytes, crc: int = 0) -> int:
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def crc16_bootloader(data: bytes) -> int:
    """AM32 bootloader crc16(): reflected poly 0xA001, init 0."""
    ret = 0
    for xb in data:
        for _ in range(8):
            if (xb & 0x01) ^ (ret & 0x0001):
                ret = (ret >> 1) ^ 0xA001
            else:
                ret >>= 1
            xb >>= 1
    return ret
