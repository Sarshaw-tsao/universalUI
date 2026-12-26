"""High-level ESC operations shared by GUI and CLI.

Works over either transport client (FourWayClient via FC passthrough,
or DirectClient via USB-UART adapter); both expose init_flash/read/write.
"""

import struct
import time

MAGIC_EEPROM = 0x20
MAGIC_FILE_NAME = 0x21
MAGIC_CONTINUE = 0x22
MAGIC_DEVINFO = 0x23

DEVINFO_MAGIC1 = 0x5925E3DA
DEVINFO_MAGIC2 = 0x4EB863D9

# Known layout fallback (AM32 64K native, e.g. signature 0x1506):
DEFAULT_LAYOUT = {
    "firmware_start": 0x4000,
    "filename_start": 0xDFE0,
    "eeprom_start": 0xE000,
    "tune_start": 0xE030,
    "address_shift": 0,
}


class EscError(Exception):
    pass


def parse_device_info(data: bytes) -> dict:
    if len(data) < 8 or data[:3] != b"471":
        raise EscError(f"not an AM32/BLHeli deviceInfo: {data.hex()}")
    return {
        "pin_code": data[3],
        "flash_size_code": data[4],
        "signature": (data[4] << 8) | data[5],
        "protocol_version": data[7],
        "raw": data.hex(),
    }


def read_devinfo(client) -> dict:
    """Read the devinfo struct via magic address 0x23 (protocol v3+).

    Falls back to the 64K default layout if the bootloader is older.
    """
    try:
        raw = client.read(MAGIC_DEVINFO, 64)
    except Exception:
        return dict(DEFAULT_LAYOUT, source="default-64k (devinfo read failed)")
    if len(raw) < 27:
        return dict(DEFAULT_LAYOUT, source="default-64k (short devinfo)")
    magic1, magic2 = struct.unpack_from("<II", raw, 0)
    if magic1 != DEVINFO_MAGIC1 or magic2 != DEVINFO_MAGIC2:
        return dict(DEFAULT_LAYOUT, source="default-64k (magic mismatch)")
    info = parse_device_info(raw[8:17])
    length, shift = raw[17], raw[18]
    fw, filename, eeprom, tune = struct.unpack_from("<HHHH", raw, 19)
    info.update({
        "length": length,
        "address_shift": shift,
        "firmware_start": fw << shift,
        "filename_start": filename << shift,
        "eeprom_start": eeprom << shift,
        "tune_start": tune << shift,
        "source": "devinfo",
    })
    return info


def read_region(client, address: int, length: int, progress=None) -> bytes:
    out = bytearray()
    while len(out) < length:
        chunk = min(256, length - len(out))
        # First chunk at the given (possibly magic) address, then
        # continue magic so we don't need real addresses.
        addr = address if not out else MAGIC_CONTINUE
        out += client.read(addr, chunk)
        if progress:
            progress(len(out), length)
    return bytes(out)


def read_settings(client, length: int = 256) -> bytes:
    """Raw EEPROM/settings backup (structured editing is TODO)."""
    return read_region(client, MAGIC_EEPROM, length)


def write_settings(client, data: bytes, progress=None):
    """Restore raw settings. Writes in 128-byte chunks at EEPROM magic
    for the first chunk; subsequent chunks need real addresses, so the
    caller should pass a client already positioned via layout. Here we
    use devinfo eeprom_start for addressing."""
    layout = read_devinfo(client)
    base = layout["eeprom_start"] >> layout["address_shift"]
    write_region(client, base, data, progress)


def write_region(client, address: int, data: bytes, progress=None,
                 chunk_size: int = 128):
    done = 0
    while done < len(data):
        chunk = data[done:done + chunk_size]
        client.write(address + done, chunk)
        done += len(chunk)
        if progress:
            progress(done, len(data))


def flash_firmware(client, start: int, data: bytes, layout: dict,
                   progress=None, verify: bool = True, log=lambda m: None):
    """Flash app firmware with region safety checks.

    Refuses to write below firmware_start (bootloader) or into the
    file-name/EEPROM area. Addresses here are protocol addresses
    (already shifted if the layout uses address_shift).
    """
    shift = layout["address_shift"]
    fw_start = layout["firmware_start"] >> shift
    limit = layout["filename_start"] >> shift
    if start < fw_start:
        raise EscError(f"firmware starts 0x{start:X}, below app start "
                       f"0x{fw_start:X} (would overwrite bootloader)")
    if start + len(data) > limit:
        raise EscError(f"firmware ends 0x{start + len(data):X}, past "
                       f"file-name/EEPROM area 0x{limit:X}")
    log(f"flashing {len(data)} bytes at 0x{start:X}..0x{start + len(data):X}")
    write_region(client, start, data, progress)
    if verify:
        log("verifying...")
        back = read_region(client, start, len(data))
        if back != data:
            for i, (a, b) in enumerate(zip(back, data)):
                if a != b:
                    raise EscError(f"verify mismatch at 0x{start + i:X}: "
                                   f"wrote 0x{b:02X} read 0x{a:02X}")
            raise EscError("verify length mismatch")
        log("verify OK")


def read_file_name(client) -> str:
    raw = client.read(MAGIC_FILE_NAME, 32)
    raw = raw.split(b"\x00")[0].rstrip(b"\xff")
    return raw.decode("ascii", "replace").strip()


def init_flash_scan(client, preferred: int, count: int, log=lambda m: None,
                    wait_seconds: float = 30.0):
    """InitFlash on the preferred channel, waiting for a power-cycle.

    ESC numbering trap (bench 2026-12-26): configurators label ESCs
    1..N but the 4-way channel param is 0-based, so a board wired to
    motor output 1 answers on channel 0. Selecting the wrong channel
    gives ACK_D_GENERAL_ERROR (0x0F) from the FC, indistinguishable
    from an unpowered ESC.

    Order matters for bootloaders with a short entry window
    (STM32C5: auto-jumps to the app 3 s after power-up without a
    session). Scanning every channel first, with retries, queues
    probe frames in the FC and delays the signature bursts on the
    ESC wire seconds behind the PC requests, so a power-cycle
    during the wait still missed the window (bench 2026-12-26:
    all channels ACK_D even power-cycling during the wait, while
    the official configurator -- fresh connect, probe immediately
    after power-cycle -- found it). So: probe the preferred
    channel once, then keep probing only it (single attempt, FC
    finishes each probe before the next is sent, no queue) while
    telling the user to power-cycle the ESC now; scan the other
    channels only after the wait, for the wrong-channel case.
    Each probe logs its latency so the FC probe cadence is
    visible in the log. Returns (channel_index_0based,
    deviceInfo_bytes).
    """
    # Pin Betaflight to imARM_BLB so InitFlash does not burn the
    # bootloader window on SimonK/STK probing first (AM32-only tool).
    set_mode = getattr(client, "set_interface_mode_arm", None)
    if set_mode is not None:
        set_mode()

    def probe(idx):
        t0 = time.monotonic()
        try:
            data = client.init_flash(idx)
        except ConnectionError as e:
            # Port closed mid-scan (Disconnect): abort immediately
            # instead of reporting every remaining channel as
            # "no answer" with a NoneType error.
            raise EscError(str(e)) from e
        except Exception as e:
            log(f"ESC {idx + 1} (channel {idx}): no answer ({e}) "
                f"[{time.monotonic() - t0:.1f}s]")
            return None, e
        log(f"ESC {idx + 1} (channel {idx}): answered "
            f"[{time.monotonic() - t0:.1f}s]")
        return data, None

    data, last = probe(preferred)
    if data is not None:
        return preferred, data
    if wait_seconds > 0:
        log(f"no ESC in bootloader; probing ESC {preferred + 1} "
            f"(channel {preferred}) for {wait_seconds:.0f}s -- "
            "power-cycle the ESC now")
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            data, last = probe(preferred)
            if data is not None:
                log(f"ESC {preferred + 1} answered after "
                    "power-cycle wait")
                return preferred, data
            time.sleep(0.1)
    others = [i for i in range(max(count, 1)) if i != preferred]
    for idx in others:
        data, last = probe(idx)
        if data is not None:
            log(f"ESC found on channel {idx} (ESC {idx + 1}), "
                f"not channel {preferred}")
            return idx, data
    raise EscError(
        f"no ESC answered InitFlash on any of {len(others) + 1} "
        f"channel(s); last error: {last}. Check ESC power "
        "(battery), signal wire to a motor output, and that the "
        "ESC is in its bootloader window (power-cycle the ESC "
        "during the wait after Read).")
