#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING, cast

from calibre.db.cli.utils import args_to_action
from calibre.utils.localization import _

readonly = False
version = 0  # change this if you change signature of implementation()
ACTIONS = ('list', 'add', 'rename', 'remove')
ACTION_DEFAULT = 'list'

from calibre import prints
from calibre.srv.changes import saved_searches

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from optparse import Values

    from calibre.db.cache import Cache
    from calibre.db.cli.main import DBContext
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser


def user_error(msg: str) -> ValueError:
    # An error caused by bad input, reported to the user without a traceback
    e = ValueError(msg)
    setattr(e, 'suppress_traceback', True)
    return e


def rename(db: Cache, old_name: str, new_name: str) -> tuple[str, str]:
    new_name = new_name.strip()
    if not new_name:
        raise user_error(_('The new name must not be empty'))
    if '"' in new_name:
        raise user_error(_('Saved search names cannot contain " (quote) characters'))
    # Hold the lock so that another client cannot create new_name between checking for it and renaming
    with db.write_lock:
        names = db._saved_search_names()
        # Names can differ only in case, so an exact match must win
        matches = [old_name] if old_name in names else [n for n in names if n.lower() == old_name.lower()]
        if not matches:
            raise user_error(_('No saved search named: {}').format(old_name))
        if len(matches) > 1:
            raise user_error(_('More than one saved search matches {0}, use one of: {1}').format(old_name, ', '.join(matches)))
        old = matches[0]
        if new_name != old:
            if any(n != old and n.lower() == new_name.lower() for n in names):
                raise user_error(_('A saved search named {} already exists').format(new_name))
            db._saved_search_rename(old, new_name)
    return old, new_name


def check_no_templates(db: Cache, query: str) -> None:
    from calibre.utils.search_query_parser import ParseException

    try:
        uses_templates = db.search_uses_templates(query)
    except ParseException as err:
        raise user_error(_('Failed to parse search query: ({0}) with error: {1}').format(query, err)) from err
    if uses_templates:
        raise user_error(_('Templates are not allowed in search expressions'))


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, action: str, *args: object) -> dict[str, str | None] | None:
    if action == 'list':
        with db.safe_read_lock:
            names = db.saved_search_names()
            return {n: db.saved_search_lookup(n) for n in names}
    if action == 'add':
        name, val = cast('tuple[str, str]', args)
        if notify_changes is not None:
            # Saved searches are used in Virtual libraries and restrictions, which are evaluated with
            # templates allowed, so remote clients must not be able to store templates in them
            check_no_templates(db, val)
        db.saved_search_add(name, val)
        if notify_changes is not None:
            notify_changes(saved_searches(added=(name,)))
        return
    if action == 'rename':
        old, new = rename(db, *cast('tuple[str, str]', args))
        if notify_changes is not None and old != new:
            notify_changes(saved_searches(removed=(old,), added=(new,)))
        return {'old_name': old, 'new_name': new}
    if action == 'remove':
        name = cast('str', args[0])
        db.saved_search_delete(name)
        if notify_changes is not None:
            notify_changes(saved_searches(removed=(name,)))
        return


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog saved_searches [options] [list|add|rename|remove]

Manage the saved searches stored in this database.

%prog saved_searches list

List the saved searches, the default action.

%prog saved_searches add search_name search_expression

Add a saved search with the specified expression. If a saved search
with that name already exists, it is replaced. Quote the search expression
if it contains spaces, for example:

    %prog saved_searches add pick 'title:Amber or title:Blue'

%prog saved_searches rename old_name new_name

Rename a saved search. An existing saved search is never replaced. Searches
that refer to the renamed one with search: still use the old name, you have to
update them yourself.

%prog saved_searches remove search_name

Remove the saved search.
    '''
        )
    )
    return parser


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    action, args = args_to_action(args, ACTIONS, default_action=ACTION_DEFAULT)
    if action == 'list':
        for name, value in cast('dict[str, str | None]', dbctx.run('saved_searches', 'list')).items():
            prints(_('Name:'), name)
            prints(_('Search string:'), value)
            print()
    elif action == 'add':
        if len(args) < 2:
            raise SystemExit(_('Error: You must specify a name and a search string'))
        if len(args) > 2:
            raise SystemExit(_('Error: Too many arguments: {}. Quote the search string if it contains spaces').format(' '.join(args[2:])))
        if '"' in args[0]:
            raise SystemExit(_('Error: Saved search names cannot contain " (quote) characters'))
        dbctx.run('saved_searches', 'add', args[0], args[1])
        prints(args[0], _('added'))
    elif action == 'rename':
        if len(args) != 2:
            raise SystemExit(_('Error: You must specify the name of the saved search and its new name'))
        try:
            ans = cast('dict[str, str] | None', dbctx.run('saved_searches', 'rename', args[0], args[1]))
        except ValueError as e:
            raise SystemExit(_('Error: {}').format(e)) from None
        # Older servers ignore actions they do not know about and return nothing
        if ans is None:
            raise SystemExit(_('Error: The calibre server is too old to rename saved searches'))
        if ans['old_name'] != ans['new_name']:
            prints(ans['old_name'], _('renamed to'), ans['new_name'])
    else:
        if len(args) < 1:
            raise SystemExit(_('Error: You must specify a name'))
        dbctx.run('saved_searches', 'remove', args[0])
        prints(args[0], _('removed'))
    return 0
