# License: GPLv3 Copyright: 2009, Kovid Goyal kovid@kovidgoyal.net

"""
ebook-meta
"""

import os
import sys
import unicodedata
from typing import IO, TYPE_CHECKING

from calibre import prints
from calibre.customize.ui import apply_null_fields, force_identifiers, metadata_readers, metadata_writers
from calibre.ebooks.lrf.meta import LRFMetaFile
from calibre.ebooks.metadata import MetaInformation, authors_to_sort_string, string_to_authors, title_sort
from calibre.ebooks.metadata.meta import get_metadata, set_metadata
from calibre.utils.config import StringConfig
from calibre.utils.date import parse_date
from calibre.utils.localization import _

if TYPE_CHECKING:
    from multiprocessing.synchronize import Lock
    from optparse import Values

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.config import OptionParser

USAGE = _('%prog ebook_file [options]\n') + _('''
Read/Write metadata from/to e-book files.

Supported formats for reading metadata: {0}

Supported formats for writing metadata: {1}

Different file types support different kinds of metadata. If you try to set
some metadata on a file type that does not support it, the metadata will be
silently ignored.

To remove the comments, publisher, series, rating, tags, book producer,
language or published date from a file, set them to an empty value, for
example: --tags "". Not all file types support removing every field.

Note that if an OPF file with the same base name as the e-book file is present
in the same folder, for example book.opf next to book.epub, the metadata from
it takes precedence over the metadata embedded in the e-book file. This applies
when writing metadata as well, so changing one field can cause metadata from
that OPF file to be written into the e-book file. To read or edit only the
embedded metadata, work on a copy of the e-book file in a folder without the
matching OPF file.
''')


def config() -> StringConfig:
    c = StringConfig('')
    c.add_opt('title', ['-t', '--title'], help=_('Set the title.'))
    c.add_opt(
        'authors',
        ['-a', '--authors'],
        help=_('Set the authors. Multiple authors should be separated by the & character. Author names should be in the order Firstname Lastname.'),
    )
    c.add_opt(
        'title_sort',
        ['--title-sort'],
        help=_('The version of the title to be used for sorting. If unspecified, and the title is specified, it will be auto-generated from the title.'),
    )
    c.add_opt(
        'author_sort',
        ['--author-sort'],
        help=_('String to be used when sorting by author. If unspecified, and the author(s) are specified, it will be auto-generated from the author(s).'),
    )
    c.add_opt('cover', ['--cover'], help=_('Set the cover to the specified file.'))
    c.add_opt('comments', ['-c', '--comments'], help=_('Set the e-book description.'))
    c.add_opt('publisher', ['-p', '--publisher'], help=_('Set the e-book publisher.'))
    c.add_opt('category', ['--category'], help=_('Set the book category.'))
    c.add_opt('series', ['-s', '--series'], help=_('Set the series this e-book belongs to.'))
    c.add_opt('series_index', ['-i', '--index'], help=_('Set the index of the book in this series.'))
    c.add_opt('rating', ['-r', '--rating'], help=_('Set the rating as a number of stars between 0.5 and 5.'))
    c.add_opt('isbn', ['--isbn'], help=_('Set the ISBN of the book.'))
    c.add_opt(
        'identifiers',
        ['--identifier'],
        action='append',
        help=_(
            'Set the identifiers for the book, can be specified multiple times.'
            ' For example: --identifier uri:{} --identifier isbn:12345'
            ' To remove an identifier, specify no value, --identifier isbn:'
            ' Note that for EPUB files, an identifier marked as the package identifier cannot be removed.'
        ).format('https://acme.com'),
    )
    c.add_opt('tags', ['--tags'], help=_('Set the tags for the book. Should be a comma separated list.'))
    c.add_opt('book_producer', ['-k', '--book-producer'], help=_('Set the book producer.'))
    c.add_opt('language', ['-l', '--language'], help=_('Set the language.'))
    c.add_opt('pubdate', ['-d', '--date'], help=_('Set the published date.'))

    c.add_opt(
        'get_cover',
        ['--get-cover'],
        help=_(
            'Get the cover from the e-book and save it as the specified file.'
            ' If the e-book has no cover, a message is printed and the specified file is not created or modified.'
        ),
    )
    c.add_opt(
        'disallow_rendered_cover',
        ['--disallow-rendered-cover'],
        action='store_true',
        help=_('For formats like EPUB that use a "default cover" of the first page rendered, disallow such default covers'),
    )

    c.add_opt('to_opf', ['--to-opf'], help=_('Specify the name of an OPF file. The metadata will be written to the OPF file.'))
    c.add_opt(
        'from_opf',
        ['--from-opf'],
        help=_(
            'Read metadata from the specified OPF file and use it to '
            'set metadata in the e-book. Metadata specified on the '
            'command line will override metadata read from the OPF file. '
            'Note that tags from the OPF file are merged with the existing tags '
            'in the e-book. To replace the existing tags, specify the complete '
            'list of tags with --tags as well.'
        ),
    )

    c.add_opt('lrf_bookid', ['--lrf-bookid'], help=_('Set the BookID in LRF files'))
    return c


#: The options that clear a field when set to an empty value, and the names of
#: the fields in Metadata
CLEARABLE_FIELDS = {
    'comments': 'comments',
    'publisher': 'publisher',
    'series': 'series',
    'rating': 'rating',
    'tags': 'tags',
    'book_producer': 'book_producer',
    'language': 'languages',
    'pubdate': 'pubdate',
}


def filetypes() -> set[str]:
    readers: set[str] = set()
    for r in metadata_readers():
        readers = readers.union(set(r.file_types))
    return readers


def option_parser() -> OptionParser:
    writers: set[str] = set()
    for w in metadata_writers():
        writers = writers.union(set(w.file_types))
    ft, w = ', '.join(sorted(filetypes())), ', '.join(sorted(writers))
    return config().option_parser(USAGE.format(ft, w))


def normalize(x: str) -> str:
    return unicodedata.normalize('NFC', x)


def do_set_metadata(opts: Values, mi: Metadata, stream: IO[bytes], stream_type: str) -> None:
    mi = MetaInformation(mi)
    for x in ('guide', 'toc', 'manifest', 'spine'):
        setattr(mi, x, None)
    if stream_type == 'pdf':
        # The Info creator and XMP CreatorTool can differ. Leave each in place
        # unless a new book producer is supplied by the OPF or command line.
        mi.book_producer = None

    from_opf = getattr(opts, 'from_opf', None)
    if from_opf is not None:
        from calibre.ebooks.metadata.opf2 import OPF, is_default_book_producer

        with open(from_opf, 'rb') as f:
            opf_mi = OPF(f).to_book_metadata()
        # OPF files generated by calibre name calibre as the book producer when
        # there is none, which must not replace the creator of a PDF
        if stream_type == 'pdf' and opf_mi.book_producer and is_default_book_producer(opf_mi.book_producer):
            opf_mi.book_producer = None
        mi.smart_update(opf_mi)
        # Generate the sort values for a title or authors from the OPF that have
        # no sort value, so that the sort values for the old title or authors are not kept
        if not opf_mi.is_null('title') and opf_mi.is_null('title_sort'):
            mi.title_sort = title_sort(mi.title)
        if not opf_mi.is_null('authors') and opf_mi.is_null('author_sort'):
            mi.author_sort = authors_to_sort_string(mi.authors)

    # Fields set to an empty value on the command line are removed from the
    # file. Other fields that are null keep the values in the file, as they
    # can be null only because they could not be read.
    null_fields = {field for name, field in CLEARABLE_FIELDS.items() if isinstance(val := getattr(opts, name, None), str) and not val.strip()}
    old_identifiers = mi.get_identifiers()
    for pref in config().option_set.preferences:
        if pref.name in (
            'to_opf',
            'from_opf',
            'authors',
            'title_sort',
            'author_sort',
            'get_cover',
            'cover',
            'tags',
            'lrf_bookid',
            'identifiers',
            'rating',
        ):
            continue
        val = getattr(opts, pref.name, None)
        if val is not None:
            setattr(mi, pref.name, val)
    if getattr(opts, 'authors', None) is not None:
        mi.authors = string_to_authors(opts.authors)
        mi.author_sort = authors_to_sort_string(mi.authors)
    if getattr(opts, 'author_sort', None) is not None:
        mi.author_sort = opts.author_sort
    if getattr(opts, 'title_sort', None) is not None:
        mi.title_sort = opts.title_sort
    elif getattr(opts, 'title', None) is not None:
        mi.title_sort = title_sort(opts.title)
    if getattr(opts, 'tags', None) is not None:
        mi.tags = [t for t in (t.strip() for t in opts.tags.split(',')) if t]
    if getattr(opts, 'series', None) is not None:
        mi.series = opts.series.strip()
    if getattr(opts, 'series_index', None) is not None:
        mi.series_index = float(opts.series_index.strip())
    if 'rating' in null_fields:
        mi.rating = None
    elif getattr(opts, 'rating', None) is not None:
        try:
            rating = float(opts.rating.strip())
        except ValueError:
            raise SystemExit(_('The rating must be a number, not: {}').format(opts.rating))
        if not 0.5 <= rating <= 5:
            raise SystemExit(_('The rating must be between 0.5 and 5, not: {}').format(opts.rating))
        # The rating is specified in stars, calibre stores ratings out of 10
        mi.rating = rating * 2
    if 'pubdate' in null_fields:
        mi.pubdate = None
    elif getattr(opts, 'pubdate', None) is not None:
        mi.pubdate = parse_date(opts.pubdate, assume_utc=False, as_utc=False)
    if getattr(opts, 'identifiers', None):
        # Work on a copy so the identifiers of the metadata passed in are not changed
        mi.set_identifiers(mi.get_identifiers())
        for x in opts.identifiers:
            typ, val = x.partition(':')[0::2]
            # set_identifier() normalizes the type and removes the identifier if the value is empty
            mi.set_identifier(typ, val.strip())
    if getattr(opts, 'isbn', None) is not None or getattr(opts, 'identifiers', None):
        # Formats that store the ISBN separately need it to be cleared as well
        identifiers = mi.get_identifiers()
        if 'isbn' in old_identifiers and 'isbn' not in identifiers:
            null_fields.add('isbn')
        if not identifiers:
            null_fields.add('identifiers')

    if getattr(opts, 'cover', None) is not None:
        ext = os.path.splitext(opts.cover)[1].replace('.', '').upper()
        with open(opts.cover, 'rb') as f:
            mi.cover_data = (ext, f.read())

    with force_identifiers, apply_null_fields(null_fields):
        set_metadata(stream, mi, stream_type)


def one(line: str, lock: Lock) -> None:
    import json

    rq = json.loads(line)
    ebookpath, coverpath = rq['path'], rq.get('cover', '')
    ans = {'path': ebookpath}
    if ebookpath:
        try:
            from calibre.ebooks.metadata.epub import epub_metadata_settings
            from calibre.utils.date import isoformat

            with open(ebookpath, 'rb') as stream, epub_metadata_settings(allow_rendered_cover=True):
                stream_type = os.path.splitext(ebookpath)[1].replace('.', '').lower()
                mi = get_metadata(stream, stream_type, force_read_metadata=True)

            if mi.cover_data[1] and coverpath:
                with open(coverpath, 'wb') as f:
                    f.write(mi.cover_data[1])
                    ans['cover'] = coverpath
            m: dict[str, object] = {'title': mi.title, 'authors': mi.authors}
            ans['metadata'] = m
            if not mi.is_null('series'):
                m['series'] = mi.series
                m['series_index'] = mi.series_index
            if not mi.is_null('tags'):
                m['tags'] = mi.tags
            if not mi.is_null('rating'):
                assert mi.rating is not None
                m['rating'] = float(mi.rating) / 2
            for field in ('pubdate', 'timestamp'):
                if not mi.is_null(field):
                    m[field] = isoformat(getattr(mi, field))
        except Exception as e:
            ans['error'] = str(e)
    else:
        ans['filetypes'] = tuple(filetypes())
    with lock:
        print(json.dumps(ans), file=sys.__stdout__, flush=True)


def simple_metadata_server() -> None:
    import calibre.ebooks.metadata.docx as speedup

    del speedup
    import calibre.ebooks.metadata.epub as speedup

    del speedup
    import calibre.ebooks.metadata.mobi as speedup

    del speedup
    import calibre.ebooks.metadata.pdf as speedup

    del speedup
    import multiprocessing

    lock = multiprocessing.Lock()
    for line in sys.stdin:
        line = line.strip()
        if line and os.fork() == 0:
            with open(os.devnull, 'w') as null:
                sys.stdout = null
                one(line, lock)
                break


def main(args: list[str] = sys.argv) -> int:
    parser = option_parser()
    opts, args = parser.parse_args(list(map(normalize, args)))
    if len(args) < 2:
        parser.print_help()
        prints(_('No file specified'), file=sys.stderr)
        return 1
    path = args[1]
    stream_type = os.path.splitext(path)[1].replace('.', '').lower()

    trying_to_set = False
    for pref in config().option_set.preferences:
        if pref.name in ('to_opf', 'get_cover', 'disallow_rendered_cover'):
            continue
        if getattr(opts, pref.name) is not None:
            trying_to_set = True
            break
    from calibre.ebooks.metadata.epub import epub_metadata_settings

    with open(path, 'rb') as stream, epub_metadata_settings(allow_rendered_cover=not opts.disallow_rendered_cover):
        mi = get_metadata(stream, stream_type, force_read_metadata=True)
    if trying_to_set:
        prints(_('Original metadata') + '::')
    metadata = str(mi)
    if trying_to_set:
        metadata = '\t' + '\n\t'.join(metadata.split('\n'))
    prints(metadata)

    if trying_to_set:
        with open(path, 'r+b') as stream:
            do_set_metadata(opts, mi, stream, stream_type)
            stream.seek(0)
            stream.flush()
            lrf = None
            if stream_type == 'lrf':
                if opts.lrf_bookid is not None:
                    lrf = LRFMetaFile(stream)
                    lrf.book_id = opts.lrf_bookid
            with epub_metadata_settings(allow_rendered_cover=not opts.disallow_rendered_cover):
                mi = get_metadata(stream, stream_type, force_read_metadata=True)
        prints('\n' + _('Changed metadata') + '::')
        metadata = str(mi)
        metadata = '\t' + '\n\t'.join(metadata.split('\n'))
        prints(metadata)
        if lrf is not None:
            prints('\tBookID:', lrf.book_id)

    if opts.to_opf is not None:
        from calibre.ebooks.metadata.opf2 import OPFCreator

        opf = OPFCreator(os.getcwd(), mi)
        with open(opts.to_opf, 'wb') as f:
            opf.render(f, mark_fallback_language=False)
        prints(_('OPF created in'), opts.to_opf)

    if opts.get_cover is not None:
        if mi.cover_data[1]:
            with open(opts.get_cover, 'wb') as f:
                f.write(mi.cover_data[1])
                prints(_('Cover saved to'), f.name)
        else:
            prints(_('No cover found'), file=sys.stderr)

    return 0


if __name__ == '__main__':
    sys.exit(main())
