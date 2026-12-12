#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

import csv
import sys
from textwrap import TextWrapper
from typing import IO, TYPE_CHECKING, cast

from calibre import prints
from calibre.utils.localization import _
from polyglot.builtins import as_bytes

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from optparse import Values

    from calibre.db.cache import Cache
    from calibre.db.categories import Tag
    from calibre.db.cli.main import DBContext
    from calibre.ebooks.metadata.book.base import FieldMetadataDict
    from calibre.library.field_metadata import FieldMetadata
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser

readonly = True
version = 0  # change this if you change signature of implementation()


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None) -> tuple[dict[str, list[Tag]], FieldMetadata]:
    return db.get_categories(), db.field_metadata


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog list_categories [options]

Produce a report of the category information in the database. The
information is the equivalent of what is shown in the Tag browser, except
that user categories and saved searches are not included. To list saved
searches, use the saved_searches command.
'''
        )
    )

    parser.add_option(
        '-i',
        '--item_count',
        default=False,
        action='store_true',
        help=_('Output only the number of items in a category instead of the counts per item within the category'),
    )
    parser.add_option('-c', '--csv', default=False, action='store_true', help=_('Output in CSV'))
    parser.add_option(
        '--dialect',
        default='excel',
        choices=csv.list_dialects(),
        help=_('The type of CSV file to produce. Choices: {}').format(', '.join(sorted(csv.list_dialects()))),
    )
    parser.add_option(
        '-r',
        '--categories',
        default='',
        dest='report',
        help=_('Comma-separated list of category lookup names. User categories and saved searches are not supported. Default: all supported categories'),
    )
    parser.add_option(
        '-w',
        '--width',
        default=-1,
        type=int,
        help=_('The maximum width of a single line in the output. Defaults to detecting screen size.'),
    )
    return parser


def do_list(fields: Sequence[str], data: Sequence[Mapping[str, object]], opts: Values | None) -> None:
    from calibre.utils.terminal import ColoredStream, geometry

    separator = ' '
    widths = [0 for x in fields]
    for i in data:
        for j, field in enumerate(fields):
            widths[j] = max(widths[j], len(field), len(str(i[field])))

    screen_width = opts.width if opts is not None and opts.width > 0 else geometry()[0]
    if not screen_width:
        screen_width = 80
    field_width = screen_width // len(fields)
    base_widths = [min(x + 1, field_width) for x in widths]

    while sum(base_widths) < screen_width:
        adjusted = False
        for i in range(len(widths)):
            if base_widths[i] < widths[i]:
                base_widths[i] += min(screen_width - sum(base_widths), widths[i] - base_widths[i])
                adjusted = True
                break
        if not adjusted:
            break

    widths = list(base_widths)
    titles = map(
        lambda x, y: '%-*s%s' % (x - len(separator), y, separator),  # ruff: ignore[printf-string-formatting]
        widths,
        fields,
    )
    with ColoredStream(sys.stdout, fg='green'):
        prints(''.join(titles))

    wrappers = [TextWrapper(x - 1) for x in widths]

    for record in data:
        text = [wrappers[i].wrap(str(record[field])) for i, field in enumerate(fields)]
        lines = max(map(len, text))
        for l in range(lines):
            for i, field in enumerate(text):
                ft = field[l] if l < len(field) else ''
                filler = ' ' * (widths[i] - len(ft) - 1)
                print(ft + filler, end=separator)
            print()


class StdoutWriter:
    def __init__(self) -> None:
        f: IO[bytes] = getattr(sys.stdout, 'buffer', cast('IO[bytes]', sys.stdout))
        self.do_write: Callable[[bytes], int] = f.write

    def write(self, x: str | bytes) -> None:
        self.do_write(as_bytes(x))


def do_csv(fields: Sequence[str], data: Sequence[Mapping[str, object]], opts: Values) -> None:
    csv_print = csv.writer(StdoutWriter(), opts.dialect)
    csv_print.writerow(fields)
    for d in data:
        row = [d[f] for f in fields]
        csv_print.writerow(row)


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    category_data, field_metadata = cast('tuple[dict[str, list[Tag]], FieldMetadata]', dbctx.run('list_categories'))
    data = []
    report_on = [c.strip() for c in opts.report.split(',') if c.strip()]

    def category_metadata(k: str) -> FieldMetadataDict | None:
        return field_metadata.get(k)

    categories = [k for k in category_data.keys() if category_metadata(k)['kind'] not in ['user', 'search'] and (not report_on or k in report_on)]  # ty: ignore[not-subscriptable]

    categories.sort(key=lambda x: x if x[0] != '#' else x[1:])

    def fmtr(v: float | None) -> str:
        v = v or 0
        ans = f'{v:.1f}'
        ans = ans.removesuffix('.0')
        return ans

    if not opts.item_count:
        for category in categories:
            is_rating = category_metadata(category)['datatype'] == 'rating'  # ty: ignore[not-subscriptable]
            for tag in category_data[category]:
                if is_rating:
                    # The name is a string of stars, where the last one can be a half star
                    tag.name = fmtr(len(tag.name) - 0.5 * tag.name.count('⯨'))
                data.append({
                    'category': category,
                    'tag_name': tag.name,
                    'count': str(tag.count),
                    'rating': fmtr(tag.avg_rating),
                })
    else:
        for category in categories:
            data.append({
                'category': category,
                'tag_name': _('CATEGORY ITEMS'),
                'count': str(len(category_data[category])),
                'rating': '',
            })

    fields = ['category', 'tag_name', 'count', 'rating']

    func = do_csv if opts.csv else do_list
    func(fields, data, opts)

    return 0
