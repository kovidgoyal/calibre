#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
The search and replace widget used by the bulk metadata edit dialog.
"""

from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from qt.core import QComboBox, QCompleter, QDialog, QIcon, QInputDialog, QLabel, QLineEdit, QMenu, QScrollArea, Qt, QWidget

from calibre import prints
from calibre.gui2 import error_dialog, question_dialog
from calibre.gui2.dialogs.bulk_search_replace import (
    CASE_CHANGE_NAMES,
    MATCH_MODE_NAMES,
    REPLACE_MODE_NAMES,
    CaseChange,
    InvalidIdentifierString,
    InvalidSavedValue,
    ReplaceMode,
    SearchMode,
    SearchReplace,
    SearchReplaceSpec,
    SequenceDialog,
    TextReplacer,
    case_change_names,
    field_values,
    match_mode_names,
    replace_mode_names,
    run_search_replaces,
    saved_enum_value,
    saved_query_from_spec,
    search_replace_fields,
)
from calibre.gui2.dialogs.search_replace_ui import Ui_SearchReplaceWidget
from calibre.gui2.dialogs.template_dialog import TemplateDialog
from calibre.gui2.widgets import LineEditIndicatorsProtocol, setup_status_actions, update_status_actions
from calibre.utils.config import JSONConfig, dynamic
from calibre.utils.icu import sort_key
from calibre.utils.localization import _
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from enum import IntEnum

    from qt.core import QCheckBox, QDoubleSpinBox, QSpinBox

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.widgets import HistoryLineEdit


class SearchReplaceWidget(QScrollArea, Ui_SearchReplaceWidget):
    book_1_text: QLineEdit
    db: LibraryDatabase
    ids: list[int]
    run_sequence: Callable[[], None] | None

    match_modes = match_mode_names()
    replace_modes = replace_mode_names()

    def __init__(self, parent: QWidget | None = None) -> None:
        QScrollArea.__init__(self, parent)
        self.setupUi(self)
        setup_status_actions(cast('LineEditIndicatorsProtocol', self.test_result))

        self.error: Exception | None = None
        self.op: SearchReplace | None = None
        self.sequence: list[SearchReplace] = []
        self.set_field_calls: defaultdict[str, dict[int, object]] = defaultdict(dict)
        self.prepared = False

        self.main_heading = _(
            '<b>You can destroy your library using this feature.</b> '
            'Changes are permanent. There is no undo function. '
            'You are strongly encouraged to back up your library '
            'before proceeding.<p>'
            'Search and replace in text fields using character matching '
            'or regular expressions. '
        )
        self.character_heading = _(
            'In character mode, the field is searched for the entered '
            'search text. The text is replaced by the specified replacement '
            'text everywhere it is found in the specified field. After '
            'replacement is finished, the text can be changed to '
            'upper-case, lower-case, or title-case. If the Case-sensitive '
            'check box is checked, the search text must match exactly. If '
            'it is unchecked, the search text will match both upper- and '
            'lower-case letters'
        )
        self.regexp_heading = _(
            'In regular expression mode, the search text is an '
            'arbitrary Python-compatible regular expression. The '
            'replacement text can contain backreferences to parenthesized '
            'expressions in the pattern. The search is not anchored, '
            'and can match and replace multiple times on the same string. '
            'The modification functions (lower-case etc) are applied to the '
            'matched text, not to the field as a whole. '
            'The destination box specifies the field where the result after '
            'matching and replacement is to be assigned. You can replace '
            'the text in the field, or prepend or append the matched text. '
            'See <a href="{}">'
            "this reference</a> for more information on Python's regular "
            "expressions, and in particular the 'sub' function."
        ).format('https://docs.python.org/library/re.html')

    def heading_text(self, val: int) -> str:
        if val == 0:
            return '<p>' + self.main_heading + self.character_heading
        return '<p>' + self.main_heading + self.regexp_heading

    def prepare_search_and_replace(self, db: LibraryDatabase, ids: list[int], run_sequence: Callable[[], None] | None) -> None:
        """
        Setup the widget to operate on the books with the specified ids. Must be called exactly once.

        run_sequence is called after the user has chosen a sequence of saved
        search/replaces to run. While it runs, :attr:`sequence` contains the
        chosen operations, so calling :meth:`do_search_replace` from it will
        apply the sequence rather than the search/replace in the form. If
        run_sequence is None, the action to run a sequence is not available.
        """
        if self.prepared:
            raise RuntimeError('prepare_search_and_replace() must be called only once')
        self.prepared = True
        self.db = db
        self.ids = ids
        self.run_sequence = run_sequence

        self.search_for.initialize('bulk_edit_search_for')
        self.replace_with.initialize('bulk_edit_replace_with')
        self.template.initialize('bulk_edit_template')
        self.template.editTextChanged[str].connect(self.paint_results)
        self.edit_template_button.setIcon(QIcon.ic('edit_input.png'))
        self.edit_template_button.clicked.connect(self.edit_template_button_clicked)
        self.test_text.initialize('bulk_edit_test_test')
        self.all_fields, self.writable_fields = search_replace_fields(self.db.field_metadata)
        self.search_field.setMaxVisibleItems(25)
        self.destination_field.setMaxVisibleItems(25)
        self.testgrid.setColumnStretch(1, 1)
        self.testgrid.setColumnStretch(2, 1)
        offset = 2
        self.number_of_books = min(10, len(self.ids))
        for i in range(1, self.number_of_books + 1):
            w = QLabel(self.main_widget)
            w.setText(_('Book %d:') % i)
            self.testgrid.addWidget(w, i + offset, 0, 1, 1)
            w = QLineEdit(self.main_widget)
            w.setReadOnly(True)
            name = f'book_{i}_text'
            setattr(self, name, w)
            w.setObjectName(name)
            self.testgrid.addWidget(w, i + offset, 1, 1, 1)
            w = QLineEdit(self.main_widget)
            w.setReadOnly(True)
            name = f'book_{i}_result'
            setattr(self, name, w)
            w.setObjectName(name)
            self.testgrid.addWidget(w, i + offset, 2, 1, 1)

        ident_types = sorted(self.db.get_all_identifier_types(), key=sort_key)
        self.dst_ident.setCompleter(QCompleter(ident_types))
        try:
            self.dst_ident.setPlaceholderText(_('Enter an identifier type'))
        except Exception:
            pass
        self.src_ident.addItems(ident_types)

        for sm in SearchMode:
            self.search_mode.addItem(self.match_modes[sm], sm)
        self.search_mode.setCurrentIndex(dynamic.get('s_r_search_mode', 0))
        for rm in ReplaceMode:
            self.replace_mode.addItem(self.replace_modes[rm], rm)
        self.replace_mode.setCurrentIndex(0)

        cc_names = case_change_names()
        for cc in sorted(CaseChange, key=lambda cc: sort_key(cc_names[cc])):
            self.replace_func.addItem(cc_names[cc], cc)
        self.search_mode.currentIndexChanged.connect(self.search_mode_changed)
        self.search_field.currentIndexChanged.connect(self.search_field_changed)
        self.destination_field.currentIndexChanged.connect(self.destination_field_changed)

        self.replace_mode.currentIndexChanged.connect(self.paint_results)
        self.replace_func.currentIndexChanged.connect(self.paint_results)
        self.search_for.editTextChanged[str].connect(self.paint_results)
        self.replace_with.editTextChanged[str].connect(self.paint_results)
        self.test_text.editTextChanged[str].connect(self.paint_results)
        self.comma_separated.stateChanged.connect(self.paint_results)
        self.case_sensitive.stateChanged.connect(self.paint_results)
        self.src_ident.currentIndexChanged.connect(self.identifier_type_changed)
        self.dst_ident.textChanged.connect(self.paint_results)

        sf_completer = self.search_for.completer()
        assert sf_completer is not None
        sf_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseSensitive)
        rw_completer = self.replace_with.completer()
        assert rw_completer is not None
        rw_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseSensitive)
        sr_completer = self.template.completer()
        assert sr_completer is not None
        sr_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseSensitive)

        self.search_mode_changed(self.search_mode.currentIndex())
        self.multiple_separator.setFixedWidth(30)
        self.multiple_separator.setText(' ::: ')
        self.multiple_separator.textChanged.connect(self.separator_changed)
        self.results_count.valueChanged[int].connect(self.display_bounds_changed)
        self.starting_from.valueChanged[int].connect(self.display_bounds_changed)

        self.save_button.clicked.connect(self.save_query)
        self.more_menu = m = QMenu(self.more_button)
        self.more_button.setMenu(m)
        ac = m.addAction(QIcon.ic('trash.png'), _('&Delete the loaded search/replace'))
        assert ac is not None
        ac.triggered.connect(self.remove_query)
        if self.run_sequence:
            ac = m.addAction(QIcon.ic('format-list-ordered.png'), _('&Run a sequence of saved search/replaces...'))
            assert ac is not None
            ac.triggered.connect(self.do_sequence)

        self.queries = JSONConfig('search_replace_queries')
        self.saved_search_name = ''
        self.query_field.addItem('')
        self.query_field_values = sorted(self.queries, key=sort_key)
        self.query_field.addItems(self.query_field_values)
        self.query_field.currentIndexChanged.connect(self.query_change)
        self.query_field.setCurrentIndex(0)
        self.search_field.setCurrentIndex(0)
        self.search_field_changed(0)

    def is_active(self) -> bool:
        "Return True if there is a search/replace (or sequence) to run"
        if self.sequence:
            return True
        return bool(self.sf_itemdata(None) and self.search_for.text())

    def reset(self) -> defaultdict[str, dict[int, object]]:
        "Clear the changes accumulated by previous calls to do_search_replace() and return the new, empty, changes map"
        self.set_field_calls = defaultdict(dict)
        return self.set_field_calls

    def save_state(self) -> None:
        dynamic['s_r_search_mode'] = self.search_mode.currentIndex()

    def sf_itemdata(self, idx: int | None) -> str:
        if idx is None:
            idx = self.search_field.currentIndex()
        return str(self.search_field.itemData(idx) or '')

    def df_itemdata(self, idx: int | None) -> str:
        if idx is None:
            idx = self.destination_field.currentIndex()
        return str(self.destination_field.itemData(idx) or '')

    def current_enum[E: IntEnum](self, combo: QComboBox, enum_type: type[E]) -> E:
        ans = combo.currentData()
        # The combo box has no current item (index -1) only while it is being
        # populated, use the same default as the first item in that case
        return ans if isinstance(ans, enum_type) else enum_type(0)

    def display_bounds_changed(self, i: int) -> None:
        self.search_field_changed(self.search_field.currentIndex())

    def edit_template_button_clicked(self) -> None:
        try:
            mi = []
            for c, _id in enumerate(self.ids):
                if c >= self.number_of_books:
                    break
                mi.append(self.db.new_api.get_proxy_metadata(_id))
        except Exception as e:
            prints(f'TemplateLineEditor: exception fetching metadata: {e}')
            mi = None
        t = TemplateDialog(self, self.template.text(), mi=mi)
        t.setWindowTitle(_('Edit search/replace template'))
        if t.exec():
            self.template.setText(t.rule[1])

    def identifier_type_changed(self, idx: int) -> None:
        self.search_field_changed(self.search_field.currentIndex())
        self.paint_results(idx)

    def search_field_changed(self, idx: int) -> None:
        self.template.setVisible(False)
        self.edit_template_button.setVisible(False)
        self.template_label.setVisible(False)
        self.src_ident_label.setVisible(False)
        self.src_ident.setVisible(False)
        if idx == 1 and self.search_mode.currentIndex() == 1:  # Template and Regex
            self.template.setVisible(True)
            self.template_label.setVisible(True)
            self.edit_template_button.setVisible(True)
        elif self.sf_itemdata(idx) == 'identifiers':
            self.src_ident_label.setVisible(True)
            self.src_ident.setVisible(True)

        for i in range(self.number_of_books):
            w = getattr(self, f'book_{i + 1}_text')
            mi = self.db.get_metadata(self.ids[i], index_is_id=True)
            src = self.sf_itemdata(idx)
            t = field_values(mi, src, self.db.field_metadata, self.template.text(), self.src_ident.currentText())
            if len(t) > 1:
                t = t[self.starting_from.value() - 1 : self.starting_from.value() - 1 + self.results_count.value()]
            w.setText(str(self.multiple_separator.text()).join(t))

        if self.search_mode.currentIndex() == 0:
            self.destination_field.setCurrentIndex(idx)
        else:
            self.destination_field_changed(self.destination_field.currentIndex())
            self.paint_results(None)

    def destination_field_changed(self, idx: int) -> None:
        self.dst_ident_label.setVisible(False)
        self.dst_ident.setVisible(False)
        txt = self.df_itemdata(idx)
        if not txt:
            txt = self.sf_itemdata(None)
        if txt == 'identifiers':
            self.dst_ident_label.setVisible(True)
            self.dst_ident.setVisible(True)
        self.paint_results(None)

    def search_mode_changed(self, val: int) -> None:
        self.search_field.clear()
        self.destination_field.clear()
        if val == 0:
            for f in self.writable_fields:
                self.search_field.addItem(f if f != 'sort' else 'title_sort', f)
                self.destination_field.addItem(f if f != 'sort' else 'title_sort', f)
            self.destination_field.setCurrentIndex(0)
            self.destination_field.setVisible(False)
            self.destination_field_label.setVisible(False)
            self.replace_mode.setCurrentIndex(0)
            self.replace_mode.setVisible(False)
            self.replace_mode_label.setVisible(False)
            self.comma_separated.setVisible(False)
        else:
            self.search_field.blockSignals(True)
            self.destination_field.blockSignals(True)
            for f in self.all_fields:
                self.search_field.addItem(f if f != 'sort' else 'title_sort', f)
            for f in self.writable_fields:
                self.destination_field.addItem(f if f != 'sort' else 'title_sort', f)
            self.search_field.blockSignals(False)
            self.destination_field.blockSignals(False)
            self.destination_field.setVisible(True)
            self.destination_field_label.setVisible(True)
            self.replace_mode.setVisible(True)
            self.replace_mode_label.setVisible(True)
            self.comma_separated.setVisible(True)
        self.heading.setText(self.heading_text(val))
        self.paint_results(None)

    def separator_changed(self, txt: str) -> None:
        self.search_field_changed(self.search_field.currentIndex())

    def set_colors(self) -> None:
        tt = ''
        if self.error is not None:
            tt = error_message(self.error)
            self.test_result.setText(tt)
        update_status_actions(cast('LineEditIndicatorsProtocol', self.test_result), self.error is None, tt)
        for i in range(self.number_of_books):
            getattr(self, f'book_{i + 1}_result').setText('')

    def current_spec(self) -> SearchReplaceSpec:
        return SearchReplaceSpec(
            search_field=self.sf_itemdata(None),
            search_for=self.search_for.text(),
            search_mode=self.current_enum(self.search_mode, SearchMode),
            template=self.template.text(),
            src_ident=self.src_ident.currentText(),
            case_sensitive=self.case_sensitive.isChecked(),
            replace_with=self.replace_with.text(),
            replace_func=self.current_enum(self.replace_func, CaseChange),
            destination_field=self.df_itemdata(None),
            dst_ident=self.dst_ident.text(),
            replace_mode=self.current_enum(self.replace_mode, ReplaceMode),
            split_result=self.comma_separated.isChecked(),
        )

    def paint_results(self, txt: object) -> None:
        self.error = None
        self.op = None
        self.set_colors()
        spec = self.current_spec()
        try:
            self.test_result.setText(TextReplacer(spec)(self.test_text.text()))
            if spec.search_field:
                self.op = SearchReplace(spec, self.db.field_metadata)
        except Exception as e:
            self.error = e
            self.set_colors()
            return
        op = self.op
        if op is None:
            return

        for i in range(self.number_of_books):
            mi = self.db.get_metadata(self.ids[i], index_is_id=True)
            wr = getattr(self, f'book_{i + 1}_result')
            try:
                t = op(mi)
                if len(t) > 1 and op.dest_fm['is_multiple']:
                    t = t[self.starting_from.value() - 1 : self.starting_from.value() - 1 + self.results_count.value()]
                    t = str(self.multiple_separator.text()).join(t)
                else:
                    t = spec.result_separator.join(t)
                wr.setText(t)
            except Exception as e:
                self.error = e
                self.set_colors()
                break

    def do_search_replace(self, book_id: int) -> bool:
        """
        Run the search/replace operations for a single book, storing the
        results in :attr:`set_field_calls`. Returns False if processing of
        books should stop.
        """
        fm = self.db.field_metadata
        cache = self.db.new_api
        try:
            if self.sequence:
                changes = run_search_replaces(self.sequence, cache.get_metadata(book_id), fm)
            elif self.op is not None:
                op = self.op
                changes = {op.dest: op.field_value(cache.get_proxy_metadata(book_id))}
            else:
                return True
        except Exception as e:
            import traceback

            title = cache.field_for('title', book_id)
            if isinstance(e, InvalidIdentifierString):
                msg = _(
                    'The identifier string for book "{0}" (id {1}) is '
                    'invalid. It must be a comma-separated list of '
                    'pairs of strings separated by a colon.\n\n'
                    'Do you want to continue processing books?'
                ).format(title, book_id)
                det_msg = '\n'.join([_('Result identifier string: '), ', '.join(e.values), '-----', traceback.format_exc()])
                return question_dialog(self, _('Invalid identifier string'), msg, det_msg=det_msg, show_copy_button=True)
            msg = _('Search/replace failed for the book "{0}" (id {1}) with error: {2}\n\nDo you want to continue processing books?').format(
                title, book_id, error_message(e)
            )
            return question_dialog(self, _('Search/replace failed'), msg, det_msg=traceback.format_exc(), show_copy_button=True)
        for field, val in changes.items():
            self.set_field_calls[field][book_id] = val
        return True

    def do_sequence(self) -> None:
        if not self.queries:
            error_dialog(self, _('No saved search/replaces'), _('You must first save some search/replaces to run them as a sequence.'), show=True)
            return
        d = SequenceDialog(self.queries, self.db.new_api, self.ids, parent=self)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        self.sequence = d.operations
        try:
            if self.run_sequence:
                self.run_sequence()
        finally:
            self.sequence = []

    def remove_query(self, *args: object) -> None:
        if self.query_field.currentIndex() == 0:
            return

        if not question_dialog(
            self,
            _('Delete saved search/replace'),
            _('The selected saved search/replace will be deleted. Are you sure?'),
        ):
            return

        item_id = self.query_field.currentIndex()
        item_name = str(self.query_field.currentText())

        self.query_field.blockSignals(True)
        self.query_field.removeItem(item_id)
        self.query_field.blockSignals(False)
        self.query_field.setCurrentIndex(0)

        if item_name in list(self.queries.keys()):
            del self.queries[item_name]
            self.queries.commit()

    def save_query(self, *args: object) -> None:
        names = ['']
        names.extend(self.query_field_values)
        try:
            dex = names.index(self.saved_search_name)
        except Exception:
            dex = 0
        name = ''
        while not name:
            name, ok = QInputDialog.getItem(self, _('Save search/replace'), _('Search/replace name:'), names, dex, True)
            if not ok:
                return
            if not name:
                error_dialog(self, _('Save search/replace'), _('You must provide a name.'), show=True)
        new = True
        name = str(name)
        if name in list(self.queries.keys()):
            if not question_dialog(
                self,
                _('Save search/replace'),
                _('That saved search/replace already exists and will be overwritten. Are you sure?'),
            ):
                return
            new = False

        query = saved_query_from_spec(replace(self.current_spec(), name=name))
        query['results_count'] = self.results_count.value()
        query['starting_from'] = self.starting_from.value()
        query['multiple_separator'] = str(self.multiple_separator.text())

        self.queries[name] = query
        self.queries.commit()

        if new:
            self.query_field.blockSignals(True)
            self.query_field.clear()
            self.query_field.addItem('')
            self.query_field_values = sorted(self.queries, key=sort_key)
            self.query_field.addItems(self.query_field_values)
            self.query_field.blockSignals(False)
        self.query_field.setCurrentIndex(self.query_field.findText(name))

    def query_change(self, idx: int) -> None:
        item_name = self.query_field.currentText()
        if not item_name:
            self.reset_query_fields()
            self.saved_search_name = ''
            return
        item = self.queries.get(str(item_name), None)
        if item is None:
            self.reset_query_fields()
            return
        self.saved_search_name = item_name

        def set_text(attr: QLineEdit | HistoryLineEdit, key: str) -> None:
            try:
                attr.setText(item[key])
            except Exception:
                pass

        def set_checked(attr: QCheckBox, key: str) -> None:
            try:
                attr.setChecked(item[key])
            except Exception:
                attr.setChecked(False)

        def set_value(attr: QSpinBox | QDoubleSpinBox, key: str) -> None:
            try:
                attr.setValue(int(item[key]))
            except Exception:
                attr.setValue(0)

        def set_index(attr: QComboBox, key: str) -> None:
            try:
                attr.setCurrentIndex(attr.findText(item[key]))
            except Exception:
                attr.setCurrentIndex(0)

        def set_enum(attr: QComboBox, key: str, enum_type: type[IntEnum], untranslated_names: Sequence[str]) -> None:
            try:
                val = saved_enum_value(item, key, enum_type, untranslated_names)
            except InvalidSavedValue as e:
                prints(f'Ignoring invalid value in saved search/replace {item_name!r}: {e}')
                val = None
            attr.setCurrentIndex(0 if val is None else max(0, attr.findData(val)))

        set_enum(self.search_mode, 'search_mode', SearchMode, MATCH_MODE_NAMES)
        set_index(self.search_field, 'search_field')
        set_text(self.template, 's_r_template')

        set_index(self.src_ident, 's_r_src_ident')
        set_text(self.dst_ident, 's_r_dst_ident')
        set_text(self.search_for, 'search_for')
        set_checked(self.case_sensitive, 'case_sensitive')
        set_text(self.replace_with, 'replace_with')
        set_enum(self.replace_func, 'replace_func', CaseChange, CASE_CHANGE_NAMES)
        set_index(self.destination_field, 'destination_field')
        set_enum(self.replace_mode, 'replace_mode', ReplaceMode, REPLACE_MODE_NAMES)
        set_checked(self.comma_separated, 'comma_separated')
        set_value(self.results_count, 'results_count')
        set_value(self.starting_from, 'starting_from')
        set_text(self.multiple_separator, 'multiple_separator')

    def reset_query_fields(self) -> None:
        # Don't reset the search mode. The user will probably want to use it
        # as it was
        self.search_field.setCurrentIndex(0)
        self.src_ident.setCurrentIndex(0)
        self.template.setText('')
        self.search_for.setText('')
        self.case_sensitive.setChecked(False)
        self.replace_with.setText('')
        self.replace_func.setCurrentIndex(0)
        self.destination_field.setCurrentIndex(0)
        self.dst_ident.setText('')
        self.replace_mode.setCurrentIndex(0)
        self.comma_separated.setChecked(True)
        self.results_count.setValue(999)
        self.starting_from.setValue(1)
        self.multiple_separator.setText(' ::: ')
