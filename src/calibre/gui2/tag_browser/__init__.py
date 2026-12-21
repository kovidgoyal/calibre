#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

from qt.core import QIcon, QSize

from calibre.gui2 import pixmap_to_data
from calibre.utils.themed_icons import save_themed_icon as _save_themed_icon

ICON_SIZE = 128


def icon_file_as_png(path: str) -> bytes:
    pm = QIcon(path).pixmap(QSize(ICON_SIZE, ICON_SIZE))
    if pm.isNull():
        raise ValueError(f'The file {path} is not a valid image')
    return pixmap_to_data(pm, format='PNG')


def save_themed_icon(src: str, dest_dir: str, dest_name: str) -> None:
    """
    Save the image at src, and any light/dark theme variants of it, as the PNG
    icon dest_name in dest_dir. See :func:`calibre.utils.themed_icons.save_themed_icon`.
    """
    _save_themed_icon(src, dest_dir, dest_name, icon_file_as_png)
