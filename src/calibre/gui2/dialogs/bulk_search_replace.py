#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
The search and replace engine used by the bulk metadata edit dialog, along with
the dialog used to run a sequence of saved search/replace operations.

The engine is independent of the widgets in the bulk metadata edit dialog so
that it can be driven both by the widgets and by saved search/replace
definitions.
"""

import numbers
import unittest
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING

import regex
from qt.core import (
    QAbstractItemView,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QIcon,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSize,
    QSplitter,
    Qt,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from calibre.db.write import get_adapter
from calibre.ebooks.metadata.book.formatter import SafeFormat
from calibre.gui2 import gprefs
from calibre.gui2.widgets2 import Dialog
from calibre.utils.icu import capitalize, sort_key
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import upper as icu_upper
from calibre.utils.localization import _, __
from calibre.utils.titlecase import titlecase
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from calibre.db.cache import Cache
    from calibre.ebooks.metadata.book.base import FieldMetadataDict, Metadata
    from calibre.library.field_metadata import FieldMetadata
    from calibre.type_hints import RegexMatch

TEMPLATE_FIELD = '{template}'
SEQUENCE_PREF = 'bulk-edit-search-replace-sequence'
SAVED_ID_SUFFIX = '_id'


# The member names of the enums below are stored in saved search/replace
# definitions, so they must not be renamed.


class SearchMode(IntEnum):
    CHARACTER = 0
    REGEX = 1


class ReplaceMode(IntEnum):
    REPLACE = 0
    PREPEND = 1
    APPEND = 2


class CaseChange(IntEnum):
    NONE = 0
    LOWER = 1
    UPPER = 2
    TITLE = 3
    CAPITALIZE = 4


# The untranslated display names, indexed by the corresponding enum
MATCH_MODE_NAMES = (__('Character match'), __('Regular expression'))
REPLACE_MODE_NAMES = (__('Replace field'), __('Prepend to field'), __('Append to field'))
CASE_CHANGE_NAMES = ('', __('Lower Case'), __('Upper Case'), __('Title Case'), __('Capitalize'))


def translated(names: Sequence[str]) -> list[str]:
    # Translating the empty string would return the translation catalog header
    return [_(x) if x else '' for x in names]


def match_mode_names() -> list[str]:
    # Indexed by SearchMode
    return translated(MATCH_MODE_NAMES)


def replace_mode_names() -> list[str]:
    # Indexed by ReplaceMode
    return translated(REPLACE_MODE_NAMES)


def case_change_names() -> list[str]:
    # Indexed by CaseChange
    return translated(CASE_CHANGE_NAMES)


def case_change_function(cc: CaseChange) -> Callable[[str], str]:
    match cc:
        case CaseChange.NONE:
            return lambda x: x
        case CaseChange.LOWER:
            return icu_lower
        case CaseChange.UPPER:
            return icu_upper
        case CaseChange.TITLE:
            return titlecase
        case CaseChange.CAPITALIZE:
            return capitalize


class InvalidSavedValue(ValueError):
    def __init__(self, key: str, value: object) -> None:
        super().__init__(f'unknown value {value!r} for {key}')
        self.key, self.value = key, value


def saved_enum_value[E: IntEnum](query: Mapping[str, object], key: str, enum_type: type[E], untranslated_names: Sequence[str]) -> E | None:
    """
    Return the value of the enum stored under key in a saved search/replace,
    or None if it is not present. Older saved search/replaces only store the
    display name, translated into the interface language in use when they were
    saved, which is used if the locale independent {key}_id entry is absent.
    Raises InvalidSavedValue if the stored value is invalid.
    """
    id_key = key + SAVED_ID_SUFFIX
    val = query.get(id_key)
    if val is not None:
        if isinstance(val, str) and val in enum_type.__members__:
            return enum_type[val]
        raise InvalidSavedValue(id_key, val)
    val = query.get(key)
    if val is None:
        return None
    if isinstance(val, str):
        # Match the untranslated names as well, so that display names saved
        # with an English interface keep working in other languages
        for names in (translated(untranslated_names), untranslated_names):
            if val in names:
                return enum_type(list(names).index(val))
    raise InvalidSavedValue(key, val)


def field_display_name(field: str) -> str:
    return 'title_sort' if field == 'sort' else field


def field_from_display_name(name: str) -> str:
    return 'sort' if name == 'title_sort' else name


def search_replace_fields(fm: FieldMetadata) -> tuple[list[str], list[str]]:
    """
    Return the fields that can be searched and the fields that can be written
    to, both sorted, with the empty string as the first entry. The searchable
    fields have the template pseudo-field as their second entry.
    """
    all_fields = ['']
    writable_fields = ['']
    for f in fm:
        dt = fm[f]['datatype']
        if (
            f == 'author_sort'
            or (
                dt in ('text', 'series', 'enumeration', 'comments', 'rating')
                and fm[f].get('search_terms', None)
                and f not in ('formats', 'ondevice', 'series_sort', 'in_tag_browser')
            )
            or (dt in ('int', 'float', 'bool', 'datetime') and f not in ('id', 'timestamp'))
        ):
            all_fields.append(f)
            writable_fields.append(f)
        if dt == 'composite':
            all_fields.append(f)
    all_fields.sort()
    all_fields.insert(1, TEMPLATE_FIELD)
    writable_fields.sort()
    return all_fields, writable_fields


class InvalidSearchReplace(ValueError):
    pass


class InvalidIdentifierString(ValueError):
    def __init__(self, values: Sequence[str]) -> None:
        super().__init__(_('Invalid identifier string: {}').format(', '.join(values)))
        self.values = tuple(values)


@dataclass(frozen=True)
class SearchReplaceSpec:
    search_field: str
    search_for: str
    search_mode: SearchMode = SearchMode.CHARACTER
    template: str = ''
    src_ident: str = ''
    case_sensitive: bool = False
    replace_with: str = ''
    replace_func: CaseChange = CaseChange.NONE
    # The empty string means the same as the source field
    destination_field: str = ''
    dst_ident: str = ''
    replace_mode: ReplaceMode = ReplaceMode.REPLACE
    split_result: bool = True
    name: str = ''

    @property
    def splits_result(self) -> bool:
        # The split result option is not available in character mode
        return self.search_mode is SearchMode.CHARACTER or self.split_result

    @property
    def result_separator(self) -> str:
        return ',' if self.splits_result else ''


def spec_from_saved_query(name: str, query: Mapping[str, object], fm: FieldMetadata) -> SearchReplaceSpec:
    """
    Convert a saved search/replace, as stored by the bulk metadata edit dialog,
    into a SearchReplaceSpec. Unlike loading a saved search/replace into the
    dialog, this is strict: references to fields, modes or functions that no
    longer exist raise InvalidSearchReplace rather than silently falling back
    to defaults, since there is no chance for the user to review the result
    before it is applied.
    """

    def fail(msg: str) -> InvalidSearchReplace:
        return InvalidSearchReplace(_('The saved search/replace "{0}" is invalid: {1}').format(name, msg))

    def text(key: str) -> str:
        val = query.get(key, '')
        if val is None:
            return ''
        if not isinstance(val, str):
            raise fail(_('the value for {} is not text').format(key))
        return val

    def flag(key: str, default: bool) -> bool:
        val = query.get(key, default)
        if not isinstance(val, bool):
            raise fail(_('the value for {} is not true or false').format(key))
        return val

    def enum_value[E: IntEnum](key: str, enum_type: type[E], untranslated_names: Sequence[str], default: E) -> E:
        try:
            ans = saved_enum_value(query, key, enum_type, untranslated_names)
        except InvalidSavedValue as e:
            raise fail(_('unknown value "{0}" for {1}').format(e.value, e.key)) from None
        return default if ans is None else ans

    search_mode = enum_value('search_mode', SearchMode, MATCH_MODE_NAMES, SearchMode.CHARACTER)
    all_fields, writable_fields = search_replace_fields(fm)
    allowed_sources = writable_fields if search_mode is SearchMode.CHARACTER else all_fields
    search_field = field_from_display_name(text('search_field'))
    if not search_field:
        raise fail(_('no search field is specified'))
    if search_field not in allowed_sources:
        raise fail(_('the field "{}" does not exist or cannot be searched').format(search_field))
    destination_field = field_from_display_name(text('destination_field'))
    replace_mode = enum_value('replace_mode', ReplaceMode, REPLACE_MODE_NAMES, ReplaceMode.REPLACE)
    if search_mode is SearchMode.CHARACTER:
        # Destination and replace mode are not available in character mode
        destination_field = ''
        replace_mode = ReplaceMode.REPLACE
    elif destination_field and destination_field not in writable_fields:
        raise fail(_('the field "{}" does not exist or cannot be changed').format(destination_field))
    replace_func = enum_value('replace_func', CaseChange, CASE_CHANGE_NAMES, CaseChange.NONE)
    return SearchReplaceSpec(
        search_field=search_field,
        search_for=text('search_for'),
        search_mode=search_mode,
        template=text('s_r_template'),
        src_ident=text('s_r_src_ident'),
        case_sensitive=flag('case_sensitive', False),
        replace_with=text('replace_with'),
        replace_func=replace_func,
        destination_field=destination_field,
        dst_ident=text('s_r_dst_ident'),
        replace_mode=replace_mode,
        split_result=flag('comma_separated', True),
        name=name,
    )


def saved_query_from_spec(spec: SearchReplaceSpec) -> dict[str, object]:
    """
    The inverse of spec_from_saved_query(). The modes and case change function
    are stored both as locale independent {key}_id entries and as translated
    display names, the latter so that older calibre versions can still read
    the saved search/replace.
    """
    return {
        'name': spec.name,
        'search_field': field_display_name(spec.search_field),
        'search_mode': match_mode_names()[spec.search_mode],
        'search_mode' + SAVED_ID_SUFFIX: spec.search_mode.name,
        's_r_template': spec.template,
        's_r_src_ident': spec.src_ident,
        'search_for': spec.search_for,
        'case_sensitive': spec.case_sensitive,
        'replace_with': spec.replace_with,
        'replace_func': case_change_names()[spec.replace_func],
        'replace_func' + SAVED_ID_SUFFIX: spec.replace_func.name,
        'destination_field': field_display_name(spec.destination_field),
        's_r_dst_ident': spec.dst_ident,
        'replace_mode': replace_mode_names()[spec.replace_mode],
        'replace_mode' + SAVED_ID_SUFFIX: spec.replace_mode.name,
        'comma_separated': spec.split_result,
    }


def field_values(mi: Metadata, field: str, fm: FieldMetadata, template: str = '', ident_type: str = '') -> list[str]:
    """Return the value of field for the book as a list of strings"""
    val: object
    if not field:
        return ['']
    if field == TEMPLATE_FIELD:
        return [SafeFormat().safe_format(template, mi, _('S/R TEMPLATE ERROR'), mi)]
    ffm = fm[field]
    if field == 'sort':
        val = mi.get('title_sort', None)
    elif ffm['datatype'] == 'datetime':
        val = mi.format_field(field)[1]
    else:
        val = mi.get(field, None)
    if isinstance(val, (numbers.Number, bool)):
        val = str(val)
    elif ffm['is_csp']:
        # convert the csp dict into a list
        ids: dict[str, str] = val if isinstance(val, dict) else {}
        val = [ids.get(ident_type, '')] if ident_type else [f'{k}:{v}' for k, v in ids.items()]
    ans: list[str]
    if val is None:
        ans = []
    elif not ffm['is_multiple']:
        ans = [str(val)]
    elif ffm['datatype'] == 'composite':
        ans = [v.strip() for v in str(val).split(ffm['is_multiple']['ui_to_list'])]
    elif isinstance(val, (list, tuple)):
        ans = [str(v).replace('|', ',') for v in val] if field == 'authors' else [str(v) for v in val]
    else:
        ans = [str(val)]
    return ans or ['']


class TextReplacer:
    """The text matching and replacement part of a search/replace. Raises InvalidSearchReplace if the spec is invalid."""

    def __init__(self, spec: SearchReplaceSpec) -> None:
        self.spec = spec
        if not spec.search_for:
            raise InvalidSearchReplace(_('You must specify a search expression in the "Search for" field'))
        flags = regex.FULLCASE | regex.UNICODE
        if not spec.case_sensitive:
            flags |= regex.IGNORECASE
        try:
            if spec.search_mode is SearchMode.CHARACTER:
                self.pat = regex.compile(regex.escape(spec.search_for), flags | regex.V1)
            else:
                try:
                    self.pat = regex.compile(spec.search_for, flags | regex.V1)
                except regex.error:
                    self.pat = regex.compile(spec.search_for, flags)
        except regex.error as e:
            raise InvalidSearchReplace(error_message(e)) from e
        self.case_changer = case_change_function(spec.replace_func)

    def replacement(self, match: RegexMatch) -> str:
        rtext = self.spec.replace_with
        if self.spec.search_mode is not SearchMode.CHARACTER:
            # In character match mode the replacement text is literal
            rtext = match.expand(rtext)
        return self.case_changer(rtext)

    def __call__(self, text: str) -> str:
        ans = self.pat.sub(self.replacement, text)
        if self.spec.search_mode is SearchMode.CHARACTER:
            ans = self.case_changer(ans)
        return ans


class SearchReplace:
    """A compiled search/replace operation. Raises InvalidSearchReplace if the spec is invalid."""

    def __init__(self, spec: SearchReplaceSpec, fm: FieldMetadata) -> None:
        self.spec, self.fm = spec, fm
        self.apply_to_text = TextReplacer(spec)
        src = spec.search_field
        if src != TEMPLATE_FIELD and src not in fm:
            raise InvalidSearchReplace(_('The field "{}" does not exist').format(src))
        dest = spec.destination_field
        if not dest:
            if src == TEMPLATE_FIELD or fm[src]['datatype'] == 'composite':
                raise InvalidSearchReplace(_('You must specify a destination when source is a composite field or a template'))
            dest = src
        if dest not in search_replace_fields(fm)[1]:
            raise InvalidSearchReplace(_('The field "{}" cannot be changed').format(dest))
        self.dest = dest
        self.dest_fm: FieldMetadataDict = fm[dest]
        if self.dest_fm['is_csp'] and (not spec.dst_ident or (src == 'identifiers' and spec.dst_ident == '*')):
            raise InvalidSearchReplace(_('You must specify a destination identifier type'))

    def source_values(self, mi: Metadata) -> list[str]:
        return field_values(mi, self.spec.search_field, self.fm, self.spec.template, self.spec.src_ident)

    def __call__(self, mi: Metadata) -> list[str]:
        """Return the new value of the destination field as a list of strings"""
        val = [self.apply_to_text(s) for s in self.source_values(mi)]
        dfm = self.dest_fm
        if dfm['datatype'] == 'rating' and val[0]:
            try:
                v = int(val[0])
            except Exception:
                v = -1
            if v < 0 or v > 10:
                raise InvalidSearchReplace(_('The replacement value for a rating column must be empty or an integer between 0 and 10'))
            if self.dest == 'rating' and v % 2:
                raise InvalidSearchReplace(
                    _(
                        'The replacement value for the rating column must be empty or an even integer between 0 and 10.'
                        ' Each star is two units, so use 2, 4, 6, 8 or 10 for one to five stars'
                    )
                )
        if dfm['is_multiple']:
            if self.spec.splits_result:
                splitter = dfm['is_multiple']['ui_to_list']
                val = [x.strip() for v in val for x in v.split(splitter) if x.strip()]
            else:
                val = [v.replace(',', '') for v in val]
        if self.spec.replace_mode is not ReplaceMode.REPLACE:
            dest_val: list[str] = []
            if dfm['is_csp']:
                ids = mi.get(self.dest, None)
                ids = ids if isinstance(ids, dict) else {}
                dst_id_type = self.spec.dst_ident
                dest_val = [ids.get(dst_id_type, '')] if dst_id_type else [f'{k}:{v}' for k, v in ids.items()]
            else:
                current = mi.get(self.dest, None)
                if isinstance(current, (list, tuple)):
                    dest_val = [str(x) for x in current]
                elif current is not None:
                    dest_val = [str(current)]
            if self.spec.replace_mode is ReplaceMode.PREPEND:
                val.extend(dest_val)
            else:
                val[0:0] = dest_val
        return val

    def field_value(self, mi: Metadata) -> object:
        """
        Return the new value of the destination field in the form accepted by
        Cache.set_field(). Raises InvalidIdentifierString if the result cannot
        be converted into identifiers.
        """
        val = self(mi)
        dfm = self.dest_fm
        ans: object
        if dfm['is_multiple']:
            if dfm['is_csp']:
                dst_id_type = self.spec.dst_ident
                if dst_id_type and dst_id_type != '*':
                    ids = mi.get(self.dest, None)
                    ids = dict(ids) if isinstance(ids, dict) else {}
                    ids[dst_id_type] = ''.join(val)
                    ans = ids
                else:
                    pairs = [t.split(':', maxsplit=1) for t in val]
                    if any(len(p) != 2 for p in pairs):
                        raise InvalidIdentifierString(val)
                    ans = dict(pairs)
            else:
                ans = val
        else:
            sval = self.spec.result_separator.join(val)
            if self.dest == 'title' and not sval:
                sval = _('Unknown')
            ans = sval
        if not ans and dfm['datatype'] == 'datetime':
            ans = None
        if dfm['datatype'] == 'rating':
            if not ans or int(str(ans)) == 0:
                ans = None
            elif self.dest == 'rating':
                ans = (int(str(ans)) // 2) * 2
        return ans


def update_metadata(mi: Metadata, field: str, fm: FieldMetadata, val: object) -> None:
    """Store val, as returned by SearchReplace.field_value(), in mi the way the database would"""
    if field == 'identifiers':
        ids = val if isinstance(val, dict) else {}
        mi.set_identifiers({str(k): str(v) for k, v in ids.items()})
        return
    adapted = get_adapter(field, fm[field])(val)
    if isinstance(adapted, tuple):
        adapted = list(adapted)
    mi.set('title_sort' if field == 'sort' else field, adapted)


def run_search_replaces(operations: Sequence[SearchReplace], mi: Metadata, fm: FieldMetadata) -> dict[str, object]:
    """
    Run the operations in order on mi, with each operation seeing the results
    of the previous ones. mi is modified in place. Returns a map of field name
    to new value for every field that was changed by any of the operations,
    suitable for Cache.set_field(). Exceptions from an operation propagate.
    """
    changes: dict[str, object] = {}
    last = len(operations) - 1
    for i, op in enumerate(operations):
        val = op.field_value(mi)
        changes[op.dest] = val
        if i < last:
            update_metadata(mi, op.dest, fm, val)
    return changes


# Sequence dialog {{{


class SequenceDialog(Dialog):
    """Choose and order saved search/replace operations to run one after the other"""

    MAX_PREVIEW_BOOKS = 10

    def __init__(self, queries: Mapping[str, Mapping[str, object]], db: Cache, book_ids: Sequence[int], parent: QWidget | None = None) -> None:
        self.queries = queries
        self.db = db
        self.preview_ids = tuple(book_ids[: self.MAX_PREVIEW_BOOKS])
        self.operations: list[SearchReplace] = []
        Dialog.__init__(self, _('Run a sequence of saved search/replaces'), 'bulk-edit-search-replace-sequence', parent=parent)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        la = QLabel(
            _(
                'Check the saved search/replaces to run and drag them into the order in which they should run.'
                ' Each one operates on the result of the previous ones. Changes made in the other tabs of the'
                ' edit metadata dialog are also applied. Changes are permanent, there is no undo.'
            )
        )
        la.setWordWrap(True)
        l.addWidget(la)
        self.splitter = s = QSplitter(Qt.Orientation.Vertical, self)
        l.addWidget(s, stretch=1)

        top = QWidget(s)
        tl = QHBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        self.names = n = QListWidget(top)
        n.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        n.setDefaultDropAction(Qt.DropAction.MoveAction)
        model = n.model()
        assert model is not None
        model.rowsMoved.connect(self.update_preview)
        n.itemChanged.connect(self.update_preview)
        tl.addWidget(n)
        bl = QVBoxLayout()
        tl.addLayout(bl)
        self.up_button = b = QToolButton(top)
        b.setIcon(QIcon.ic('arrow-up.png'))
        b.setToolTip(_('Move the selected search/replace up'))
        b.clicked.connect(lambda: self.move_current(-1))
        bl.addWidget(b)
        self.down_button = b = QToolButton(top)
        b.setIcon(QIcon.ic('arrow-down.png'))
        b.setToolTip(_('Move the selected search/replace down'))
        b.clicked.connect(lambda: self.move_current(1))
        bl.addWidget(b)
        bl.addStretch(10)
        s.addWidget(top)

        bottom = QWidget(s)
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(QLabel(_('Preview of changes to the first few selected books:')))
        self.error_label = el = QLabel(bottom)
        el.setWordWrap(True)
        el.setTextFormat(Qt.TextFormat.PlainText)
        el.setStyleSheet('QLabel { color: red }')
        el.setVisible(False)
        bl.addWidget(el)
        self.preview = p = QTableWidget(0, 4, bottom)
        p.setHorizontalHeaderLabels([_('Book'), _('Field'), _('Before'), _('After')])
        p.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        vh, hh = p.verticalHeader(), p.horizontalHeader()
        assert vh is not None and hh is not None
        vh.setVisible(False)
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        bl.addWidget(p)
        s.addWidget(bottom)

        rb = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        assert rb is not None
        self.run_button = rb
        rb.setText(_('&Run'))
        l.addWidget(self.bb)
        self.populate()

    def sizeHint(self) -> QSize:
        return QSize(800, 650)

    def populate(self) -> None:
        previous = gprefs.get(SEQUENCE_PREF, None)
        previous = [x for x in previous if isinstance(x, str) and x in self.queries] if isinstance(previous, list) else []
        rest = sorted((x for x in self.queries if x not in previous), key=sort_key)
        self.names.blockSignals(True)
        for name in previous + rest:
            i = QListWidgetItem(name, self.names)
            i.setFlags(i.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            i.setFlags(i.flags() & ~Qt.ItemFlag.ItemIsDropEnabled)
            i.setCheckState(Qt.CheckState.Checked if name in previous else Qt.CheckState.Unchecked)
        self.names.blockSignals(False)
        if self.names.count():
            self.names.setCurrentRow(0)
        self.update_preview()

    def move_current(self, delta: int) -> None:
        row = self.names.currentRow()
        dest = row + delta
        if row < 0 or dest < 0 or dest >= self.names.count():
            return
        self.names.blockSignals(True)
        item = self.names.takeItem(row)
        self.names.insertItem(dest, item)
        self.names.blockSignals(False)
        self.names.setCurrentRow(dest)
        self.update_preview()

    def checked_names(self) -> list[str]:
        ans = []
        for r in range(self.names.count()):
            i = self.names.item(r)
            if i is not None and i.checkState() == Qt.CheckState.Checked:
                ans.append(i.text())
        return ans

    def build_operations(self, names: Iterable[str]) -> list[SearchReplace]:
        fm = self.db.field_metadata
        ans = []
        for name in names:
            spec = spec_from_saved_query(name, self.queries[name], fm)
            try:
                ans.append(SearchReplace(spec, fm))
            except InvalidSearchReplace as e:
                raise InvalidSearchReplace(_('The saved search/replace "{0}" is invalid: {1}').format(name, e)) from e
        return ans

    def update_preview(self, *args: object) -> None:
        self.preview.setRowCount(0)
        self.operations = []
        names = self.checked_names()
        error = ''
        rows: list[tuple[str, str, str, str]] = []
        if names:
            fm = self.db.field_metadata
            try:
                self.operations = self.build_operations(names)
                for book_id in self.preview_ids:
                    mi = self.db.get_metadata(book_id)
                    title = mi.title or ''
                    before = {op.dest: ', '.join(field_values(mi, op.dest, fm)) for op in self.operations}
                    changes = run_search_replaces(self.operations, mi, fm)
                    for field, val in changes.items():
                        update_metadata(mi, field, fm, val)
                    for field, old in before.items():
                        new = ', '.join(field_values(mi, field, fm))
                        if new != old:
                            rows.append((title, field_display_name(field), old, new))
            except Exception as e:
                self.operations = []
                error = error_message(e)
        self.error_label.setText(error)
        self.error_label.setVisible(bool(error))
        self.preview.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                i = QTableWidgetItem(text)
                i.setToolTip(text)
                self.preview.setItem(r, c, i)
        self.run_button.setEnabled(bool(self.operations))

    def accept(self) -> None:
        if not self.operations:
            return
        gprefs.set(SEQUENCE_PREF, self.checked_names())
        Dialog.accept(self)


# }}}


# Tests {{{


class TestSearchReplace(unittest.TestCase):
    def setUp(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.library.field_metadata import FieldMetadata

        self.fm = FieldMetadata()
        self.mi = Metadata('The Title', ['Author One', 'Author Two'])
        self.mi.tags = ['fiction', 'sci-fi']
        self.mi.set_identifiers({'isbn': '123', 'goodreads': '456'})

    def op(self, **kw: object) -> SearchReplace:
        return SearchReplace(SearchReplaceSpec(**kw), self.fm)  # ty: ignore[invalid-argument-type]

    def test_single_operations(self) -> None:
        o = self.op(search_field='title', search_for='title', replace_with='Book')
        self.assertEqual(o.field_value(self.mi), 'The Book')
        o = self.op(search_field='title', search_for='title', replace_with='book', replace_func=CaseChange.UPPER)
        self.assertEqual(o.field_value(self.mi), 'THE BOOK')
        o = self.op(search_field='title', search_for='title', replace_with='Book', case_sensitive=True)
        self.assertEqual(o.field_value(self.mi), 'The Title')
        o = self.op(search_field='authors', search_for=r'(\w+) (\w+)', replace_with=r'\2 \1', search_mode=SearchMode.REGEX)
        self.assertEqual(o.field_value(self.mi), ['One Author', 'Two Author'])
        o = self.op(
            search_field='title',
            search_for='^.*$',
            replace_with='new',
            search_mode=SearchMode.REGEX,
            destination_field='tags',
            replace_mode=ReplaceMode.APPEND,
        )
        self.assertEqual(o.field_value(self.mi), ['fiction', 'sci-fi', 'new'])
        o = self.op(search_field='identifiers', search_for='^.*$', replace_with='999', search_mode=SearchMode.REGEX, src_ident='isbn', dst_ident='isbn')
        self.assertEqual(o.field_value(self.mi), {'isbn': '999', 'goodreads': '456'})
        o = self.op(search_field='title', search_for='x', search_mode=SearchMode.REGEX, destination_field='identifiers', dst_ident='*')
        self.assertRaises(InvalidIdentifierString, o.field_value, self.mi)
        self.assertRaises(InvalidSearchReplace, self.op, search_field='title', search_for='')
        self.assertRaises(InvalidSearchReplace, self.op, search_field='title', search_for='(', search_mode=SearchMode.REGEX)
        self.assertRaises(InvalidSearchReplace, self.op, search_field=TEMPLATE_FIELD, search_for='x', search_mode=SearchMode.REGEX)

    def test_sequence(self) -> None:
        ops = [
            self.op(search_field='title', search_for='The ', replace_with=''),
            self.op(search_field='title', search_for='title', replace_with='name', replace_func=CaseChange.UPPER),
            self.op(search_field='tags', search_for='sci-fi', replace_with='science fiction'),
        ]
        changes = run_search_replaces(ops, self.mi, self.fm)
        self.assertEqual(changes, {'title': 'NAME', 'tags': ['fiction', 'science fiction']})
        self.assertEqual(self.mi.title, 'NAME')

    def test_saved_queries(self) -> None:
        q = {
            'search_field': 'title_sort',
            'search_mode': match_mode_names()[SearchMode.REGEX],
            'search_for': 'a',
            'replace_with': 'b',
            'replace_func': '',
            'destination_field': '',
            'replace_mode': replace_mode_names()[ReplaceMode.APPEND],
            'comma_separated': False,
            'case_sensitive': True,
        }
        spec = spec_from_saved_query('q', q, self.fm)
        self.assertEqual(spec.search_field, 'sort')
        self.assertIs(spec.search_mode, SearchMode.REGEX)
        self.assertIs(spec.replace_mode, ReplaceMode.APPEND)
        self.assertFalse(spec.split_result)
        self.assertTrue(spec.case_sensitive)
        for key, val in (('search_field', '#nonexistent'), ('search_mode', 'nonsense'), ('destination_field', 'formats'), ('case_sensitive', 'x')):
            self.assertRaises(InvalidSearchReplace, spec_from_saved_query, 'q', {**q, key: val}, self.fm)

    def test_saved_query_round_trip(self) -> None:
        import json

        specs = (
            SearchReplaceSpec(search_field='title', search_for='a.c', replace_with='X', replace_func=CaseChange.LOWER, name='c'),
            SearchReplaceSpec(
                search_field='sort',
                search_for='^(.)',
                search_mode=SearchMode.REGEX,
                case_sensitive=True,
                replace_with=r'\1',
                replace_func=CaseChange.CAPITALIZE,
                destination_field='tags',
                replace_mode=ReplaceMode.PREPEND,
                split_result=False,
                name='r',
            ),
        )
        for spec in specs:
            q = json.loads(json.dumps(saved_query_from_spec(spec)))
            loaded = spec_from_saved_query(spec.name, q, self.fm)
            self.assertEqual(loaded, spec)
            self.assertIs(type(loaded.search_mode), SearchMode)
            self.assertIs(type(loaded.replace_mode), ReplaceMode)
            self.assertIs(type(loaded.replace_func), CaseChange)
            # The locale independent values take precedence over the display
            # names, which change with the interface language
            q.update(search_mode='x', replace_mode='y', replace_func='z')
            self.assertEqual(spec_from_saved_query(spec.name, q, self.fm), spec)
            for key in ('search_mode_id', 'replace_mode_id', 'replace_func_id'):
                self.assertRaises(InvalidSearchReplace, spec_from_saved_query, 'q', {**q, key: 'nonsense'}, self.fm)
            # A null id falls back to the display name
            legacy = saved_query_from_spec(spec)
            self.assertEqual(spec_from_saved_query(spec.name, {**legacy, 'search_mode_id': None}, self.fm), spec)
        # Display names saved with an English interface are always understood
        q = {'search_field': 'title', 'search_for': 'a', 'search_mode': 'Regular expression', 'replace_func': 'Upper Case', 'replace_mode': 'Append to field'}
        spec = spec_from_saved_query('q', q, self.fm)
        self.assertEqual((spec.search_mode, spec.replace_func, spec.replace_mode), (SearchMode.REGEX, CaseChange.UPPER, ReplaceMode.APPEND))
        # A character match, replace mode search/replace must not be applied
        # as a regex or append to the field after being loaded
        self.mi.title = 'abc a.c'
        loaded = spec_from_saved_query('c', saved_query_from_spec(specs[0]), self.fm)
        self.assertEqual(SearchReplace(loaded, self.fm).field_value(self.mi), 'abc x')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestSearchReplace)


# }}}
