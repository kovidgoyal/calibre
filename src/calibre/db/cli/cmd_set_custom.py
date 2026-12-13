#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING, cast

from calibre import prints
from calibre.db import _get_series_values
from calibre.srv.changes import metadata
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from optparse import Values

    from calibre.db.cache import Cache
    from calibre.db.cli.main import DBContext
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser

readonly = False
version = 0  # change this if you change signature of implementation()


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, col: str, book_id: int, val: str, append: bool) -> tuple[bool, str]:
    is_remote = notify_changes is not None
    field = db.field_metadata.custom_field_prefix + col
    with db.write_lock:
        if not db.has_id(book_id):
            return False, _('No book with id {} exists').format(book_id)
        try:
            fm = db.field_metadata[field]
        except KeyError:
            return False, _('No column with name {} exists').format(col)
        if fm['datatype'] == 'enumeration' and val and val not in fm['display']['enum_values']:
            return False, _('{0} is not a valid value for the column {1}. Valid values: {2}').format(val, col, ', '.join(fm['display']['enum_values']))
        if fm['datatype'] == 'series':
            val, s_index = _get_series_values(val)
            if s_index is None:
                s_index = db.get_next_series_num_for(val, field=field)
            db.set_field(field, {book_id: val}), db.set_field(field + '_index', {book_id: s_index})
            msg = _('Data set to: {} [{}]').format(db.field_for(field, book_id), db.field_for(field + '_index', book_id))
        else:
            if append and fm['is_multiple']:
                val = list(db.field_for(field, book_id)) + val.split(fm['is_multiple']['ui_to_list'])  # ty: ignore[invalid-assignment, invalid-argument-type]
            db.set_field(field, {book_id: val})
            val = db.field_for(field, book_id)  # ty: ignore[invalid-assignment]
            if isinstance(val, (tuple, list)):
                val = fm['is_multiple']['list_to_ui'].join(val)
            msg = _('Data set to: {}').format(val)
    if is_remote:
        notify_changes(metadata((book_id,)))
    return True, msg


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog set_custom [options] column id value

Set the value of a custom column for the book identified by id.
You can get a list of ids using the search command.
You can get a list of custom column names using the custom_columns
command. Note that for rating columns, the value is a number from 0 to 10,
in units of half stars, so to set a rating of three stars use 6. This is
different from the set_metadata command, which uses a number of stars from
0 to 5. For columns that store multiple values, separate the values with
commas, or with & for columns that store names, like authors. For series
columns, you can specify the series index in square brackets after the series
name, for example: "Series name [5]". If you do not, the index is calculated
using the preferences for series numbering, which means that setting the same
series again can change it.
    '''
        )
    )

    parser.add_option(
        '-a',
        '--append',
        default=False,
        action='store_true',
        help=_('If the column stores multiple values, append the specified values to the existing ones, instead of replacing them.'),
    )
    return parser


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    if len(args) < 3:
        raise SystemExit(_('Error: You must specify a field name, id and value'))
    ok, msg = cast('tuple[bool, str]', dbctx.run('set_custom', args[0], int(args[1]), args[2], opts.append))
    if ok:
        prints(msg)
    else:
        raise SystemExit(msg)
    return 0
