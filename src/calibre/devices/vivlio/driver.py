# License: GPLv3 Copyright: 2026, Vivlio SAS <contact@vivlio.com>

"""
Device driver for Vivlio e-readers.

Vivlio devices are PocketBook-based e-readers sold under the Vivlio brand
in France (and under the Tea brand previously). They share the same USB
vendor/product IDs as PocketBook devices but may report different vendor
name strings and Windows volume labels.
"""

from typing import TYPE_CHECKING

from calibre.devices.eb600.driver import EB600
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.devices.interface import USBDeviceInfo


class VIVLIO(EB600):
    name = 'Vivlio e-reader Device Interface'
    gui_name = 'Vivlio'
    description = _('Communicate with Vivlio (and Tea) e-readers: Light, Light HD, Touch Lux 5, Touch HD Plus, InkPad 3, InkPad 4, Color, InkPad Color 3, Muse.')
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
    # - 0xFFFE: PocketBook 626/1040 family
    # - 0x0001: PocketBook 301
    VENDOR_ID = [0x1F85, 0x0525, 0x0489, 0x18D1, 0xFFFE, 0x0001]

    # Product IDs covering all known Vivlio models (PocketBook equivalents):
    # 0x1688 - PocketBook 360 / EB600 base
    # 0xA4A5 - PocketBook 360+/602/902
    # 0x6A42 - PocketBook Touch HD
    # 0xE107, 0xCFF1 - PocketBook 622/623
    # 0xA004 - PocketBook 701
    # 0x0001 - PocketBook 740 (InkPad 3) / 626 / 1040 (InkPad X/4)
    # 0x0003 - PocketBook 632 family (Touch HD 3 / Vivlio Touch HD Plus)
    # 0x6053, 0x6033, 0x6052, 0x8000 - Tolino-compatible IDs also seen on some Vivlio firmware
    PRODUCT_ID = [
        0x1688,
        0xA4A5,
        0x6A42,
        0xE107,
        0xCFF1,
        0xA004,
        0x0001,
        0x0003,
        0x6053,
        0x6033,
        0x6052,
        0x8000,
    ]
    BCD = [0x110, 0x132, 0x224, 0x226, 0x0323, 0x0324, 0x0326, 0x0330, 0x0399, 0x0101, 0x0230, 0x9999]

    # Vivlio devices may report any of these vendor name strings
    VENDOR_NAME = [
        'VIVLIO',
        'TEA',
        'POCKETBO',
        '__POCKET',
        'PHILIPS',
        'LINUX',
        'ANDROID',
        'NETRONIX',
        'USB_2.0',
        '',
    ]

    # Windows PnP volume identifiers seen on Vivlio/PocketBook devices
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = [
        'MASS_STORAGE',
        'BOOK_USB_STORAGE',
        'OK_POCKET_611_61',
        'OK_POCKET_360+61',
        'PB602',
        'PB603',
        'PB902',
        'PB903',
        'Pocket912',
        'PB',
        'FILE-STOR_GADGET',
        'FILE-CD_GADGET',
        '__UMS_COMPOSITE',
        'USB_FLASH_DRIVER',
        'EBOOK',
        'VIVLIO',
        'TEA',
    ]

    OSX_MAIN_MEM = 'Vivlio Internal Storage Media'
    OSX_CARD_A_MEM = 'Vivlio Card Storage Media'

    MAIN_MEMORY_VOLUME_LABEL = 'Vivlio Main Memory'
    STORAGE_CARD_VOLUME_LABEL = 'Vivlio Storage Card'

    EBOOK_DIR_MAIN = ''
    EBOOK_DIR_CARD_A = ''
    SUPPORTS_SUB_DIRS = True
    SCAN_FROM_ROOT = True

    @classmethod
    def can_handle(cls, device_info: USBDeviceInfo, debug: bool = False) -> bool:
        # device_info is (vid, pid, bcd, manufacturer, product, serial).
        # Vivlio and PocketBook share VID/PID, so we use the manufacturer/product
        # strings to decide: if they clearly say PocketBook, let the PocketBook
        # drivers handle it; otherwise claim the device (Vivlio/Tea branding or
        # generic strings like LINUX/ANDROID where we cannot tell apart).
        manufacturer = (device_info[3] or '').upper()
        product = (device_info[4] or '').upper()
        for s in (manufacturer, product):
            if 'VIVLIO' in s or s.startswith('TEA'):
                return True
        # Known PocketBook-specific strings: defer to PocketBook drivers
        pocketbook_markers = ('POCKETBO', '__POCKET', 'PHILIPS', 'NETRONIX')
        for marker in pocketbook_markers:
            if marker in manufacturer or marker in product:
                return False
        # Generic or empty strings: claim it (could be a Vivlio with generic firmware)
        return True


class VIVLIO_TOUCH_LUX_5(VIVLIO):
    """Vivlio Touch Lux 5 (PocketBook PB628)."""
    name = 'Vivlio Touch Lux 5 Device Interface'
    gui_name = 'Vivlio Touch Lux 5'
    description = _('Communicate with the Vivlio Touch Lux 5 e-reader.')


class VIVLIO_TOUCH_HD_PLUS(VIVLIO):
    """Vivlio Touch HD Plus (PocketBook PB632 / Touch HD 3)."""
    name = 'Vivlio Touch HD Plus Device Interface'
    gui_name = 'Vivlio Touch HD Plus'
    description = _('Communicate with the Vivlio Touch HD Plus e-reader.')


class VIVLIO_INKPAD_3(VIVLIO):
    """Vivlio InkPad 3 (PocketBook PB740)."""
    name = 'Vivlio InkPad 3 Device Interface'
    gui_name = 'Vivlio InkPad 3'
    description = _('Communicate with the Vivlio InkPad 3 e-reader.')
    EBOOK_DIR_MAIN = 'books'


class VIVLIO_INKPAD_4(VIVLIO):
    """Vivlio InkPad 4 (PocketBook PB1040 / InkPad X)."""
    name = 'Vivlio InkPad 4 Device Interface'
    gui_name = 'Vivlio InkPad 4'
    description = _('Communicate with the Vivlio InkPad 4 e-reader.')
    EBOOK_DIR_MAIN = 'Books'


class VIVLIO_LIGHT(VIVLIO):
    """Vivlio Light (PocketBook PB629 / Basic Lux 4)."""
    name = 'Vivlio Light Device Interface'
    gui_name = 'Vivlio Light'
    description = _('Communicate with the Vivlio Light e-reader.')


class VIVLIO_LIGHT_HD(VIVLIO):
    """Vivlio Light HD (PocketBook PB634 / Verse Pro)."""
    name = 'Vivlio Light HD Device Interface'
    gui_name = 'Vivlio Light HD'
    description = _('Communicate with the Vivlio Light HD e-reader.')


class VIVLIO_COLOR(VIVLIO):
    """Vivlio Color (PocketBook PB633)."""
    name = 'Vivlio Color Device Interface'
    gui_name = 'Vivlio Color'
    description = _('Communicate with the Vivlio Color e-reader.')


class VIVLIO_INKPAD_COLOR_3(VIVLIO):
    """Vivlio InkPad Color 3 (PocketBook PB743)."""
    name = 'Vivlio InkPad Color 3 Device Interface'
    gui_name = 'Vivlio InkPad Color 3'
    description = _('Communicate with the Vivlio InkPad Color 3 e-reader.')
    EBOOK_DIR_MAIN = 'books'


class VIVLIO_MUSE(VIVLIO):
    """Vivlio Muse."""
    name = 'Vivlio Muse Device Interface'
    gui_name = 'Vivlio Muse'
    description = _('Communicate with the Vivlio Muse e-reader.')
