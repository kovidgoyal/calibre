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

    # Vivlio devices use the same USB vendor IDs as PocketBook:
    # - 0x1F85: Netronix/PocketBook (older devices)
    # - 0x0525: Philips/NXP (PocketBook 602 family)
    # - 0x0489: PocketBook 622 family
    # - 0x18D1: Google Inc. (newer PocketBook/Vivlio devices)
    # - 0xFFFE: PocketBook 626/1040 family (InkPad X / Vivlio InkPad 4)
    VENDOR_ID = [0x1F85, 0x0525, 0x0489, 0x18D1, 0xFFFE]

    # Product IDs covering all known Vivlio models (PocketBook equivalents):
    # 0x1688 - PocketBook 360 / EB600 base
    # 0xA4A5 - PocketBook 360+/602/902
    # 0x6A42 - PocketBook Touch HD
    # 0xE107, 0xCFF1 - PocketBook 622/623
    # 0xA004 - PocketBook 701
    # 0x0001 - PocketBook 740 (InkPad 3) / 626 / 1040 (InkPad X/4)
    # 0x6053, 0x6033, 0x6052, 0x8000 - Tolino-compatible IDs also seen on some Vivlio firmware
    PRODUCT_ID = [
        0x1688,
        0xA4A5,
        0x6A42,
        0xE107,
        0xCFF1,
        0xA004,
        0x0001,
        0x6053,
        0x6033,
        0x6052,
        0x8000,
    ]
    # Let can_handle do the discrimination instead of a hard BCD pre-filter
    BCD = None

    # Vivlio devices may report any of these vendor name strings
    VENDOR_NAME = ['VIVLIO', 'TEA']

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
        # identify as Vivlio or Tea. Everything else falls through to the
        # PocketBook/Android/Tolino drivers, which are functionally identical
        # (same EB600/USBMS base class).
        manufacturer = (device_info[3] or '').upper()
        product = (device_info[4] or '').upper()
        for s in (manufacturer, product):
            if 'VIVLIO' in s or s.startswith('TEA'):
                return True
        return False

    def post_open_callback(self) -> None:
        # Set the ebook upload directory based on the detected product ID,
        # matching the PocketBook equivalents:
        # - vid 0x18D1 / pid 0x0001 (InkPad 3, PB740): 'books'
        # - vid 0xFFFE / pid 0x0001 (InkPad X/4, PB1040): 'Books'
        device_info = self.device_being_opened
        vid = device_info[0] if device_info is not None else 0
        pid = device_info[1] if device_info is not None else 0
        if vid == 0xFFFE and pid == 0x0001:
            self.ebook_dir_for_upload = 'Books'
        elif vid == 0x18D1 and pid == 0x0001:
            self.ebook_dir_for_upload = 'books'
        else:
            self.ebook_dir_for_upload = self.EBOOK_DIR_MAIN

    def get_main_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        if for_upload:
            return getattr(self, 'ebook_dir_for_upload', self.EBOOK_DIR_MAIN)
        return self.EBOOK_DIR_MAIN
