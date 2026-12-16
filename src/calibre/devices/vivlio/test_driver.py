# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

import unittest

from calibre.devices.vivlio.driver import VIVLIO


class TestVivlioCanHandle(unittest.TestCase):
    """Test the can_handle discrimination between Vivlio and other PocketBook-based devices."""

    def _info(self, vid: int, pid: int, bcd: int, manufacturer: str, product: str, serial: str = '') -> tuple:
        return (vid, pid, bcd, manufacturer, product, serial)

    def test_vivlio_manufacturer_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'VIVLIO', 'Vivlio Touch Lux 5')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO manufacturer should be claimed')

    def test_vivlio_product_claimed(self) -> None:
        info = self._info(0x18D1, 0x0001, 0x0101, '', 'Vivlio InkPad 3')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO in product string should be claimed')

    def test_tea_manufacturer_claimed(self) -> None:
        info = self._info(0x18D1, 0x0001, 0x0101, 'Tea', 'PB632')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA manufacturer should be claimed')

    def test_tea_prefix_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'TEA_EREADER', '')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA-prefixed string should be claimed')

    def test_pocketbook_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'POCKETBO', 'PocketBook 360')
        self.assertFalse(VIVLIO.can_handle(info), 'POCKETBO should fall through to PocketBook driver')

    def test_pocketbook_underscore_not_claimed(self) -> None:
        info = self._info(0x0525, 0xA4A5, 0x0324, '__POCKET', '')
        self.assertFalse(VIVLIO.can_handle(info), '__POCKET should fall through')

    def test_philips_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'PHILIPS', 'Mass Storage')
        self.assertFalse(VIVLIO.can_handle(info), 'PHILIPS should fall through')

    def test_netronix_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'NETRONIX', 'EBOOK')
        self.assertFalse(VIVLIO.can_handle(info), 'NETRONIX should fall through')

    def test_generic_linux_not_claimed(self) -> None:
        info = self._info(0x0525, 0xA4A5, 0x0324, 'LINUX', 'FILE-STOR_GADGET')
        self.assertFalse(VIVLIO.can_handle(info), 'Generic LINUX should fall through to PocketBook driver')

    def test_generic_android_not_claimed(self) -> None:
        info = self._info(0x18D1, 0xA004, 0x0224, 'ANDROID', '__UMS_COMPOSITE')
        self.assertFalse(VIVLIO.can_handle(info), 'ANDROID should fall through to Android driver')

    def test_empty_strings_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, '', '', '1.00')
        self.assertFalse(VIVLIO.can_handle(info), 'Empty strings should fall through (POCKETBOOK360 case)')

    def test_tolino_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x6053, 0x226, 'DEUTSCHE', 'LINUX')
        self.assertFalse(VIVLIO.can_handle(info), 'Tolino should fall through to TOLINO driver')

    def test_case_insensitive(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'vivlio', 'touch')
        self.assertTrue(VIVLIO.can_handle(info), 'Lowercase vivlio should still be claimed')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestVivlioCanHandle)


if __name__ == '__main__':
    unittest.main()
