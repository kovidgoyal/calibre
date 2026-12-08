#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

import sys
from typing import TYPE_CHECKING

from calibre import prints
from calibre.db.restore import Restore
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


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, *args: object) -> NoReturn:
    raise NotImplementedError()


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog restore_database [options]

Restore this database from the metadata stored in OPF files in each
folder of the calibre library. This is useful if your metadata.db file
has been corrupted.

WARNING: This command completely regenerates your database. You will lose
all stored per-book conversion settings and custom recipes. Library preferences
such as saved searches, user categories and plugboards are restored from the
metadata_db_prefs_backup.json file in the library folder, which the calibre
program updates when it shuts down. Changes made after that backup was written, or all
such preferences if no usable backup exists, will be lost. Restored metadata
will only be as accurate as what is found in the OPF files.

The exit status is 0 if the restore succeeded, 1 if it failed completely and
2 if the database was restored but some books or other data could not be.
    '''
        )
    )

    parser.add_option(
        '-r',
        '--really-do-it',
        default=False,
        action='store_true',
        help=_('Really do the recovery. The command will not run unless this option is specified.'),
    )
    return parser


class Progress:
    def __init__(self) -> None:
        self.total = 1

    def __call__(self, msg: str | None, step: float) -> None:
        if msg is None:
            self.total = float(step)
        else:
            prints(msg, '...', f'{int(100 * (step / self.total))}%')


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    if not opts.really_do_it:
        raise SystemExit(_('You must provide the %s option to do a recovery') % '--really-do-it')

    r = Restore(dbctx.library_path, progress_callback=Progress())
    r.start()
    r.join()

    if r.tb is not None:
        prints('Restoring database failed with error:', file=sys.stderr)
        prints(r.tb, file=sys.stderr)
        return 1

    prints('Restoring database succeeded')
    prints('old database saved as', r.olddb)
    if r.errors_occurred:
        name = 'calibre_db_restore_report.txt'
        with open(name, 'wb') as f:
            f.write(r.report.encode('utf-8'))
        prints('Some errors occurred. A detailed report was saved to', name, file=sys.stderr)
        return 2
    return 0
