# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

"""
Device driver for Vivlio e-readers.

Vivlio devices are PocketBook-based e-readers sold under the Vivlio brand
in France (and under the Tea brand previously). They share the same USB
vendor/product IDs as PocketBook devices but report "VIVLIO" or "TEA" as
the USB manufacturer string.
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
    description = _(
        'Communicate with Vivlio (and Tea) e-readers: Light, Light HD, Touch Lux 5, '
        'Touch HD Plus, InkPad 3, InkPad 4, Color, InkPad Color 3, Muse.'
    )
    author = 'Vivlio SAS'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'mobi', 'prc', 'pdf', 'djvu', 'rtf', 'chm', 'txt', 'doc', 'docx', 'html', 'tcr']
    DRM_FORMATS = ['prc', 'mobi', 'html', 'pdf', 'txt']

    # Vivlio devices are PocketBook hardware and share its USB IDs. Only the
    # (vid, pid, bcd) combinations below correspond to Vivlio/Tea branded
    # models (PocketBook equivalents); each entry carries the bcd list of
    # the PocketBook driver handling the same hardware:
    # - 0x1F85/0x1688: PocketBook 360 / EB600 base (Vivlio Light)
    # - 0x0525/0xA4A5: PocketBook 602/902 family
    # - 0x0489/0xE107, 0xCFF1: PocketBook 622/623 (Touch Lux 5)
    # - 0x18D1/0xA004: PocketBook 701
    # - 0x18D1/0x0001: PocketBook 740 (InkPad 3)
    # - 0xFFFE/0x0001: PocketBook 626/1040 (InkPad X / InkPad 4)
    VENDOR_ID = {
        0x1F85: {0x1688: [0x110]},
        0x0525: {0xA4A5: [0x0324, 0x0330, 0x0399]},
        0x0489: {0xE107: [0x0326], 0xCFF1: [0x0326]},
        0x18D1: {0xA004: [0x0224], 0x0001: [0x0101]},
        0xFFFE: {0x0001: [0x0230, 0x0101]},
    }
    # bcd filtering is done per (vid, pid) via the VENDOR_ID dict above
    BCD = None

    # Whole USB manufacturer/product strings reported by Vivlio/Tea devices.
    # Match these exactly: prefix or substring matching would also claim
    # unrelated devices such as TEAC or TEAM (Team Group).
    VENDOR_NAME = ['VIVLIO', 'TEA']

    # Upload folder per (vid, pid), matching the PocketBook driver that
    # handles the same hardware so existing devices keep their folder:
    # - 0x0525/0xA4A5 and 0x18D1/0xA004: 'books' (POCKETBOOK602/POCKETBOOK701)
    # - 0x18D1/0x0001: 'books' (POCKETBOOK740)
    # - 0xFFFE/0x0001: 'Books' (POCKETBOOK626)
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
        # manufacturer/product strings: only claim devices that positively
        # identify as Vivlio or Tea with a whole-string match. Everything
        # else falls through to the PocketBook/Android/Tolino drivers, which
        # are functionally identical (same EB600/USBMS base class). On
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
