# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

import unittest
from typing import TYPE_CHECKING
from unittest.mock import patch

from calibre.devices.eb600.driver import POCKETBOOK360, POCKETBOOK602, POCKETBOOK622, POCKETBOOK701, POCKETBOOK740
from calibre.devices.misc import POCKETBOOK626
from calibre.devices.scanner import USBDevice
from calibre.devices.vivlio.driver import VIVLIO

if TYPE_CHECKING:
    from calibre.devices.interface import USBDeviceInfo


# Captured from a Vivlio Light (PB629). The serial number is intentionally
# omitted from this fixture; the other fields are the real USB values.
REAL_DEVICE_INFO = (0xFFFE, 0x0001, 0x0101, 'Obreey', 'Vivlio', '')
# Other fixtures below exercise string matching and compatibility behavior;
# they are not presented as captures from additional physical devices.


class TestVivlioCanHandle(unittest.TestCase):
    """Test positive, whole-string identification of Vivlio/Tea devices."""

    def _info(
        self, vid: int, pid: int, bcd: int, manufacturer: str | None, product: str | None, serial: str | None = ''
    ) -> USBDeviceInfo:
        return (vid, pid, bcd, manufacturer, product, serial)

    def _real_info(self, manufacturer: str | None, product: str | None) -> USBDeviceInfo:
        return self._info(0xFFFE, 0x0001, 0x0101, manufacturer, product)

    def test_real_vivlio_light_claimed(self) -> None:
        self.assertTrue(VIVLIO.can_handle(REAL_DEVICE_INFO), 'The captured Obreey/Vivlio device should be claimed')

    def test_windows_empty_strings_not_claimed(self) -> None:
        info = self._real_info('', '')
        self.assertFalse(VIVLIO.can_handle(info), 'A failed Windows USB info query must fall through')

    def test_none_strings_not_claimed(self) -> None:
        info = self._real_info(None, None)
        self.assertFalse(VIVLIO.can_handle(info), 'Missing USB strings must not be claimed')

    def test_pocketbook_unit_on_same_tuple_falls_through(self) -> None:
        info = self._real_info('USB_2.0', 'PocketBook 626')
        self.assertFalse(VIVLIO.can_handle(info), 'PocketBook units sharing the tuple must keep their existing driver')

    def test_vivlio_manufacturer_claimed(self) -> None:
        info = self._real_info('VIVLIO', '')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO manufacturer should be claimed')

    def test_vivlio_product_claimed(self) -> None:
        info = self._real_info('', 'VIVLIO')
        self.assertTrue(VIVLIO.can_handle(info), 'VIVLIO product string should be claimed')

    def test_tea_manufacturer_claimed(self) -> None:
        info = self._real_info('Tea', '')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA manufacturer should be claimed')

    def test_tea_product_claimed(self) -> None:
        info = self._real_info('', 'TEA')
        self.assertTrue(VIVLIO.can_handle(info), 'TEA product string should be claimed')

    def test_tea_prefix_not_claimed(self) -> None:
        info = self._real_info('TEA_EREADER', '')
        self.assertFalse(VIVLIO.can_handle(info), 'TEA-prefixed string must not be claimed (whole names only)')

    def test_teac_not_claimed(self) -> None:
        info = self._real_info('TEAC', 'TEAC USB device')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAC must not be claimed')

    def test_team_not_claimed(self) -> None:
        info = self._real_info('TEAM', 'Team Group storage')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAM (Team Group) must not be claimed')

    def test_teac_product_not_claimed(self) -> None:
        info = self._real_info('LINUX', 'TEAC')
        self.assertFalse(VIVLIO.can_handle(info), 'TEAC in the product string must not be claimed')

    def test_vivlio_substring_not_claimed(self) -> None:
        info = self._real_info('MYVIVLIO', 'reader')
        self.assertFalse(VIVLIO.can_handle(info), 'Strings merely containing VIVLIO must not be claimed')

    def test_vivlio_model_name_not_claimed(self) -> None:
        info = self._real_info('Obreey', 'Vivlio Light')
        self.assertFalse(VIVLIO.can_handle(info), 'Only the complete reported product name VIVLIO is accepted')

    def test_generic_strings_not_claimed(self) -> None:
        for manufacturer, product in (
            ('POCKETBO', 'PocketBook 360'),
            ('__POCKET', ''),
            ('PHILIPS', 'Mass Storage'),
            ('NETRONIX', 'EBOOK'),
            ('LINUX', 'FILE-STOR_GADGET'),
            ('ANDROID', '__UMS_COMPOSITE'),
            ('USB_2.0', ''),
            ('', ''),
        ):
            with self.subTest(manufacturer=manufacturer, product=product):
                self.assertFalse(VIVLIO.can_handle(self._real_info(manufacturer, product)))

    def test_case_insensitive(self) -> None:
        info = self._real_info('vivlio', 'tea')
        self.assertTrue(VIVLIO.can_handle(info), 'Lowercase vivlio/tea should still be claimed')

    def test_surrounding_whitespace_claimed(self) -> None:
        info = self._real_info(' VIVLIO ', '')
        self.assertTrue(VIVLIO.can_handle(info), 'Surrounding whitespace should be ignored')


class TestVivlioIds(unittest.TestCase):
    """Only the USB combination captured from real Vivlio hardware is accepted."""

    def test_only_observed_vivlio_light_combination(self) -> None:
        self.assertEqual(VIVLIO.VENDOR_ID, {0xFFFE: {0x0001: [0x0101]}})

    def test_tolino_ids_not_present(self) -> None:
        all_pids = {pid for pid_map in VIVLIO.VENDOR_ID.values() for pid in pid_map}
        for tolino_pid in (0x6053, 0x6033, 0x6052, 0x8000):
            self.assertNotIn(tolino_pid, all_pids, f'Tolino pid {tolino_pid:#x} must not be claimed')


class TestVivlioDetection(unittest.TestCase):
    """Exercise the same VID/PID/BCD filtering used by calibre's scanner."""

    def _is_connected(self, device: USBDevice) -> bool:
        # The scanner tuple is platform-independent; force the Unix callback
        # so this test does not query Windows USB information on Windows.
        with patch('calibre.devices.interface.iswindows', False):
            connected, _ = VIVLIO(None).is_usb_connected([device])
        return connected

    def test_real_vivlio_light_detected(self) -> None:
        device = USBDevice(0xFFFE, 0x0001, 0x0101, 'Obreey', 'Vivlio', '')
        self.assertTrue(self._is_connected(device))

    def test_unobserved_combinations_rejected(self) -> None:
        devices = (
            USBDevice(0x0525, 0xA4A5, 0x0324, 'Obreey', 'Vivlio', ''),
            USBDevice(0x18D1, 0xA004, 0x0224, 'Obreey', 'Vivlio', ''),
            USBDevice(0x18D1, 0x0001, 0x0101, 'Obreey', 'Vivlio', ''),
            USBDevice(0x1F85, 0x1688, 0x0110, 'Obreey', 'Vivlio', ''),
            USBDevice(0xFFFE, 0x0001, 0x0230, 'Obreey', 'Vivlio', ''),
        )
        for device in devices:
            with self.subTest(vid=device.vendor_id, pid=device.product_id, bcd=device.bcd):
                self.assertFalse(self._is_connected(device))

    def test_look_alike_strings_rejected_during_detection(self) -> None:
        for manufacturer, product in (('TEAC', ''), ('TEAM', ''), ('Obreey', 'Vivlio Light')):
            with self.subTest(manufacturer=manufacturer, product=product):
                device = USBDevice(0xFFFE, 0x0001, 0x0101, manufacturer, product, '')
                self.assertFalse(self._is_connected(device))


class TestVivlioUploadDir(unittest.TestCase):
    """Upload folders stay identical to the existing PocketBook drivers."""

    def _upload_dir(self, vid: int, pid: int) -> str:
        d = VIVLIO(None)
        d.device_being_opened = (vid, pid, 0x0101, 'Obreey', 'Vivlio', '')
        d.post_open_callback()
        return d.get_main_ebook_dir(for_upload=True)

    def test_vivlio_light_uploads_to_Books(self) -> None:
        self.assertEqual(self._upload_dir(0xFFFE, 0x0001), 'Books')
        self.assertEqual(self._upload_dir(0xFFFE, 0x0001), POCKETBOOK626.EBOOK_DIR_MAIN)

    def test_shared_id_folders_match_pocketbook_drivers(self) -> None:
        # These are compatibility checks for the folder mapping, not claims
        # that these IDs have been observed on Vivlio hardware.
        cases = (
            ((0x0525, 0xA4A5), POCKETBOOK602),
            ((0x18D1, 0xA004), POCKETBOOK701),
            ((0x18D1, 0x0001), POCKETBOOK740),
            ((0x1F85, 0x1688), POCKETBOOK360),
            ((0x0489, 0xE107), POCKETBOOK622),
            ((0x0489, 0xCFF1), POCKETBOOK622),
        )
        for (vid, pid), driver in cases:
            with self.subTest(vid=vid, pid=pid, driver=driver.__name__):
                self.assertEqual(self._upload_dir(vid, pid), driver.EBOOK_DIR_MAIN)

    def test_no_device_opened_uploads_to_root(self) -> None:
        d = VIVLIO(None)
        d.device_being_opened = None
        d.post_open_callback()
        self.assertEqual(d.get_main_ebook_dir(for_upload=True), VIVLIO.EBOOK_DIR_MAIN)

    def test_main_ebook_dir_not_for_upload(self) -> None:
        d = VIVLIO(None)
        d.device_being_opened = REAL_DEVICE_INFO
        d.post_open_callback()
        self.assertEqual(d.get_main_ebook_dir(for_upload=False), VIVLIO.EBOOK_DIR_MAIN)


def find_tests() -> unittest.TestSuite:
    suite = unittest.TestSuite()
    loader = unittest.defaultTestLoader
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioCanHandle))
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioIds))
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioDetection))
    suite.addTests(loader.loadTestsFromTestCase(TestVivlioUploadDir))
    return suite


if __name__ == '__main__':
    unittest.main()
