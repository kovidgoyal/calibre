#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import os
from typing import TYPE_CHECKING

from calibre import fsync
from calibre.devices.usbms.driver import USBMS
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.devices.interface import USBDeviceInfo
    from calibre.ebooks.metadata.book.base import Metadata


class PALMPRE(USBMS):
    name = 'Palm Pre Device Interface'
    gui_name = 'Palm Pre'
    description = _('Communicate with the Palm Pre')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'mobi', 'prc', 'pdb', 'txt']

    VENDOR_ID = [0x0830]
    PRODUCT_ID = [0x8004, 0x8002, 0x0101, 0x8042]
    BCD = [0x0316]

    VENDOR_NAME = 'PALM'
    WINDOWS_MAIN_MEM = ['PRE', 'PALM_DEVICE']

    EBOOK_DIR_MAIN = 'E-books'


class AVANT(USBMS):
    name = 'Booq Avant Device Interface'
    gui_name = 'Bq Avant'
    description = _('Communicate with the Bq Avant')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'html', 'rtf', 'pdf', 'txt']

    VENDOR_ID = [0x0525]
    PRODUCT_ID = [0xA4A5]
    BCD = [0x0319]

    VENDOR_NAME = 'E-BOOK'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = 'READER'

    EBOOK_DIR_MAIN = ''
    SUPPORTS_SUB_DIRS = True


class SWEEX(USBMS):
    # Identical to the Promedia
    name = 'Sweex Device Interface'
    gui_name = 'Sweex/Kogan/Q600/Wink'
    description = _('Communicate with the Sweex/Kogan/Q600/Wink')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'mobi', 'prc', 'fb2', 'html', 'rtf', 'chm', 'pdf', 'txt']

    VENDOR_ID = [0x0525, 0x177F]
    PRODUCT_ID = [0xA4A5, 0x300]
    BCD = [0x0319, 0x110, 0x325]

    VENDOR_NAME = ['SWEEX', 'LINUX']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['EBOOKREADER', 'FILE-STOR_GADGET']

    EBOOK_DIR_MAIN = ''
    SUPPORTS_SUB_DIRS = True


class PDNOVEL(USBMS):
    name = 'Pandigital Novel device interface'
    gui_name = 'PD Novel'
    description = _('Communicate with the Pandigital Novel')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'linux', 'osx']
    FORMATS = ['epub', 'pdf']

    VENDOR_ID = [0x18D1]
    PRODUCT_ID = [0xB004, 0xA004]
    BCD = [0x224]

    VENDOR_NAME = 'ANDROID'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = '__UMS_COMPOSITE'
    THUMBNAIL_HEIGHT = 130

    EBOOK_DIR_MAIN = EBOOK_DIR_CARD_A = 'eBooks'
    SUPPORTS_SUB_DIRS = False
    DELETE_EXTS = ['.jpg', '.jpeg', '.png']

    def upload_cover(self, path: str, filename: str, metadata: Metadata, filepath: str) -> None:
        coverdata = getattr(metadata, 'thumbnail', None)
        if coverdata and coverdata[2]:
            with open(f'{os.path.join(path, filename)}.jpg', 'wb') as coverfile:
                coverfile.write(coverdata[2])
                fsync(coverfile)


class PDNOVEL_KOBO(PDNOVEL):
    name = 'Pandigital Kobo device interface'
    gui_name = 'PD Novel (Kobo)'
    description = _('Communicate with the Pandigital Novel')

    BCD = [0x222]

    EBOOK_DIR_MAIN = 'eBooks'

    def upload_cover(self, path: str, filename: str, metadata: Metadata, filepath: str) -> None:
        coverdata = getattr(metadata, 'thumbnail', None)
        if coverdata and coverdata[2]:
            dirpath = os.path.join(path, '.thumbnail')
            if not os.path.exists(dirpath):
                os.makedirs(dirpath)
            with open(os.path.join(dirpath, filename + '.jpg'), 'wb') as coverfile:
                coverfile.write(coverdata[2])
                fsync(coverfile)


class VELOCITYMICRO(USBMS):
    name = 'VelocityMicro device interface'
    gui_name = 'VelocityMicro'
    description = _('Communicate with the VelocityMicro')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'linux', 'osx']
    FORMATS = ['epub', 'pdb', 'txt', 'html', 'pdf']

    VENDOR_ID = [0x18D1]
    PRODUCT_ID = [0xB015]
    BCD = [0x224]

    VENDOR_NAME = 'ANDROID'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = '__UMS_COMPOSITE'

    EBOOK_DIR_MAIN = 'eBooks'
    SUPPORTS_SUB_DIRS = False


class GEMEI(USBMS):
    name = 'Gemei Device Interface'
    gui_name = 'GM2000'
    description = _('Communicate with the GM2000')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'chm', 'html', 'pdb', 'pdf', 'txt']

    VENDOR_ID = [0x07C4]
    PRODUCT_ID = [0xA4A5]
    BCD = None

    VENDOR_NAME = 'CHINA'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = 'CHIP'

    EBOOK_DIR_MAIN = 'eBooks'
    SUPPORTS_SUB_DIRS = True


class LUMIREAD(USBMS):
    name = 'Acer Lumiread Device Interface'
    gui_name = 'Lumiread'
    description = _('Communicate with the Acer Lumiread')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'pdf', 'mobi', 'chm', 'txt', 'doc', 'docx', 'rtf']

    VENDOR_ID = [0x1025]
    PRODUCT_ID = [0x048D]
    BCD = [0x323]

    EBOOK_DIR_MAIN = EBOOK_DIR_CARD_A = 'books'
    SUPPORTS_SUB_DIRS = True

    THUMBNAIL_HEIGHT = 200

    VENDOR_NAME = 'ACER'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = 'LUMIREAD_600'

    def upload_cover(self, path: str, filename: str, metadata: Metadata, filepath: str) -> None:
        thumbnail = metadata.thumbnail
        # (width, height, data) or None, see update_thumbnail() in gui2/device.py
        assert thumbnail is None or isinstance(thumbnail, tuple)
        if thumbnail and thumbnail[-1]:
            cfilepath = filepath.replace('/', os.sep)
            cfilepath = cfilepath.replace(os.sep + 'books' + os.sep, os.sep + 'covers' + os.sep, 1)
            pdir = os.path.dirname(cfilepath)
            if not os.path.exists(pdir):
                os.makedirs(pdir)
            with open(cfilepath + '.jpg', 'wb') as f:
                f.write(thumbnail[-1])
                fsync(f)


class ALURATEK_COLOR(USBMS):
    name = 'Aluratek Color Device Interface'
    gui_name = 'Aluratek Color'
    description = _('Communicate with the Aluratek Color')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'txt', 'pdf']

    VENDOR_ID = [0x1F3A]
    PRODUCT_ID = [0x1000]
    BCD = [0x0002]

    EBOOK_DIR_MAIN = EBOOK_DIR_CARD_A = 'books'

    VENDOR_NAME = ['USB_2.0', 'EZREADER', 'C4+', 'WOXTER', 'KIANO', 'SAD', 'LARK']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = [
        'USB_FLASH_DRIVER',
        '.',
        'TOUCH',
        'SCRIBA_190',
        'BOOKYLIGHT',
        'SAPIENS_V2',
        'EBOOK',
    ]
    SCAN_FROM_ROOT = True
    SUPPORTS_SUB_DIRS_FOR_SCAN = True


class TREKSTOR(USBMS):
    name = 'Trekstor E-book player device interface'
    gui_name = 'Trekstor'
    description = _('Communicate with the Trekstor')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'txt', 'pdf']

    VENDOR_ID = [0x1E68]
    PRODUCT_ID = [
        0x0041,
        0x0042,
        0x0052,
        0x004E,
        0x0056,
        0x0067,  # This is for the Pyrus Mini
        0x006F,  # This is for the Pyrus Maxi
        0x003E,  # This is for the EBOOK_PLAYER_5M https://bugs.launchpad.net/bugs/792091
        0x05C,  # This is for the 4ink https://www.mobileread.com/forums/showthread.php?t=191318
        0x006C,  # This is for the 4ink https://www.mobileread.com/forums/showthread.php?t=218273
        0x006D,  # Another Pyrus? https://www.mobileread.com/forums/showthread.php?t=231982
        0x73,  # This is for the Pyrus 2 LED https://bugs.launchpad.net/bugs/1376018
    ]
    BCD = [0x0002, 0x100, 0x0222, 0x2]

    EBOOK_DIR_MAIN = 'Ebooks'

    VENDOR_NAME = 'TREKSTOR'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = [
        'EBOOK_PLAYER_7',
        'EBOOK_PLAYER_5M',
        'EBOOK-READER_3.0',
        'EREADER_PYRUS',
        'PYRUS_MINI',
        'PYRUS_MAXI',
        'PYRUS_2_LED',
    ]
    SUPPORTS_SUB_DIRS = True
    SUPPORTS_SUB_DIRS_DEFAULT = False


class EEEREADER(USBMS):
    name = 'Asus EEE Reader device interface'
    gui_name = 'EEE Reader'
    description = _('Communicate with the EEE Reader')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'txt', 'pdf']

    VENDOR_ID = [0x0B05]
    PRODUCT_ID = [0x178F, 0x17A1]
    BCD = [0x0319]

    EBOOK_DIR_MAIN = EBOOK_DIR_CARD_A = 'Book'

    VENDOR_NAME = ['LINUX', 'ASUS']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['FILE-STOR_GADGET', 'EEE_NOTE']


class ADAM(USBMS):
    name = 'Notion Ink Adam device interface'
    gui_name = 'Adam'

    description = _('Communicate with the Adam tablet')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'pdf', 'doc']

    VENDOR_ID = [0x0955]
    PRODUCT_ID = [0x7100]
    BCD = [0x9999]

    EBOOK_DIR_MAIN = 'eBooks'

    VENDOR_NAME = 'NI'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['ADAM']
    SUPPORTS_SUB_DIRS = True


class NEXTBOOK(USBMS):
    name = 'Nextbook device interface'
    gui_name = 'Nextbook'
    description = _('Communicate with the Nextbook Reader')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'fb2', 'txt', 'pdf']

    VENDOR_ID = [0x05E3]
    PRODUCT_ID = [0x0726]
    BCD = [0x021A]

    EBOOK_DIR_MAIN = ''

    VENDOR_NAME = ['NEXT2', 'BK7005']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['1.0.14', 'PLAYER']
    SUPPORTS_SUB_DIRS = True
    THUMBNAIL_HEIGHT = 120

    # def upload_cover(self, path, filename, metadata, filepath):
    #     if metadata.thumbnail and metadata.thumbnail[-1]:
    #         path = path.replace('/', os.sep)
    #         is_main = path.startswith(self._main_prefix)
    #         prefix = None
    #         if is_main:
    #             prefix = self._main_prefix
    #         else:
    #             if self._card_a_prefix and \
    #                 path.startswith(self._card_a_prefix):
    #                 prefix = self._card_a_prefix
    #             elif self._card_b_prefix and \
    #                     path.startswith(self._card_b_prefix):
    #                 prefix = self._card_b_prefix
    #         if prefix is None:
    #             prints('WARNING: Failed to find prefix for:', filepath)
    #             return
    #         thumbnail_dir = os.path.join(prefix, '.Cover')
    #
    #         relpath = os.path.relpath(filepath, prefix)
    #         if relpath.startswith('..\\'):
    #             relpath = relpath[3:]
    #         thumbnail_dir = os.path.join(thumbnail_dir, relpath)
    #         if not os.path.exists(thumbnail_dir):
    #             os.makedirs(thumbnail_dir)
    #         with open(os.path.join(thumbnail_dir, filename+'.jpg'), 'wb') as f:
    #             f.write(metadata.thumbnail[-1])
    #             fsync(f)


class MOOVYBOOK(USBMS):
    name = 'Moovybook device interface'
    gui_name = 'Moovybook'
    description = _('Communicate with the Moovybook Reader')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'txt', 'pdf']

    VENDOR_ID = [0x1CAE]
    PRODUCT_ID = [0x9B08]
    BCD = [0x02]

    EBOOK_DIR_MAIN = ''

    SUPPORTS_SUB_DIRS = True

    def get_main_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        return 'Books' if for_upload else self.EBOOK_DIR_MAIN


class COBY(USBMS):
    name = 'COBY MP977 device interface'
    gui_name = 'COBY'
    description = _('Communicate with the COBY')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'pdf']

    VENDOR_ID = [0x1E74]
    PRODUCT_ID = [0x7121]
    BCD = [0x02]
    VENDOR_NAME = 'USB_2.0'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = 'MP977_DRIVER'

    EBOOK_DIR_MAIN = ''

    SUPPORTS_SUB_DIRS = False

    def get_carda_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        if for_upload:
            return 'eBooks'
        return self.EBOOK_DIR_CARD_A


class EX124G(USBMS):
    name = 'Motorola Ex124G device interface'
    gui_name = 'Ex124G'
    description = _('Communicate with the Ex124G')

    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['mobi', 'prc', 'azw']

    VENDOR_ID = [0x0E8D]
    PRODUCT_ID = [0x0002]
    BCD = [0x0100]
    VENDOR_NAME = 'MOTOROLA'
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = '_PHONE'

    EBOOK_DIR_MAIN = 'eBooks'

    SUPPORTS_SUB_DIRS = False

    def get_carda_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        if for_upload:
            return 'eBooks'
        return self.EBOOK_DIR_CARD_A


class WAYTEQ(USBMS):
    name = 'WayteQ device interface'
    gui_name = 'WayteQ xBook'
    description = _('Communicate with the WayteQ and SPC Dickens Readers')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'mobi', 'prc', 'fb2', 'txt', 'pdf', 'html', 'rtf', 'chm', 'djvu', 'doc']

    VENDOR_ID = [0x05E3, 0x05E8]
    PRODUCT_ID = [0x0726, 0x0728]
    BCD = [0x0222]

    EBOOK_DIR_MAIN = 'Documents'
    SCAN_FROM_ROOT = True

    VENDOR_NAME = ['ROCKCHIP', 'CBR']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['RK28_SDK_DEMO', 'EINK_EBOOK_READE']
    SUPPORTS_SUB_DIRS = True

    def get_gui_name(self) -> str:
        try:
            detected_device = self.detected_device
            assert detected_device is not None
            if detected_device.idVendor == 0x05E8:
                return 'SPC Dickens'
        except Exception:
            pass
        return self.gui_name

    def get_carda_ebook_dir(self, for_upload: bool = False) -> str | list[str]:
        if for_upload:
            return 'Documents'
        return self.EBOOK_DIR_CARD_A

    def windows_sort_drives(self, drives: dict[str, str]) -> dict[str, str]:
        if len(drives) < 2:
            return drives
        main = drives.get('main')
        carda = drives.get('carda')
        if main and carda:
            drives['main'] = carda
            drives['carda'] = main
        return drives

    def linux_swap_drives(self, drives: list[str | None]) -> list[str | None]:
        # See https://bugs.launchpad.net/bugs/1151901
        if len(drives) < 2 or not drives[0] or not drives[1]:
            return drives
        drives = list(drives)
        t = drives[0]
        drives[0] = drives[1]
        drives[1] = t
        return drives

    def osx_sort_names(self, names: dict[str, str]) -> dict[str, str]:
        if len(names) < 2:
            return names
        main = names.get('main')
        card = names.get('carda')

        if main is not None and card is not None:
            names['main'] = card
            names['carda'] = main

        return names


class WOXTER(USBMS):
    name = 'Woxter Scriba device interface'
    gui_name = 'Woxter Scriba'
    description = _('Communicate with the Woxter Scriba reader')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']

    # Ordered list of supported formats
    FORMATS = ['epub', 'mobi', 'fb2', 'txt', 'pdf', 'html', 'rtf', 'djvu', 'doc']

    VENDOR_ID = [0x2207]
    PRODUCT_ID = [0x2818]
    BCD = [0x0100]

    EBOOK_DIR_MAIN = 'Books'
    SCAN_FROM_ROOT = True
    SUPPORTS_SUB_DIRS = True

    VENDOR_NAME = ['ROCKCHIP', 'TEXET']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['EREADER', 'TB-146SE']


class POCKETBOOK626(USBMS):
    name = 'PocketBook Touch Lux 2'
    gui_name = 'PocketBook Touch Lux 2'
    description = _('Communicate with the PocketBook Touch Lux 2 and Inkpad X readers')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']
    # Ordered list of supported formats
    FORMATS = ['epub', 'pdf', 'fb2', 'txt', 'pdf', 'html', 'djvu', 'doc', 'docx', 'rtf', 'chm']
    VENDOR_ID = [0xFFFE]
    PRODUCT_ID = [0x0001]
    BCD = [0x0230, 0x101]

    EBOOK_DIR_MAIN = 'Books'
    SCAN_FROM_ROOT = True
    SUPPORTS_SUB_DIRS = True

    VENDOR_NAME = ['USB_2.0']
    WINDOWS_MAIN_MEM = WINDOWS_CARD_A_MEM = ['USB_FLASH_DRIVER']


class VIVLIO(POCKETBOOK626):
    # Vivlio readers are rebranded PocketBooks sharing their USB ids, so we
    # identify them by the USB product string. The Vivlio Light (PB629)
    # reports manufacturer Obreey and product Vivlio.
    name = 'Vivlio Device Interface'
    gui_name = 'Vivlio'
    description = _('Communicate with Vivlio readers')
    VENDOR_ID = {0xFFFE: {0x0001: [0x0101]}}

    @classmethod
    def can_handle(cls, device_info: USBDeviceInfo, debug: bool = False) -> bool:
        return (device_info[4] or '').strip().upper() == 'VIVLIO'


class SONYDPTS1(USBMS):
    name = 'SONY DPT-S1'
    gui_name = 'SONY DPT'
    description = _('Communicate with the SONY DPT-S1')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']
    # Ordered list of supported formats
    FORMATS = ['pdf']
    VENDOR_ID = [0x054C]
    PRODUCT_ID = [0x0854]
    BCD = [0x0226]

    EBOOK_DIR_MAIN = 'Books'
    SCAN_FROM_ROOT = True
    SUPPORTS_SUB_DIRS = True

    VENDOR_NAME = ['SONY']
    WINDOWS_MAIN_MEM = ['DPT-S1']
    WINDOWS_CARD_A_MEM = ['DPT-S1__SD']


class CERVANTES(USBMS):
    name = 'Bq Cervantes Device Interface'
    gui_name = 'Bq Cervantes'
    description = _('Communicate with the Bq Cervantes')
    author = 'Kovid Goyal'
    supported_platforms = ['windows', 'osx', 'linux']
    FORMATS = ['epub', 'fb2', 'mobi', 'doc', 'rtf', 'pdf', 'txt']
    VENDOR_ID = [0x2A47]
    PRODUCT_ID = [0xAD79, 0xAD78, 0xAD77, 0xAD75]
    BCD = [0x0110]

    EBOOK_DIR_MAIN = 'Books'
    SCAN_FROM_ROOT = True
    SUPPORTS_SUB_DIRS = True
