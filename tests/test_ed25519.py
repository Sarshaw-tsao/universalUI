"""Ed25519 trailer recognition/verify tests (no hardware).

Fixture: app signed offline with tools/sign_app.py build_trailer,
seed bytes(range(32)), hw_id 0xA153, fw_version 7, key_id 3.
universalUI is verify-only; no private key lives in this repo --
the fixture pubkey below is a test key, not the bootloader DEV key.
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from universal_ui import ed25519 as ed
from universal_ui import esc as esc_mod

TEST_PUBKEY = bytes.fromhex(
    "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8")
SIGNED = bytes.fromhex(
    "0080002054455354415050000102030405060708090a0b0c0d0e0f1011121314"
    "15161718191a1b1c1d1e1f202122232425262728292a2b2c2d2e2f3031323334"
    "35363738393a3b3c3d3e3f41503332010053a1070000004b0000006caacac9a9"
    "5f71f0f76b6818df2c61401214a6c659079f392eee0135a05e150e5076b62c69"
    "160fab5d3fdba6641c9da30c8e57d123e4e5bc127a05516f3037e82c581ccca2"
    "1422d77914067856e2b2b6da91a76f61b7d28aa132dce442928a000300000000"
    "0000000000000000000000")
APP = SIGNED[:-ed.TRAILER_LEN]


class TestTrailer(unittest.TestCase):
    def test_signed_image_verifies(self):
        r = ed.inspect_signed_image(SIGNED, TEST_PUBKEY, 0xA153)
        self.assertEqual(r["status"], "signed")
        self.assertEqual(r["trailer"]["hw_id"], 0xA153)
        self.assertEqual(r["trailer"]["fw_version"], 7)
        self.assertEqual(r["trailer"]["key_id"], 3)
        self.assertEqual(r["warnings"], [])

    def test_unsigned_image(self):
        r = ed.inspect_signed_image(APP + bytes(200), TEST_PUBKEY)
        self.assertEqual(r["status"], "unsigned")
        self.assertIsNone(r["trailer"])

    def test_tampered_app_is_invalid(self):
        bad = bytearray(SIGNED)
        bad[10] ^= 0xFF
        r = ed.inspect_signed_image(bytes(bad), TEST_PUBKEY)
        self.assertEqual(r["status"], "invalid")
        self.assertIn("sha256", r["reason"])

    def test_wrong_pubkey_is_invalid(self):
        r = ed.inspect_signed_image(SIGNED, ed.DEV_PUBKEY)
        self.assertEqual(r["status"], "invalid")
        self.assertIn("signature", r["reason"])

    def test_hw_id_mismatch_warns(self):
        r = ed.inspect_signed_image(SIGNED, TEST_PUBKEY, 0xA174)
        self.assertEqual(r["status"], "signed")
        self.assertTrue(any("hw_id" in w for w in r["warnings"]))

    def test_image_len_mismatch_is_invalid(self):
        r = ed.inspect_signed_image(SIGNED + b"\x00", TEST_PUBKEY)
        # Trailer no longer at the end: magic not found there.
        self.assertEqual(r["status"], "unsigned")
        bad = bytearray(SIGNED)
        struct.pack_into("<I", bad, len(APP) + 12, len(APP) + 4)
        r = ed.inspect_signed_image(bytes(bad), TEST_PUBKEY)
        self.assertEqual(r["status"], "invalid")
        self.assertIn("image_len", r["reason"])

    def test_rfc8032_vector(self):
        # RFC 8032 TEST 1: empty message.
        pub = bytes.fromhex(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertTrue(ed.ed_verify(pub, b"", sig))
        self.assertFalse(ed.ed_verify(pub, b"x", sig))


class TestSegments(unittest.TestCase):
    def setUp(self):
        self.layout = esc_mod.layout_for_signature(0x1806)
        self.shift = self.layout["address_shift"]
        self.base = self.layout["firmware_start"] >> self.shift

    def test_signed_segments_a153(self):
        name = b"FRDM_A153" + bytes(23)
        segments = [(self.base, SIGNED),
                    (self.layout["filename_start"] >> self.shift, name)]
        r = ed.inspect_segments(segments, self.layout, 0x1806,
                                TEST_PUBKEY)
        self.assertEqual(r["status"], "signed")
        # Enforcement default OFF (2026-12-31): nothing required.
        self.assertFalse(r["requires_signature"])
        self.assertEqual(r["warnings"], [])

    def test_unsigned_segments_no_warning_by_default(self):
        segments = [(self.base, APP + bytes(200))]
        r = ed.inspect_segments(segments, self.layout, 0x1806,
                                TEST_PUBKEY)
        self.assertEqual(r["status"], "unsigned")
        self.assertFalse(r["requires_signature"])
        self.assertEqual(r["warnings"], [])

    def test_unsigned_segments_warn_when_enforced(self):
        segments = [(self.base, APP + bytes(200))]
        old = ed.ENFORCE_SIGNATURE
        ed.ENFORCE_SIGNATURE = True
        try:
            r = ed.inspect_segments(segments, self.layout, 0x1806,
                                    TEST_PUBKEY)
        finally:
            ed.ENFORCE_SIGNATURE = old
        self.assertTrue(r["requires_signature"])
        self.assertTrue(any("will NOT start" in w
                            for w in r["warnings"]))

    def test_signed_on_unknown_signature_notes_inert(self):
        layout = esc_mod.layout_for_signature(0x1506)
        segments = [(0x4000, SIGNED)]
        r = ed.inspect_segments(segments, layout, 0x1506, TEST_PUBKEY)
        self.assertEqual(r["status"], "signed")
        self.assertFalse(r["requires_signature"])
        self.assertTrue(any("inert" in w for w in r["warnings"]))

    def test_signed_image_flashes_and_readback_verifies(self):
        # Signed app segment + file-name record through the real
        # flash path (128B chunks, shifted addresses, readback).
        class Client:
            def __init__(self):
                self.mem = {}
                self.continue_addr = 0

            def write(self, address, data):
                for i, b in enumerate(data):
                    self.mem[address + (i >> 2)] = \
                        self.mem.get(address + (i >> 2), bytearray(4))
                    self.mem[address + (i >> 2)][i & 3] = b
                self.continue_addr = address + (len(data) >> 2)

            def read(self, address, length):
                if address == esc_mod.MAGIC_CONTINUE:
                    address = self.continue_addr
                out = bytearray()
                for i in range(length):
                    word = self.mem.get(address + (i >> 2),
                                        bytearray([0xFF] * 4))
                    out.append(word[i & 3])
                self.continue_addr = address + (length >> 2)
                return bytes(out)

        client = Client()
        name = b"FRDM_A153" + bytes(23)
        segments = [(self.base, SIGNED),
                    (self.layout["filename_start"] >> self.shift, name)]
        esc_mod.flash_segments(client, segments, self.layout,
                               verify=True)
        back = esc_mod.read_region(client, self.base, len(SIGNED))
        self.assertEqual(back, SIGNED)
        r = ed.inspect_signed_image(back, TEST_PUBKEY, 0xA153)
        self.assertEqual(r["status"], "signed")


if __name__ == "__main__":
    unittest.main()
