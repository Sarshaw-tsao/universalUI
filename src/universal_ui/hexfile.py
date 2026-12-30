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


def image_to_segments(image: dict) -> list:
    """Sparse {address: byte} image -> sorted [(start, bytes)] segments.

    AM32 app hex is sparse by design: app code at 0x4000 plus the
    32-byte .file_name record at 0xDFE0 (EEPROM-32), with a large
    unwritten gap between. Merging that into one contiguous image
    (gap filled 0xFF) made the image end at 0xE000, which the flash
    safety check then rejected as "past file-name/EEPROM area"
    (bench 2026-12-26, STM32C5 app.hex) -- and writing the 0xFF gap
    would needlessly erase/program whole pages. Keep segments.
    """
    segments = []
    for addr in sorted(image):
        if segments and addr == segments[-1][0] + len(segments[-1][1]):
            segments[-1][1].append(image[addr])
        else:
            segments.append([addr, bytearray([image[addr]])])
    return [(start, bytes(data)) for start, data in segments]


def load_firmware_segments(path: str, bin_base: int = 0x4000,
                           address_shift: int = 0) -> list:
    """Return [(start_address, bytes)] sparse segments to flash.

    .hex/.ihx parsed as Intel HEX (segments preserved, flash base
    0x08000000 stripped to protocol offsets); anything else treated
    as raw binary loaded at bin_base as a single segment.

    Segment addresses are protocol addresses. With address_shift
    (FRDM-MCXA153: 2) HEX record addresses are real flash
    addresses and are converted (app 0x4000 -> 0x1000, file-name
    record 0x1BFE0 -> 0x6FF8); bin_base must already be a
    protocol address. Without the conversion a 128K hex is
    rejected as past the EEPROM area (0x1BFE0 > 0x7000).
    """
    with open(path, "rb") as f:
        raw = f.read()
    if path.lower().endswith((".hex", ".ihx")):
        image = parse_intel_hex(raw.decode("ascii", "strict"))
        if min(image) >= 0x08000000:
            image = {a - 0x08000000: b for a, b in image.items()}
        segments = image_to_segments(image)
        if address_shift:
            converted = []
            for start, data in segments:
                if start & ((1 << address_shift) - 1):
                    raise HexError(
                        f"segment at 0x{start:X} not aligned to "
                        f"address_shift {address_shift}")
                converted.append((start >> address_shift, data))
            segments = converted
        return segments
    if not raw:
        raise HexError("empty firmware file")
    return [(bin_base, raw)]


def load_firmware(path: str, bin_base: int = 0x4000):
    """Return (start_address, bytes) contiguous image, gaps filled 0xFF.

    Kept for callers that need a flat image; flashing should use
    load_firmware_segments so the file-name record stays separate.
    """
    segments = load_firmware_segments(path, bin_base)
    start = segments[0][0]
    end = segments[-1][0] + len(segments[-1][1])
    data = bytearray([0xFF] * (end - start))
    for seg_start, seg_data in segments:
        data[seg_start - start:seg_start - start + len(seg_data)] = seg_data
    return start, bytes(data)
