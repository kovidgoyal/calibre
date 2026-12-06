#!/usr/bin/env python
# License: GPLv3 Copyright: 2012, Kovid Goyal <kovid@kovidgoyal.net>

from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAbstractItemView,
    QAbstractListModel,
    QApplication,
    QComboBox,
    QEvent,
    QKeySequence,
    QLineEdit,
    QListView,
    QModelIndex,
    QObject,
    QPoint,
    QStyle,
    QStyleOptionComboBox,
    Qt,
    QTimer,
    QWidget,
    pyqtProperty,
    pyqtSignal,
    sip,
)

from calibre.constants import ismacos
from calibre.gui2.widgets import EnComboBox, LineEditECM
from calibre.spell.break_iterator import get_word_break_iterator_with_extra_chars
from calibre.utils.config import tweaks
from calibre.utils.icu import primary_collator, primary_contains, primary_find, primary_sort_key, primary_startswith, sort_key, word_prefix_find

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from types import EllipsisType
    from typing import TypedDict, Unpack

    from _typeshed import SupportsRichComparison
    from qt.core import QInputMethodQueryEvent, QKeyEvent, QMouseEvent, pyqtBoundSignal

    from calibre.gui2.removable_history import HistoryItemRemover
    from calibre.spell.break_iterator import BreakIterator
    from calibre_extensions.icu import Collator

    type SortFunc = Callable[[str], SupportsRichComparison]

    class EditWithCompleteKwargs(TypedDict, total=False):
        parent: QWidget | None
        sort_func: SortFunc
        strip_completion_entries: bool


def containsq(x: str, prefix: str) -> bool:
    return primary_contains(prefix, x)


def hierarchy_startswith(x: str, prefix: str, sep: str = '.') -> bool:
    return primary_startswith(x, prefix) or primary_contains(sep + prefix, x)


def word_prefix_matcher(collator: Collator, it: BreakIterator, x: str, prefix: str) -> bool:
    return word_prefix_find(collator, it, x, prefix) >= 0


_completion_mode_override: str | None = None


def get_completion_mode() -> str:
    return _completion_mode_override or tweaks['completion_mode']


class CompleteModel(QAbstractListModel):  # {{{
    def __init__(self, parent: QObject | None = None, sort_func: SortFunc = sort_key, strip_completion_entries: bool = True) -> None:
        QAbstractListModel.__init__(self, parent)
        self.strip_completion_entries = strip_completion_entries
        self.sort_func = sort_func
        self.all_items: tuple[str, ...] = ()
        self.current_items: tuple[str, ...] = ()
        self.current_prefix = ''
        completion_mode = get_completion_mode()
        self.use_startswith_search = completion_mode == 'prefix'
        self.use_word_prefix_search = completion_mode == 'word-prefix'
        ewbc = str(tweaks['extra_word_break_chars'] or '')
        self.extra_word_break_chars = ''.join(set(ewbc))

    def set_items(self, items: Iterable[object]) -> None:
        if self.strip_completion_entries:
            gen = (str(x).strip() for x in items if x)
        else:
            gen = (str(x) for x in items if x)
        sorted_items = tuple(sorted(gen, key=self.sort_func))
        self.beginResetModel()
        self.all_items = self.current_items = sorted_items
        self.current_prefix = ''
        self.endResetModel()

    def set_completion_prefix(self, prefix: str, hierarchy_separator: str = '') -> None:
        old_prefix = self.current_prefix
        self.current_prefix = prefix
        if prefix == old_prefix:
            return
        if not prefix:
            self.beginResetModel()
            self.current_items = self.all_items
            self.endResetModel()
            return
        subset = prefix.startswith(old_prefix)
        universe = self.current_items if subset else self.all_items
        # Separators such as ' / ' contain spaces, which are already word breaks
        extra_break_chars = hierarchy_separator.strip() + self.extra_word_break_chars
        word_iterator = get_word_break_iterator_with_extra_chars(extra_break_chars=extra_break_chars)
        collator = primary_collator()
        word_prefix_match = partial(word_prefix_matcher, collator, word_iterator)
        func: Callable[[str, str], bool]
        if self.use_word_prefix_search:
            func = word_prefix_match
        else:
            func = primary_startswith if self.use_startswith_search else containsq
        if func is primary_startswith and hierarchy_separator:
            if hierarchy_separator != '.':
                func = partial(hierarchy_startswith, sep=hierarchy_separator)
            else:
                func = hierarchy_startswith
        self.beginResetModel()
        self.current_items = tuple(x for x in universe if func(x, prefix))
        if func is containsq:

            def skey(x: str) -> tuple[int, bytes | tuple[int, int]]:
                sk = primary_sort_key(x)
                x = x.lower()
                try:
                    ans = primary_find(prefix, x)[0]
                    if ans == -1:
                        ans = len(x) + 10
                    return ans, sk
                except Exception:
                    return len(x) + 10, sk

            self.current_items = tuple(sorted(self.current_items, key=skey))
        elif func is word_prefix_match:

            def skey(x: str) -> tuple[int, bytes | tuple[int, int]]:
                sk = primary_sort_key(x)
                pos = word_prefix_find(collator, word_iterator, x, prefix)
                return (pos if pos >= 0 else len(x) + 10), sk

            self.current_items = tuple(sorted(self.current_items, key=skey))
        self.endResetModel()

    def rowCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return len(self.current_items)

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> object:
        if role == Qt.ItemDataRole.DisplayRole:
            with suppress(IndexError):
                ans = self.current_items[index.row()].replace('\n', ' ')
                if not self.strip_completion_entries:
                    ls = ans.lstrip()
                    if len(ls) < len(ans):
                        ans = '␣' * (len(ans) - len(ls)) + ls
                    rs = ans.rstrip()
                    if len(rs) < len(ans):
                        ans = rs + '␣' * (len(ans) - len(rs))
                return ans
        if role == Qt.ItemDataRole.UserRole:
            with suppress(IndexError):
                return self.current_items[index.row()]

    def index_for_prefix(self, prefix: str) -> QModelIndex | None:
        for i, item in enumerate(self.current_items):
            if primary_startswith(item, prefix):
                return self.index(i)


# }}}


class Completer(QListView):  # {{{
    item_selected = pyqtSignal(object)
    remove_item_requested = pyqtSignal(object)
    apply_current_text = pyqtSignal()
    relayout_needed = pyqtSignal()

    def __init__(self, completer_widget: QWidget, max_visible_items: int = 7, sort_func: SortFunc = sort_key, strip_completion_entries: bool = True) -> None:
        QListView.__init__(self, completer_widget)
        self.item_remover: HistoryItemRemover | None = None
        self.disable_popup = False
        self.setWindowFlags(Qt.WindowType.Popup)
        self.max_visible_items = max_visible_items
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setUniformItemSizes(True)
        self.setAlternatingRowColors(True)
        self.setModel(CompleteModel(self, sort_func=sort_func, strip_completion_entries=strip_completion_entries))
        self.setMouseTracking(True)
        self.activated.connect(self.item_chosen)
        self.pressed.connect(self.item_chosen)
        self.installEventFilter(self)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_accepts_uncompleted_text = tweaks['tab_accepts_uncompleted_text'] and not tweaks['preselect_first_completion']

    def hide(self) -> None:
        self.setCurrentIndex(QModelIndex())
        QListView.hide(self)

    def enable_item_removal(self) -> None:
        "Allow the user to remove individual entries from the list of completions"
        if self.item_remover is None:
            from calibre.gui2.removable_history import HistoryItemRemover

            self.item_remover = HistoryItemRemover(self, self.remove_item_requested.emit, hide_popup=self.hide, text_role=Qt.ItemDataRole.UserRole)

    def _complete_model(self) -> CompleteModel:
        m = self.model()
        assert isinstance(m, CompleteModel)
        return m

    def item_chosen(self, index: QModelIndex) -> None:
        if not self.isVisible():
            return
        self.hide()
        m = self._complete_model()
        text = m.data(index, Qt.ItemDataRole.UserRole)
        self.item_selected.emit(str(text))

    def set_items(self, items: Iterable[object]) -> None:
        self._complete_model().set_items(items)
        if self.isVisible():
            self.relayout_needed.emit()

    def set_completion_prefix(self, prefix: str, hierarchy_separator: str = '') -> None:
        self._complete_model().set_completion_prefix(prefix, hierarchy_separator=hierarchy_separator)
        if self.isVisible():
            self.relayout_needed.emit()

    def next_match(self, previous: bool = False) -> None:
        c = self.currentIndex()
        m = self.model()
        assert m is not None
        if c.isValid():
            r = c.row()
        else:
            r = m.rowCount() if previous else -1
        r = r + (-1 if previous else 1)
        index = m.index(r % m.rowCount(), 0)
        self.setCurrentIndex(index)

    def scroll_to(self, orig: str | None) -> None:
        if orig:
            index = self._complete_model().index_for_prefix(orig)
            if index is not None and index.isValid():
                self.setCurrentIndex(index)

    def popup(self, select_first: bool = True) -> None:
        if self.disable_popup:
            return
        p = self
        m = p.model()
        assert m is not None
        widget = self.parent()
        if not isinstance(widget, QWidget):
            return
        s = widget.screen()
        assert s is not None
        screen = s.availableGeometry()
        h = (p.sizeHintForRow(0) * min(self.max_visible_items, m.rowCount()) + 3) + 3
        hsb = p.horizontalScrollBar()
        if hsb and hsb.isVisible():
            h += hsb.sizeHint().height()

        rh = widget.height()
        pos = widget.mapToGlobal(QPoint(0, widget.height() - 2))
        w = min(widget.width(), screen.width())

        if (pos.x() + w) > (screen.x() + screen.width()):
            pos.setX(screen.x() + screen.width() - w)
        if pos.x() < screen.x():
            pos.setX(screen.x())

        top = pos.y() - rh - screen.top() + 2
        bottom = screen.bottom() - pos.y()
        h = max(h, p.minimumHeight())
        if h > bottom:
            h = min(max(top, bottom), h)

            if top > bottom:
                pos.setY(pos.y() - h - rh + 2)

        p.setGeometry(pos.x(), pos.y(), w, h)

        if tweaks['preselect_first_completion'] and select_first and not self.currentIndex().isValid() and m.rowCount() > 0:
            self.setCurrentIndex(m.index(0, 0))

        if not p.isVisible():
            p.show()

    def debug_event(self, ev: QEvent) -> None:
        from calibre.gui2 import event_type_name

        print('Event:', event_type_name(ev))
        if ev.type() in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride, QEvent.Type.KeyRelease):
            print('\tkey:', QKeySequence(cast('QKeyEvent', ev).key()).toString())

    def mouseMoveEvent(self, e: QMouseEvent | None) -> None:
        assert e is not None
        idx = self.indexAt(e.pos())
        if idx.isValid():
            ci = self.currentIndex()
            if idx.row() != ci.row():
                self.setCurrentIndex(idx)
        return QListView.mouseMoveEvent(self, e)

    def eventFilter(self, object: QObject | None, event: QEvent | None) -> bool:
        "Redirect key presses from the popup to the widget"
        widget = self.parent()
        if widget is None or sip.isdeleted(widget) or not isinstance(widget, QWidget):
            return False
        if event is None:
            return False
        etype = event.type()
        if object is not self:
            return QObject.eventFilter(self, object, event)

        # self.debug_event(event)

        if etype == QEvent.Type.KeyPress:
            kev = cast('QKeyEvent', event)
            try:
                key = kev.key()
            except AttributeError:
                return QObject.eventFilter(self, object, event)
            if key == Qt.Key.Key_Escape:
                self.hide()
                event.accept()
                return True
            if key == Qt.Key.Key_F4 and kev.modifiers() & Qt.KeyboardModifier.AltModifier:
                self.hide()
                event.accept()
                return True
            if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
                # We handle this explicitly because on OS X activated() is
                # not emitted on pressing Enter.
                idx = self.currentIndex()
                if idx.isValid():
                    self.item_chosen(idx)
                self.hide()
                event.accept()
                return True
            if key == Qt.Key.Key_Tab:
                idx = self.currentIndex()
                if idx.isValid():
                    self.item_chosen(idx)
                    self.hide()
                elif self.tab_accepts_uncompleted_text:
                    self.hide()
                    self.apply_current_text.emit()
                elif self._complete_model().rowCount() > 0:
                    self.next_match()
                event.accept()
                return True
            if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                # Let the list view handle these keys
                return False
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                self.next_match(previous=key == Qt.Key.Key_Up)
                event.accept()
                return True
            # Send to widget
            setattr(widget, 'eat_focus_out', False)
            widget.keyPressEvent(kev)
            setattr(widget, 'eat_focus_out', True)
            if not widget.hasFocus():
                # Widget lost focus hide the popup
                self.hide()
            if event.isAccepted():
                return True
        elif (
            ismacos
            and etype == QEvent.Type.InputMethodQuery
            and cast('QInputMethodQueryEvent', event).queries() == (Qt.InputMethodQuery.ImHints | Qt.InputMethodQuery.ImEnabled)
            and self.isVisible()
        ):
            # In Qt 5 the Esc key causes this event and the line edit does not
            # handle it, which causes the parent dialog to be closed
            # See https://bugreports.qt-project.org/browse/QTBUG-41806
            event.accept()
            return True
        elif (
            etype == QEvent.Type.MouseButtonPress
            and hasattr(event, 'globalPos')
            and not self.rect().contains(self.mapFromGlobal(cast('QMouseEvent', event).globalPosition().toPoint()))
        ):
            # A click outside the popup, close it
            if isinstance(widget, QComboBox):
                # This workaround is needed to ensure clicking on the drop down
                # arrow of the combobox closes the popup
                opt = QStyleOptionComboBox()
                widget.initStyleOption(opt)
                widget_style = widget.style()
                assert widget_style is not None
                gpos = cast('QMouseEvent', event).globalPosition().toPoint()
                sc = widget_style.hitTestComplexControl(QStyle.ComplexControl.CC_ComboBox, opt, widget.mapFromGlobal(gpos), widget)
                if sc == QStyle.SubControl.SC_ComboBoxArrow:
                    QTimer.singleShot(0, self.hide)
                    event.accept()
                    return True
            self.hide()
            event.accept()
            return True
        elif etype in (QEvent.Type.InputMethod, QEvent.Type.ShortcutOverride):
            QApplication.sendEvent(widget, event)
        return False


# }}}


class LineEdit(QLineEdit, LineEditECM):
    """
    A line edit that completes on multiple items separated by a
    separator. Use the :meth:`update_items_cache` to set the list of
    all possible completions. Separator can be controlled with the
    :meth:`set_separator` and :meth:`set_space_before_sep` methods.

    A call to self.set_separator(None) will allow this widget to be used
    to complete non multiple fields as well.
    """

    item_selected = pyqtSignal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        completer_widget: QWidget | None = None,
        sort_func: SortFunc = sort_key,
        strip_completion_entries: bool = True,
    ) -> None:
        QLineEdit.__init__(self, parent)
        self.setClearButtonEnabled(True)

        self.sep: str | None = ','
        self.space_before_sep = False
        self.add_separator = True
        self.hierarchy_separator = ''
        self.original_cursor_pos: int | None = None
        completer_widget = self if completer_widget is None else completer_widget

        self.mcompleter = Completer(completer_widget, sort_func=sort_func, strip_completion_entries=strip_completion_entries)
        self.mcompleter.item_selected.connect(self.completion_selected, type=Qt.ConnectionType.QueuedConnection)
        self.mcompleter.apply_current_text.connect(self.apply_current_text, type=Qt.ConnectionType.QueuedConnection)
        self.mcompleter.relayout_needed.connect(self.relayout)
        self.mcompleter.setFocusProxy(completer_widget)
        self.textEdited.connect(self.text_edited)
        self.cursorPositionChanged.connect(self.cursor_position_changed)
        self.no_popup = False
        self.remove_completion_item_callback: Callable[[str], object] | None = None

    # Interface {{{
    def set_use_startswith_search(self, yes: bool) -> None:
        self.mcompleter._complete_model().use_startswith_search = yes

    def set_sort_func(self, sort_func: SortFunc) -> None:
        self.mcompleter._complete_model().sort_func = sort_func

    def update_items_cache(self, complete_items: Iterable[object]) -> None:
        self.all_items = complete_items

    def set_separator(self, sep: str | None) -> None:
        self.sep = sep

    def set_hierarchy_separator(self, sep: str = '') -> None:
        self.hierarchy_separator = sep

    def set_space_before_sep(self, space_before: bool) -> None:
        self.space_before_sep = space_before

    def set_add_separator(self, what: object) -> None:
        self.add_separator = bool(what)

    @property
    def all_items(self) -> tuple[str, ...]:
        return self.mcompleter._complete_model().all_items

    @all_items.setter
    def all_items(self, items: Iterable[object]) -> None:
        self.mcompleter._complete_model().set_items(items)

    @property
    def disable_popup(self) -> bool:
        return self.mcompleter.disable_popup

    @disable_popup.setter
    def disable_popup(self, val: object) -> None:
        self.mcompleter.disable_popup = bool(val)

    def set_elide_mode(self, val: Qt.TextElideMode) -> None:
        self.mcompleter.setTextElideMode(val)

    def enable_history_item_removal(self, callback: Callable[[str], object]) -> None:
        """
        Allow the user to remove individual entries from the completion popup
        with Shift+Delete or the remove button shown when hovering over an
        entry. callback() is called with the text of the removed entry and must
        update the list of completions via update_items_cache().
        """
        self.remove_completion_item_callback = callback
        self.mcompleter.remove_item_requested.connect(self.remove_completion_item)
        self.mcompleter.enable_item_removal()

    # }}}

    def remove_completion_item(self, text: str) -> None:
        if self.remove_completion_item_callback is None:
            return
        cm = self.mcompleter._complete_model()
        # updating the list of completions resets the completion prefix, so
        # restore it, to keep the popup showing the same set of entries
        prefix = cm.current_prefix
        self.remove_completion_item_callback(text)
        self.mcompleter.set_completion_prefix(prefix, self.hierarchy_separator)
        if cm.rowCount() > 0:
            self.relayout()

    def event(self, a0: QEvent | None) -> bool:
        # See https://bugreports.qt.io/browse/QTBUG-46911
        try:
            kev = cast('QKeyEvent', a0)
            if kev.type() == QEvent.Type.ShortcutOverride and (
                kev.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)
                and (kev.modifiers() & ~Qt.KeyboardModifier.KeypadModifier) == Qt.KeyboardModifier.ControlModifier
            ):
                kev.accept()
        except AttributeError:
            pass
        return QLineEdit.event(self, a0)

    def complete(self, show_all: bool = False, select_first: bool = True) -> None:
        orig = None
        cm = self.mcompleter._complete_model()
        if show_all:
            orig = cm.current_prefix
            self.mcompleter.set_completion_prefix('', self.hierarchy_separator)
        if not cm.current_items:
            self.mcompleter.hide()
            return
        self.mcompleter.popup(select_first=select_first)
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self.mcompleter.scroll_to(orig)

    def relayout(self) -> None:
        self.mcompleter.popup()
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    def text_edited(self, *args: object) -> None:
        if self.no_popup:
            return
        self._update_and_complete()

    def cursor_position_changed(self, old: int, new: int) -> None:
        if self.no_popup:
            return
        if self.mcompleter.isVisible():
            self._update_and_complete()

    def _update_and_complete(self) -> None:
        self.update_completions()
        select_first = len(self.mcompleter._complete_model().current_prefix) > 0
        if not select_first:
            self.mcompleter.setCurrentIndex(QModelIndex())
        self.complete(select_first=select_first)

    def update_completions(self) -> None:
        "Update the list of completions"
        self.original_cursor_pos = cpos = self.cursorPosition()
        text = str(self.text())
        prefix = text[:cpos]
        complete_prefix = prefix.lstrip()
        if self.sep:
            complete_prefix = prefix.split(self.sep)[-1].lstrip()
        self.mcompleter.set_completion_prefix(complete_prefix, self.hierarchy_separator)

    def get_completed_text(self, text: str) -> tuple[str, str]:
        "Get completed text in before and after parts"
        if self.sep is None:
            return text, ''
        else:
            cursor_pos = self.original_cursor_pos
            if cursor_pos is None:
                cursor_pos = self.cursorPosition()
            self.original_cursor_pos = None
            # Split text
            curtext = str(self.text())
            before_text = curtext[:cursor_pos]
            after_text = curtext[cursor_pos:].rstrip()
            # Remove the completion prefix from the before text
            before_text = self.sep.join(before_text.split(self.sep)[:-1]).rstrip()
            if before_text:
                # Add the separator to the end of before_text
                if self.space_before_sep:
                    before_text += ' '
                before_text += self.sep + ' '
            if self.add_separator or after_text:
                # Add separator to the end of completed text
                if self.space_before_sep:
                    text = text.rstrip() + ' '
                completed_text = text + self.sep + ' '
            else:
                completed_text = text
            return before_text + completed_text, after_text

    def completion_selected(self, text: str) -> None:
        before_text, after_text = self.get_completed_text(str(text))
        self.setText(before_text + after_text)
        self.setCursorPosition(len(before_text))
        self.item_selected.emit(text)

    def apply_current_text(self) -> None:
        if self.sep is not None:
            txt = str(self.text())
            sep_pos = txt.rfind(self.sep)
            if sep_pos:
                ntxt = txt[sep_pos + 1 :].strip()
                self.completion_selected(ntxt)


class EditWithComplete(EnComboBox):
    item_selected = pyqtSignal(object)

    def __init__(self, *args: QWidget | None, **kwargs: Unpack[EditWithCompleteKwargs]) -> None:
        EnComboBox.__init__(self, *args)
        self.setLineEdit(
            LineEdit(
                self,
                completer_widget=self,
                sort_func=kwargs.get('sort_func', sort_key),
                strip_completion_entries=kwargs.get('strip_completion_entries', False),
            )
        )
        self._line_edit().item_selected.connect(self.item_selected)
        self.setCompleter(None)
        self.eat_focus_out = True
        self.installEventFilter(self)

    def _line_edit(self) -> LineEdit:
        le = self.lineEdit()
        assert isinstance(le, LineEdit)
        return le

    # Interface {{{

    def set_sort_func(self, sort_func: SortFunc) -> None:
        self._line_edit().set_sort_func(sort_func)

    def showPopup(self) -> None:
        orig = self.disable_popup
        self.disable_popup = False
        try:
            self._line_edit().complete(show_all=True)
        finally:
            self.disable_popup = orig

    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        le = self._line_edit()
        if e.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up) and not le.text() and not self.disable_popup:
            e.accept()
            self.showPopup()
            return
        super().keyPressEvent(e)

    def update_items_cache(self, complete_items: Iterable[object]) -> None:
        self._line_edit().update_items_cache(complete_items)

    def set_separator(self, sep: str | None) -> None:
        self._line_edit().set_separator(sep)

    def set_hierarchy_separator(self, sep: str) -> None:
        self._line_edit().set_hierarchy_separator(sep)

    def set_space_before_sep(self, space_before: bool) -> None:
        self._line_edit().set_space_before_sep(space_before)

    def set_add_separator(self, what: object) -> None:
        self._line_edit().set_add_separator(what)

    def show_initial_value(self, what: str | None) -> None:
        what = str(what) if what else ''
        self.setText(what)
        self._line_edit().selectAll()

    @property
    def all_items(self) -> tuple[str, ...]:
        return self._line_edit().all_items

    @all_items.setter
    def all_items(self, val: Iterable[object]) -> None:
        self._line_edit().all_items = val

    @property
    def disable_popup(self) -> bool:
        return self._line_edit().disable_popup

    @disable_popup.setter
    def disable_popup(self, val: object) -> None:
        self._line_edit().disable_popup = bool(val)

    def set_elide_mode(self, val: Qt.TextElideMode) -> None:
        self._line_edit().set_elide_mode(val)

    def set_clear_button_enabled(self, val: bool = True) -> None:
        self._line_edit().setClearButtonEnabled(bool(val))

    def enable_history_item_removal(self, callback: Callable[[str], object]) -> None:
        self._line_edit().enable_history_item_removal(callback)

    # }}}

    def text(self) -> str:
        return self._line_edit().text()

    def set_current_text(self, text: str) -> None:
        self.setText(text)
        self.selectAll()

    # Create a Qt user property for the current text so that when this widget
    # is used as an edit widget in a table view it selects all text, as
    # matching the behavior of all other Qt widgets.
    current_text = pyqtProperty(str, fget=text, fset=set_current_text, user=True)

    def selectAll(self) -> None:
        self._line_edit().selectAll()

    def setText(self, text: str | None) -> None:
        le = self._line_edit()
        le.no_popup = True
        le.setText(text)
        le.no_popup = False

    def home(self, mark: bool = False) -> None:
        self._line_edit().home(mark)

    def setCursorPosition(self, *args: int) -> None:
        self._line_edit().setCursorPosition(*args)

    @property
    def textChanged(self) -> pyqtBoundSignal:
        return self._line_edit().textChanged

    def clear(self) -> None:
        self._line_edit().clear()
        EnComboBox.clear(self)

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        try:
            c = self._line_edit().mcompleter
        except AttributeError:
            return False
        if a1 is None:
            return False
        etype = a1.type()
        if self.eat_focus_out and self is a0 and etype == QEvent.Type.FocusOut:
            if c.isVisible():
                return True
        return EnComboBox.eventFilter(self, a0, a1)


if __name__ == '__main__':
    from qt.core import QDialog, QVBoxLayout

    from calibre.gui2 import Application

    app = Application([])
    d = QDialog()
    d.setLayout(QVBoxLayout())
    _completion_mode_override = 'word-prefix'
    le = EditWithComplete(d)
    layout = d.layout()
    assert layout is not None
    layout.addWidget(le)
    items = [
        'oane\n line2\n line3',
        'otwo',
        'othree',
        'ooone',
        'ootwo',
        'other',
        'odd',
        'over',
        'orc',
        'oven',
        'owe',
        'oothree',
        'a1',
        'a2',
        'Edgas',
        'Èdgar',
        'Édgaq',
        'Edgar',
        'Édgar',
        'Asimov',
        'Isaac Asimov',
        'Quasimodo',
        'Fiction.Cozy Mystery',
        'Fiction.Mystery',
    ]
    le.set_hierarchy_separator('.')
    le.update_items_cache(items)
    le.show_initial_value('')
    d.exec()
