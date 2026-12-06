# License: GPLv3 Copyright: 2011, Anthon van der Neut <anthon@mnt.org>

import os
from io import BytesIO
from typing import IO, TYPE_CHECKING, cast

from calibre.customize.conversion import InputFormatPlugin
from calibre.utils.localization import _

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log


class DJVUInput(InputFormatPlugin):
    name = 'DJVU Input'
    author = 'Anthon van der Neut'
    description = _('Convert OCR-ed DJVU files (.djvu) to HTML')
    file_types = {'djvu', 'djv'}
    commit_name = 'djvu_input'

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> OEBBook:
        from calibre.ebooks.txt.processor import convert_basic

        stdout = BytesIO()
        from calibre.ebooks.djvu.djvu import DJVUFile

        x = DJVUFile(stream)
        x.get_text(stdout)
        raw_text = stdout.getvalue()
        if not raw_text:
            raise ValueError(
                'The DJVU file contains no text, only images, probably page scans. calibre only supports conversion of DJVU files with actual text in them.'
            )

        html = convert_basic(raw_text.replace(b'\n', b' ').replace(b'\037', b'\n\n'))
        # Run the HTMLized text through the html processing plugin.
        from calibre.customize.ui import plugin_for_input_format

        html_input = plugin_for_input_format('html')
        assert html_input is not None
        for opt in html_input.options:
            setattr(options, opt.option.name, opt.recommended_value)
        options.input_encoding = 'utf-8'
        base = os.getcwd()
        htmlfile = os.path.join(base, 'index.html')
        c = 0
        while os.path.exists(htmlfile):
            c += 1
            htmlfile = os.path.join(base, f'index{c}.html')
        with open(htmlfile, 'wb') as f:
            f.write(html.encode('utf-8'))
        odi = options.debug_pipeline
        options.debug_pipeline = None
        # Generate oeb from html conversion.
        with open(htmlfile, 'rb') as f:
            oeb = html_input.convert(f, options, 'html', log, {})
            assert oeb is not None and not isinstance(oeb, str)  # HTML input returns an OEBBook
        options.debug_pipeline = odi
        os.remove(htmlfile)

        # Set metadata from file.
        from contextlib import nullcontext

        from calibre.customize.ui import get_file_type_metadata, quick_metadata
        from calibre.ebooks.oeb.transforms.metadata import meta_info_to_oeb_metadata

        # A cover given to the conversion replaces the first page, which then
        # need not be rendered, unless the cover of the file is preferred
        given_cover = getattr(options, 'cover', None) and not getattr(options, 'prefer_metadata_cover', False)
        with quick_metadata if given_cover else nullcontext():
            mi = get_file_type_metadata(stream, file_ext)
        meta_info_to_oeb_metadata(mi, oeb.metadata, log)
        fmt, cdata = mi.cover_data
        if cdata:
            from calibre import guess_type

            cover_name = f'cover.{fmt}'
            id, href = oeb.manifest.generate('cover', cover_name)
            oeb.manifest.add(id, href, cast('str', guess_type(cover_name)[0]), data=cdata)
            oeb.guide.add('cover', 'Cover', href)

        return oeb
