"""Ed25519 signed-app trailer recognition and verification.

Syncs with the AM32 bootloader Ed25519 v1 format (bootloader
commit 12b08c0a, tools/sign_app.py). universalUI only *verifies*:
signing stays offline with tools/sign_app.py and the private key
never enters this configurator (transport-only, no secret).

Trailer layout (128 bytes, little-endian), appended to the app bin:
  0   4s  magic "AP32"
  4   u16 format_version = 1
  6   u16 hw_id          (0xA153 = FRDM-MCXA153 / MCXA153VFM)
  8   u32 fw_version     (monotonic; anti-rollback basis)
  12  u32 image_len      (app length without trailer)
  16  32B sha256(app)
  48  64B Ed25519 signature over the first 48 trailer bytes
  112 16B reserved       (byte 0 = key_id, rest zero)

Signature enforcement is OFF by default (KKo decision
2026-12-31: encryption research results not used for now; the
A153 bootloader defaults BL_ED25519_VERIFY=0, unsigned apps
start). Code is retained: set ENFORCE_SIGNATURE=True here and
BL_ED25519_VERIFY=1 in the bootloader to re-enable warnings /
CLI refusal. Explicit verify-firmware still checks on request.

Pure stdlib (RFC 8032 math, verify only), same as sign_app.py.
GPL-3.0-or-later, same as AM32. Signing/locking a consumer
product may interact with GPLv3 section 6; legal review before
production use.
"""

import hashlib
import struct

MAGIC = b"AP32"
TRAILER_LEN = 128
HEADER_LEN = 48
FORMAT_VERSION = 1

# Default OFF: no signature warning/refusal in GUI or CLI flash.
ENFORCE_SIGNATURE = False

# Bootloader signature -> expected trailer hw_id, for bootloaders
# that can verify Ed25519. FRDM-MCXA153: signature 0x1806.
SIGNATURE_HW_ID = {
    0x1806: 0xA153,
}

# Public key embedded in the current A153 bootloader
# (bootloader/bl_pubkey.h). DEV KEY: bring-up only; production
# must regenerate the keypair and update both sides. Callers can
# override with --pubkey-header/--pubkey-hex (CLI).
DEV_PUBKEY = bytes.fromhex(
    "026b8b609782b8630b8fb02f69d1506e88372561955bdc125d5308de2e97c892")


# --- Ed25519 verify (RFC 8032 reference math) ---
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * _I % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BY = 4 * pow(5, _P - 2, _P) % _P
_B = (_xrecover(_BY), _BY)


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    t = _D * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P
    y3 = (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P
    return x3, y3


def _scalarmult(P, e):
    if e == 0:
        return (0, 1)
    Q = _scalarmult(P, e // 2)
    Q = _edwards(Q, Q)
    if e & 1:
        Q = _edwards(Q, P)
    return Q


def _decodeint(s):
    return int.from_bytes(s, "little")


def _decodepoint(s):
    y = _decodeint(s) & ((1 << 255) - 1)
    sign = s[31] >> 7
    x = _xrecover(y)
    if x & 1 != sign:
        x = _P - x
    return (x, y)


def ed_verify(pub, msg, sig):
    """RFC 8032 Ed25519 verification. Returns True/False."""
    if len(pub) != 32 or len(sig) != 64:
        return False
    try:
        R = _decodepoint(sig[:32])
        A = _decodepoint(pub)
    except Exception:
        return False
    S = _decodeint(sig[32:])
    if S >= _L:
        return False
    k = int.from_bytes(
        hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _L
    return _scalarmult(_B, S) == _edwards(R, _scalarmult(A, k))


def read_pubkey_header(path):
    """32-byte public key from a bl_pubkey.h-style C header."""
    text = open(path).read()
    body = text.split("{", 1)[1].split("}", 1)[0]
    vals = [int(t.strip(), 16)
            for t in body.replace("\n", " ").split(",") if t.strip()]
    if len(vals) != 32:
        raise ValueError(
            f"pubkey header {path}: expected 32 bytes, got {len(vals)}")
    return bytes(vals)


def parse_trailer(trailer: bytes):
    """Parse a 128-byte trailer, or None if the magic is absent."""
    if len(trailer) != TRAILER_LEN or trailer[:4] != MAGIC:
        return None
    _magic, fmt, hw_id, fw_version, image_len = struct.unpack(
        "<4sHHII", trailer[:16])
    return {
        "format_version": fmt,
        "hw_id": hw_id,
        "fw_version": fw_version,
        "image_len": image_len,
        "sha256": trailer[16:48],
        "signature": trailer[48:112],
        "key_id": trailer[112],
        "reserved": trailer[113:],
        "header": trailer[:HEADER_LEN],
    }


def inspect_signed_image(data: bytes, pubkey: bytes = DEV_PUBKEY,
                         expected_hw_id=None) -> dict:
    """Inspect a flat app image (app bin, optionally + trailer).

    Returns a report dict:
      status: "signed" (trailer present, sha256 + signature OK),
              "invalid" (trailer magic present but a check failed),
              "unsigned" (no trailer magic at the end)
      reason: human-readable detail
      trailer: parse_trailer dict or None
      warnings: list of strings (hw_id mismatch etc.)
    """
    report = {"status": "unsigned", "reason": "no AP32 trailer",
              "trailer": None, "warnings": []}
    if len(data) <= TRAILER_LEN:
        report["reason"] = "image too short for a trailer"
        return report
    trailer = parse_trailer(data[-TRAILER_LEN:])
    if trailer is None:
        return report
    report["trailer"] = trailer
    report["status"] = "invalid"
    if trailer["format_version"] != FORMAT_VERSION:
        report["reason"] = (f"bad format_version "
                            f"{trailer['format_version']}")
        return report
    if trailer["image_len"] != len(data) - TRAILER_LEN:
        report["reason"] = (
            f"image_len {trailer['image_len']} != "
            f"{len(data) - TRAILER_LEN} (trailer not at image end?)")
        return report
    app = data[:trailer["image_len"]]
    if hashlib.sha256(app).digest() != trailer["sha256"]:
        report["reason"] = "sha256 mismatch (app modified after signing?)"
        return report
    if not ed_verify(pubkey, trailer["header"], trailer["signature"]):
        report["reason"] = ("Ed25519 signature mismatch "
                            "(wrong key or tampered trailer)")
        return report
    report["status"] = "signed"
    report["reason"] = (
        f"hw_id=0x{trailer['hw_id']:04X} "
        f"fw_version={trailer['fw_version']} "
        f"image_len={trailer['image_len']} key_id={trailer['key_id']}")
    if (expected_hw_id is not None
            and trailer["hw_id"] != expected_hw_id):
        report["warnings"].append(
            f"trailer hw_id 0x{trailer['hw_id']:04X} != expected "
            f"0x{expected_hw_id:04X}; bootloader will refuse to jump")
    if any(trailer["reserved"]):
        report["warnings"].append("trailer reserved bytes non-zero")
    return report


def app_image_from_segments(segments, layout) -> bytes:
    """Reconstruct the flat app image from flash segments.

    Segments carry protocol addresses; the app area is
    firmware_start..filename_start in real addresses. The
    file-name record segment (>= filename_start) is not part of
    the signed image and is excluded. Gaps are filled 0xFF, as
    erased flash reads; a signed bin is one contiguous segment,
    so gaps only appear for sparse hex inputs.
    """
    shift = layout["address_shift"]
    fw_start = layout["firmware_start"]
    filename_start = layout["filename_start"]
    pieces = []
    for start, data in segments:
        real_start = start << shift
        if real_start >= filename_start:
            continue
        pieces.append((real_start, data))
    if not pieces:
        return b""
    end = max(s + len(d) for s, d in pieces)
    image = bytearray([0xFF] * max(0, end - fw_start))
    for real_start, data in pieces:
        off = real_start - fw_start
        if off < 0:
            continue
        image[off:off + len(data)] = data
    return bytes(image)


def inspect_segments(segments, layout, signature=None,
                     pubkey: bytes = DEV_PUBKEY) -> dict:
    """inspect_signed_image over flash segments + target warnings.

    Only when ENFORCE_SIGNATURE is on and the target bootloader
    verifies Ed25519 (signature in SIGNATURE_HW_ID) does an
    unsigned/invalid image warn that the app will not start.
    Default off: status is reported, nothing is blocked.
    """
    expected_hw_id = SIGNATURE_HW_ID.get(signature)
    image = app_image_from_segments(segments, layout)
    report = inspect_signed_image(image, pubkey, expected_hw_id)
    report["expected_hw_id"] = expected_hw_id
    report["requires_signature"] = (ENFORCE_SIGNATURE
                                    and expected_hw_id is not None)
    if report["requires_signature"] and report["status"] != "signed":
        report["warnings"].append(
            f"WARNING: signature 0x{signature:04X} bootloader "
            f"verifies Ed25519 (hw_id 0x{expected_hw_id:04X}); this "
            f"image is {report['status']} ({report['reason']}) and "
            "the app will NOT start after flashing -- the ESC "
            "stays in the bootloader. Sign offline with "
            "tools/sign_app.py, or flash anyway only for recovery/"
            "bring-up with verification disabled in the bootloader.")
    elif report["status"] == "signed" and expected_hw_id is None:
        report["warnings"].append(
            "signed image (AP32 trailer) flashed to a bootloader "
            "with no known Ed25519 check; trailer bytes are inert "
            "app-area data there")
    return report


def format_report(report) -> str:
    """One-line summary for log/dialog use."""
    line = f"Ed25519: {report['status']} ({report['reason']})"
    for warning in report["warnings"]:
        line += f"\n{warning}"
    return line
