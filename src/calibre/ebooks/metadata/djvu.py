#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

from typing import IO

from calibre.ebooks.metadata.book.base import Metadata
from calibre.utils.localization import _


def get_metadata(stream: IO[bytes], cover: bool = True) -> Metadata:
    """
    The metadata of a DjVu file: its first page as the cover. DjVu files
    rarely have a title or authors, so those are left unknown.
    """
    mi = Metadata(_('Unknown'))
    if cover:
        from calibre.ebooks.djvu.render import cover_image

        stream.seek(0)
        try:
            mi.cover_data = ('jpeg', cover_image(stream.read()))
        except Exception:
            # A page the renderer does not support, such as one with JPEG
            # layers, leaves the book without a cover rather than unread
            import traceback

            traceback.print_exc()
    return mi
