# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

"""
Device driver for Vivlio e-readers.

Vivlio devices are PocketBook-based e-readers sold under the Vivlio brand
in France (and under the Tea brand previously). They share the same USB
vendor/product IDs as PocketBook devices but may report "VIVLIO" or "TEA"
as the USB manufacturer or product string. The tested Vivlio Light (PB629)
reports manufacturer "Obreey" and product "Vivlio".
"""

import re
from typing import TYPE_CHECKING

from calibre.devices.eb600.driver import EB600
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.devices.interface import USBDeviceInfo


class VIVLIO(EB600):
    name = 'Vivlio e-reader Device Interface'
    gui_name = 'Vivlio'
    description = _('Communicate with Vivlio (and Tea) e-readers.')
    author = 'Vivlio SAS'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'mobi', 'prc', 'pdf', 'djvu', 'rtf', 'chm', 'txt', 'doc', 'docx', 'html', 'tcr']
    DRM_FORMATS = ['prc', 'mobi', 'html', 'pdf', 'txt']

    # Only the combination captured from the tested Vivlio Light (PB629)
    # is listed. Add other combinations only when they have been captured
    # from real Vivlio hardware, rather than inferred from PocketBook models.
    VENDOR_ID = {0xFFFE: {0x0001: [0x0101]}}

    # Whole USB manufacturer/product strings used for positive identification.
    # The tested Light reports Obreey/Vivlio, so its product string claims it.
    # Match exactly: prefix or substring matching would also claim unrelated
    # devices such as TEAC or TEAM (Team Group).
    VENDOR_NAME = ['VIVLIO', 'TEA']

    # Upload folder per (vid, pid), matching the PocketBook driver that
    # handles the same hardware. These compatibility entries do not broaden
    # detection: VENDOR_ID above remains the only detection gate.
    # - 0x0525/0xA4A5 and 0x18D1/0xA004: 'books' (POCKETBOOK602/POCKETBOOK701)
    # - 0x18D1/0x0001: 'books' (POCKETBOOK740)
    # - 0xFFFE/0x0001: 'Books' (POCKETBOOK626, including the tested Light)
    # Everything else uploads to the root folder, like EB600/POCKETBOOK360/622.
    UPLOAD_DIR_BY_ID = {
        (0x0525, 0xA4A5): 'books',
        (0x18D1, 0xA004): 'books',
        (0x18D1, 0x0001): 'books',
        (0xFFFE, 0x0001): 'Books',
    }

    # Windows PnP volume identifiers seen on Vivlio/PocketBook devices
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = [
        'MASS_STORAGE',
        'BOOK_USB_STORAGE',
        'FILE-STOR_GADGET',
        'FILE-CD_GADGET',
        '__UMS_COMPOSITE',
        'USB_FLASH_DRIVER',
        'VIVLIO',
        'TEA',
    ]

    # macOS: disambiguate main memory from SD card by mount path pattern
    OSX_MAIN_MEM_VOL_PAT = re.compile(r'/(Pocket|Vivlio|Tea)', re.IGNORECASE)

    MAIN_MEMORY_VOLUME_LABEL = 'Vivlio Main Memory'
    STORAGE_CARD_VOLUME_LABEL = 'Vivlio Storage Card'

    EBOOK_DIR_MAIN = ''
    EBOOK_DIR_CARD_A = ''
    SUPPORTS_SUB_DIRS = True
    SCAN_FROM_ROOT = True

    @classmethod
    def can_handle(cls, device_info: USBDeviceInfo, debug: bool = False) -> bool:
        # device_info is (vid, pid, bcd, manufacturer, product, serial).
        # Vivlio and PocketBook share VID/PID, so we discriminate on the
        # manufacturer/product strings after the scanner has checked the
        # restricted VENDOR_ID mapping. Only complete VIVLIO/TEA names are
        # accepted; the tested Light is claimed by its product string
        # (manufacturer Obreey, product Vivlio). Everything else falls
        # through to the existing PocketBook/Android/Tolino drivers. On
        # Windows, if the USB info query fails both strings are empty, so
        # the device falls through there as well.
        manufacturer = (device_info[3] or '').strip().upper()
        product = (device_info[4] or '').strip().upper()
        return manufacturer in cls.VENDOR_NAME or product in cls.VENDOR_NAME

    def post_open_callback(self) -> None:
        # Set the ebook upload directory based on the detected (vid, pid),
        # keeping the folder used by the PocketBook driver for the same
        # hardware.
        device_info = self.device_being_opened
        vid = device_info[0] if device_info is not None else 0
        pid = device_info[1] if device_info is not None else 0
        self.ebook_dir_for_upload = self.UPLOAD_DIR_BY_ID.get((vid, pid), self.EBOOK_DIR_MAIN)

    def get_main_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        if for_upload:
            return getattr(self, 'ebook_dir_for_upload', self.EBOOK_DIR_MAIN)
        return self.EBOOK_DIR_MAIN
