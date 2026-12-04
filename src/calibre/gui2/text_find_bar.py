#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING

from qt.core import (
    QAction,
    QCheckBox,
    QColor,
    QEvent,
    QHBoxLayout,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    Qt,
    QTextCursor,
    QTextDocument,
    QTextEdit,
    QTextFormat,
    QTimer,
    QToolButton,
    QWidget,
    pyqtSignal,
)

from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Callable

    type TextWidget = QTextEdit | QPlainTextEdit

MAX_MATCHES = 10000
ALL_MATCHES_BACKGROUND = QColor(0xFF, 0xEE, 0x58)
CURRENT_MATCH_BACKGROUND = QColor(0xFF, 0x96, 0x32)


def shortcuts_text(key: QKeySequence.StandardKey, *extra: str) -> str:
    keys = list(extra) + [ks.toString(QKeySequence.SequenceFormat.NativeText) for ks in QKeySequence.keyBindings(key)]
    return _(' or ').join(keys)


class FindInput(QLineEdit):
    find_next = pyqtSignal()
    find_previous = pyqtSignal()
    close_requested = pyqtSignal()

    def event(self, e: QEvent | None) -> bool:
        # Prevent enclosing dialogs/windows from treating these keys as
        # shortcuts, so that, for example, Enter does not accept the Edit
        # metadata dialog and Esc does not close it.
        if e is not None and e.type() == QEvent.Type.ShortcutOverride and isinstance(e, QKeyEvent):
            if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape):
                e.accept()
                return True
        return super().event(e)

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if a0 is not None:
            k = a0.key()
            if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                a0.accept()
                if a0.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.find_previous.emit()
                else:
                    self.find_next.emit()
                return
            if k == Qt.Key.Key_Escape:
                a0.accept()
                self.close_requested.emit()
                return
        super().keyPressEvent(a0)


class TextFindBar(QWidget):
    """
    A find bar that searches the text of a QTextEdit or QPlainTextEdit,
    highlighting all matches. Use :meth:`install_shortcuts` to make the
    platform default Find, Find next and Find previous shortcuts work in a host
    widget containing the text widget. The
    target text widget can be changed at any time with :meth:`set_target`.
    """

    def __init__(self, target: TextWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.target: TextWidget | None = None
        self.matches: list[QTextCursor] = []
        self.refresh_timer = t = QTimer(self)
        t.setSingleShot(True), t.setInterval(150)
        t.timeout.connect(self.refresh_after_text_change)

        self.l = l = QHBoxLayout(self)
        l.setContentsMargins(0, 2, 0, 2)
        self.input = i = FindInput(self)
        i.setPlaceholderText(_('Find text'))
        i.setClearButtonEnabled(True)
        i.textChanged.connect(self.query_changed)
        i.find_next.connect(self.find_next)
        i.find_previous.connect(self.find_previous)
        i.close_requested.connect(self.close_bar)
        l.addWidget(i, stretch=10)

        def button(icon: str, tooltip: str, slot: Callable[[], object]) -> QToolButton:
            b = QToolButton(self)
            b.setIcon(QIcon.ic(icon))
            b.setToolTip(tooltip)
            b.setAutoRaise(True)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(slot)
            l.addWidget(b)
            return b

        self.prev_button = button(
            'arrow-up.png', _('Find previous [{}]').format(shortcuts_text(QKeySequence.StandardKey.FindPrevious, 'Shift+Enter')), self.find_previous
        )
        self.next_button = button('arrow-down.png', _('Find next [{}]').format(shortcuts_text(QKeySequence.StandardKey.FindNext, 'Enter')), self.find_next)
        self.case_sensitive = cs = QCheckBox(_('Case sensiti&ve'), self)
        cs.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        cs.toggled.connect(self.query_changed)
        l.addWidget(cs)
        self.count_label = QLabel(self)
        l.addWidget(self.count_label)
        l.addStretch(1)
        self.close_button = button('window-close.png', _('Close the find bar [Esc]'), self.close_bar)
        self.set_target(target)
        self.setVisible(False)

    def install_shortcuts(self, host: QWidget, context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut) -> None:
        def a(name: str, text: str, keys: QKeySequence.StandardKey, slot: Callable[[], object]) -> QAction:
            ac = QAction(text, host)
            ac.setShortcutContext(context)
            ac.setShortcuts(keys)
            ac.triggered.connect(slot)
            host.addAction(ac)
            setattr(self, f'action_{name}', ac)
            return ac

        a('find', _('Find text'), QKeySequence.StandardKey.Find, self.show_bar)
        a('find_next', _('Find next'), QKeySequence.StandardKey.FindNext, self.find_next)
        a('find_previous', _('Find previous'), QKeySequence.StandardKey.FindPrevious, self.find_previous)

    # Target management {{{
    def set_target(self, target: TextWidget) -> None:
        if target is self.target:
            return
        if self.target is not None:
            self.target.textChanged.disconnect(self.text_changed)
            self.target.setExtraSelections([])
        self.target = target
        self.matches = []
        target.textChanged.connect(self.text_changed)
        if self.is_open:
            self.update_matches()

    @property
    def is_open(self) -> bool:
        # Not isVisible() as that is False when an ancestor is hidden, for
        # example, when the bar is on an inactive tab
        return not self.isHidden()

    def text_changed(self) -> None:
        if self.is_open and self.input.text():
            self.refresh_timer.start()

    def refresh_after_text_change(self) -> None:
        if self.is_open:
            self.update_matches()

    # }}}

    def show_bar(self) -> None:
        if self.target is not None:
            selected = self.target.textCursor().selectedText()
            if selected and ' ' not in selected and '\n' not in selected:
                self.input.setText(selected)
        was_visible = self.is_open
        self.setVisible(True)
        self.input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.input.selectAll()
        if not was_visible:
            self.update_matches()

    def close_bar(self) -> None:
        self.refresh_timer.stop()
        self.setVisible(False)
        self.matches = []
        if self.target is not None:
            self.target.setExtraSelections([])
            self.target.setFocus(Qt.FocusReason.OtherFocusReason)

    @property
    def find_flags(self) -> QTextDocument.FindFlag:
        return QTextDocument.FindFlag.FindCaseSensitively if self.case_sensitive.isChecked() else QTextDocument.FindFlag(0)

    def find_all(self) -> list[QTextCursor]:
        q = self.input.text()
        if not q or self.target is None:
            return []
        doc = self.target.document()
        if doc is None:
            return []
        flags = self.find_flags
        ans: list[QTextCursor] = []
        c = QTextCursor(doc)
        while len(ans) < MAX_MATCHES:
            c = doc.find(q, c, flags)
            if c.isNull():
                break
            if not c.hasSelection():  # should never happen, guard against infinite loops
                break
            ans.append(c)
        return ans

    def update_matches(self) -> None:
        self.matches = self.find_all()
        self.highlight(self.current_match_index())

    def query_changed(self) -> None:
        # Incremental search: find the first match at or after the start of
        # the current selection in the target
        self.matches = self.find_all()
        if not self.matches or self.target is None:
            self.highlight(-1)
            return
        start = self.target.textCursor().selectionStart()
        idx = next((i for i, m in enumerate(self.matches) if m.selectionStart() >= start), 0)
        self.select_match(idx)

    def current_match_index(self) -> int:
        if self.target is None:
            return -1
        c = self.target.textCursor()
        s, e = c.selectionStart(), c.selectionEnd()
        for i, m in enumerate(self.matches):
            if m.selectionStart() == s and m.selectionEnd() == e:
                return i
        return -1

    def find_next(self) -> None:
        self.ensure_visible_with_matches()
        if not self.matches or self.target is None:
            return
        end = self.target.textCursor().selectionEnd()
        idx = next((i for i, m in enumerate(self.matches) if m.selectionStart() >= end), 0)
        self.select_match(idx)

    def find_previous(self) -> None:
        self.ensure_visible_with_matches()
        if not self.matches or self.target is None:
            return
        start = self.target.textCursor().selectionStart()
        idx = next((i for i in range(len(self.matches) - 1, -1, -1) if self.matches[i].selectionEnd() <= start), len(self.matches) - 1)
        self.select_match(idx)

    def ensure_visible_with_matches(self) -> None:
        if not self.is_open:
            self.show_bar()
        elif self.refresh_timer.isActive():
            self.refresh_timer.stop()
            self.update_matches()

    def select_match(self, idx: int) -> None:
        if self.target is not None and 0 <= idx < len(self.matches):
            self.target.setTextCursor(QTextCursor(self.matches[idx]))
            self.target.ensureCursorVisible()
        self.highlight(idx)

    def highlight(self, current: int) -> None:
        if self.target is None:
            return
        sels: list[QTextEdit.ExtraSelection] = []
        for i, m in enumerate(self.matches):
            sel = QTextEdit.ExtraSelection()
            sel.cursor = m
            sel.format.setBackground(CURRENT_MATCH_BACKGROUND if i == current else ALL_MATCHES_BACKGROUND)
            sel.format.setForeground(QColor(Qt.GlobalColor.black))
            sel.format.setProperty(QTextFormat.Property.FullWidthSelection, False)
            sels.append(sel)
        self.target.setExtraSelections(sels)
        n = len(self.matches)
        if not self.input.text():
            self.count_label.setText('')
        elif n == 0:
            self.count_label.setText(_('No matches'))
        elif current < 0:
            self.count_label.setText(ngettext('{} match', '{} matches', n).format(n))
        else:
            self.count_label.setText(_('{0} of {1}').format(current + 1, n))


if __name__ == '__main__':
    from qt.core import QVBoxLayout

    from calibre.gui2 import Application

    app = Application([])
    w = QWidget()
    l = QVBoxLayout(w)
    te = QTextEdit(w)
    te.setPlainText('The quick brown fox jumps over the lazy dog.\n' * 50)
    l.addWidget(te)
    fb = TextFindBar(te, w)
    fb.install_shortcuts(w)
    l.addWidget(fb)
    w.resize(800, 600)
    w.show()
    app.exec()
