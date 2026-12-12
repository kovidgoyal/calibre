#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

from typing import TYPE_CHECKING, cast

from qt.core import QToolButton

from calibre.gui2.actions import InterfaceAction
from calibre.startup import connect_lambda
from calibre.utils.config import tweaks
from calibre.utils.icu import lower as icu_lower
from calibre.utils.localization import _
from calibre.utils.search_query_parser import exact_match_search

if TYPE_CHECKING:
    from collections.abc import Iterable


class SimilarBooksAction(InterfaceAction):
    name = 'Similar Books'
    action_spec = (_('Similar books'), 'similar.png', _('Show books similar to the current book'), None)
    popup_type = QToolButton.ToolButtonPopupMode.InstantPopup
    action_type = 'current'
    action_add_menu = True

    def genesis(self) -> None:
        m = self.qaction.menu()
        assert m is not None
        for text, icon, target, shortcut in [
            (_('Books by same author'), 'user_profile.png', 'authors', 'Alt+A'),
            (_('Books in this series'), 'books_in_series.png', 'series', 'Alt+Shift+S'),
            (_('Books by this publisher'), 'publisher.png', 'publisher', 'Alt+P'),
            (_('Books with the same tags'), 'tags.png', 'tags', 'Alt+T'),
        ]:
            ac = self.create_action(spec=(text, icon, None, shortcut), attr=target)
            ac.setObjectName(target)
            m.addAction(ac)
            connect_lambda(ac.triggered, self, lambda self: self.show_similar_books(self.gui.sender().objectName()))
        ac = self.create_action(spec=(_('Ask AI for what to read next'), 'ai.png', None, 'Ctrl+Shift+A'), attr='ai')
        ac.setObjectName('ai')
        m.addAction(ac)
        ac.triggered.connect(self.ask_ai)
        ac.setVisible(not tweaks['hide_ai_features'])
        self.qaction.setMenu(m)

    def ask_ai(self) -> None:
        from calibre.gui2.dialogs.llm_book import read_next_action

        self.gui.iactions['Discuss book with AI'].ask_ai_with_action(read_next_action())

    def show_similar_books(self, typ: str, *args: object) -> None:
        idx = self.gui.library_view.currentIndex()
        if not idx.isValid():
            return
        db = self.gui.current_db
        row = idx.row()

        # Get the parameters for this search
        key = 'similar_' + typ + '_search_key'
        col = cast('str', db.prefs[key])
        match = db.prefs['similar_' + typ + '_match_kind']
        if match == 'match_all':
            join = ' and '
        else:
            join = ' or '

        # Get all the data for the current record
        mi = db.get_metadata(row)

        # Get the definitive field name to use for this search. If the field
        # is a grouped search term, the function returns the list of fields that
        # are to be searched, otherwise it returns the field name.
        loc = db.field_metadata.search_term_to_field_key(icu_lower(col))
        if isinstance(loc, list):
            # Grouped search terms are a list of fields. Get all the values,
            # pruning duplicates
            val = set()
            for f in loc:
                v = mi.get(f, None)
                if not v:
                    continue
                v = db.new_api.split_if_is_multiple_composite(f, v)
                if isinstance(v, list):
                    val.update(v)
                else:
                    val.add(v)
        else:
            # Get the value of the requested field. Can be a list or a simple
            # val. It is possible that col no longer exists, in which case fall
            # back to the default
            if col not in mi.all_field_keys():
                col = cast('str', db.prefs.defaults[key])
            val = db.new_api.split_if_is_multiple_composite(col, mi.get(col, None))
        if not val:
            return

        if isinstance(val, (str, bytes)):
            val = [val]
        vals = cast('Iterable[str]', val)
        if typ == 'authors':
            import re

            def remove_et_al(au: str) -> str:
                return re.sub(r'\s+et al\.$', '', au)

            vals = list(map(remove_et_al, vals))
        search = [exact_match_search(col, str(t)) for t in vals]
        if search:
            self.gui.search.set_search_string(join.join(search), store_in_history=True)
