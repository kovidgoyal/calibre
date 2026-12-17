# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import json
import sys
import textwrap
from contextlib import suppress
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol, TypedDict
from urllib.parse import quote

from qt.core import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateTime,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QNetworkCookie,
    QPalette,
    QPushButton,
    QSize,
    Qt,
    QTabWidget,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)
from qt.webengine import QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineView

from calibre import prints, random_user_agent
from calibre.ebooks.metadata.sources.search_engines import google_consent_cookies
from calibre.gui2 import error_dialog, qapplication_or_fail
from calibre.gui2.viewer.web_view import apply_font_settings, vprefs
from calibre.gui2.widgets2 import Dialog
from calibre.utils.config import tweaks
from calibre.utils.localization import _, canonicalize_lang, get_lang, lang_as_iso639_1
from calibre.utils.resources import get_path as P
from calibre.utils.webengine import create_script, insert_scripts, secure_webengine, setup_profile

if TYPE_CHECKING:
    from collections.abc import Iterable

    from qt.core import QContextMenuEvent

    from calibre.gui2.viewer import BookMetadata, CurrentBookData
    from calibre.gui2.viewer.llm import LLMPanel
    from calibre.gui2.viewer.ui import EbookViewer

    class SpecialProcessor(Protocol):
        __name__: str

        def __call__(self, word: str, /) -> str: ...

    class LookupSource(TypedDict, total=False):
        name: str
        url: str
        special_processor: str
        langs: list[str]


@lru_cache
def lookup_lang() -> str | None:
    ans = canonicalize_lang(get_lang())
    if ans:
        ans = lang_as_iso639_1(ans) or ans
    return ans


special_processors: dict[str, SpecialProcessor] = {}


def special_processor(func: SpecialProcessor) -> SpecialProcessor:
    special_processors[func.__name__] = func
    return func


@special_processor
def google_dictionary(word: str) -> str:
    ans = f'https://www.google.com/search?q=define:{quote(word, safe="")}'
    lang = lookup_lang()
    if lang:
        ans += f'#dobc={lang}'
    return ans


vprefs.defaults['lookup_locations'] = [
    {
        'name': 'Google dictionary',
        'url': 'https://www.google.com/search?q=define:{word}',
        'special_processor': 'google_dictionary',
        'langs': [],
    },
    {
        'name': 'Google search',
        'url': 'https://www.google.com/search?q={word}',
        'langs': [],
    },
    {
        'name': 'Wordnik',
        'url': 'https://www.wordnik.com/words/{word}',
        'langs': ['eng'],
    },
]
vprefs.defaults['lookup_location'] = 'Google dictionary'
vprefs.defaults['llm_lookup_tab_index'] = 0


class SourceEditor(Dialog):
    def __init__(self, parent: SourcesEditor, source_to_edit: LookupSource | None = None) -> None:
        self.all_names = {x['name'] for x in parent.all_entries}
        self.initial_name = self.initial_url = None
        self.langs: list[str] = []
        if source_to_edit is not None:
            self.langs = source_to_edit['langs']
            self.initial_name = source_to_edit['name']
            self.initial_url = source_to_edit['url']
        Dialog.__init__(self, _('Edit lookup source'), 'viewer-edit-lookup-location', parent=parent)
        self.resize(self.sizeHint())

    def setup_ui(self) -> None:
        self.l = l = QFormLayout(self)
        self.name_edit = n = QLineEdit(self)
        n.setPlaceholderText(_('The name of the source'))
        n.setMinimumWidth(450)
        l.addRow(_('&Name:'), n)
        if self.initial_name:
            n.setText(self.initial_name)
            n.setReadOnly(True)
        self.url_edit = u = QLineEdit(self)
        u.setPlaceholderText(_('The URL template of the source'))
        u.setMinimumWidth(n.minimumWidth())
        l.addRow(_('&URL:'), u)
        if self.initial_url:
            u.setText(self.initial_url)
        la = QLabel(_('The URL template must start with https:// or http:// and have {word} in it which will be replaced by the actual query'))
        la.setWordWrap(True)
        l.addRow(la)
        l.addRow(self.bb)
        if self.initial_name:
            u.setFocus(Qt.FocusReason.OtherFocusReason)

    @property
    def source_name(self) -> str:
        return self.name_edit.text().strip()

    @property
    def url(self) -> str:
        return self.url_edit.text().strip()

    def accept(self) -> None:
        q = self.source_name
        if not q:
            error_dialog(self, _('No name'), _('You must specify a name'), show=True)
            return
        if not self.initial_name and q in self.all_names:
            error_dialog(
                self,
                _('Name already exists'),
                _('A lookup source with the name {} already exists').format(q),
                show=True,
            )
            return
        if not self.url:
            error_dialog(self, _('No name'), _('You must specify a URL'), show=True)
            return
        if not self.url.startswith('http://') and not self.url.startswith('https://'):
            error_dialog(self, _('Invalid URL'), _('The URL must start with https:// or http://'), show=True)
            return
        if '{word}' not in self.url:
            error_dialog(self, _('Invalid URL'), _('The URL must contain the placeholder {word}'), show=True)
            return
        return Dialog.accept(self)

    @property
    def entry(self) -> LookupSource:
        return {'name': self.source_name, 'url': self.url, 'langs': self.langs}


class SourcesEditor(Dialog):
    def __init__(self, parent: QWidget | None, viewer: EbookViewer | None = None) -> None:
        Dialog.__init__(self, _('Edit lookup sources'), 'viewer-edit-lookup-locations', parent=parent)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.la = la = QLabel(_('Double-click to edit an entry'))
        la.setWordWrap(True)
        l.addWidget(la)
        self.entries = e = QListWidget(self)
        e.setDragEnabled(True)
        e.itemDoubleClicked.connect(self.edit_source)
        vp = e.viewport()
        assert vp is not None
        vp.setAcceptDrops(True)
        e.setDropIndicatorShown(True)
        e.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        e.setDefaultDropAction(Qt.DropAction.MoveAction)
        l.addWidget(e)
        l.addWidget(self.bb)
        self.build_entries(vprefs['lookup_locations'])

        self.add_button = b = self.bb.addButton(_('Add'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('plus.png'))
        b.clicked.connect(self.add_source)
        self.remove_button = b = self.bb.addButton(_('Remove'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('minus.png'))
        b.clicked.connect(self.remove_source)
        self.restore_defaults_button = b = self.bb.addButton(_('Restore defaults'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.restore_defaults)

    def add_entry(self, entry: LookupSource, prepend: bool = False) -> None:
        i = QListWidgetItem(entry['name'])
        i.setData(Qt.ItemDataRole.UserRole, entry.copy())
        self.entries.insertItem(0, i) if prepend else self.entries.addItem(i)

    def build_entries(self, entries: Iterable[LookupSource]) -> None:
        self.entries.clear()
        for entry in entries:
            self.add_entry(entry)

    def restore_defaults(self) -> None:
        self.build_entries(vprefs.defaults['lookup_locations'])

    def add_source(self) -> None:
        d = SourceEditor(self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.add_entry(d.entry, prepend=True)

    def remove_source(self) -> None:
        idx = self.entries.currentRow()
        if idx > -1:
            self.entries.takeItem(idx)

    def edit_source(self, source_item: QListWidgetItem) -> None:
        d = SourceEditor(self, source_item.data(Qt.ItemDataRole.UserRole))
        if d.exec() == QDialog.DialogCode.Accepted:
            source_item.setData(Qt.ItemDataRole.UserRole, d.entry)
            source_item.setData(Qt.ItemDataRole.DisplayRole, d.source_name)

    @property
    def all_entries(self) -> list[LookupSource]:
        result = []
        for r in range(self.entries.count()):
            item = self.entries.item(r)
            assert item is not None
            result.append(item.data(Qt.ItemDataRole.UserRole))
        return result

    def accept(self) -> None:
        entries = self.all_entries
        if not entries:
            error_dialog(self, _('No sources'), _('You must specify at least one lookup source'), show=True)
            return
        if entries == vprefs.defaults['lookup_locations']:
            del vprefs['lookup_locations']
        else:
            vprefs['lookup_locations'] = entries
        return Dialog.accept(self)


def create_profile() -> QWebEngineProfile:
    ans = getattr(create_profile, 'ans', None)
    if ans is None:
        ans = QWebEngineProfile('viewer-lookup', QApplication.instance())
        ans.setHttpUserAgent(random_user_agent(allow_ie=False))
        setup_profile(ans)
        js = P('lookup.js', data=True, allow_user_override=True)
        insert_scripts(ans, create_script('lookup.js', js, injection_point=QWebEngineScript.InjectionPoint.DocumentCreation))
        s = ans.settings()
        assert s is not None
        s.setDefaultTextEncoding('utf-8')
        cs = ans.cookieStore()
        assert cs is not None
        for c in google_consent_cookies():
            cookie = QNetworkCookie()
            cookie.setName(c['name'].encode())
            cookie.setValue(c['value'].encode())
            cookie.setDomain(c['domain'])
            cookie.setPath(c['path'])
            cookie.setSecure(False)
            cookie.setHttpOnly(False)
            cookie.setExpirationDate(QDateTime())
            cs.setCookie(cookie)
        setattr(create_profile, 'ans', ans)
    return ans


class Page(QWebEnginePage):
    def javaScriptConsoleMessage(self, level: QWebEnginePage.JavaScriptConsoleMessageLevel, message: str | None, lineNumber: int, sourceID: str | None) -> None:
        prefix = {
            QWebEnginePage.JavaScriptConsoleMessageLevel.InfoMessageLevel: 'INFO',
            QWebEnginePage.JavaScriptConsoleMessageLevel.WarningMessageLevel: 'WARNING',
        }.get(level, 'ERROR')
        if sourceID == 'userscript:lookup.js':
            prints(f'{prefix}: {sourceID}:{lineNumber}: {message}', file=sys.stderr)
            sys.stderr.flush()

    def zoom_in(self) -> None:
        factor = min(self.zoomFactor() + 0.2, 5)
        vprefs['lookup_zoom_factor'] = factor
        self.setZoomFactor(factor)

    def zoom_out(self) -> None:
        factor = max(0.25, self.zoomFactor() - 0.2)
        vprefs['lookup_zoom_factor'] = factor
        self.setZoomFactor(factor)

    def default_zoom(self) -> None:
        vprefs['lookup_zoom_factor'] = 1
        self.setZoomFactor(1)

    def set_initial_zoom_factor(self) -> None:
        try:
            self.setZoomFactor(float(vprefs.get('lookup_zoom_factor', 1)))
        except Exception:
            pass


class View(QWebEngineView):
    inspect_element = pyqtSignal()

    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        assert a0 is not None
        menu = self.createStandardContextMenu()
        assert menu is not None
        menu.addSeparator()
        p = self.page()
        assert p is not None
        assert isinstance(p, Page)
        menu.addAction(_('Zoom in'), p.zoom_in)
        menu.addAction(_('Zoom out'), p.zoom_out)
        menu.addAction(_('Default zoom'), p.default_zoom)
        menu.addAction(_('Inspect'), self.do_inspect_element)
        menu.exec(a0.globalPos())

    def do_inspect_element(self) -> None:
        self.inspect_element.emit()


def set_sync_override(allowed: bool) -> None:
    li = getattr(set_sync_override, 'instance', None)
    if li is not None:
        li.set_sync_override(allowed)


def blank_html() -> str:
    msg = _("Double click on a word in the book's text to look it up.")
    html = '<p>' + msg
    app = qapplication_or_fail()
    if app.is_dark_theme:
        pal = app.palette()
        bg = pal.color(QPalette.ColorRole.Base).name()
        fg = pal.color(QPalette.ColorRole.Text).name()
        html = f'<style> * {{ color: {fg}; background-color: {bg} }} </style>' + html
    return html


class Lookup(QTabWidget):
    add_note_requested = pyqtSignal(str, str)

    def __init__(self, parent: EbookViewer, viewer: EbookViewer | None = None) -> None:
        QTabWidget.__init__(self, parent)
        self.viewer_parent = parent
        self.viewer = viewer
        self.setDocumentMode(True)
        self.setTabsClosable(False)

        self.is_visible = False
        self.selected_text = ''
        self.current_highlight_cache: dict | None = None
        self.current_query = ''
        self.current_source = ''
        self.llm_panel: LLMPanel | None = None
        self.llm_tab_index = -1
        self.current_book_metadata: BookMetadata = {}

        self.debounce_timer = t = QTimer(self)
        t.setInterval(150), t.timeout.connect(self.update_query)

        self.dictionary_panel = self._create_dictionary_panel()
        self.addTab(self.dictionary_panel, QIcon.ic('dialog_question.png'), _('&Dictionary'))

        self.llm_container = QWidget(self)
        QVBoxLayout(self.llm_container).setContentsMargins(0, 0, 0, 0)
        self.llm_tab_index = self.addTab(self.llm_container, QIcon.ic('ai.png'), _('Ask &AI'))
        self.setTabVisible(self.llm_tab_index, not tweaks['hide_ai_features'])

        self.currentChanged.connect(self._tab_changed)
        setattr(set_sync_override, 'instance', self)

    def book_loaded(self, book_data: CurrentBookData) -> None:
        self.current_book_metadata = book_data.get('metadata', {})
        if self.llm_panel:
            self.llm_panel.update_book_metadata(self.current_book_metadata)

    def _create_dictionary_panel(self) -> QWidget:
        panel = QWidget(self)
        l = QVBoxLayout(panel)
        h = QHBoxLayout()
        l.addLayout(h)

        self.source_box = sb = QComboBox(self)
        self.label = la = QLabel(_('Lookup &in:'))
        h.addWidget(la), h.addWidget(sb), la.setBuddy(sb)
        self.view = View(self)
        self.view.inspect_element.connect(self.show_devtools)
        self._page = Page(create_profile(), self.view)
        apply_font_settings(self._page)
        secure_webengine(self._page, for_viewer=True)
        self.view.setPage(self._page)
        self._page.set_initial_zoom_factor()
        l.addWidget(self.view)
        self.populate_sources()
        self.source_box.currentIndexChanged.connect(self.source_changed)
        self.view.setHtml(blank_html())
        self.add_button = b = QPushButton(QIcon.ic('plus.png'), _('Add sources'))
        b.setToolTip(_('Add more sources at which to lookup words'))
        b.clicked.connect(self.add_sources)
        self.refresh_button = rb = QPushButton(QIcon.ic('view-refresh.png'), _('Refresh'))
        rb.setToolTip(_('Refresh the result to match the currently selected text'))
        rb.clicked.connect(self.update_query)

        h_bottom = QHBoxLayout()
        l.addLayout(h_bottom)
        h_bottom.addWidget(b)
        h_bottom.addWidget(rb)

        self.auto_update_query = a = QCheckBox(_('Update on selection change'), self)
        self.disallow_auto_update = False
        a.setToolTip(
            textwrap.fill(
                _(
                    'Automatically update the displayed result when selected text in the book changes. With this disabled,'
                    ' selecting text alone does not change the lookup, but clicking the Refresh button, reopening the'
                    ' Lookup panel or changing the source will look up the currently selected text.'
                )
            )
        )
        a.setChecked(vprefs['auto_update_lookup'])
        a.stateChanged.connect(self.auto_update_state_changed)
        l.addWidget(a)
        self.update_refresh_button_status()
        return panel

    def _activate_llm_panel(self) -> None:
        "Only load LLM code when actually requested by the user"
        if self.llm_panel is not None:
            return
        from calibre.live import start_worker

        start_worker()  # needed for live loading of AI backends
        from calibre.gui2.viewer.llm import LLMPanel

        self.llm_panel = LLMPanel(self)
        llm_layout = self.llm_container.layout()
        assert llm_layout is not None
        llm_layout.addWidget(self.llm_panel)
        if self.current_book_metadata:
            self.llm_panel.update_book_metadata(self.current_book_metadata)
        self.llm_panel.add_note_requested.connect(self.add_note_requested)
        self.llm_panel.update_with_text(self.selected_text)

    def _tab_changed(self, index: int) -> None:
        vprefs.set('llm_lookup_tab_index', index)
        if index == self.llm_tab_index:
            self._activate_llm_panel()
        self.update_query()

    def set_sync_override(self, allowed: bool) -> None:
        self.disallow_auto_update = not allowed
        if self.auto_update_query.isChecked() and allowed:
            self.update_query()

    def auto_update_state_changed(self, state: int) -> None:
        vprefs['auto_update_lookup'] = self.auto_update_query.isChecked()
        self.update_refresh_button_status()

    def show_devtools(self) -> None:
        if not hasattr(self, '_devtools_page'):
            self._devtools_page = QWebEnginePage()
            self._devtools_view = QWebEngineView(self)
            self._devtools_view.setPage(self._devtools_page)
            setup_profile(self._devtools_page.profile())
            self._page.setDevToolsPage(self._devtools_page)
            self._devtools_dialog = d = QDialog(self)
            d.setWindowTitle('Inspect Lookup page')
            v = QVBoxLayout(d)
            v.addWidget(self._devtools_view)
            bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            bb.rejected.connect(d.reject)
            v.addWidget(bb)
            d.resize(QSize(800, 600))
            d.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._devtools_dialog.show()
        self._page.triggerAction(QWebEnginePage.WebAction.InspectElement)

    def add_sources(self) -> None:
        if SourcesEditor(self).exec() == QDialog.DialogCode.Accepted:
            self.populate_sources()
            self.source_box.setCurrentIndex(0)
            self.update_query()

    def source_changed(self) -> None:
        s = self.source
        if s is not None:
            vprefs['lookup_location'] = s['name']
            self.update_query()

    def populate_sources(self) -> None:
        sb = self.source_box
        sb.clear()
        sb.blockSignals(True)
        for item in vprefs['lookup_locations']:
            sb.addItem(item['name'], item)
        idx = sb.findText(vprefs['lookup_location'], Qt.MatchFlag.MatchExactly)
        if idx > -1:
            sb.setCurrentIndex(idx)
        sb.blockSignals(False)

    def visibility_changed(self, is_visible: bool) -> None:
        self.is_visible = is_visible
        if is_visible:
            last_idx = vprefs.get('llm_lookup_tab_index', 0)
            if last_idx == self.llm_tab_index and tweaks['hide_ai_features']:
                last_idx = 0
            if 0 <= last_idx < self.count():
                self.setCurrentIndex(last_idx)
            if self.llm_panel:
                self.llm_panel.update_book_metadata(self.current_book_metadata)
        self.update_query()

    @property
    def source(self) -> LookupSource | None:
        idx = self.source_box.currentIndex()
        if idx > -1:
            return self.source_box.itemData(idx)

    @property
    def url_template(self) -> str | None:
        idx = self.source_box.currentIndex()
        if idx > -1:
            return self.source_box.itemData(idx)['url']

    @property
    def special_processor(self) -> SpecialProcessor | None:
        idx = self.source_box.currentIndex()
        if idx > -1:
            return special_processors.get(self.source_box.itemData(idx).get('special_processor'))

    @property
    def query_is_up_to_date(self) -> bool:
        query = self.selected_text or self.current_query
        return self.current_query == query and self.current_source == self.url_template

    def update_refresh_button_status(self) -> None:
        b = self.refresh_button
        b.setVisible(not self.auto_update_query.isChecked())
        b.setEnabled(not self.query_is_up_to_date)

    def update_query(self) -> None:
        self.debounce_timer.stop()
        if not self.is_visible:
            return

        current_idx = self.currentIndex()
        if current_idx == self.llm_tab_index:
            if self.llm_panel:
                self.llm_panel.update_with_text(self.selected_text)
        else:
            query = self.selected_text or self.current_query
            if self.query_is_up_to_date or not query:
                return
            self.current_source = self.url_template
            sp = self.special_processor
            if sp is None:
                assert self.current_source is not None
                url = self.current_source.format(word=quote(query, safe=''))
            else:
                url = sp(query)

            self.view.load(QUrl(url))
            self.current_query = query
            self.update_refresh_button_status()

    def _find_highlight_by_uuid(self, uuid: str | None) -> dict | None:
        if not uuid or not self.viewer:
            return None
        with suppress(Exception):
            highlight_list = self.viewer.current_book_data['annotations_map']['highlight']
            for h in highlight_list:
                if h.get('uuid') == uuid:
                    return h
        return None

    def selected_text_changed(self, text: str, annot_data: object) -> None:
        text = text.replace('\u00ad', '')  # remove soft hyphens
        processed_annot_data: dict | None = None
        uuid_from_signal = None

        if isinstance(annot_data, dict):
            processed_annot_data = annot_data
            uuid_from_signal = processed_annot_data.get('uuid')
        elif isinstance(annot_data, str):
            try:
                data = json.loads(annot_data)
                if isinstance(data, dict):
                    processed_annot_data = data
                    uuid_from_signal = processed_annot_data.get('uuid')
            except json.JSONDecodeError, TypeError:
                uuid_from_signal = annot_data

        if uuid_from_signal and not processed_annot_data:
            processed_annot_data = self._find_highlight_by_uuid(uuid_from_signal)

        if not processed_annot_data and text and self.current_highlight_cache:
            if self.current_highlight_cache.get('text', '').strip() == text.strip():
                processed_annot_data = self.current_highlight_cache

        if processed_annot_data and processed_annot_data.get('uuid'):
            self.current_highlight_cache = processed_annot_data

        self.selected_text = text or ''

        if self.selected_text and self.currentIndex() == self.llm_tab_index:
            self.viewer_parent.web_view.generic_action('suppress-selection-popup', True)

        if not self.disallow_auto_update and self.auto_update_query.isChecked():
            self.debounce_timer.start()

        self.update_refresh_button_status()
        if self.llm_panel:
            self.llm_panel.update_with_text(self.selected_text)

    def on_forced_show(self) -> None:
        self.update_query()
