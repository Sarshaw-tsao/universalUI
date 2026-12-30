"""Aeroprobing Inc. CLI entry: python -m universal_ui [gui|ports|read|flash|backup|restore]

Examples (Windows):
  python -m universal_ui gui
  python -m universal_ui read  --port COM5 --mode fc --esc 0
  python -m universal_ui flash --port COM5 --mode fc --esc 0 firmware.hex
  python -m universal_ui read  --port COM6 --mode direct
  python -m universal_ui verify-firmware app_signed.bin
"""

import argparse
import sys

from . import ed25519 as ed_mod
from . import esc as esc_mod
from . import settings as settings_mod
from .direct import DirectClient
from .fourway import FourWayClient
from .hexfile import load_firmware_segments
from .msp import MspClient
from .transport import SerialTransport, list_ports


def connect(port, mode):
    if mode == "fc":
        transport = SerialTransport(port, 115200)
        try:
            info = MspClient(transport, print).handshake()
        except Exception:
            transport.close()
            raise
        print(info)
        return FourWayClient(transport, print)
    transport = SerialTransport(port, 19200)
    return DirectClient(transport, print)


def resolve_pubkey(args):
    if getattr(args, "pubkey_hex", None):
        pub = bytes.fromhex(args.pubkey_hex)
        if len(pub) != 32:
            raise SystemExit("--pubkey-hex must be 32 bytes")
        return pub
    if getattr(args, "pubkey_header", None):
        return ed_mod.read_pubkey_header(args.pubkey_header)
    return ed_mod.DEV_PUBKEY


def verify_firmware(args):
    """Offline trailer recognition + Ed25519 verify (no ESC)."""
    pub = resolve_pubkey(args)
    if args.file.lower().endswith((".hex", ".ihx")):
        layout = esc_mod.layout_for_signature(args.signature)
        segments = load_firmware_segments(
            args.file,
            bin_base=layout["firmware_start"] >> layout["address_shift"],
            address_shift=layout["address_shift"])
        report = ed_mod.inspect_segments(
            segments, layout, args.signature, pub)
    else:
        with open(args.file, "rb") as f:
            data = f.read()
        expected = ed_mod.SIGNATURE_HW_ID.get(args.signature)
        report = ed_mod.inspect_signed_image(data, pub, expected)
        report["requires_signature"] = expected is not None
        if report["requires_signature"] and report["status"] != "signed":
            report["warnings"].append(
                "WARNING: target bootloader verifies Ed25519; "
                "this image will NOT start after flashing")
    print(ed_mod.format_report(report))
    return 0 if report["status"] == "signed" else 1


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="aeroprobing-inc",
        description="Aeroprobing Inc. offline ESC configurator")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("gui")
    sub.add_parser("ports")
    for name in ("read", "flash", "backup", "restore", "settings"):
        sp = sub.add_parser(name)
        sp.add_argument("--port", required=True)
        sp.add_argument("--mode", choices=["fc", "direct"], default="fc")
        sp.add_argument("--esc", type=int, default=0)
        if name in ("flash", "restore"):
            sp.add_argument("file")
        if name == "backup":
            sp.add_argument("file")
        if name == "flash":
            sp.add_argument("--allow-unsigned", action="store_true",
                            help="flash even if the target bootloader "
                                 "verifies Ed25519 and the image is "
                                 "unsigned/invalid (app will not start)")
            sp.add_argument("--pubkey-header",
                            help="bl_pubkey.h to verify against "
                                 "(default: embedded DEV key)")
            sp.add_argument("--pubkey-hex",
                            help="32-byte public key hex to verify "
                                 "against (overrides --pubkey-header)")
    vf = sub.add_parser(
        "verify-firmware",
        help="offline Ed25519 trailer check on a signed .bin/.hex")
    vf.add_argument("file")
    vf.add_argument("--signature", type=lambda x: int(x, 0),
                    help="target bootloader signature, e.g. 0x1806 "
                         "(default: infer hw_id check only)")
    vf.add_argument("--pubkey-header")
    vf.add_argument("--pubkey-hex")
    args = p.parse_args(argv)

    if args.cmd == "verify-firmware":
        return verify_firmware(args)

    if args.cmd in (None, "gui"):
        from .app import main as gui_main
        gui_main()
        return 0
    if args.cmd == "ports":
        for dev, desc in list_ports():
            print(dev, desc)
        return 0

    client = connect(args.port, args.mode)
    try:
        data = client.init_flash(args.esc)
        info = esc_mod.parse_device_info(data)
        print("deviceInfo", data.hex(), info)
        layout = esc_mod.read_devinfo(client, info["signature"])
        print("layout", layout)
        print("file name", esc_mod.read_file_name(client))
        if args.cmd == "flash":
            segments = load_firmware_segments(
                args.file,
                bin_base=layout["firmware_start"] >> layout["address_shift"],
                address_shift=layout["address_shift"])
            report = ed_mod.inspect_segments(
                segments, layout, info["signature"],
                resolve_pubkey(args))
            print(ed_mod.format_report(report))
            if (report["requires_signature"]
                    and report["status"] != "signed"
                    and not args.allow_unsigned):
                print("refusing to flash: unsigned/invalid image "
                      "on an Ed25519-verifying bootloader; sign "
                      "offline with tools/sign_app.py or pass "
                      "--allow-unsigned for recovery/bring-up")
                return 1
            esc_mod.flash_segments(
                client, segments, layout,
                progress=lambda d, t: print(f"\r{d}/{t}", end=""),
                verify=True, log=print)
            print("\nflash complete")
        elif args.cmd == "settings":
            buffer = esc_mod.read_settings(client, settings_mod.EEPROM_SIZE)
            values = settings_mod.parse_settings(buffer)
            print(f"firmware v{values.get('MAIN_REVISION', 0)}."
                  f"{values.get('SUB_REVISION', 0):02d} EEPROM layout "
                  f"v{values.get('LAYOUT_REVISION', 0)}")
            specs = settings_mod.field_specs(
                values.get("LAYOUT_REVISION", 0),
                (values.get("MAIN_REVISION", 0),
                 values.get("SUB_REVISION", 0)))
            for spec in specs:
                raw = values.get(spec.key)
                if raw is not None:
                    print(f"{spec.label}: "
                          f"{spec.format_display(spec.to_display(raw))} "
                          f"(raw {raw})")
            tune = settings_mod.melody_to_rtttl(
                values.get("STARTUP_MELODY", bytes(128)))
            print(f"Startup tune: {tune or '(default beeps)'}")
        elif args.cmd == "backup":
            blob = esc_mod.read_settings(client, settings_mod.EEPROM_SIZE)
            with open(args.file, "wb") as f:
                f.write(blob)
            print(f"saved {len(blob)} bytes to {args.file}")
        elif args.cmd == "restore":
            with open(args.file, "rb") as f:
                blob = f.read()
            esc_mod.write_settings(client, blob[:settings_mod.EEPROM_SIZE],
                                   layout=layout, log=print)
            print("settings restored")
    finally:
        try:
            client.exit()
        except Exception:
            pass
        client.t.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
