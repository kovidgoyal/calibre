#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

from functools import partial
from html import escape
from typing import TYPE_CHECKING, Literal, cast

from qt.core import (
    QAction,
    QEasingCurve,
    QEvent,
    QFrame,
    QHBoxLayout,
    QHelpEvent,
    QKeySequence,
    QMenu,
    QMenuBar,
    QObject,
    QPainter,
    QPalette,
    QPropertyAnimation,
    QSize,
    QSizePolicy,
    Qt,
    QTimer,
    QToolBar,
    QToolButton,
    QToolTip,
    QWidget,
    pyqtProperty,
    pyqtSignal,
    sip,
)

from calibre.constants import ismacos
from calibre.gui2 import config, gprefs, native_menubar_defaults
from calibre.gui2.throbber import ThrobbingButton
from calibre.gui2.widgets2 import RightClickButton
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from qt.core import QContextMenuEvent, QDragEnterEvent, QDragMoveEvent, QDropEvent, QMimeData, QPaintEvent, QResizeEvent

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.actions import InterfaceAction
    from calibre.gui2.layout import LocationManager
    from calibre.gui2.ui import Main


class RevealBar(QWidget):  # {{{
    def __init__(self, parent: QWidget | None) -> None:
        QWidget.__init__(self, parent)
        self.setVisible(False)
        self._animated_size = 1.0
        self.animation = QPropertyAnimation(self, b'animated_size', self)
        self.animation.setEasingCurve(QEasingCurve.Type.Linear)
        self.animation.setDuration(1000), self.animation.setStartValue(0.0), self.animation.setEndValue(1.0)
        self.animation.valueChanged.connect(self.animation_value_changed)
        self.animation.finished.connect(self.animation_done)

    @pyqtProperty(float)
    def animated_size(self) -> float:
        return self._animated_size

    @animated_size.setter
    def animated_size(self, val: float) -> None:
        self._animated_size = val

    def animation_value_changed(self, *args: object) -> None:
        self.update()

    def animation_done(self) -> None:
        self.setVisible(False)
        self.update()

    def start(self, bar: QWidget) -> None:
        self.setGeometry(bar.geometry())
        self.setVisible(True)
        self.animation.start()

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        if self._animated_size < 1.0:
            rect = self.rect()
            painter = QPainter(self)
            pal = self.palette()
            col = pal.color(QPalette.ColorRole.Button)
            rect.setLeft(rect.left() + int(rect.width() * self._animated_size))
            painter.setClipRect(rect)
            painter.fillRect(self.rect(), col)


# }}}

MAX_TEXT_LENGTH = 10
connected_pairs: set[tuple[int, int]] = set()


def wrap_button_text(text: str, max_len: int = MAX_TEXT_LENGTH) -> str:
    parts = text.split()
    ans = ''
    broken = False
    for word in parts:
        if broken:
            ans += ' ' + word
        elif len(ans) + len(word) < max_len:
            if ans:
                ans += ' ' + word
            else:
                ans = word
        elif ans:
            ans += '\n' + word
            broken = True
        else:
            ans = word
    if broken:
        prefix, suffix = ans.split('\n', 1)
        if len(suffix) > len(prefix) and len(suffix) > MAX_TEXT_LENGTH and len(prefix) < MAX_TEXT_LENGTH and suffix.count(' ') > 1:
            word, rest = suffix.split(' ', 1)
            if len(word) + len(prefix) <= len(rest):
                ans = prefix + ' ' + word + '\n' + rest
    elif ' ' in ans:
        ans = '\n'.join(ans.split(' ', 1))
    elif '/' in ans:
        ans = '/\n'.join(ans.split('/', 1))
    else:
        ans += '\n\xa0'
    return ans


def rewrap_button(w: QToolButton) -> None:
    if not sip.isdeleted(w) and (ac := w.defaultAction()) is not None:
        w.setText(wrap_button_text(ac.text()))


def wrap_all_button_texts(all_buttons: Sequence[QToolButton]) -> None:
    if not all_buttons:
        return
    for w in all_buttons:
        if hasattr(w, 'defaultAction'):
            ac = w.defaultAction()
            assert ac is not None
            text = ac.text()
            key = id(w), id(ac)
            if key not in connected_pairs:
                ac.changed.connect(partial(rewrap_button, w))
                connected_pairs.add(key)
        else:
            text = w.text()
        w.setText(wrap_button_text(text))


def tooltip_with_name(name: str, tooltip: str) -> str:
    name = name.replace('&&', '\0').replace('&', '').replace('\0', '&')
    if not tooltip or tooltip == name:
        return name
    if tooltip.lstrip().startswith('<'):
        return f'<p><b>{escape(name)}</b></p>{tooltip}'
    return f'{name}\n{tooltip}'


class ShowNameInToolTip(QObject):
    # When a tool button is showing only its icon, include the name of its
    # action in its tooltip. This is done when the tooltip is about to be shown
    # as both the button style and the action can change at any time.

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        if (
            isinstance(a0, QToolButton)
            and isinstance(a1, QHelpEvent)
            and a1.type() == QEvent.Type.ToolTip
            and a0.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
            and (ac := a0.defaultAction()) is not None
        ):
            QToolTip.showText(a1.globalPos(), tooltip_with_name(ac.text(), a0.toolTip()), a0)
            return True
        return False


def create_donate_button(action: QAction) -> ThrobbingButton:
    ans = ThrobbingButton()
    ans.setAutoRaise(True)
    ans.setCursor(Qt.CursorShape.PointingHandCursor)
    ans.clicked.connect(action.trigger)
    ans.setToolTip(action.text().replace('&', ''))
    ans.setIcon(action.icon())
    ans.setStatusTip(ans.toolTip())
    return ans


class ToolBar(QToolBar):  # {{{
    def __init__(self, donate_action: QAction, location_manager: LocationManager, parent: Main) -> None:
        QToolBar.__init__(self, parent)
        self.setMovable(False)
        self.setFloatable(False)
        self.setOrientation(Qt.Orientation.Horizontal)
        self.setAllowedAreas(Qt.ToolBarArea.TopToolBarArea | Qt.ToolBarArea.BottomToolBarArea)
        self.setStyleSheet('QToolButton:checked { font-weight: bold }')
        self.preferred_width = self.sizeHint().width()
        self.gui = parent
        self.donate_action = donate_action
        self.donate_button: ThrobbingButton | None = None
        self.added_actions: list[QAction] = []
        self.show_name_in_tooltip = ShowNameInToolTip(self)
        self.all_widgets: list[QToolButton] = []

        self.location_manager = location_manager
        self.setAcceptDrops(True)
        self.showing_donate = False

    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        QToolBar.resizeEvent(self, a0)
        style = self.get_text_style()
        self.setToolButtonStyle(style)
        if self.showing_donate:
            donate_button = self.donate_button
            assert donate_button is not None
            donate_button.setToolButtonStyle(style)

    def get_text_style(self) -> Qt.ToolButtonStyle:
        style = Qt.ToolButtonStyle.ToolButtonTextUnderIcon
        s = gprefs['toolbar_icon_size']
        if s != 'off':
            p = gprefs['toolbar_text']
            if p == 'never':
                style = Qt.ToolButtonStyle.ToolButtonIconOnly
            elif p == 'auto' and self.preferred_width > self.width() + 15:
                style = Qt.ToolButtonStyle.ToolButtonIconOnly
        return style

    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        assert a0 is not None
        ac = self.actionAt(a0.pos())
        if ac is None:
            return
        ch = self.widgetForAction(ac)
        sm = getattr(ch, 'showMenu', None)
        if callable(sm):
            a0.accept()
            sm()

    def update_lm_actions(self) -> None:
        for ac in self.added_actions:
            if ac in self.location_manager.all_actions:
                ac.setVisible(ac in self.location_manager.available_actions)

    def init_bar(self, actions: Iterable[str | None]) -> None:
        self.showing_donate = False
        for ac in self.added_actions:
            m = ac.menu()
            if m is not None:
                m.setVisible(False)

        self.clear()
        self.added_actions = []
        self.donate_button = None
        self.all_widgets = []

        for what in actions:
            if what is None:
                self.addSeparator()
            elif what == 'Location Manager':
                for ac in self.location_manager.all_actions:
                    self.addAction(ac)
                    self.added_actions.append(ac)
                    self.setup_tool_button(self, ac, QToolButton.ToolButtonPopupMode.MenuButtonPopup)
                    ac.setVisible(False)
            elif what == 'Donate':
                self.donate_button = create_donate_button(self.donate_action)
                self.addWidget(self.donate_button)
                self.donate_button.setIconSize(self.iconSize())
                self.donate_button.setToolButtonStyle(self.toolButtonStyle())
                self.showing_donate = True
            elif what in self.gui.iactions:
                action = self.gui.iactions[what]
                self.addAction(action.qaction)
                self.added_actions.append(action.qaction)
                self.setup_tool_button(self, action.qaction, action.popup_type)
        if gprefs['wrap_toolbar_text']:
            wrap_all_button_texts(self.all_widgets)
        self.preferred_width = self.sizeHint().width()
        self.all_widgets = []

    def setup_tool_button(self, bar: QToolBar, ac: QAction, menu_mode: QToolButton.ToolButtonPopupMode | None = None) -> QWidget | None:
        ch = bar.widgetForAction(ac)
        # if ch is None:
        #     ch = self.child_bar.widgetForAction(ac)
        assert ch is not None
        ch.setCursor(Qt.CursorShape.PointingHandCursor)
        if hasattr(ch, 'setText') and hasattr(ch, 'text'):
            self.all_widgets.append(cast('QToolButton', ch))
        if hasattr(ch, 'setAutoRaise'):  # is a QToolButton or similar
            ch = cast('QToolButton', ch)
            ch.setAutoRaise(True)
            ch.installEventFilter(self.show_name_in_tooltip)
            m = ac.menu()
            if m is not None:
                if menu_mode is not None:
                    ch.setPopupMode(QToolButton.ToolButtonPopupMode(menu_mode))
            return ch

    # support drag&drop from/to library, from/to reader/card, enabled plugins
    def check_iactions_for_drag(self, event: QDropEvent, md: QMimeData, func: str) -> bool:
        if self.added_actions:
            pos = event.position().toPoint()
            for iac in self.gui.iactions.values():
                if iac.accepts_drops:
                    aa = iac.qaction
                    w = self.widgetForAction(aa)
                    m = aa.menu()
                    if ((w is not None and w.geometry().contains(pos)) or (m is not None and m.isVisible() and m.geometry().contains(pos))) and getattr(
                        iac, func
                    )(event, md):
                        return True
        return False

    def dragEnterEvent(self, a0: QDragEnterEvent | None) -> None:
        assert a0 is not None
        md = a0.mimeData()
        assert md is not None
        if md.hasFormat('application/calibre+from_library') or md.hasFormat('application/calibre+from_device'):
            a0.setDropAction(Qt.DropAction.CopyAction)
            a0.accept()
            return

        if self.check_iactions_for_drag(a0, md, 'accept_enter_event'):
            a0.accept()
        else:
            a0.ignore()

    def dragMoveEvent(self, a0: QDragMoveEvent | None) -> None:
        assert a0 is not None
        allowed = False
        md = a0.mimeData()
        assert md is not None
        # Drop is only allowed in the location manager widget's different from the selected one
        for ac in self.location_manager.available_actions:
            w = self.widgetForAction(ac)
            if w is not None:
                if (
                    (md.hasFormat('application/calibre+from_library') or md.hasFormat('application/calibre+from_device'))
                    and w.geometry().contains(a0.position().toPoint())
                    and isinstance(w, QToolButton)
                    and not w.isChecked()
                ):
                    allowed = True
                    break
        if allowed:
            a0.acceptProposedAction()
            return

        if self.check_iactions_for_drag(a0, md, 'accept_drag_move_event'):
            a0.acceptProposedAction()
        else:
            a0.ignore()

    def dropEvent(self, a0: QDropEvent | None) -> None:
        assert a0 is not None
        md = a0.mimeData()
        assert md is not None
        mime = 'application/calibre+from_library'
        if md.hasFormat(mime):
            ids = list(map(int, md.data(mime).data().split()))
            tgt = None
            for ac in self.location_manager.available_actions:
                w = self.widgetForAction(ac)
                if w is not None and w.geometry().contains(a0.position().toPoint()):
                    tgt = ac.property('calibre_name') or ''
            if tgt is not None:
                if tgt == 'main':
                    tgt = None
                self.gui.sync_to_device(tgt, False, send_ids=ids)
                a0.accept()
                return

        mime = 'application/calibre+from_device'
        if md.hasFormat(mime):
            paths = [str(u.toLocalFile()) for u in md.urls()]
            if paths:
                self.gui.iactions['Add Books'].add_books_from_device(self.gui.current_view(), paths=paths)
                a0.accept()
                return

        # Give added_actions an opportunity to process the drag&drop event
        if self.check_iactions_for_drag(a0, md, 'drop_event'):
            a0.accept()
        else:
            a0.ignore()


# }}}


class MenuAction(QAction):  # {{{
    def __init__(self, clone: QAction, parent: QObject | None) -> None:
        QAction.__init__(self, clone.text(), parent)
        self.clone = clone
        clone.changed.connect(self.clone_changed)

    def clone_changed(self) -> None:
        self.setText(self.clone.text())


# }}}

# MenuBar {{{

if ismacos:
    # On OS X we need special handling for the application global menu bar and
    # the context menus, since Qt does not handle dynamic menus or menus in
    # which the same action occurs in more than one place.

    class CloneAction(QAction):
        text_changed = pyqtSignal()
        visibility_changed = pyqtSignal()

        def __init__(self, clone: QAction, parent: QObject | None, is_top_level: bool = False, clone_shortcuts: bool = True) -> None:
            QAction.__init__(self, clone.text().replace('&&', '&'), parent)
            self.setMenuRole(QAction.MenuRole.NoRole)  # ensure this action is not moved around by Qt
            self.is_top_level = is_top_level
            self.clone_shortcuts = clone_shortcuts
            self.clone = clone
            clone.changed.connect(self.clone_changed)
            self.clone_changed()
            self.triggered.connect(self.do_trigger)

        def clone_menu(self) -> None:
            m = self.menu()
            assert m is not None
            m.clear()
            cm = self.clone.menu()
            assert cm is not None
            for ac in QMenu.actions(cm):
                if ac.isSeparator():
                    m.addSeparator()
                else:
                    m.addAction(CloneAction(ac, self.parent(), clone_shortcuts=self.clone_shortcuts))

        def clone_changed(self) -> None:
            otext = self.text()
            self.setText(self.clone.text())
            if otext != self.text:
                self.text_changed.emit()
            ov = self.isVisible()
            self.setVisible(self.clone.isVisible())
            if ov != self.isVisible():
                self.visibility_changed.emit()
            self.setEnabled(self.clone.isEnabled())
            self.setCheckable(self.clone.isCheckable())
            self.setChecked(self.clone.isChecked())
            self.setIcon(self.clone.icon())
            self.setStatusTip(self.clone.statusTip())
            if self.clone_shortcuts:
                sc = self.clone.shortcut()
                if sc and not sc.isEmpty():
                    self.setText(self.text() + '\t' + sc.toString(QKeySequence.SequenceFormat.NativeText))
            if self.clone.menu() is None:
                if not self.is_top_level:
                    self.setMenu(None)
            else:
                p = self.parent()
                assert p is None or isinstance(p, QWidget)
                m = QMenu(self.text(), p)
                m.aboutToShow.connect(self.about_to_show)
                self.setMenu(m)
                self.clone_menu()

        def about_to_show(self) -> None:
            if sip.isdeleted(self.clone):
                return
            cm = self.clone.menu()
            if cm is None:
                return
            before = list(QMenu.actions(cm))
            cm.aboutToShow.emit()
            after = list(QMenu.actions(cm))
            if before != after:
                self.clone_menu()

        def do_trigger(self, checked: bool = False) -> None:
            if not sip.isdeleted(self.clone):
                self.clone.trigger()

    def populate_menu(m: QMenu, items: Iterable[str | None], iactions: Mapping[str, InterfaceAction]) -> None:
        for what in items:
            if what is None:
                m.addSeparator()
            elif what in iactions:
                ia = iactions[what]
                ac = ia.qaction
                if not ac.menu() and hasattr(ia, 'shortcut_action_for_context_menu'):
                    ia.shortcut_action_for_context_menu.setIcon(ac.icon())
                    ac = ia.shortcut_action_for_context_menu
                m.addAction(CloneAction(ac, m))

    class MenuBar(QObject):
        is_native_menubar: Literal[True] = True

        @property
        def native_menubar(self) -> QMenuBar:
            mb = self.gui.native_menubar
            assert mb is not None
            if mb.parent() is None:
                # Without this the menubar does not update correctly with Qt >=
                # 5.6. See the last couple of lines in updateMenuBarImmediately
                # in qcocoamenubar.mm
                mb.setParent(self.gui)
            return mb

        def __init__(self, location_manager: LocationManager, parent: Main) -> None:
            QObject.__init__(self, parent)
            self.gui = parent
            self.location_manager = location_manager
            self.added_actions: list[QAction] = []
            self.last_actions: Sequence[str | None] = []

            self.donate_action = QAction(_('Donate'), self)
            self.donate_menu = QMenu()
            self.donate_menu.addAction(self.gui.donate_action)
            self.donate_action.setMenu(self.donate_menu)
            self.refresh_timer = t = QTimer(self)
            t.setInterval(200), t.setSingleShot(True), t.timeout.connect(self.refresh_bar)

        def adapt_for_dialog(self, enter: bool) -> None:

            def ac(text: str, key: QKeySequence.StandardKey, role: QAction.MenuRole = QAction.MenuRole.TextHeuristicRole) -> QAction:
                ans = QAction(text, self)
                ans.setMenuRole(role)
                ans.setShortcut(QKeySequence(key))
                self.edit_menu.addAction(ans)
                return ans

            mb = self.native_menubar
            if enter:
                self.clear_bar(mb)
                self.edit_menu = QMenu()
                self.edit_action = QAction(_('Edit'), self)
                self.edit_action.setMenu(self.edit_menu)
                ac(_('Copy'), QKeySequence.StandardKey.Copy)
                ac(_('Paste'), QKeySequence.StandardKey.Paste)
                ac(_('Select all'), QKeySequence.StandardKey.SelectAll)
                mb.addAction(self.edit_action)
                self.added_actions = [self.edit_action]
            else:
                self.refresh_bar()

        def clear_bar(self, mb: QMenuBar) -> None:
            for ac in self.added_actions:
                m = ac.menu()
                if m is not None:
                    m.setVisible(False)

            for ac in self.added_actions:
                mb.removeAction(ac)
                if ac is not self.donate_action:
                    ac.setMenu(None)
                    ac.deleteLater()
            self.added_actions = []

        def init_bar(self, actions: Sequence[str | None]) -> None:
            mb = self.native_menubar
            self.last_actions = actions
            self.clear_bar(mb)

            for what in actions:
                if what is None:
                    continue
                elif what == 'Location Manager':
                    for ac in self.location_manager.available_actions:
                        self.build_menu(ac)
                elif what == 'Donate':
                    mb.addAction(self.donate_action)
                elif what in self.gui.iactions:
                    action = self.gui.iactions[what]
                    self.build_menu(action.qaction)

        def build_menu(self, ac: QAction) -> CloneAction:
            ans = CloneAction(ac, self.native_menubar, is_top_level=True)
            if ans.menu() is None:
                m = QMenu()
                m.addAction(CloneAction(ac, self.native_menubar))
                ans.setMenu(m)
            # Qt (as of 5.3.0) does not update global menubar entries
            # correctly, so we have to rebuild the global menubar.
            # Without this the Choose Library action shows the text
            # 'Untitled' and the Location Manager items do not work.
            ans.text_changed.connect(self.refresh_timer.start)
            ans.visibility_changed.connect(self.refresh_timer.start)
            self.native_menubar.addAction(ans)
            self.added_actions.append(ans)
            return ans

        def setVisible(self, yes: bool) -> None:
            pass  # no-op on OS X since menu bar is always visible

        def update_lm_actions(self) -> None:
            pass  # no-op as this is taken care of by init_bar()

        def refresh_bar(self) -> None:
            self.init_bar(self.last_actions)

else:

    def populate_menu(m: QMenu, items: Iterable[str | None], iactions: Mapping[str, InterfaceAction]) -> None:
        for what in items:
            if what is None:
                m.addSeparator()
            elif what in iactions:
                ia = iactions[what]
                ac = ia.qaction
                if not ac.menu() and hasattr(ia, 'shortcut_action_for_context_menu'):
                    ia.shortcut_action_for_context_menu.setIcon(ac.icon())
                    ac = ia.shortcut_action_for_context_menu
                m.addAction(ac)

    class MenuBar(QObject):
        is_native_menubar: Literal[False] = False

        def __init__(self, location_manager: LocationManager, parent: Main) -> None:
            QObject.__init__(self, parent)
            self.menu_bar = QMenuBar(parent)
            setattr(self.menu_bar, 'is_native_menubar', False)
            parent.setMenuBar(self.menu_bar)
            self.gui = parent

            self.location_manager = location_manager
            self.added_actions: list[QAction] = []

            self.donate_action = QAction(_('Donate'), self)
            self.donate_menu = QMenu()
            self.donate_menu.addAction(self.gui.donate_action)
            self.donate_action.setMenu(self.donate_menu)

        def addAction(self, *args: *tuple[QAction]) -> None:
            self.menu_bar.addAction(*args)

        def setVisible(self, visible: bool) -> None:
            self.menu_bar.setVisible(visible)

        def clear(self) -> None:
            self.menu_bar.clear()

        def init_bar(self, actions: Iterable[str | None]) -> None:
            for ac in self.added_actions:
                m = ac.menu()
                if m is not None:
                    m.setVisible(False)

            self.clear()
            self.added_actions = []

            for what in actions:
                if what is None:
                    continue
                elif what == 'Location Manager':
                    for ac in self.location_manager.all_actions:
                        ac = self.build_menu(ac)
                        self.addAction(ac)
                        self.added_actions.append(ac)
                        ac.setVisible(False)
                elif what == 'Donate':
                    self.addAction(self.donate_action)
                elif what in self.gui.iactions:
                    action = self.gui.iactions[what]
                    ac = self.build_menu(action.qaction)
                    self.addAction(ac)
                    self.added_actions.append(ac)

        def build_menu(self, action: QAction) -> MenuAction:
            m = action.menu()
            ac = MenuAction(action, self)
            if m is None:
                m = QMenu()
                m.addAction(action)
            ac.setMenu(m)
            return ac

        def update_lm_actions(self) -> None:
            for ac in self.added_actions:
                clone = getattr(ac, 'clone', None)
                if clone is not None and clone in self.location_manager.all_actions:
                    ac.setVisible(clone in self.location_manager.available_actions)

# }}}


class AdaptMenuBarForDialog:
    def __init__(self, menu_bar: MenuBar) -> None:
        self.menu_bar = menu_bar

    def __enter__(self) -> None:
        if ismacos and self.menu_bar.is_native_menubar:
            self.menu_bar.adapt_for_dialog(True)

    def __exit__(self, *a: object) -> None:
        if ismacos and self.menu_bar.is_native_menubar:
            self.menu_bar.adapt_for_dialog(False)


class SearchToolBar(QHBoxLayout):
    # Simulate an instance of the above Toolbar class using widgets instead of
    # actions. The tool buttons are fixed size and the text is either gone or to
    # the right.

    def __init__(self, gui: Main) -> None:
        QHBoxLayout.__init__(self)
        self.search_tool_bar_widgets: list[QFrame | RightClickButton] = []
        self.gui = gui
        self.show_name_in_tooltip = ShowNameInToolTip(self)
        self.has_sort_by_button = False
        self.has_reverse_sort_button = False
        self.donate_button = None

    def init_bar(self, actions: Iterable[str | None]) -> None:
        for widget in self.search_tool_bar_widgets:
            self.removeWidget(widget)

        self.setContentsMargins(0, 0, 10, 0)
        self.setSpacing(0)

        self.search_tool_bar_widgets = []
        self.search_tool_bar_actions: list[QAction | None] = []
        self.has_sort_by_button = False
        self.has_reverse_sort_button = False
        for what in gprefs['action-layout-searchbar']:
            if what is None:
                frame = QFrame()
                frame.setFrameShape(QFrame.Shape.VLine)
                frame.setFrameShadow(QFrame.Shadow.Sunken)
                frame.setLineWidth(1)
                frame.setContentsMargins(0, 5, 0, 5)
                self.addWidget(frame)
                self.search_tool_bar_widgets.append(frame)
                self.search_tool_bar_actions.append(None)
            elif what in self.gui.iactions:
                if what == 'Sort By':
                    self.has_sort_by_button = True
                elif what == 'Reverse Sort':
                    self.has_reverse_sort_button = True
                act = self.gui.iactions[what]
                qact = act.qaction
                tb = RightClickButton()
                tb.menu = qact.menu
                tb.setContentsMargins(0, 0, 0, 0)
                tb.setDefaultAction(qact)
                if not gprefs['search_tool_bar_shows_text'] or getattr(act, 'search_bar_icon_only', False):
                    tb.setText(None)
                    tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                    if getattr(act, 'search_bar_icon_only', False):
                        tb.setMinimumWidth(28)
                        tb.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Minimum)
                else:
                    tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                self.addWidget(tb)
                self.search_tool_bar_widgets.append(tb)
                self.search_tool_bar_actions.append(qact)
                self.setup_tool_button(self, qact, act.popup_type)

    def widgetForAction(self, action: QAction | None) -> QFrame | RightClickButton | None:
        try:
            dex = self.search_tool_bar_actions.index(action)
            return self.search_tool_bar_widgets[dex]
        except Exception:
            return None

    def setup_tool_button(self, bar: SearchToolBar, ac: QAction, menu_mode: QToolButton.ToolButtonPopupMode | None = None) -> QWidget | None:
        widget = self.widgetForAction(ac)
        if widget is None:
            return
        widget.setCursor(Qt.CursorShape.PointingHandCursor)
        if hasattr(widget, 'setAutoRaise'):  # is a QToolButton or similar
            widget = cast('QToolButton', widget)
            widget.setAutoRaise(True)
            widget.installEventFilter(self.show_name_in_tooltip)
            m = ac.menu()
            if m is not None:
                if menu_mode is not None:
                    widget.setPopupMode(QToolButton.ToolButtonPopupMode(menu_mode))
            return widget

    def setIconSize(self, *args: object) -> None:
        pass

    def setToolButtonStyle(self, *args: object) -> None:
        pass

    def isVisible(self) -> bool:
        return True

    def setVisible(self, toWhat: bool) -> None:
        pass

    def update_lm_actions(self, *args: object) -> None:
        pass

    @property
    def showing_donate(self) -> bool:
        return False

    @property
    def added_actions(self) -> list[QAction | None]:
        return self.search_tool_bar_actions


class BarsManager(QObject):
    def __init__(self, donate_action: QAction, location_manager: LocationManager, parent: Main) -> None:
        self.gui = parent
        QObject.__init__(self, parent)
        self.location_manager = location_manager

        bars = [ToolBar(donate_action, location_manager, parent) for i in range(3)]
        self.main_bars = tuple(bars[:2])
        self.child_bars = tuple(bars[2:])
        self.reveal_bar = RevealBar(parent)
        self.search_tool_bar = SearchToolBar(parent)

        self.menu_bar = MenuBar(self.location_manager, self.gui)
        is_native_menubar = self.menu_bar.is_native_menubar
        self.adapt_menu_bar_for_dialog = AdaptMenuBarForDialog(self.menu_bar)
        self.menubar_fallback = native_menubar_defaults['action-layout-menubar'] if is_native_menubar else ()
        self.menubar_device_fallback = native_menubar_defaults['action-layout-menubar-device'] if is_native_menubar else ()

        self.apply_settings()
        self.search_tool_bar_actions = []
        self.init_bars()

    def database_changed(self, db: LibraryDatabase | None) -> None:
        pass

    @property
    def bars(self) -> Iterator[ToolBar | SearchToolBar]:
        yield from self.main_bars + self.child_bars + (self.search_tool_bar,)

    @property
    def showing_donate(self) -> bool:
        return any(b.isVisible() and b.showing_donate for b in self.bars)

    def start_animation(self) -> bool | None:
        for b in self.bars:
            if b.isVisible() and b.showing_donate:
                donate_button = b.donate_button
                assert donate_button is not None
                donate_button.start_animation()
                return True

    def init_bars(self) -> None:
        self.bar_actions = tuple(
            [gprefs['action-layout-toolbar' + x] for x in ('', '-device')]
            + [gprefs['action-layout-toolbar-child']]
            + [gprefs['action-layout-menubar'] or self.menubar_fallback]
            + [gprefs['action-layout-menubar-device'] or self.menubar_device_fallback]
        )

        for bar, actions in zip(self.bars, self.bar_actions[:3]):
            bar.init_bar(actions)

        # Build the layout containing the buttons to go into the search bar
        self.search_tool_bar.init_bar(gprefs['action-layout-searchbar'])

    def update_bars(self, reveal_bar: bool = False) -> None:
        """
        This shows the correct main toolbar and rebuilds the menubar based on
        whether a device is connected or not. Note that the toolbars are
        explicitly not rebuilt, this is to workaround a Qt limitation with
        QToolButton's popup menus and modal dialogs. If you want the toolbars
        rebuilt, call init_bars().
        """
        showing_device = self.location_manager.has_device
        main_bar = self.main_bars[1 if showing_device else 0]
        child_bar = self.child_bars[0]
        for bar in self.bars:
            bar.setVisible(False)
            bar.update_lm_actions()
        if main_bar.added_actions:
            main_bar.setVisible(True)
            if reveal_bar and not config['disable_animations']:
                self.reveal_bar.start(main_bar)
        if child_bar.added_actions:
            child_bar.setVisible(True)

        self.menu_bar.init_bar(self.bar_actions[4 if showing_device else 3])
        self.menu_bar.update_lm_actions()
        self.menu_bar.setVisible(bool(self.menu_bar.added_actions))
        # No need to update the Searchbar

    def apply_settings(self) -> None:
        sz = gprefs['toolbar_icon_size']
        sz = {'off': 0, 'small': 24, 'mid-small': 30, 'medium': 48, 'large': 64}[sz]
        style = Qt.ToolButtonStyle.ToolButtonTextUnderIcon
        if sz > 0 and gprefs['toolbar_text'] == 'never':
            style = Qt.ToolButtonStyle.ToolButtonIconOnly

        for bar in self.bars:
            bar.setIconSize(QSize(sz, sz))
            bar.setToolButtonStyle(style)
            if isinstance(bar, ToolBar) and bar.donate_button:
                bar.donate_button.setIconSize(bar.iconSize())
                bar.donate_button.setToolButtonStyle(style)
