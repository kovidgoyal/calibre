#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import os
import sys
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, cast, overload

from qt.core import (
    QAbstractScrollArea,
    QAbstractTextDocumentLayout,
    QApplication,
    QComboBox,
    QDate,
    QDateTime,
    QDateTimeEdit,
    QDialog,
    QDoubleSpinBox,
    QEvent,
    QFont,
    QFontInfo,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QLineEdit,
    QLocale,
    QMenu,
    QObject,
    QPalette,
    QPixmap,
    QSize,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStyleOptionSpinBox,
    QStyleOptionViewItem,
    Qt,
    QTextDocument,
    QUrl,
    QWidget,
)

from calibre.constants import iswindows
from calibre.ebooks.metadata import rating_to_stars, title_sort
from calibre.gui2 import UNDEFINED_QDATETIME, gprefs, qapplication_or_fail, rating_font
from calibre.gui2.complete2 import EditWithComplete
from calibre.gui2.dialogs.comments_dialog import CommentsDialog, PlainTextDialog
from calibre.gui2.dialogs.tag_editor import TagEditor
from calibre.gui2.languages import LanguagesEdit
from calibre.gui2.markdown_editor import MarkdownEditDialog
from calibre.gui2.widgets import EnLineEdit
from calibre.gui2.widgets2 import DateTimeEdit as DateTimeEditBase
from calibre.gui2.widgets2 import RatingEditor, populate_standard_spinbox_context_menu
from calibre.library.comments import markdown
from calibre.utils.config import tweaks
from calibre.utils.date import format_date, internal_iso_format_string, is_date_undefined, now, qt_from_dt, qt_to_dt
from calibre.utils.icu import sort_key
from calibre.utils.localization import _

if TYPE_CHECKING:
    from qt.core import QAbstractItemModel, QContextMenuEvent, QModelIndex, QPainter

    from calibre.gui2.library.models import BooksModel


def books_model(index: QModelIndex) -> BooksModel:
    # The delegates in this module are only used with views of BooksModel
    return cast('BooksModel', index.model())


def date_editor_tab_target(editor: QDateTimeEdit, ev: QKeyEvent) -> int:
    # Return the index of the section a Tab/Shift+Tab key press should move to
    # in the date editor, or -1 if it should move out of the editor instead
    if ev.modifiers() & ~(Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.KeypadModifier):
        return -1
    if ev.key() == Qt.Key.Key_Backtab or (ev.key() == Qt.Key.Key_Tab and ev.modifiers() & Qt.KeyboardModifier.ShiftModifier):
        delta = -1
    elif ev.key() == Qt.Key.Key_Tab:
        delta = 1
    else:
        return -1
    if editor.dateTime() == editor.minimumDateTime() and editor.specialValueText():
        return -1  # Showing the Undefined text, there are no sections
    section = editor.currentSectionIndex() + delta
    return section if 0 <= section < editor.sectionCount() else -1


class StyledItemDelegate(QStyledItemDelegate):
    """
    Set the flag ignore_kb_mods_on_edit before opening an editor if you don't
    want keyboard modifiers taken into account, for example when using Shift-Tab
    as a backtab when editing cells. This prevents opening dialogs by mistake.
    See gui2.library.views.closeEditor() for an example.
    """

    is_editable_with_tab = True  # sub-classes set to False is needed
    ignore_kb_mods_on_edit = False
    nuke_option_data = False

    def icon_only_alignment(self, index: QModelIndex) -> Qt.AlignmentFlag | None:
        # Return the horizontal alignment to use when painting a cell that has
        # an icon but no text, or None to use the default Qt painting, which
        # always puts the icon on the left.
        try:
            align = Qt.AlignmentFlag(int(index.data(Qt.ItemDataRole.TextAlignmentRole) or 0))
        except TypeError, ValueError:
            return None
        align &= Qt.AlignmentFlag.AlignHorizontal_Mask
        if align & (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignRight):
            return align
        return None

    def initStyleOption(self, option: QStyleOptionViewItem | None, index: QModelIndex) -> None:
        super().initStyleOption(option, index)
        if self.nuke_option_data and option is not None:
            option.icon = QIcon()
            option.text = ''
            option.features &= ~QStyleOptionViewItem.ViewItemFeature.HasDisplay & ~QStyleOptionViewItem.ViewItemFeature.HasDecoration

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        text, icon = index.data(Qt.ItemDataRole.DisplayRole), index.data(Qt.ItemDataRole.DecorationRole)
        if text or not isinstance(icon, QPixmap) or icon.isNull() or (align := self.icon_only_alignment(index)) is None:
            return super().paint(painter, option, index)
        # Paint the background, selection, etc. without the icon, then paint
        # the icon ourselves so that it respects the column alignment
        self.nuke_option_data = True
        try:
            super().paint(painter, option, index)
        finally:
            self.nuke_option_data = False
        style = so.style() if isinstance(so := option.styleObject, QWidget) else qapplication_or_fail().style()
        assert style is not None
        margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, option.widget) + 1
        rect = option.rect.adjusted(margin, 0, -margin, 0)
        style.drawItemPixmap(painter, rect, align | Qt.AlignmentFlag.AlignVCenter, icon)

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget | None:
        e = self.create_editor(parent, option, index)
        if e is not None and (book_id := index.data(Qt.ItemDataRole.UserRole)) and isinstance(book_id, int):
            setattr(e, 'underlying_book_id', book_id)
        return e

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        # Refresh the index using the underlying book_id in case the book list
        # was changed while the editor was open, for example, by auto add
        if book_id := getattr(editor, 'underlying_book_id', 0):
            if model is not None and (db := getattr(model, 'db', None)) and callable(getattr(db, 'row', None)):
                with suppress(Exception):
                    row = db.row(book_id)
                    index = model.index(row, index.column(), index.parent())
        super().setModelData(editor, model, index)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        raise NotImplementedError()

    def eventFilter(self, obj: QObject | None, ev: QEvent | None) -> bool:
        # Make Tab/Shift+Tab move between the sections of a date editor, the
        # same as they do in the edit metadata dialogs, only moving to the
        # next/previous cell when there are no more sections in that direction.
        if isinstance(obj, QDateTimeEdit) and isinstance(ev, QKeyEvent) and ev.type() == QEvent.Type.KeyPress:
            if (section := date_editor_tab_target(obj, ev)) > -1:
                obj.setCurrentSectionIndex(section)
                obj.setSelectedSection(obj.currentSection())
                return True
        return super().eventFilter(obj, ev)

    def setEditorData(self, editor: QWidget | None, index: QModelIndex) -> None:
        # This method exists because of the ignore_kb_mods_on_edit flag. The
        # flag is cleared after the editor data is set, in set_editor_data. It
        # is possible that the subclass doesn't implement set_editor_data(). I
        # can't find a case where this is true, but just in case call the
        # default.
        try:
            self.set_editor_data(editor, index)
        except NotImplementedError:
            super().setEditorData(editor, index)
        self.ignore_kb_mods_on_edit = False

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget | None:
        # Must be overridden by the "real" createEditor
        raise NotImplementedError

    def get_required_width(self, editor: QWidget, style: QStyle, fm: QFontMetrics) -> int:
        return -1

    def updateEditorGeometry(self, editor: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if editor is None:
            return
        fm = editor.fontMetrics()

        # get the original size of the edit widget
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.showDecorationSelected = True
        opt.decorationSize = QSize(0, 0)  # We want the editor to cover the decoration
        style = QApplication.style()
        assert style is not None
        initial_geometry = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, None)
        orig_width = initial_geometry.width()

        # Compute the required width: the width that can show all of the current value
        new_width = self.get_required_width(editor, style, fm)
        if new_width < 0:
            # The line edit box seems to extend by the space consumed by an 'M'.
            # So add that to the text
            text = self.displayText(index.data(Qt.ItemDataRole.DisplayRole), QLocale()) + 'M'
            srect = style.itemTextRect(fm, editor.geometry(), Qt.AlignmentFlag.AlignLeft, False, text)
            new_width = srect.width()

        # Now get the size of the combo/spinner arrows and add them to the needed width
        if isinstance(editor, (QComboBox, QDateTimeEdit)):
            r = style.subControlRect(QStyle.ComplexControl.CC_ComboBox, QStyleOptionComboBox(), QStyle.SubControl.SC_ComboBoxArrow, editor)
            new_width += r.width()
        elif isinstance(editor, (QSpinBox, QDoubleSpinBox)):
            r = style.subControlRect(QStyle.ComplexControl.CC_SpinBox, QStyleOptionSpinBox(), QStyle.SubControl.SC_SpinBoxUp, editor)
            new_width += r.width()

        # Compute the maximum we can show if we consume the entire viewport
        p = self.parent()
        assert p is not None
        if isinstance(p, QAbstractScrollArea):
            vp = p.viewport()
            assert vp is not None
            max_width = vp.rect().width()
        elif isinstance(p, QWidget):
            max_width = p.rect().width()
        else:
            max_width = new_width

        # What we have to display might not fit. If so, adjust down
        new_width = min(max_width, new_width)

        # See if we need to change the editor's geometry
        if new_width <= orig_width:
            delta_x = 0
            delta_width = 0
        else:
            # Compute the space available from the left edge of the widget to
            # the right edge of the displayed table (the viewport) and the left
            # edge of the widget to the left edge of the viewport. These are
            # used to position the edit box
            space_left = initial_geometry.x()
            space_right = max_width - space_left

            if editor.layoutDirection() == Qt.LayoutDirection.RightToLeft:
                # If language is RtL, align to the cell's right edge if possible
                cw = initial_geometry.width()
                consume_on_left = min(space_left, new_width - cw)
                consume_on_right = max(0, new_width - (consume_on_left + cw))
                delta_x = -consume_on_left
                delta_width = consume_on_right
            else:
                # If language is LtR, align to the left if possible
                consume_on_right = min(space_right, new_width)
                consume_on_left = max(0, new_width - consume_on_right)
                delta_x = -consume_on_left
                delta_width = consume_on_right - initial_geometry.width()

        initial_geometry.adjust(delta_x, 0, delta_width, 0)
        editor.setGeometry(initial_geometry)


class EditableTextDelegate:
    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert editor is not None
        mo = editor.metaObject()
        assert mo is not None
        n = mo.userProperty().name()
        editor.setProperty(n, get_val_for_textlike_columns(index))


class DateTimeEdit(DateTimeEditBase):  # {{{
    def __init__(self, parent: QWidget | None, format_: str) -> None:
        DateTimeEditBase.__init__(self, parent)
        self.setFrame(False)
        if format_ == 'iso':
            format_ = internal_iso_format_string()
        self.setDisplayFormat(format_)


# }}}

# Number Editor {{{


@overload
def make_clearing_spinbox(spinbox: type[QSpinBox]) -> type[QSpinBox]: ...
@overload
def make_clearing_spinbox(spinbox: type[QDoubleSpinBox]) -> type[QDoubleSpinBox]: ...
def make_clearing_spinbox(spinbox: type[QSpinBox | QDoubleSpinBox]) -> type[QSpinBox | QDoubleSpinBox]:

    class SpinBox(spinbox):  # ty: ignore[unsupported-base]
        def contextMenuEvent(self, ev: QContextMenuEvent | None) -> None:
            m = QMenu(self)
            m.addAction(
                _('Set to undefined') + '\t' + QKeySequence(Qt.Key.Key_Space).toString(QKeySequence.SequenceFormat.NativeText),
                self.clear_to_undefined,
            )
            m.addSeparator()
            populate_standard_spinbox_context_menu(self, m)
            if ev is not None:
                m.popup(ev.globalPos())

        def clear_to_undefined(self) -> None:
            self.setValue(self.minimum())

        def keyPressEvent(self, ev: QKeyEvent | None) -> None:
            if ev is not None and ev.key() == Qt.Key.Key_Space:
                self.clear_to_undefined()
            else:
                if self.value() == self.minimum():
                    self.clear()
                return spinbox.keyPressEvent(self, ev)

    return SpinBox


ClearingSpinBox = make_clearing_spinbox(QSpinBox)
ClearingDoubleSpinBox = make_clearing_spinbox(QDoubleSpinBox)

# }}}

# setter for text-like delegates. Return '' if CTRL is pushed {{{


def check_key_modifier(which_modifier: Qt.KeyboardModifier) -> bool:
    v = QApplication.keyboardModifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    return v == which_modifier


def get_val_for_textlike_columns(index_: QModelIndex) -> str:
    if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
        ct = ''
    else:
        ct = index_.data(Qt.ItemDataRole.DisplayRole) or ''
    return str(ct)


# }}}


class RatingDelegate(StyledItemDelegate):  # {{{
    def __init__(self, *args: QWidget | None, **kwargs: bool) -> None:
        StyledItemDelegate.__init__(self, *args)
        self.is_half_star = kwargs.get('is_half_star', False)
        self.rf = QFont(rating_font())
        self.em = Qt.TextElideMode.ElideMiddle
        delta = 0
        if iswindows and sys.getwindowsversion().major >= 6:
            delta = 2
        self.rf.setPointSize(QFontInfo(QApplication.font()).pointSize() + delta)

    def get_required_width(self, editor: QWidget, style: QStyle, fm: QFontMetrics) -> int:
        return editor.sizeHint().width()

    def displayText(self, value: int, locale: QLocale) -> str:
        return rating_to_stars(value, self.is_half_star)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> RatingEditor:
        return RatingEditor(parent, is_half_star=self.is_half_star)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, RatingEditor)
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = 0
        else:
            val = index.data(Qt.ItemDataRole.EditRole)
        editor.rating_value = val

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, RatingEditor) and model is not None
        val = editor.rating_value
        model.setData(index, val, Qt.ItemDataRole.EditRole)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        option.font = self.rf
        option.textElideMode = self.em
        return StyledItemDelegate.sizeHint(self, option, index)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        option.font = self.rf
        option.textElideMode = self.em
        return StyledItemDelegate.paint(self, painter, option, index)


# }}}


class DateDelegate(StyledItemDelegate):  # {{{
    def __init__(self, parent: QWidget | None, tweak_name: str = 'gui_timestamp_display_format', default_format: str = 'dd MMM yyyy') -> None:
        StyledItemDelegate.__init__(self, parent)
        self.tweak_name = tweak_name
        self.format = tweaks[self.tweak_name]
        if self.format is None:
            self.format = default_format

    def displayText(self, value: QDateTime | None, locale: QLocale) -> str:
        d = qt_to_dt(value)
        if is_date_undefined(d):
            return ''
        return format_date(d, self.format)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DateTimeEdit:
        return DateTimeEdit(parent, self.format)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, DateTimeEdit)
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = UNDEFINED_QDATETIME
        elif not self.ignore_kb_mods_on_edit and check_key_modifier(Qt.KeyboardModifier.ShiftModifier):
            val = now()
        else:
            val = index.data(Qt.ItemDataRole.EditRole)
            if is_date_undefined(val):
                val = now()
        if isinstance(val, datetime):
            val = qt_from_dt(val)
        editor.setDateTime(val)


# }}}


class PubDateDelegate(StyledItemDelegate):  # {{{
    def __init__(self, *args: QWidget | None, **kwargs: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, *args, **kwargs)
        self.format = tweaks['gui_pubdate_display_format']
        if self.format is None:
            self.format = 'MMM yyyy'

    def displayText(self, value: QDateTime | None, locale: QLocale) -> str:
        d = qt_to_dt(value)
        if is_date_undefined(d):
            return ''
        return format_date(d, self.format)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DateTimeEdit:
        return DateTimeEdit(parent, self.format)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, DateTimeEdit)
        val = index.data(Qt.ItemDataRole.EditRole)
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = UNDEFINED_QDATETIME
        elif not self.ignore_kb_mods_on_edit and check_key_modifier(Qt.KeyboardModifier.ShiftModifier):
            val = now()
        elif is_date_undefined(val):
            val = QDate.currentDate()
        if isinstance(val, QDateTime):
            val = val.date()
        editor.setDate(val)


# }}}


class TextDelegate(StyledItemDelegate, EditableTextDelegate):  # {{{
    use_title_sort = False
    auto_complete_function_name = ''

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> EditWithComplete | EnLineEdit:
        db = books_model(index).db
        if self.auto_complete_function_name and (f := getattr(db, self.auto_complete_function_name, None)):
            if self.use_title_sort:
                editor = EditWithComplete(parent, sort_func=title_sort)
            else:
                editor = EditWithComplete(parent)
            editor.set_separator(None)
            editor.set_clear_button_enabled(False)
            if self.auto_complete_function_name.startswith('all_'):
                field = self.auto_complete_function_name[4:]
                assert db is not None
                editor.set_hierarchy_separator(db.new_api.hierarchy_separators().get(field, ''))
            complete_items = [i[1] for i in f()]
            editor.update_items_cache(complete_items)
        else:
            editor = EnLineEdit(parent)
        return editor

    def setEditorData(self, editor: QWidget | None, index: QModelIndex) -> None:
        super().setEditorData(editor, index)
        with suppress(Exception):
            if isinstance(editor, (EditWithComplete, QLineEdit)):
                setattr(editor, 'original_data_value', editor.text())

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        if isinstance(editor, (EditWithComplete, EnLineEdit)):
            assert model is not None
            val = editor.text()
            # Only set the data if it changed, see https://bugs.launchpad.net/bugs/2144489
            if (oval := getattr(editor, 'original_data_value', editor)) is editor or oval != val:
                model.setData(index, (val), Qt.ItemDataRole.EditRole)
        else:
            StyledItemDelegate.setModelData(self, editor, model, index)


# }}}


class SeriesDelegate(TextDelegate):  # {{{
    use_title_sort = True
    auto_complete_function_name = 'all_series'

    def initStyleOption(self, option: QStyleOptionViewItem | None, index: QModelIndex) -> None:
        TextDelegate.initStyleOption(self, option, index)
        if option is not None:
            option.textElideMode = Qt.TextElideMode.ElideMiddle


# }}}


class CompleteDelegate(StyledItemDelegate, EditableTextDelegate):  # {{{
    def __init__(self, parent: QWidget | None, sep: str, items_func_name: str, space_before_sep: bool = False) -> None:
        StyledItemDelegate.__init__(self, parent)
        self.sep = sep
        self.items_func_name = items_func_name
        self.space_before_sep = space_before_sep

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> EditWithComplete | EnLineEdit | None:
        db = books_model(index).db
        if hasattr(db, self.items_func_name):
            assert db is not None
            m = books_model(index)
            col = m.column_map[index.column()]
            # If shifted, bring up the tag editor instead of the line editor.
            if not self.ignore_kb_mods_on_edit and check_key_modifier(Qt.KeyboardModifier.ShiftModifier) and col != 'authors':
                key = col if m.is_custom_column(col) else None
                d = TagEditor(parent, db, m.id(index.row()), key=key)
                if d.exec() == QDialog.DialogCode.Accepted:
                    m.setData(index, self.sep.join(d.tags), Qt.ItemDataRole.EditRole)
                return None
            editor = EditWithComplete(parent)
            if col == 'tags':
                editor.set_elide_mode(Qt.TextElideMode.ElideMiddle)
            editor.set_hierarchy_separator(db.new_api.hierarchy_separators().get(col, ''))
            editor.set_separator(self.sep)
            editor.set_clear_button_enabled(False)
            editor.set_space_before_sep(self.space_before_sep)
            if self.sep == '&':
                editor.set_add_separator(tweaks['authors_completer_append_separator'])
            if not m.is_custom_column(col):
                all_items = getattr(db, self.items_func_name)()
            else:
                all_items = list(db.all_custom(label=db.field_metadata.key_to_label(col)))
            editor.update_items_cache(all_items)
        else:
            editor = EnLineEdit(parent)
        return editor

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        if isinstance(editor, EditWithComplete):
            assert model is not None
            le = editor.lineEdit()
            assert le is not None
            val = le.text()
            model.setData(index, (val), Qt.ItemDataRole.EditRole)
        else:
            StyledItemDelegate.setModelData(self, editor, model, index)


# }}}


class LanguagesDelegate(StyledItemDelegate):  # {{{
    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> LanguagesEdit:
        editor = LanguagesEdit(parent=parent)
        editor.init_langs(books_model(index).db)
        return editor

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, LanguagesEdit)
        editor.show_initial_value(get_val_for_textlike_columns(index))

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, LanguagesEdit) and model is not None
        val = ','.join(editor.lang_codes)
        editor.update_recently_used()
        model.setData(index, (val), Qt.ItemDataRole.EditRole)


# }}}


class CcDateDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for custom columns dates. Because this delegate stores the
    format as an instance variable, a new instance must be created for each
    column. This differs from all the other delegates.
    """

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)

    def set_format(self, _format: str | None) -> None:
        if not _format:
            self.format = 'dd MMM yyyy'
        elif _format == 'iso':
            self.format = internal_iso_format_string()
        else:
            self.format = _format

    def displayText(self, value: QDateTime | None, locale: QLocale) -> str:
        d = qt_to_dt(value)
        if is_date_undefined(d):
            return ''
        return format_date(d, self.format)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DateTimeEdit:
        return DateTimeEdit(parent, self.format)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, DateTimeEdit)
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = UNDEFINED_QDATETIME
        elif not self.ignore_kb_mods_on_edit and check_key_modifier(Qt.KeyboardModifier.ShiftModifier):
            val = now()
        else:
            val = index.data(Qt.ItemDataRole.EditRole)
            if is_date_undefined(val):
                val = now()
        if isinstance(val, datetime):
            val = qt_from_dt(val)
        editor.setDateTime(val)

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, DateTimeEdit) and model is not None
        val = editor.dateTime()
        if is_date_undefined(val):
            val = None
        model.setData(index, (val), Qt.ItemDataRole.EditRole)


# }}}


class CcTextDelegate(StyledItemDelegate, EditableTextDelegate):  # {{{
    """
    Delegate for text data.
    """

    use_title_sort = False

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> EditWithComplete | QLineEdit:
        m = books_model(index)
        assert m.db is not None
        col = m.column_map[index.column()]
        key = m.db.field_metadata.key_to_label(col)
        if m.db.field_metadata[col]['datatype'] != 'comments':
            if self.use_title_sort:
                editor = EditWithComplete(parent, sort_func=title_sort)
            else:
                editor = EditWithComplete(parent)
            editor.set_separator(None)
            editor.set_clear_button_enabled(False)
            editor.set_hierarchy_separator(m.db.new_api.hierarchy_separators().get(col, ''))
            complete_items = sorted(m.db.all_custom(label=key), key=sort_key)
            editor.update_items_cache(complete_items)
        else:
            editor = QLineEdit(parent)
            text = index.data(Qt.ItemDataRole.DisplayRole)
            if text:
                editor.setText(text)
        return editor

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, (EditWithComplete, QLineEdit)) and model is not None
        val = editor.text() or ''
        if not isinstance(editor, EditWithComplete):
            val = val.strip()
        model.setData(index, val, Qt.ItemDataRole.EditRole)


# }}}


class CcSeriesDelegate(CcTextDelegate):  # {{{
    use_title_sort = True

    def initStyleOption(self, option: QStyleOptionViewItem | None, index: QModelIndex) -> None:
        CcTextDelegate.initStyleOption(self, option, index)
        if option is not None:
            option.textElideMode = Qt.TextElideMode.ElideMiddle


# }}}


class CcLongTextDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for comments data.
    """

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)
        self.document = QTextDocument()
        self.is_editable_with_tab = False

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        m = books_model(index)
        assert m.db is not None
        col = m.column_map[index.column()]
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            text = ''
        else:
            text = cast('str | None', m.db.data[index.row()][m.custom_columns[col]['rec_index']])
        d = PlainTextDialog(parent, text, column_name=m.custom_columns[col]['name'])
        if d.exec() == QDialog.DialogCode.Accepted:
            m.setData(index, d.text, Qt.ItemDataRole.EditRole)

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, CommentsDialog) and model is not None
        model.setData(index, (editor.textbox.html), Qt.ItemDataRole.EditRole)


# }}}


class CcMarkdownDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for markdown data.
    """

    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.document = QTextDocument()
        self.is_editable_with_tab = False

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        assert painter is not None
        self.initStyleOption(option, index)
        style = QApplication.style() if option.widget is None else option.widget.style()
        assert style is not None
        option.text = markdown(option.text or '')
        self.document.setHtml(option.text)
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, widget=option.widget)
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemDecoration, option, option.widget)
        ic = option.icon
        if rect.isValid() and not ic.isNull():
            sz = ic.actualSize(option.decorationSize)
            painter.drawPixmap(rect.topLeft(), ic.pixmap(sz))
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette = option.palette
        if option.state & QStyle.StateFlag.State_Selected:
            ctx.palette.setColor(QPalette.ColorRole.Text, ctx.palette.color(QPalette.ColorRole.HighlightedText))
        textRect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, option, option.widget)
        painter.save()
        painter.translate(textRect.topLeft())
        painter.setClipRect(textRect.translated(-textRect.topLeft()))
        doc_layout = self.document.documentLayout()
        assert doc_layout is not None
        doc_layout.draw(painter, ctx)
        painter.restore()

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        m = books_model(index)
        assert m.db is not None
        col = m.column_map[index.column()]
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            text = ''
        else:
            text = m.db.data[index.row()][m.custom_columns[col]['rec_index']]
            assert text is None or isinstance(text, str)

        path = m.db.abspath(index.row(), index_is_id=False)
        base_url = QUrl.fromLocalFile(os.path.join(path, 'metadata.html')) if path else None
        d = MarkdownEditDialog(parent, text, column_name=m.custom_columns[col]['name'], base_url=base_url)
        if d.exec() == QDialog.DialogCode.Accepted:
            m.setData(index, (d.text), Qt.ItemDataRole.EditRole)

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, CommentsDialog) and model is not None
        model.setData(index, (editor.textbox.html), Qt.ItemDataRole.EditRole)


# }}}


class CcNumberDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for text/int/float data.
    """

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QSpinBox | QDoubleSpinBox:
        m = books_model(index)
        col = m.column_map[index.column()]
        editor: QSpinBox | QDoubleSpinBox
        if m.custom_columns[col]['datatype'] == 'int':
            editor = ClearingSpinBox(parent)
            editor.setRange(-1000000, 100000000)
            editor.setSpecialValueText(_('Undefined'))
            editor.setSingleStep(1)
        else:
            editor = ClearingDoubleSpinBox(parent)
            editor.setSpecialValueText(_('Undefined'))
            editor.setRange(-1000000.0, 100000000.0)
            editor.setDecimals(int(m.custom_columns[col]['display'].get('decimals', 2)))
        return editor

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, (QSpinBox, QDoubleSpinBox)) and model is not None
        val = editor.value()
        if val == editor.minimum():
            val = None
        model.setData(index, (val), Qt.ItemDataRole.EditRole)
        editor.adjustSize()

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, (QSpinBox, QDoubleSpinBox))
        m = books_model(index)
        assert m.db is not None
        val = m.db.data[index.row()][m.custom_columns[m.column_map[index.column()]]['rec_index']]
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = -1000000
        elif val is None:
            val = 0
        if isinstance(editor, QSpinBox):
            assert isinstance(val, int)
            editor.setValue(val)
        else:
            assert isinstance(val, (int, float))
            editor.setValue(val)

    def get_required_width(self, editor: QWidget, style: QStyle, fm: QFontMetrics) -> int:
        if isinstance(editor, QSpinBox):
            text = editor.textFromValue(editor.maximum())
        else:
            assert isinstance(editor, QDoubleSpinBox)
            text = editor.textFromValue(editor.maximum())
        srect = style.itemTextRect(fm, editor.geometry(), Qt.AlignmentFlag.AlignLeft, False, text + 'M')
        return srect.width()


# }}}


class CcEnumDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for text/int/float data.
    """

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)
        self.longest_text = ''

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DelegateCB:
        m = books_model(index)
        col = m.column_map[index.column()]
        editor = DelegateCB(parent)
        editor.addItem('')
        max_len = 0
        self.longest_text = ''
        for v in m.custom_columns[col]['display']['enum_values']:
            editor.addItem(v)
            if len(v) > max_len:
                self.longest_text = v
        return editor

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox) and model is not None
        val = str(editor.currentText())
        if not val:
            val = None
        model.setData(index, (val), Qt.ItemDataRole.EditRole)

    def get_required_width(self, editor: QWidget, style: QStyle, fm: QFontMetrics) -> int:
        srect = style.itemTextRect(fm, editor.geometry(), Qt.AlignmentFlag.AlignLeft, False, self.longest_text + 'M')
        return srect.width()

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox)
        m = books_model(index)
        assert m.db is not None
        val = m.db.data[index.row()][m.custom_columns[m.column_map[index.column()]]['rec_index']]
        if val is None or check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            val = ''
        assert isinstance(val, str)
        idx = editor.findText(val)
        if idx < 0:
            editor.setCurrentIndex(0)
        else:
            editor.setCurrentIndex(idx)


# }}}


class CcCommentsDelegate(StyledItemDelegate):  # {{{
    """
    Delegate for comments data.
    """

    def __init__(self, parent: QWidget | None) -> None:
        StyledItemDelegate.__init__(self, parent)
        self.document = QTextDocument()
        self.is_editable_with_tab = False

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        assert painter is not None
        self.initStyleOption(option, index)
        style = QApplication.style() if option.widget is None else option.widget.style()
        assert style is not None
        self.document.setHtml(option.text)
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, widget=option.widget)
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemDecoration, option, option.widget)
        ic = option.icon
        if rect.isValid() and not ic.isNull():
            sz = ic.actualSize(option.decorationSize)
            painter.drawPixmap(rect.topLeft(), ic.pixmap(sz))
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette = option.palette
        if option.state & QStyle.StateFlag.State_Selected:
            ctx.palette.setColor(QPalette.ColorRole.Text, ctx.palette.color(QPalette.ColorRole.HighlightedText))
        textRect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, option, option.widget)
        painter.save()
        painter.translate(textRect.topLeft())
        painter.setClipRect(textRect.translated(-textRect.topLeft()))
        doc_layout = self.document.documentLayout()
        assert doc_layout is not None
        doc_layout.draw(painter, ctx)
        painter.restore()

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        m = books_model(index)
        assert m.db is not None
        col = m.column_map[index.column()]
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            text = ''
        else:
            text = cast('str | None', m.db.data[index.row()][m.custom_columns[col]['rec_index']])
        editor = CommentsDialog(parent, text, column_name=m.custom_columns[col]['name'])
        d = editor.exec()
        if d:
            m.setData(index, (editor.textbox.html), Qt.ItemDataRole.EditRole)

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, CommentsDialog) and model is not None
        model.setData(index, (editor.textbox.html), Qt.ItemDataRole.EditRole)


# }}}


class DelegateCB(QComboBox):  # {{{
    def __init__(self, parent: QWidget | None) -> None:
        QComboBox.__init__(self, parent)

    def event(self, event: QEvent | None) -> bool:
        if event is not None and event.type() == QEvent.Type.ShortcutOverride:
            event.accept()
        return QComboBox.event(self, event)


# }}}


class CcBoolDelegate(StyledItemDelegate):  # {{{
    def __init__(self, parent: QWidget | None) -> None:
        """
        Delegate for custom_column bool data.
        """
        StyledItemDelegate.__init__(self, parent)

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DelegateCB:
        editor = DelegateCB(parent)
        items = [_('Yes'), _('No'), _('Undefined')]
        icons = ['ok.png', 'list_remove.png', 'blank.png']
        db = books_model(index).db
        assert db is not None
        if not db.new_api.pref('bools_are_tristate'):
            items = items[:-1]
            icons = icons[:-1]
        self.longest_text = ''
        for icon, text in zip(icons, items):
            editor.addItem(QIcon.ic(icon), text)
            if len(text) > len(self.longest_text):
                self.longest_text = text
        return editor

    def get_required_width(self, editor: QWidget, style: QStyle, fm: QFontMetrics) -> int:
        srect = style.itemTextRect(fm, editor.geometry(), Qt.AlignmentFlag.AlignLeft, False, self.longest_text + 'M')
        assert isinstance(editor, QComboBox)
        return srect.width() + editor.iconSize().width()

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox) and model is not None
        val = {0: True, 1: False, 2: None}[editor.currentIndex()]
        model.setData(index, val, Qt.ItemDataRole.EditRole)

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox)
        m = books_model(index)
        assert m.db is not None
        val = m.db.data[index.row()][m.custom_columns[m.column_map[index.column()]]['rec_index']]
        if not m.db.new_api.pref('bools_are_tristate'):
            val = 1 if not val or check_key_modifier(Qt.KeyboardModifier.ControlModifier) else 0
        else:
            val = 2 if val is None or check_key_modifier(Qt.KeyboardModifier.ControlModifier) else 1 if not val else 0
        editor.setCurrentIndex(val)

    def icon_only_alignment(self, index: QModelIndex) -> Qt.AlignmentFlag | None:
        # Checkmark icons in bool columns are always centered
        return Qt.AlignmentFlag.AlignHCenter


# }}}


class CcTemplateDelegate(StyledItemDelegate):  # {{{
    def __init__(self, parent: QWidget | None) -> None:
        """
        Delegate for composite custom_columns.
        """
        StyledItemDelegate.__init__(self, parent)
        self.disallow_edit = gprefs['edit_metadata_templates_only_F2_on_booklist']
        self.is_editable_with_tab = False

    def create_editor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QLineEdit | None:
        if self.disallow_edit:
            editor = QLineEdit(parent)
            editor.setText(_('Template editing disabled'))
            return editor
        self.disallow_edit = gprefs['edit_metadata_templates_only_F2_on_booklist']
        from calibre.gui2.dialogs.template_dialog import TemplateDialog

        m = books_model(index)
        assert m.db is not None
        mi = m.db.get_metadata(index.row(), index_is_id=False)
        if check_key_modifier(Qt.KeyboardModifier.ControlModifier):
            text = ''
        else:
            text = m.custom_columns[m.column_map[index.column()]]['display']['composite_template']
        editor = TemplateDialog(parent, text, mi)
        editor.setWindowTitle(_('Edit template'))
        editor.textbox.setTabChangesFocus(False)
        editor.textbox.setTabStopDistance(20)
        d = editor.exec()
        if d:
            m.setData(index, (editor.rule[1]), Qt.ItemDataRole.EditRole)
        return None

    def set_editor_data(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QLineEdit)
        editor.setText('editing templates disabled')
        editor.setReadOnly(True)

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        pass

    def allow_one_edit(self) -> None:
        self.disallow_edit = False

    def refresh(self) -> None:
        self.disallow_edit = gprefs['edit_metadata_templates_only_F2_on_booklist']


# }}}
