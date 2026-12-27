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

    def test_unknown_board(self):
        self.assertIsNone(boards.detect_board("SOME_ESC", 0x07))
        self.assertIsNone(boards.detect_board("", None))

    def test_photos_are_png(self):
        for key in boards.BOARDS:
            raw = base64.b64decode(boards.board_photo_png_base64(key))
            self.assertTrue(raw.startswith(b"\x89PNG"), key)

    def test_board_identity_fields(self):
        self.assertIn("MB2213B",
                      boards.BOARDS["nucleo_c562re"]["hardware"])
        self.assertIn("FRDM-MCXA174",
                      boards.BOARDS["frdm_mcxa174"]["model"])


if __name__ == "__main__":
    unittest.main()
