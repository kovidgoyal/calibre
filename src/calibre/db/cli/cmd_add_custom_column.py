#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

import json
from typing import TYPE_CHECKING

from calibre import prints
from calibre.db.legacy import LibraryDatabase
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from optparse import Values
    from typing import NoReturn

    from calibre.db.cache import Cache
    from calibre.db.cli.main import DBContext
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser

readonly = False
version = 0  # change this if you change signature of implementation()
no_remote = True
CUSTOM_DATA_TYPES = frozenset((
    'rating',
    'text',
    'comments',
    'datetime',
    'int',
    'float',
    'bool',
    'series',
    'composite',
    'enumeration',
))


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, *args: object) -> NoReturn:
    raise NotImplementedError()


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog add_custom_column [options] label name datatype

Create a custom column. label is the machine friendly name of the column. It must
start with a letter and contain only lower case letters, digits and underscores.
It must not end with _index.
name is the human friendly name of the column, it can contain spaces.
datatype is one of: {0}
'''
        ).format(', '.join(sorted(CUSTOM_DATA_TYPES)))
    )

    parser.add_option(
        '--is-multiple',
        default=False,
        action='store_true',
        help=_(
            'This column stores tag like data (i.e. multiple comma separated values). Only applies if datatype is text or composite.'
            ' For text columns with is_names set in --display, the values are separated by & instead, like authors.'
        ),
    )
    parser.add_option(
        '--display',
        default='{}',
        help=_(
            'A dictionary of options to customize how '
            'the data in this column will be interpreted. This is a JSON '
            ' string. For enumeration columns, use '
            '--display="{\\"enum_values\\":[\\"val1\\", \\"val2\\"]}"'
            '\n'
            'There are many options that can go into the display variable.'
            'The options by column type are:\n'
            'composite: composite_template, composite_sort, make_category,'
            'contains_html, use_decorations\n'
            'datetime: date_format\n'
            'enumeration: enum_values, enum_colors, use_decorations\n'
            'int, float: number_format\n'
            'text: is_names, use_decorations\n'
            '\n'
            'The best way to find legal combinations is to create a custom '
            'column of the appropriate type in the GUI then look at the '
            'backup OPF for a book (ensure that a new OPF has been created '
            'since the column was added). You will see the JSON for the '
            '"display" for the new column in the OPF.'
        ),
    )
    return parser


def do_add_custom_column(db: LibraryDatabase, label: str, name: str, datatype: str, is_multiple: bool, display: dict[str, object]) -> None:
    num = db.create_custom_column(label, name, datatype, is_multiple, display=display)
    prints(f'Custom column created with id: {num}')


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    if len(args) < 3:
        raise SystemExit(_('You must specify label, name and datatype'))
    do_add_custom_column(dbctx.db, args[0], args[1], args[2], opts.is_multiple, json.loads(opts.display))
    # Update the stored field_metadata
    dbctx.db.close()
    db = LibraryDatabase(dbctx.db.library_path)
    m = db.field_metadata.all_metadata()
    db.new_api.set_pref('field_metadata', m)
    return 0
