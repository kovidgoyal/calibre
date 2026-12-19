# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

import unittest
from typing import TYPE_CHECKING

from calibre.devices.vivlio.driver import VIVLIO

if TYPE_CHECKING:
    from calibre.devices.interface import USBDeviceInfo


class TestVivlioCanHandle(unittest.TestCase):
    """Test the can_handle discrimination between Vivlio and other PocketBook-based devices."""

    def _info(self, vid: int, pid: int, bcd: int, manufacturer: str, product: str, serial: str = '') -> USBDeviceInfo:
        return (vid, pid, bcd, manufacturer, product, serial)

    def test_vivlio_manufacturer_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'VIVLIO', 'Vivlio Touch Lux 5')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO manufacturer should be claimed')

    def test_vivlio_product_claimed(self) -> None:
        info = self._info(0x18D1, 0x0001, 0x0101, '', 'VIVLIO')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO product string should be claimed')

    def test_tea_manufacturer_claimed(self) -> None:
        info = self._info(0x18D1, 0x0001, 0x0101, 'Tea', 'PB632')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA manufacturer should be claimed')

    def test_tea_product_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, '', 'TEA')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA product string should be claimed')

    def test_tea_prefix_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'TEA_EREADER', '')
        self.assertFalse(VIVLIO.can_handle(info), 'TEA-prefixed string must not be claimed (whole names only)')

    def test_teac_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'TEAC', 'TEAC USB device')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAC must not be claimed')

    def test_team_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'TEAM', 'Team Group storage')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAM (Team Group) must not be claimed')

    def test_teac_product_not_claimed(self) -> None:
        info = self._info(0x0525, 0xA4A5, 0x0324, 'LINUX', 'TEAC')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAC in the product string must not be claimed')

    def test_vivlio_substring_not_claimed(self) -> None:
        info = self._info(0x18D1, 0x0001, 0x0101, 'MYVIVLIO', 'reader')
        self.assertFalse(VIVLIO.can_handle(info), 'Strings merely containing VIVLIO must not be claimed')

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
        self.assertFalse(VIVLIO.can_handle(info), 'Empty strings should fall through (POCKETBOOK360 case, also Windows when the USB info query fails)')

    def test_tolino_not_claimed(self) -> None:
        info = self._info(0x1F85, 0x6053, 0x226, 'DEUTSCHE', 'LINUX')
        self.assertFalse(VIVLIO.can_handle(info), 'Tolino should fall through to TOLINO driver')

    def test_case_insensitive(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, 'vivlio', 'tea')
        self.assertTrue(VIVLIO.can_handle(info), 'Lowercase vivlio/tea should still be claimed')

    def test_surrounding_whitespace_claimed(self) -> None:
        info = self._info(0x1F85, 0x1688, 0x110, ' VIVLIO ', '')
        self.assertTrue(VIVLIO.can_handle(info), 'Surrounding whitespace should be ignored')


class TestVivlioIds(unittest.TestCase):
    """The (vid, pid) pairs must be restricted to known Vivlio/PocketBook hardware."""

    def test_vendor_id_is_dict_with_bcd_lists(self) -> None:
        self.assertIsInstance(VIVLIO.VENDOR_ID, dict)
        for vid, pid_map in VIVLIO.VENDOR_ID.items():
            for pid, bcds in pid_map.items():
                self.assertIsInstance(bcds, list, f'{vid:#x}/{pid:#x} must carry an explicit bcd list')
                self.assertTrue(bcds, f'{vid:#x}/{pid:#x} must not accept every bcd')

    def test_tolino_ids_not_present(self) -> None:
        all_pids = {pid for pid_map in VIVLIO.VENDOR_ID.values() for pid in pid_map}
        for tolino_pid in (0x6053, 0x6033, 0x6052, 0x8000):
            self.assertNotIn(tolino_pid, all_pids, f'Tolino pid {tolino_pid:#x} must not be claimed')


class TestVivlioUploadDir(unittest.TestCase):
    """post_open_callback must keep the upload folder of the PocketBook driver for the same hardware."""

    def _upload_dir(self, vid: int, pid: int) -> str:
        d = VIVLIO(None)
        d.device_being_opened = (vid, pid, 0x0101, 'VIVLIO', 'VIVLIO', '1.00')
        d.post_open_callback()
        return d.get_main_ebook_dir(for_upload=True)

    def test_pb602_family_uploads_to_books(self) -> None:
        self.assertEqual(self._upload_dir(0x0525, 0xA4A5), 'books')

    def test_pb701_uploads_to_books(self) -> None:
        self.assertEqual(self._upload_dir(0x18D1, 0xA004), 'books')

    def test_pb740_uploads_to_books(self) -> None:
        self.assertEqual(self._upload_dir(0x18D1, 0x0001), 'books')

    def test_pb626_1040_uploads_to_Books(self) -> None:
        self.assertEqual(self._upload_dir(0xFFFE, 0x0001), 'Books')

    def test_other_models_upload_to_root(self) -> None:
        self.assertEqual(self._upload_dir(0x1F85, 0x1688), '')
        self.assertEqual(self._upload_dir(0x0489, 0xE107), '')
        self.assertEqual(self._upload_dir(0x0489, 0xCFF1), '')

    def test_no_device_opened_uploads_to_root(self) -> None:
        d = VIVLIO(None)
        d.device_being_opened = None
        d.post_open_callback()
        self.assertEqual(d.get_main_ebook_dir(for_upload=True), VIVLIO.EBOOK_DIR_MAIN)

    def test_main_ebook_dir_not_for_upload(self) -> None:
        d = VIVLIO(None)
        d.device_being_opened = (0x18D1, 0x0001, 0x0101, 'VIVLIO', 'VIVLIO', '1.00')
        d.post_open_callback()
        self.assertEqual(d.get_main_ebook_dir(for_upload=False), VIVLIO.EBOOK_DIR_MAIN)


def find_tests() -> unittest.TestSuite:
    suite = unittest.TestSuite()
    loader = unittest.defaultTestLoader
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioCanHandle))
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioIds))
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioUploadDir))
    return suite


if __name__ == '__main__':
    unittest.main()
