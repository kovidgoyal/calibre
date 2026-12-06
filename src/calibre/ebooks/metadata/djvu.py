#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

from typing import IO

from calibre import prints
from calibre.ebooks.metadata.book.base import Metadata
from calibre.utils.localization import _


def get_metadata(stream: IO[bytes], cover: bool = True) -> Metadata:
    """
    The metadata of a DjVu file: its first page as the cover. DjVu files
    rarely have a title or authors, so those are left unknown.
    """
    mi = Metadata(_('Unknown'))
    if cover:
        from calibre.ebooks.djvu.render import cover_image_in_worker

        try:
            mi.cover_data = ('jpeg', cover_image_in_worker(stream))
        except Exception as e:
            # A page the renderer does not support, such as one with JPEG
            # layers, leaves the book without a cover rather than unread
            prints(f'Could not read the cover of the DjVu file: {e}')
    return mi
