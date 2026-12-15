# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
from typing import IO, TYPE_CHECKING

from calibre.customize.conversion import InputFormatPlugin
from calibre.utils.localization import _

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log


class MOBIInput(InputFormatPlugin):
    name = 'MOBI Input'
    author = 'Kovid Goyal'
    description = _('Convert MOBI files (.mobi, .prc, .azw) to HTML')
    file_types = {'mobi', 'prc', 'azw', 'azw3', 'pobi'}
    commit_name = 'mobi_input'

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        self.is_kf8 = False
        self.mobi_is_joint = False

        from lxml import html

        from calibre.ebooks.mobi.reader.mobi6 import MobiReader

        parse_cache = {}
        try:
            mr = MobiReader(stream, log, options.input_encoding, options.debug_pipeline)
            if mr.kf8_type is None:
                mr.extract_content('.', parse_cache)

        except Exception:
            mr = MobiReader(stream, log, options.input_encoding, options.debug_pipeline, try_extra_data_fix=True)
            if mr.kf8_type is None:
                mr.extract_content('.', parse_cache)

        if mr.kf8_type is not None:
            log(f'Found KF8 MOBI of type {mr.kf8_type!r}')
            if mr.kf8_type == 'joint':
                self.mobi_is_joint = True
            from calibre.ebooks.mobi.reader.mobi8 import Mobi8Reader

            mr = Mobi8Reader(mr, log)
            opf = os.path.abspath(mr())
            self.encrypted_fonts = mr.encrypted_fonts
            self.is_kf8 = True
            return opf

        raw = parse_cache.pop('calibre_raw_mobi_markup', False)
        if raw:
            if isinstance(raw, str):
                raw = raw.encode('utf-8')
            with open('debug-raw.html', 'wb') as f:
                f.write(raw)
        from calibre.ebooks.oeb.base import close_self_closing_tags

        for f, root in parse_cache.items():
            raw = html.tostring(root, encoding='utf-8', method='xml', include_meta_content_type=False)
            raw = close_self_closing_tags(raw)
            with open(f, 'wb') as q:
                q.write(raw)
        accelerators['pagebreaks'] = '//h:div[@class="mbp_pagebreak"]'
        return mr.created_opf_path

    def postprocess_book(self, oeb: OEBBook, opts: Values, log: Log) -> None:
        if self.is_kf8:
            from lxml import etree

            from calibre.ebooks.mobi.reader.markup import restore_epub_types
            from calibre.ebooks.oeb.base import OEB_DOCS

            for item in oeb.manifest:
                if item.media_type in OEB_DOCS and isinstance(item.data, etree._Element):
                    item.data = restore_epub_types(item.data)
