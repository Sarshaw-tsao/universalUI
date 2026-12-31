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
    "flash_size": 64 * 1024,
}

# Layouts keyed by bootloader signature, used when the devinfo
# struct cannot be read. FRDM-MCXA153 (2026-12-30): 128K flash,
# app at 0x4000, file-name record 0x1BFE0, EEPROM/settings
# 0x1C000, ADDRESS_SHIFT 2 (protocol address = real >> 2, so the
# 16-bit SET_ADDRESS field reaches past 64K).
KNOWN_LAYOUTS = {
    0x1806: {
        "firmware_start": 0x4000,
        "filename_start": 0x1BFE0,
        "eeprom_start": 0x1C000,
        "tune_start": 0x1C030,
        "address_shift": 2,
        "flash_size": 128 * 1024,
    },
}


def layout_for_signature(signature):
    """Known layout for a signature, or the 64K default."""
    known = KNOWN_LAYOUTS.get(signature)
    if known is not None:
        return dict(known,
                    source=f"known-signature-0x{signature:04X}")
    return dict(DEFAULT_LAYOUT, source="default-64k")


class EscError(Exception):
    pass


def parse_device_info(data: bytes) -> dict:
    """Parse deviceInfo in either wire form.

    Direct BootInit (and the devinfo struct) carry the full
    9-byte form: '4','7','1',pin,flash_code,0x06,0x06,
    protocol_version,0x30 -- signature is flash_code<<8|0x06.

    The FC 4-way cmd_DeviceInitFlash reply does NOT relay that
    form. Betaflight condenses it to 4 bytes (official AM32
    configurator Flash.getInfo: signature = params[1]<<8 |
    params[0], input = params[2], interfaceMode = params[3]).
    Bench 2026-12-26, STM32C5 bootloader: reply 06 15 0f 04 =
    signature 0x1506, pin 0x0F (PA15), interface mode 4
    (imARM_BLB). Rejecting it as "not AM32/BLHeli" was a
    parser bug: the ESC had answered correctly.
    """
    if len(data) >= 8 and data[:3] == b"471":
        return {
            "pin_code": data[3],
            "flash_size_code": data[4],
            "signature": (data[4] << 8) | data[5],
            "protocol_version": data[7],
            "interface_mode": None,
            "raw": data.hex(),
        }
    if len(data) == 4:
        return {
            "pin_code": data[2],
            "flash_size_code": data[1],
            "signature": (data[1] << 8) | data[0],
            "protocol_version": None,
            "interface_mode": data[3],
            "raw": data.hex(),
        }
    raise EscError(f"not an AM32/BLHeli deviceInfo: {data.hex()}")


def read_devinfo(client, signature=None) -> dict:
    """Read the devinfo struct via magic address 0x23 (protocol v3+).

    Falls back to the known layout for `signature` (e.g. 0x1806
    FRDM-MCXA153 128K/EEPROM 0x1C000), else the 64K default, if
    the bootloader is older or devinfo cannot be read. Without
    the signature an FRDM-MCXA153 would silently get the 64K
    layout and settings/flashing would target 0xE000.
    """
    fallback = layout_for_signature(signature)
    try:
        raw = client.read(MAGIC_DEVINFO, 64)
    except Exception:
        return dict(fallback,
                    source=f"{fallback['source']} (devinfo read failed)")
    if len(raw) < 27:
        return dict(fallback, source=f"{fallback['source']} (short devinfo)")
    magic1, magic2 = struct.unpack_from("<II", raw, 0)
    if magic1 != DEVINFO_MAGIC1 or magic2 != DEVINFO_MAGIC2:
        return dict(fallback,
                    source=f"{fallback['source']} (magic mismatch)")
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
    known = KNOWN_LAYOUTS.get(info["signature"])
    if known is not None:
        info["flash_size"] = known["flash_size"]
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


def read_settings(client, length: int = 192) -> bytes:
    """Raw EEPROM/settings block (192 bytes: settings + tune + CAN)."""
    return read_region(client, MAGIC_EEPROM, length)


def write_settings(client, data: bytes, progress=None, layout=None,
                   verify: bool = True, log=lambda m: None):
    """Write the settings block at the layout EEPROM address.

    Official configurator writeSettings: InitFlash, write the whole
    192-byte block, read it back (its compare is commented out; we
    verify). Byte 2 (BOOT_LOADER_REVISION) is excluded from the
    compare: some bootloaders (STM32C5) overwrite it with their own
    version on every EEPROM write. Returns the readback bytes.
    """
    if layout is None:
        layout = read_devinfo(client)
    base = layout["eeprom_start"] >> layout["address_shift"]
    data = bytes(data[:192])
    write_region(client, base, data, progress,
                 address_shift=layout["address_shift"])
    if not verify:
        return data
    back = read_region(client, base, len(data))
    for i, (a, b) in enumerate(zip(back, data)):
        if a != b and i != 2:
            raise EscError(
                f"settings verify mismatch at byte {i}: "
                f"wrote 0x{b:02X} read 0x{a:02X}")
    if len(back) > 2 and back[2] != data[2]:
        log(f"note: bootloader set BOOT_LOADER_REVISION byte to "
            f"{back[2]} (was {data[2]})")
    log("settings verify OK")
    return back


def write_region(client, address: int, data: bytes, progress=None,
                 chunk_size: int = 128, address_shift: int = 0):
    """Write data in chunk_size pieces at a protocol address.

    128-byte chunks match the MCXA program page. With
    address_shift (FRDM-MCXA153: 2) the protocol address is
    real >> shift, so each 128-byte chunk advances the protocol
    address by 128 >> shift = 32, not by 128 -- advancing by the
    byte count would land every chunk after the first 4x too far
    (settings chunk 2 at EEPROM+512 instead of EEPROM+128).
    """
    # Alignment (2026-12-31 A153 reflash stuck at real 0x6090):
    # chunks taken straight from the segment start need not be
    # page/sector aligned (0x6090 => chunks at ...0x5F90,
    # 0x6010, 0x6090), so no chunk ever starts at a sector
    # boundary and the bootloader's erase-on-sector-start
    # never fires. First flash onto blank flash works; reflash
    # programs over old data and verify fails at the first
    # changed chunk. Pad the start down to a 128-byte page
    # boundary with 0xFF (segment at 0x4010 -> first chunk at
    # 0x4000, which is also the sector start, so erase fires;
    # the file-name record at 0x1BFE0 is already page-aligned,
    # no pad, its sector is not erased) and split chunks at
    # 8K sector boundaries so every spanned sector gets a
    # chunk starting exactly at its first address.
    real_start = address << address_shift
    pad = real_start % chunk_size
    # Only pad when it lands exactly on a sector start (the
    # erase trigger). Padding the file-name record at 0x1BFE0
    # down to 0x1BF80 would program 0xFF over app tail bytes
    # and fail bootloader verify.
    if pad and (real_start - pad) % 0x2000 == 0:
        data = b"\xff" * pad + data
        address -= pad >> address_shift
        real_start -= pad
    done = 0
    sector_retries = {}
    while done < len(data):
        real = real_start + done
        room = chunk_size - (real % chunk_size)
        sector_room = 0x2000 - (real % 0x2000)
        n = min(chunk_size, room, sector_room, len(data) - done)
        chunk = data[done:done + n]
        addr = address + (done >> address_shift)
        try:
            client.write(addr, chunk)
        except Exception as e:
            # A153 bench 2026-12-31: DeviceWrite (0x3B) returns
            # ACK_D_GENERAL_ERROR (0x0F) during app flash. That
            # ACK is generated by the FC when the ESC bootloader
            # does not ACK PROG_FLASH inside its ~40 ms window
            # (sector erase + program overruns it) -- the data
            # may still have landed. Read the chunk back: if it
            # matches, the write succeeded and flashing must
            # continue instead of aborting the whole flash.
            # Only re-raise when readback proves it did not land.
            try:
                back = read_region(client, addr, len(chunk))
            except Exception:
                back = None
            if back != chunk:
                # Bench 2026-12-31 round 2: aligned chunks, write
                # failed at real 0x6080 (second chunk of sector
                # 0x6000), green ACK latch, readback mismatch.
                # The sector-start chunk apparently did not leave
                # the sector erased (erase missed/timed out on
                # the FC retry path), so programming over old
                # data fails verify. Recover by rewinding to the
                # sector start within this data and rewriting the
                # sector: the sector-start chunk re-triggers the
                # bootloader erase, then chunks rewrite in order.
                # Max 2 rewinds per sector, then report as before.
                sector = real // 0x2000
                sector_start_done = sector * 0x2000 - real_start
                if (0 <= sector_start_done <= done
                        and sector_retries.get(sector, 0) < 2):
                    sector_retries[sector] = \
                        sector_retries.get(sector, 0) + 1
                    done = sector_start_done
                    continue
                raise EscError(
                    f"write failed at protocol address 0x{addr:X} "
                    f"(real 0x{addr << address_shift:X}), "
                    f"{len(chunk)} bytes: {e}; readback "
                    f"{'unreadable' if back is None else 'mismatch'} "
                    "-- ESC bootloader did not program this chunk "
                    "(check LED pattern during write)") from e
        done += len(chunk)
        if progress:
            progress(done, len(data))


def flash_segments(client, segments, layout: dict,
                   progress=None, verify: bool = True, log=lambda m: None):
    """Flash sparse firmware segments with region safety checks.

    AM32 app hex carries the app plus a separate 32-byte file-name
    record at filename_start..eeprom_start (0xDFE0..0xE000 on the
    64K layout). That record is part of the firmware image and must
    be written -- the official configurator writes it, and the
    bootloader identifies the app by it. Bench 2026-12-26: merging
    app+file-name into one contiguous image ending at 0xE000 was
    rejected by the old check ("firmware ends 0xE000, past
    file-name/EEPROM area 0xDFE0"), so flashing never started.

    Rules per segment: never below firmware_start (bootloader),
    never at/after eeprom_start (settings), and a segment may not
    straddle filename_start -- app code ends at or before it, the
    file-name record starts at or after it. Gaps between segments
    are not written. Addresses are protocol addresses (already
    shifted if the layout uses address_shift).
    """
    shift = layout["address_shift"]
    # Safety checks in real flash addresses: segment starts are
    # protocol addresses (real >> shift) but lengths are bytes,
    # so start+len mixes units when shift != 0 -- the 32-byte
    # file-name record at protocol 0x6FF8 (real 0x1BFE0) would
    # "end" at 0x7018, past EEPROM protocol 0x7000, and be
    # refused. Convert the start back to real, then add bytes.
    fw_start = layout["firmware_start"]
    filename_start = layout["filename_start"]
    eeprom_start = layout["eeprom_start"]
    segments = sorted(segments)
    if not segments:
        raise EscError("no firmware segments to flash")
    total = 0
    for start, data in segments:
        real_start = start << shift
        end = real_start + len(data)
        if not data:
            raise EscError(f"empty firmware segment at 0x{real_start:X}")
        if real_start < fw_start:
            raise EscError(f"firmware starts 0x{real_start:X}, below app "
                           f"start 0x{fw_start:X} (would overwrite "
                           "bootloader)")
        if end > eeprom_start:
            raise EscError(f"firmware ends 0x{end:X}, past EEPROM/settings "
                           f"area 0x{eeprom_start:X}")
        if real_start < filename_start < end:
            raise EscError(f"firmware segment 0x{real_start:X}..0x{end:X} "
                           f"straddles file-name area 0x{filename_start:X}; "
                           "app and file-name record must be separate "
                           "segments (use the .hex, not a merged .bin)")
        total += len(data)
    done = 0
    for start, data in segments:
        real_start = start << shift
        kind = ("file-name record" if real_start >= filename_start
                else "firmware")
        log(f"flashing {kind}: {len(data)} bytes at "
            f"0x{real_start:X}..0x{real_start + len(data):X}")
        base = done

        def _prog(d, _t, base=base):
            if progress:
                progress(base + d, total)

        write_region(client, start, data, _prog, address_shift=shift)
        done += len(data)
    if verify:
        log("verifying...")
        for start, data in segments:
            back = read_region(client, start, len(data))
            if back != data:
                for i, (a, b) in enumerate(zip(back, data)):
                    if a != b:
                        raise EscError(
                            f"verify mismatch at 0x{(start << shift) + i:X}: "
                            f"wrote 0x{b:02X} read 0x{a:02X}")
                raise EscError("verify length mismatch")
        log("verify OK")


def flash_firmware(client, start: int, data: bytes, layout: dict,
                   progress=None, verify: bool = True, log=lambda m: None):
    """Flash one contiguous firmware image (see flash_segments)."""
    flash_segments(client, [(start, data)], layout,
                   progress=progress, verify=verify, log=log)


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

    Match the official configurator's wire sequence exactly: it
    never sends cmd_InterfaceSetMode, it just sends InitFlash and
    lets Betaflight autodetect. An earlier universalUI version
    pinned imARM_BLB first on a SimonK-probe hypothesis; the
    official tool finds the STM32C5 board on this FC without it,
    so the extra frame is removed -- known-good sequence beats
    hypothesis (bench 2026-12-26: every probe ACK_D in [0.0s],
    official configurator found the same board).

    Order matters for bootloaders with a short entry window
    (STM32C5: auto-jumps to the app 3 s after power-up without a
    session). Probe the preferred channel, then keep probing only
    it while telling the user to power-cycle the ESC now; scan
    the other channels only after the wait, for the wrong-channel
    case.

    Wait-probe cadence (bench 2026-12-26, after one successful
    read at this cadence the same board then ACK_D'd every probe
    at 40-45 ms through a power-cycle during the wait, while the
    official configurator still found it): a fixed 250 ms sleep
    after a ~40 ms probe repeats every ~290 ms, near-commensurate
    with the STM32C5 bootloader's idle main-loop cycle (~300 ms
    pre-session RX timeout + autojump sampling, which can eat
    burst bytes while it samples). Near-equal periods phase-lock:
    bursts keep arriving at the same point of the bootloader loop
    instead of sweeping it, and a 3 s window only gets ~10
    bursts. Each probe here waits for the FC's full ACK_D reply
    before the next is sent, so denser probing cannot queue
    frames in the FC (the earlier backlog failure was sending
    retries before the FC finished probing). Probe back-to-back
    with a short, varying inter-probe delay: ~30 bursts inside a
    3 s window, at continually shifting phase.

    Logging: one line per probe flooded the log (~8 lines/s) and
    scrolled the power-cycle prompt away before the user could
    read it (bench 2026-12-26: "no power-cycle message seen",
    it had scrolled off). Wait probes are silent; a status line
    with the prompt repeats every 5 s. Probe latency is logged
    in ms on the lines that do print: Betaflight's Connect()
    probe (3 BootInit bursts + reply waits) takes ~30 ms, so a
    ~30 ms ACK_D means the FC probed and the ESC was silent,
    while <10 ms would mean the FC rejected without probing.
    Returns (channel_index_0based, deviceInfo_bytes).
    """
    def probe(idx, quiet=False):
        t0 = time.monotonic()
        try:
            data = client.init_flash(idx)
        except ConnectionError as e:
            # Port closed mid-scan (Disconnect): abort immediately
            # instead of reporting every remaining channel as
            # "no answer" with a NoneType error.
            raise EscError(str(e)) from e
        except Exception as e:
            ms = (time.monotonic() - t0) * 1000
            if not quiet:
                log(f"ESC {idx + 1} (channel {idx}): no answer ({e}) "
                    f"[{ms:.0f}ms]")
            return None, e, ms
        ms = (time.monotonic() - t0) * 1000
        log(f"ESC {idx + 1} (channel {idx}): answered [{ms:.0f}ms]")
        return data, None, ms

    data, last, _ms = probe(preferred)
    if data is not None:
        return preferred, data
    if wait_seconds > 0:
        log(f">>> power-cycle the ESC now: probing ESC "
            f"{preferred + 1} (channel {preferred}) for "
            f"{wait_seconds:.0f}s, waiting for its bootloader "
            "window <<<")
        deadline = time.monotonic() + wait_seconds
        next_status = time.monotonic() + 5.0
        # Varying short delays: dense enough for ~30 bursts in a
        # 3 s bootloader window, incommensurate with the
        # bootloader's ~302 ms idle loop so burst phase sweeps
        # instead of locking (see docstring).
        delays = (0.03, 0.07, 0.11, 0.05, 0.09, 0.04, 0.13, 0.06)
        n = 0
        while time.monotonic() < deadline:
            data, last, ms = probe(preferred, quiet=True)
            if data is not None:
                log(f"ESC {preferred + 1} answered after "
                    "power-cycle wait")
                return preferred, data
            now = time.monotonic()
            if now >= next_status and now < deadline:
                log(f">>> still probing ESC {preferred + 1}: "
                    f"power-cycle the ESC now "
                    f"({deadline - now:.0f}s left, last probe "
                    f"{ms:.0f}ms) <<<")
                next_status = now + 5.0
            time.sleep(delays[n % len(delays)])
            n += 1
    others = [i for i in range(max(count, 1)) if i != preferred]
    for idx in others:
        data, last, _ms = probe(idx)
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
