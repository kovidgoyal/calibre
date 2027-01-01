# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read content from ereader pdb file with a 132 byte header created by Dropbook.
"""

import os
import re
import struct
from compression import zlib
from typing import IO, TYPE_CHECKING

from calibre import CurrentDir
from calibre.ebooks import DRMError
from calibre.ebooks.metadata.opf2 import OPFCreator
from calibre.ebooks.pdb.ereader import EreaderError
from calibre.ebooks.pdb.formatreader import FormatReader

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.metadata.toc import TOC
    from calibre.ebooks.pdb.header import PdbHeaderReader
    from calibre.utils.logging import Log
from calibre.utils.localization import _


class HeaderRecord:
    """
    The first record in the file is always the header record. It holds
    information related to the location of text, images, and so on
    in the file. This is used in conjunction with the sections
    defined in the file header.
    """

    def __init__(self, raw: bytes) -> None:
        (self.compression,) = struct.unpack('>H', raw[0:2])
        (self.non_text_offset,) = struct.unpack('>H', raw[12:14])
        (self.chapter_count,) = struct.unpack('>H', raw[14:16])
        (self.image_count,) = struct.unpack('>H', raw[20:22])
        (self.link_count,) = struct.unpack('>H', raw[22:24])
        (self.has_metadata,) = struct.unpack('>H', raw[24:26])
        (self.footnote_count,) = struct.unpack('>H', raw[28:30])
        (self.sidebar_count,) = struct.unpack('>H', raw[30:32])
        (self.chapter_offset,) = struct.unpack('>H', raw[32:34])
        (self.small_font_page_offset,) = struct.unpack('>H', raw[36:38])
        (self.large_font_page_offset,) = struct.unpack('>H', raw[38:40])
        (self.image_data_offset,) = struct.unpack('>H', raw[40:42])
        (self.link_offset,) = struct.unpack('>H', raw[42:44])
        (self.metadata_offset,) = struct.unpack('>H', raw[44:46])
        (self.footnote_offset,) = struct.unpack('>H', raw[48:50])
        (self.sidebar_offset,) = struct.unpack('>H', raw[50:52])
        (self.last_data_offset,) = struct.unpack('>H', raw[52:54])

        self.num_text_pages = self.non_text_offset - 1
        self.num_image_pages = self.metadata_offset - self.image_data_offset


class Reader132(FormatReader):
    def __init__(self, header: PdbHeaderReader, stream: IO[bytes], log: Log, options: Values) -> None:
        self.log = log
        self.encoding = options.input_encoding

        self.log.debug('132 byte header version found.')

        self.sections = []
        for i in range(header.num_sections):
            self.sections.append(header.section_data(i))

        self.header_record = HeaderRecord(self.section_data(0))

        if self.header_record.compression not in (2, 10):
            if self.header_record.compression in (260, 272):
                raise DRMError('eReader DRM is not supported.')
            else:
                raise EreaderError(f'Unknown book compression {self.header_record.compression}.')

        from calibre.ebooks.metadata.pdb import get_metadata

        self.mi = get_metadata(stream, False)

    def section_data(self, number: int) -> bytes:
        return self.sections[number]

    def decompress_text(self, number: int) -> str:
        if self.header_record.compression == 2:
            from calibre.ebooks.compression.palmdoc import decompress_doc

            return decompress_doc(self.section_data(number)).decode('cp1252' if self.encoding is None else self.encoding, 'replace')
        if self.header_record.compression == 10:
            return zlib.decompress(self.section_data(number)).decode('cp1252' if self.encoding is None else self.encoding, 'replace')
        # Unreachable: __init__ rejects any other compression value
        raise EreaderError(f'Unknown book compression {self.header_record.compression}.')

    def get_image(self, number: int) -> tuple[str, bytes]:
        if number < self.header_record.image_data_offset or number > self.header_record.image_data_offset + self.header_record.num_image_pages - 1:
            return 'empty', b''
        data = self.section_data(number)
        # The images are counted as all records before the metadata, which can
        # also include sidebar and footnote records
        if not data.startswith(b'PNG '):
            return '', b''
        name = data[4 : 4 + 32].strip(b'\x00').decode(self.encoding or 'cp1252')
        img = data[62:]
        return name, img

    def image_dest(self, name: str, cwd: str) -> str:
        base = os.path.abspath(cwd)
        if not base.endswith(os.sep):
            base += os.sep
        ans = os.path.abspath(os.path.join(base, name))
        if not ans.startswith(base):
            ans = ''
        return ans

    def get_text_page(self, number: int) -> str:
        """
        Only palmdoc and zlib compressed are supported. The text is
        assumed to be encoded as Windows-1252. The encoding is part of
        the eReader file spec and should always be this encoding.
        """
        if not (1 <= number <= self.header_record.num_text_pages):
            return ''

        return self.decompress_text(number)

    def extract_content(self, output_dir: str) -> str:
        from calibre.ebooks.pml.pmlconverter import PML_HTMLizer, footnote_to_html, sidebar_to_html

        output_dir = os.path.abspath(output_dir)

        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

        title = self.mi.title
        if not isinstance(title, str):
            title = title.decode('utf-8', 'replace')
        html = f'<html><head><title>{title}</title></head><body>'

        pml = ''
        for i in range(1, self.header_record.num_text_pages + 1):
            self.log.debug(f'Extracting text page {i}')
            pml += self.get_text_page(i)
        hizer = PML_HTMLizer()
        html += hizer.parse_pml(pml, 'index.html')
        toc = hizer.get_toc()

        if self.header_record.footnote_count > 0:
            html += '<br /><h1>{}</h1>'.format(_('Footnotes'))
            footnoteids = re.findall(
                r'\w+(?=\x00)',
                self.section_data(self.header_record.footnote_offset).decode('cp1252' if self.encoding is None else self.encoding),
            )
            for fid, i in enumerate(
                range(
                    self.header_record.footnote_offset + 1,
                    self.header_record.footnote_offset + self.header_record.footnote_count,
                )
            ):
                self.log.debug(f'Extracting footnote page {i}')
                if fid < len(footnoteids):
                    fid = footnoteids[fid]
                else:
                    fid = ''
                html += footnote_to_html(fid, self.decompress_text(i))

        if self.header_record.sidebar_count > 0:
            html += '<br /><h1>{}</h1>'.format(_('Sidebar'))
            sidebarids = re.findall(
                r'\w+(?=\x00)',
                self.section_data(self.header_record.sidebar_offset).decode('cp1252' if self.encoding is None else self.encoding),
            )
            for sid, i in enumerate(
                range(
                    self.header_record.sidebar_offset + 1,
                    self.header_record.sidebar_offset + self.header_record.sidebar_count,
                )
            ):
                self.log.debug(f'Extracting sidebar page {i}')
                if sid < len(sidebarids):
                    sid = sidebarids[sid]
                else:
                    sid = ''
                html += sidebar_to_html(sid, self.decompress_text(i))

        html += '</body></html>'

        with CurrentDir(output_dir):
            with open('index.html', 'wb') as index:
                self.log.debug('Writing text to index.html')
                index.write(html.encode('utf-8'))

        if not os.path.exists(os.path.join(output_dir, 'images/')):
            os.makedirs(os.path.join(output_dir, 'images/'))
        images = []
        images_dir = os.path.abspath(os.path.join(output_dir, 'images/'))
        with CurrentDir(images_dir):
            for i in range(self.header_record.num_image_pages):
                name, img = self.get_image(self.header_record.image_data_offset + i)
                if dest := self.image_dest(name, images_dir):
                    images.append(name)
                    with open(dest, 'wb') as imgf:
                        self.log.debug(f'Writing image {name} to images/')
                        imgf.write(img)

        opf_path = self.create_opf(output_dir, images, toc)

        return opf_path

    def create_opf(self, output_dir: str, images: list[str], toc: TOC) -> str:
        with CurrentDir(output_dir):
            if 'cover.png' in images:
                self.mi.cover = os.path.join('images', 'cover.png')

            opf = OPFCreator(output_dir, self.mi)

            manifest = [('index.html', None)]

            for i in images:
                manifest.append((os.path.join('images', i), None))

            opf.create_manifest(manifest)
            opf.create_spine(['index.html'])
            opf.set_toc(toc)
            with open('metadata.opf', 'wb') as opffile:
                with open('toc.ncx', 'wb') as tocfile:
                    opf.render(opffile, tocfile, 'toc.ncx')

        return os.path.join(output_dir, 'metadata.opf')

    def dump_pml(self) -> str:
        """
        This is primarily used for debugging and 3rd party tools to
        get the plm markup that comprises the text in the file.
        """
        pml = ''

        for i in range(1, self.header_record.num_text_pages + 1):
            pml += self.get_text_page(i)

        return pml

    def dump_images(self, output_dir: str) -> None:
        """
        This is primarily used for debugging and 3rd party tools to
        get the images in the file.
        """
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

        output_dir = os.path.abspath(output_dir)
        with CurrentDir(output_dir):
            for i in range(self.header_record.num_image_pages):
                name, img = self.get_image(self.header_record.image_data_offset + i)
                if dest := self.image_dest(name, output_dir):
                    with open(dest, 'wb') as imgf:
                        imgf.write(img)
