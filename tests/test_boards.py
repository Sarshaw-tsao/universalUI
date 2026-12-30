"""Board detection tests: file name first, then pin_code."""

import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from universal_ui import boards


class DetectBoardTests(unittest.TestCase):
    def test_stm32c5_by_file_name(self):
        self.assertEqual(boards.detect_board("STM32C5", 0x0F),
                         "nucleo_c562re")

    def test_stm32c5_by_pin_code(self):
        self.assertEqual(boards.detect_board("", 0x0F),
                         "nucleo_c562re")

    def test_frdm_by_file_name(self):
        self.assertEqual(boards.detect_board("FRDM_A174", 0x16),
                         "frdm_mcxa174")

    def test_frdm_by_pin_code(self):
        self.assertEqual(boards.detect_board("", 0x16),
                         "frdm_mcxa174")

    def test_file_name_wins_over_pin_code(self):
        self.assertEqual(boards.detect_board("STM32C5", 0x16),
                         "nucleo_c562re")

    def test_frdm_mcxa153_by_file_name(self):
        # FRDM_A153 also contains "FRDM": must not match the A174 board.
        self.assertEqual(boards.detect_board("FRDM_A153", 0x12, 0x1806),
                         "frdm_mcxa153")
        self.assertEqual(boards.detect_board("FRDM_A153", None),
                         "frdm_mcxa153")

    def test_frdm_mcxa153_by_signature(self):
        self.assertEqual(boards.detect_board("", 0x12, 0x1806),
                         "frdm_mcxa153")
        self.assertEqual(boards.detect_board("", None, 0x1806),
                         "frdm_mcxa153")

    def test_pb2_pin_code_alone_is_not_mcxa153(self):
        # pin_code 0x12 (PB2) is shared with MCXA173VFM.
        self.assertIsNone(boards.detect_board("", 0x12))
        self.assertIsNone(boards.detect_board("", 0x12, 0x1606))

    def test_unknown_board(self):
        self.assertIsNone(boards.detect_board("SOME_ESC", 0x07))
        self.assertIsNone(boards.detect_board("", None))

    def test_photos_are_png(self):
        for key in boards.BOARDS:
            photo = boards.board_photo_png_base64(key)
            self.assertIsNotNone(photo, key)
            raw = base64.b64decode(photo)
            self.assertTrue(raw.startswith(b"\x89PNG"), key)

    def test_mcxa153_has_embedded_photo(self):
        photo = boards.board_photo_png_base64("frdm_mcxa153")
        self.assertIsNotNone(photo)
        self.assertTrue(base64.b64decode(photo).startswith(b"\x89PNG"))

    def test_board_identity_fields(self):
        self.assertIn("MB2213B",
                      boards.BOARDS["nucleo_c562re"]["hardware"])
        self.assertIn("FRDM-MCXA174",
                      boards.BOARDS["frdm_mcxa174"]["model"])
        self.assertIn("FRDM-MCXA153",
                      boards.BOARDS["frdm_mcxa153"]["model"])
        self.assertEqual(boards.BOARDS["frdm_mcxa153"]["signature"],
                         0x1806)


if __name__ == "__main__":
    unittest.main()
