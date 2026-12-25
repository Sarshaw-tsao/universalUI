"""Intel HEX / raw binary firmware loading (offline, local files only)."""


class HexError(Exception):
    pass


def parse_intel_hex(text: str) -> dict:
    """Return {address: byte} sparse image."""
    image = {}
    base = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise HexError(f"line {lineno}: not an Intel HEX record")
        try:
            raw = bytes.fromhex(line[1:])
        except ValueError:
            raise HexError(f"line {lineno}: bad hex")
        if len(raw) < 5 or (sum(raw) & 0xFF) != 0:
            raise HexError(f"line {lineno}: checksum/length error")
        count, addr, rectype = raw[0], (raw[1] << 8) | raw[2], raw[3]
        data = raw[4:4 + count]
        if rectype == 0x00:
            for i, b in enumerate(data):
                image[base + addr + i] = b
        elif rectype == 0x01:
            break
        elif rectype == 0x04:
            base = ((data[0] << 8) | data[1]) << 16
        elif rectype == 0x02:
            base = ((data[0] << 8) | data[1]) << 4
        # other record types (start address etc.) ignored
    if not image:
        raise HexError("empty HEX image")
    return image


def load_firmware(path: str, bin_base: int = 0x4000):
    """Return (start_address, bytes) contiguous image, gaps filled 0xFF.

    .hex/.ihx parsed as Intel HEX; anything else treated as raw binary
    loaded at bin_base (AM32 app start on the 64K layout).
    """
    with open(path, "rb") as f:
        raw = f.read()
    if path.lower().endswith((".hex", ".ihx")):
        image = parse_intel_hex(raw.decode("ascii", "strict"))
        start, end = min(image), max(image)
        # Strip a flash base like 0x08000000 down to the relative offset
        # the bootloader protocol addresses (16-bit SET_ADDRESS).
        if start >= 0x08000000:
            start -= 0x08000000
            end -= 0x08000000
            image = {a - 0x08000000: b for a, b in image.items()}
        data = bytes(image.get(a, 0xFF) for a in range(start, end + 1))
        return start, data
    if not raw:
        raise HexError("empty firmware file")
    return bin_base, raw
