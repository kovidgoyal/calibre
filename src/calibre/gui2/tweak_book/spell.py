#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import os
import sys
from collections import OrderedDict, defaultdict
from functools import partial
from itertools import chain
from threading import Thread
from typing import TYPE_CHECKING

import regex
from qt.core import (
    QT_VERSION_STR,
    QAbstractItemView,
    QAbstractTableModel,
    QAction,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFont,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QIcon,
    QInputDialog,
    QKeySequence,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QModelIndex,
    QPlainTextEdit,
    QPushButton,
    QSize,
    QStackedLayout,
    Qt,
    QTableView,
    QTabWidget,
    QTimer,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre.constants import __appname__
from calibre.ebooks.oeb.base import NCX_MIME, OEB_DOCS, OPF_MIME
from calibre.ebooks.oeb.polish.spell import get_all_words, get_checkable_file_names, merge_locations, replace_word, undo_replace_word
from calibre.gui2 import choose_files, choose_save_file, error_dialog
from calibre.gui2.complete2 import LineEdit
from calibre.gui2.languages import LanguagesEdit
from calibre.gui2.progress_indicator import ProgressIndicator
from calibre.gui2.tweak_book import current_container, dictionaries, editors, set_book_locale, tprefs
from calibre.gui2.tweak_book.widgets import Dialog
from calibre.gui2.widgets import BusyCursor
from calibre.gui2.widgets2 import FlowLayout
from calibre.spell import DictionaryLocale
from calibre.spell.break_iterator import split_into_words
from calibre.spell.dictionary import (
    best_locale_for_language,
    builtin_dictionaries,
    catalog_online_dictionaries,
    custom_dictionaries,
    dprefs,
    get_dictionary,
    remove_dictionary,
    rename_dictionary,
)
from calibre.spell.import_from import import_from_online, import_from_oxt
from calibre.startup import connect_lambda
from calibre.utils.icu import contains, lower, primary_contains, primary_sort_key, sort_key, upper
from calibre.utils.localization import _, calibre_langcode_to_name, canonicalize_lang, get_lang, get_language
from calibre.utils.resources import get_path as P
from calibre_extensions.progress_indicator import set_no_activate_on_click

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from _typeshed import SupportsRichComparison
    from qt.core import QContextMenuEvent, QKeyEvent, QObject

    from calibre.ebooks.oeb.polish.spell import Location, UndoCache
    from calibre.gui2.dialogs.message_box import MessageBox
    from calibre.gui2.tweak_book import EditorType
    from calibre.spell.dictionary import Dictionary, OnlineDictionary, UserDictionary

    #: A word and the locale it is in
    type WordKey = tuple[str, DictionaryLocale]
    #: A request to change a word to a new word
    type ChangeRequest = tuple[WordKey, str]

LANG = 0
COUNTRY = 1
DICTIONARY = 2

_country_map: dict[str, dict[str, str]] | None = None


def country_map() -> dict[str, dict[str, str]]:
    global _country_map
    if _country_map is None:
        from calibre.utils.serialize import msgpack_loads

        _country_map = msgpack_loads(P('localization/iso3166.calibre_msgpack', data=True, allow_user_override=False))
    return _country_map


def current_languages_dictionaries(reread: bool = False) -> defaultdict[str, defaultdict[str | None, set[Dictionary]]]:
    all_dictionaries = builtin_dictionaries() | custom_dictionaries(reread=reread)
    languages = defaultdict(lambda: defaultdict(set))
    for d in all_dictionaries:
        for locale in d.locales | {d.primary_locale}:
            languages[locale.langcode][locale.countrycode].add(d)
    return languages


class AddDictionary(QDialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        self.setWindowTitle(_('Add a dictionary'))
        l = QVBoxLayout(self)
        self.setLayout(l)

        self.tabs = tabs = QTabWidget(self)
        l.addWidget(self.tabs)

        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        l.addWidget(bb)

        self.web_download = QWidget(self)
        self.oxt_import = QWidget(self)
        tabs.setTabIcon(tabs.addTab(self.web_download, _('&Download')), QIcon.ic('download-metadata.png'))
        tabs.setTabIcon(tabs.addTab(self.oxt_import, _('&Import from OXT file')), QIcon.ic('unpack-book.png'))
        tabs.currentChanged.connect(self.tab_changed)

        # Download online tab
        l = QFormLayout(self.web_download)
        l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.web_download.setLayout(l)

        la = QLabel(
            '<p>'
            + _(
                '''{0} supports the use of LibreOffice dictionaries for spell checking. Choose the language you
        want below and click OK to download the dictionary from the <a href="{1}">LibreOffice dictionaries repository</a>.'''
            ).format(__appname__, 'https://github.com/LibreOffice/dictionaries')
            + '<p>'
        )
        la.setWordWrap(True)
        la.setOpenExternalLinks(True)
        la.setMinimumWidth(450)
        l.addRow(la)

        self.combobox_online = c = QComboBox(self)
        l.addRow(_('&Language to download:'), c)

        c.addItem('', None)
        languages = current_languages_dictionaries(reread=False)

        def k(dictionary: OnlineDictionary) -> bytes | tuple[int, int]:
            return sort_key(calibre_langcode_to_name(dictionary['primary_locale'].langcode))

        for data in sorted(catalog_online_dictionaries(), key=k):
            installed = languages.get(data['primary_locale'].langcode, {})
            # A catalog entry without a country is installed if any dictionary for its language is
            if installed.get(data['primary_locale'].countrycode, None) or (data['primary_locale'].countrycode is None and installed):
                continue
            local = calibre_langcode_to_name(data['primary_locale'].langcode)
            country = country_map()['names'].get(data['primary_locale'].countrycode, None)
            text = f'{local} ({country})' if country else local
            data['text'] = text
            c.addItem(text, data)

        # Oxt import tab
        l = QFormLayout(self.oxt_import)
        l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.oxt_import.setLayout(l)

        la = QLabel(
            '<p>'
            + _(
                '''{0} supports the use of LibreOffice dictionaries for spell checking. You can
            download more dictionaries from <a href="{1}">the LibreOffice extensions repository</a>.
            The dictionary will download as an .oxt file. Simply specify the path to the
            downloaded .oxt file here to add the dictionary to {0}.'''
            ).format(__appname__, 'https://extensions.libreoffice.org/?Tags%5B%5D=50')
            + '<p>'
        )
        la.setWordWrap(True)
        la.setOpenExternalLinks(True)
        la.setMinimumWidth(450)
        l.addRow(la)

        h = QHBoxLayout()
        self.path = p = QLineEdit(self)
        p.setPlaceholderText(_('Path to OXT file'))
        h.addWidget(p)

        self.button_open_oxt = b = QToolButton(self)
        b.setIcon(QIcon.ic('document_open.png'))
        b.setToolTip(_('Browse for an OXT file'))
        b.clicked.connect(self.choose_file)
        h.addWidget(b)
        l.addRow(_('&Path to OXT file:'), h)
        lw = l.labelForField(h)
        assert isinstance(lw, QLabel)
        lw.setBuddy(p)

        self.nick = n = QLineEdit(self)
        n.setPlaceholderText(_('Choose a nickname for this dictionary'))
        l.addRow(_('&Nickname:'), n)

    def tab_changed(self, idx: int) -> None:
        if idx == 0:
            self.combobox_online.setFocus(Qt.FocusReason.OtherFocusReason)
        elif idx == 1:
            self.button_open_oxt.setFocus(Qt.FocusReason.OtherFocusReason)

    def choose_file(self) -> None:
        path = choose_files(
            self,
            'choose-dict-for-import',
            _('Choose OXT Dictionary'),
            filters=[(_('Dictionaries'), ['oxt'])],
            all_files=False,
            select_only_single_file=True,
        )
        if path is not None:
            self.path.setText(path[0])
            if not self.nickname:
                n = os.path.basename(path[0])
                self.nick.setText(n.rpartition('.')[0])

    @property
    def nickname(self) -> str:
        return str(self.nick.text()).strip()

    def _process_oxt_import(self) -> int | None:
        nick = self.nickname
        if not nick:
            return error_dialog(self, _('Must specify nickname'), _('You must specify a nickname for this dictionary'), show=True)
        if nick in {d.name for d in custom_dictionaries()}:
            return error_dialog(
                self,
                _('Nickname already used'),
                _('A dictionary with the nick name "%s" already exists.') % nick,
                show=True,
            )
        oxt = str(self.path.text())
        try:
            num = import_from_oxt(oxt, nick)
        except Exception:
            import traceback

            return error_dialog(
                self,
                _('Failed to import dictionaries'),
                _('Failed to import dictionaries from %s. Click "Show details" for more information') % oxt,
                det_msg=traceback.format_exc(),
                show=True,
            )
        if num == 0:
            return error_dialog(self, _('No dictionaries'), _('No dictionaries were found in %s') % oxt, show=True)

    def _process_online_download(self) -> int | None:
        data = self.combobox_online.currentData()
        nick = 'online-' + data['name']
        directory = data['directory']
        if nick in {d.name for d in custom_dictionaries()}:
            return error_dialog(
                self,
                _('Nickname already used'),
                _('A dictionary with the nick name "%s" already exists.') % nick,
                show=True,
            )
        try:
            num = import_from_online(directory, nick)
        except Exception:
            import traceback

            return error_dialog(
                self,
                _('Failed to download dictionaries'),
                _('Failed to download dictionaries for "{}". Click "Show details" for more information').format(data['text']),
                det_msg=traceback.format_exc(),
                show=True,
            )
        if num == 0:
            return error_dialog(self, _('No dictionaries'), _('No dictionary was found for "{}"').format(data['text']), show=True)

    def accept(self) -> None:
        idx = self.tabs.currentIndex()
        if idx == 0:
            with BusyCursor():
                self._process_online_download()
        elif idx == 1:
            self._process_oxt_import()
        QDialog.accept(self)


# }}}

# User Dictionaries {{{


class UserWordList(QListWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        QListWidget.__init__(self, parent)

    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        assert a0 is not None
        m = QMenu(self)
        m.addAction(_('Copy selected words to clipboard'), self.copy_to_clipboard)
        m.addAction(_('Select all words'), self.select_all)
        m.exec(a0.globalPos())

    def select_all(self) -> None:
        for item in (self.item(i) for i in range(self.count())):
            assert item is not None
            item.setSelected(True)

    def copy_to_clipboard(self) -> None:
        words = []
        for item in (self.item(i) for i in range(self.count())):
            assert item is not None
            if item.isSelected():
                words.append(item.data(Qt.ItemDataRole.UserRole)[0])
        if words:
            cb = QApplication.clipboard()
            assert cb is not None
            cb.setText('\n'.join(words))

    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        if e == QKeySequence.StandardKey.Copy:
            self.copy_to_clipboard()
            e.accept()
            return
        return QListWidget.keyPressEvent(self, e)


class ManageUserDictionaries(Dialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        self.dictionaries_changed = False
        Dialog.__init__(self, _('Manage user dictionaries'), 'manage-user-dictionaries', parent=parent)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.h = h = QHBoxLayout()
        l.addLayout(h)
        l.addWidget(self.bb)
        self.bb.clear(), self.bb.addButton(QDialogButtonBox.StandardButton.Close)
        b = self.bb.addButton(_('&New dictionary'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('spell-check.png'))
        b.clicked.connect(self.new_dictionary)

        self.dictionaries = d = QListWidget(self)
        self.emph_font = f = QFont(self.font())
        f.setBold(True)
        self.build_dictionaries()
        d.currentItemChanged.connect(self.show_current_dictionary)
        h.addWidget(d)

        l = QVBoxLayout()
        h.addLayout(l)
        h = QHBoxLayout()
        self.remove_button = b = QPushButton(QIcon.ic('trash.png'), _('&Remove dictionary'), self)
        b.clicked.connect(self.remove_dictionary)
        h.addWidget(b)
        self.rename_button = b = QPushButton(QIcon.ic('modified.png'), _('Re&name dictionary'), self)
        b.clicked.connect(self.rename_dictionary)
        h.addWidget(b)
        self.dlabel = la = QLabel('')
        l.addWidget(la)
        l.addLayout(h)
        self.is_active = a = QCheckBox(_('Mark this dictionary as active'))
        self.is_active.stateChanged.connect(self.active_toggled)
        l.addWidget(a)
        self.la = la = QLabel(_('Words in this dictionary:'))
        l.addWidget(la)
        self.words = w = UserWordList(self)
        w.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        l.addWidget(w)
        self.add_word_button = b = QPushButton(_('&Add word'), self)
        b.clicked.connect(self.add_word)
        b.setIcon(QIcon.ic('plus.png'))
        h = QHBoxLayout()
        l.addLayout(h)
        h.addWidget(b)
        self.remove_word_button = b = QPushButton(_('&Remove selected words'), self)
        b.clicked.connect(self.remove_word)
        b.setIcon(QIcon.ic('minus.png'))
        h.addWidget(b)
        self.import_words_button = b = QPushButton(_('&Import list of words'), self)
        b.clicked.connect(self.import_words)
        l.addWidget(b)

        self.show_current_dictionary()

    def sizeHint(self) -> QSize:
        return Dialog.sizeHint(self) + QSize(30, 100)

    def build_dictionaries(self, current: str | None = None) -> None:
        self.dictionaries.clear()
        for dic in sorted(dictionaries.all_user_dictionaries, key=lambda d: sort_key(d.name)):
            i = QListWidgetItem(dic.name, self.dictionaries)
            i.setData(Qt.ItemDataRole.UserRole, dic)
            if dic.is_active:
                i.setData(Qt.ItemDataRole.FontRole, self.emph_font)
            if current == dic.name:
                self.dictionaries.setCurrentItem(i)
        if current is None and self.dictionaries.count() > 0:
            self.dictionaries.setCurrentRow(0)

    def new_dictionary(self) -> int | None:
        name, ok = QInputDialog.getText(self, _('New dictionary'), _('Name of the new dictionary'))
        if ok:
            name = str(name)
            if name in {d.name for d in dictionaries.all_user_dictionaries}:
                return error_dialog(self, _('Already used'), _('A dictionary with the name %s already exists') % name, show=True)
            dictionaries.create_user_dictionary(name)
            self.dictionaries_changed = True
            self.build_dictionaries(name)
            self.show_current_dictionary()

    def remove_dictionary(self) -> None:
        d = self.current_dictionary
        if d is None:
            return
        if dictionaries.remove_user_dictionary(d.name):
            self.build_dictionaries()
            self.dictionaries_changed = True
            self.show_current_dictionary()

    def rename_dictionary(self) -> int | None:
        d = self.current_dictionary
        if d is None:
            return
        name, ok = QInputDialog.getText(self, _('New name'), _('New name for the dictionary'))
        if ok:
            name = str(name)
            if name == d.name:
                return
            if name in {d.name for d in dictionaries.all_user_dictionaries}:
                return error_dialog(self, _('Already used'), _('A dictionary with the name %s already exists') % name, show=True)
            if dictionaries.rename_user_dictionary(d.name, name):
                self.build_dictionaries(name)
                self.dictionaries_changed = True
                self.show_current_dictionary()

    @property
    def current_dictionary(self) -> UserDictionary | None:
        d = self.dictionaries.currentItem()
        if d is None:
            return
        return d.data(Qt.ItemDataRole.UserRole)

    def active_toggled(self) -> None:
        d = self.current_dictionary
        if d is not None:
            dictionaries.mark_user_dictionary_as_active(d.name, self.is_active.isChecked())
            self.dictionaries_changed = True
            for item in (self.dictionaries.item(i) for i in range(self.dictionaries.count())):
                assert item is not None
                d = item.data(Qt.ItemDataRole.UserRole)
                item.setData(Qt.ItemDataRole.FontRole, self.emph_font if d.is_active else None)

    def show_current_dictionary(self, *args: object) -> None:
        d = self.current_dictionary
        if d is None:
            return
        self.dlabel.setText(_('Configure the dictionary: <b>%s') % d.name)
        self.is_active.blockSignals(True)
        self.is_active.setChecked(d.is_active)
        self.is_active.blockSignals(False)
        self.words.clear()
        for word, lang in sorted(d.words, key=lambda x: sort_key(x[0])):
            i = QListWidgetItem(f'{word} [{get_language(lang)}]', self.words)
            i.setData(Qt.ItemDataRole.UserRole, (word, lang))

    def add_word(self) -> None:
        d = QDialog(self)
        l = QFormLayout(d)
        d.setWindowTitle(_('Add a word'))
        w = QLineEdit(d)
        w.setPlaceholderText(_('Word to add'))
        l.addRow(_('&Word:'), w)
        loc = LanguagesEdit(parent=d)
        l.addRow(_('&Language:'), loc)
        loc.lang_codes = [canonicalize_lang(get_lang())]
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept), bb.rejected.connect(d.reject)
        l.addRow(bb)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        loc.update_recently_used()
        word = str(w.text())
        lang = (loc.lang_codes or [canonicalize_lang(get_lang()) or 'eng'])[0]
        if not word:
            return
        current_dictionary = self.current_dictionary
        assert current_dictionary is not None
        if (word, lang) not in current_dictionary.words:
            dictionaries.add_to_user_dictionary(current_dictionary.name, word, DictionaryLocale(lang, None))
            dictionaries.clear_caches()
            self.show_current_dictionary()
            self.dictionaries_changed = True
        idx = self.find_word(word, lang)
        if idx > -1:
            self.words.scrollToItem(self.words.item(idx))

    def import_words(self) -> int | None:
        d = QDialog(self)
        l = QFormLayout(d)
        d.setWindowTitle(_('Import list of words'))
        w = QPlainTextEdit(d)
        l.addRow(QLabel(_('Enter a list of words, one per line')))
        l.addRow(w)
        b = QPushButton(_('Paste from clipboard'))
        l.addRow(b)
        b.clicked.connect(w.paste)
        la = QLabel(_('Words in the user dictionary must have an associated language. Choose the language below:'))
        la.setWordWrap(True)
        l.addRow(la)
        le = LanguagesEdit(d)
        lc = canonicalize_lang(get_lang())
        if lc:
            le.lang_codes = [lc]
        l.addRow(_('&Language:'), le)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        l.addRow(bb)
        bb.accepted.connect(d.accept), bb.rejected.connect(d.reject)

        if d.exec() != QDialog.DialogCode.Accepted:
            return
        lc = le.lang_codes
        if not lc:
            return error_dialog(self, _('Must specify language'), _('You must specify a language to import words'), show=True)
        words = set(filter(None, [x.strip() for x in str(w.toPlainText()).splitlines()]))
        lang = lc[0]
        current_dictionary = self.current_dictionary
        assert current_dictionary is not None
        words_with_lang = {(w, lang) for w in words} - current_dictionary.words
        if dictionaries.add_to_user_dictionary(current_dictionary.name, words_with_lang, DictionaryLocale(lang, None)):
            dictionaries.clear_caches()
            self.show_current_dictionary()
            self.dictionaries_changed = True

    def remove_word(self) -> None:
        words = {i.data(Qt.ItemDataRole.UserRole) for i in self.words.selectedItems()}
        if words:
            kwords = [(w, DictionaryLocale(l, None)) for w, l in words]
            d = self.current_dictionary
            assert d is not None
            if dictionaries.remove_from_user_dictionary(d.name, kwords):
                dictionaries.clear_caches()
                self.show_current_dictionary()
                self.dictionaries_changed = True

    def find_word(self, word: str, lang: str) -> int:
        key = (word, lang)
        for i in range(self.words.count()):
            wi = self.words.item(i)
            assert wi is not None
            if wi.data(Qt.ItemDataRole.UserRole) == key:
                return i
        return -1

    @classmethod
    def test(cls) -> None:
        d = cls()
        d.exec()


# }}}


class ManageDictionaries(Dialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Manage dictionaries'), 'manage-dictionaries', parent=parent)

    def sizeHint(self) -> QSize:
        ans = Dialog.sizeHint(self)
        ans.setWidth(ans.width() + 250)
        ans.setHeight(ans.height() + 200)
        return ans

    def setup_ui(self) -> None:
        self.l = l = QGridLayout(self)
        self.setLayout(l)
        self.stack = s = QStackedLayout()
        self.helpl = la = QLabel('<p>')
        la.setWordWrap(True)
        self.pcb = pc = QPushButton(self)
        pc.clicked.connect(self.set_preferred_country)
        self.lw = w = QWidget(self)
        self.ll = ll = QVBoxLayout(w)
        ll.addWidget(pc)
        self.dw = w = QWidget(self)
        self.dl = dl = QVBoxLayout(w)
        self.fb = b = QPushButton(self)
        b.clicked.connect(self.set_favorite)
        self.remove_dictionary_button = rd = QPushButton(_('&Remove this dictionary'), w)
        rd.clicked.connect(self.remove_dictionary)
        dl.addWidget(b), dl.addWidget(rd)
        w.setLayout(dl)
        s.addWidget(la)
        s.addWidget(self.lw)
        s.addWidget(w)

        self.dictionaries = d = QTreeWidget(self)
        d.itemChanged.connect(self.data_changed, type=Qt.ConnectionType.QueuedConnection)
        self.build_dictionaries()
        d_model = d.model()
        assert d_model is not None
        d.setCurrentIndex(d_model.index(0, 0))
        d_header = d.header()
        assert d_header is not None
        d_header.close()
        d.currentItemChanged.connect(self.current_item_changed)
        self.current_item_changed()
        l.addWidget(d)
        l.addLayout(s, 0, 1)

        self.bb.clear()
        self.bb.addButton(QDialogButtonBox.StandardButton.Close)
        b = self.bb.addButton(_('Manage &user dictionaries'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('user_profile.png'))
        b.setToolTip(_('Manage the list of user dictionaries (dictionaries to which you can add words)'))
        b.clicked.connect(self.manage_user_dictionaries)
        b = self.bb.addButton(_('&Add dictionary'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setToolTip(_('Add a new dictionary that you downloaded from the internet'))
        b.setIcon(QIcon.ic('plus.png'))
        b.clicked.connect(self.add_dictionary)
        l.addWidget(self.bb, l.rowCount(), 0, 1, l.columnCount())

    def manage_user_dictionaries(self) -> None:
        d = ManageUserDictionaries(self)
        d.exec()
        if d.dictionaries_changed:
            self.dictionaries_changed = True

    def data_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if column == 0 and item.type() == DICTIONARY:
            d = item.data(0, Qt.ItemDataRole.UserRole)
            if not d.builtin and str(item.text(0)) != d.name:
                rename_dictionary(d, str(item.text(0)))

    def build_dictionaries(self, reread: bool = False) -> None:
        languages = current_languages_dictionaries(reread=reread)
        bf = QFont(self.dictionaries.font())
        bf.setBold(True)
        itf = QFont(self.dictionaries.font())
        itf.setItalic(True)
        self.dictionaries.clear()

        for lc in sorted(languages, key=lambda x: sort_key(calibre_langcode_to_name(x))):
            i = QTreeWidgetItem(self.dictionaries, LANG)
            i.setText(0, calibre_langcode_to_name(lc))
            i.setData(0, Qt.ItemDataRole.UserRole, lc)
            best_locale = best_locale_for_language(lc)
            for countrycode in sorted(languages[lc], key=lambda x: country_map()['names'].get(x, x) or ''):
                j = QTreeWidgetItem(i, COUNTRY)
                j.setText(0, country_map()['names'].get(countrycode, countrycode) or _('All countries'))
                j.setData(0, Qt.ItemDataRole.UserRole, countrycode)
                if best_locale is not None and countrycode == best_locale.countrycode:
                    j.setData(0, Qt.ItemDataRole.FontRole, bf)
                pd = get_dictionary(DictionaryLocale(lc, countrycode))
                for dictionary in sorted(languages[lc][countrycode], key=lambda d: d.name or ''):
                    k = QTreeWidgetItem(j, DICTIONARY)
                    pl = calibre_langcode_to_name(dictionary.primary_locale.langcode)
                    if dictionary.primary_locale.countrycode:
                        pl += '-' + dictionary.primary_locale.countrycode.upper()
                    k.setText(0, dictionary.name or (_('<Builtin dictionary for {0}>').format(pl)))
                    k.setData(0, Qt.ItemDataRole.UserRole, dictionary)
                    if dictionary.name:
                        k.setFlags(k.flags() | Qt.ItemFlag.ItemIsEditable)
                    if pd == dictionary:
                        k.setData(0, Qt.ItemDataRole.FontRole, itf)

        self.dictionaries.expandAll()

    def add_dictionary(self) -> None:
        d = AddDictionary(self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.build_dictionaries(reread=True)

    def remove_dictionary(self) -> None:
        item = self.dictionaries.currentItem()
        if item is not None and item.type() == DICTIONARY:
            dic = item.data(0, Qt.ItemDataRole.UserRole)
            if not dic.builtin:
                remove_dictionary(dic)
                self.build_dictionaries(reread=True)

    def current_item_changed(self) -> None:
        item = self.dictionaries.currentItem()
        if item is not None:
            self.stack.setCurrentIndex(item.type())
            if item.type() == LANG:
                self.init_language(item)
            elif item.type() == COUNTRY:
                self.init_country(item)
            elif item.type() == DICTIONARY:
                self.init_dictionary(item)

    def init_language(self, item: QTreeWidgetItem) -> None:
        self.helpl.setText(
            _(
                '''<p>You can change the dictionaries used for any specified language.</p>
            <p>A language can have many country specific variants. Each of these variants
            can have one or more dictionaries assigned to it. The default variant for each language
            is shown in bold to the left.</p>
            <p>You can change the default country variant as well as changing the dictionaries used for
            every variant.</p>
            <p>When a book specifies its language as a plain language, without any country variant,
            the default variant you choose here will be used.</p>
        '''
            )
        )

    def init_country(self, item: QTreeWidgetItem) -> None:
        pc = self.pcb
        font = item.data(0, Qt.ItemDataRole.FontRole)
        preferred = bool(font and font.bold())
        pc.setText(
            (
                _('This is already the preferred variant for the {1} language') if preferred else _('Use this as the preferred variant for the {1} language')
            ).format(str(item.text(0)), str(item.parent().text(0)))
        )
        pc.setEnabled(not preferred)

    def set_preferred_country(self) -> None:
        item = self.dictionaries.currentItem()
        assert item is not None
        bf = QFont(self.dictionaries.font())
        bf.setBold(True)
        item_parent = item.parent()
        assert item_parent is not None
        for x in (item_parent.child(i) for i in range(item_parent.childCount())):
            assert x is not None
            x.setData(0, Qt.ItemDataRole.FontRole, bf if x is item else None)
        lc = str(item_parent.data(0, Qt.ItemDataRole.UserRole))
        pl = dprefs['preferred_locales']
        cc = item.data(0, Qt.ItemDataRole.UserRole)
        pl[lc] = f'{lc}-{cc}' if cc else lc
        dprefs['preferred_locales'] = pl

    def init_dictionary(self, item: QTreeWidgetItem) -> None:
        saf = self.fb
        font = item.data(0, Qt.ItemDataRole.FontRole)
        preferred = bool(font and font.italic())
        saf.setText(_('This is already the preferred dictionary') if preferred else _('Use this as the preferred dictionary'))
        saf.setEnabled(not preferred)
        self.remove_dictionary_button.setEnabled(not item.data(0, Qt.ItemDataRole.UserRole).builtin)

    def set_favorite(self) -> None:
        item = self.dictionaries.currentItem()
        assert item is not None
        bf = QFont(self.dictionaries.font())
        bf.setItalic(True)
        item_parent = item.parent()
        assert item_parent is not None
        item_grandparent = item_parent.parent()
        assert item_grandparent is not None
        for x in (item_parent.child(i) for i in range(item_parent.childCount())):
            assert x is not None
            x.setData(0, Qt.ItemDataRole.FontRole, bf if x is item else None)
        cc = item_parent.data(0, Qt.ItemDataRole.UserRole)
        lc = str(item_grandparent.data(0, Qt.ItemDataRole.UserRole))
        d = item.data(0, Qt.ItemDataRole.UserRole)
        locale = f'{lc}-{cc}' if cc else lc
        pl = dprefs['preferred_dictionaries']
        pl[locale] = d.id
        dprefs['preferred_dictionaries'] = pl

    @classmethod
    def test(cls) -> None:
        d = cls()
        d.exec()


# }}}

# Spell Check Dialog {{{


class WordsModel(QAbstractTableModel):
    word_ignored = pyqtSignal(object, object)
    counts_changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None, show_only_misspelt: bool = True) -> None:
        QAbstractTableModel.__init__(self, parent)
        self.counts = (0, 0)
        self.all_caps = self.with_numbers = self.camel_case = self.snake_case = False
        self.words: dict[WordKey, list[Location]] = {}  # Map of (word, locale) to location data for the word
        self.spell_map: dict[WordKey, bool] = {}  # Map of (word, locale) to dictionaries.recognized(word, locale)
        self.sort_on = (0, False)
        self.items: list[WordKey] = []  # The currently displayed items
        self.filter_expression: str | None = None
        self.show_only_misspelt = show_only_misspelt
        self.headers = (_('Word'), _('Count'), _('Language'), _('Misspelled?'))
        self.alignments = (
            Qt.AlignmentFlag.AlignLeft,
            Qt.AlignmentFlag.AlignRight,
            Qt.AlignmentFlag.AlignLeft,
            Qt.AlignmentFlag.AlignHCenter,
        )
        self.num_pat = regex.compile(r'\d', flags=regex.UNICODE)
        self.camel_case_pat = regex.compile(r'\p{Ll}\p{Lu}', flags=regex.UNICODE)
        self.snake_case_pat = regex.compile(r'\w_\w', flags=regex.UNICODE)

    def to_csv(self) -> str:
        from csv import writer as csv_writer
        from io import StringIO

        buf = StringIO(newline='')
        w = csv_writer(buf)
        w.writerow(self.headers)
        cols = self.columnCount()
        for r in range(self.rowCount()):
            items = [self.index(r, c).data(Qt.ItemDataRole.DisplayRole) for c in range(cols)]
            w.writerow(items)
        return buf.getvalue()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self.items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self.headers)

    def clear(self) -> None:
        self.beginResetModel()
        self.words = {}
        self.spell_map = {}
        self.items = []
        self.endResetModel()

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                try:
                    return self.headers[section]
                except IndexError:
                    pass
            elif role == Qt.ItemDataRole.InitialSortOrderRole:
                return (Qt.SortOrder.DescendingOrder if section == 1 else Qt.SortOrder.AscendingOrder).value  # https://bugreports.qt.io/browse/PYSIDE-1974
            elif role == Qt.ItemDataRole.TextAlignmentRole:
                return int(Qt.AlignmentFlag.AlignVCenter | self.alignments[section])  # https://bugreports.qt.io/browse/PYSIDE-1974

    def misspelled_text(self, w: WordKey) -> str:
        if self.spell_map[w]:
            return _('Ignored') if dictionaries.is_word_ignored(*w) else ''
        return '✓'

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        try:
            word, locale = self.items[index.row()]
        except IndexError:
            return
        if role == Qt.ItemDataRole.DisplayRole:
            col = index.column()
            if col == 0:
                return word
            if col == 1:
                return f'{len(self.words[(word, locale)])} '
            if col == 2:
                pl = calibre_langcode_to_name(locale.langcode)
                countrycode = locale.countrycode
                if countrycode:
                    pl = f' {pl} ({countrycode})'
                return pl
            if col == 3:
                return self.misspelled_text((word, locale))
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignVCenter | self.alignments[index.column()])  # https://bugreports.qt.io/browse/PYSIDE-1974

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        reverse = order != Qt.SortOrder.AscendingOrder
        self.sort_on = (column, reverse)
        self.beginResetModel()
        self.do_sort()
        self.endResetModel()

    def filter(
        self,
        filter_text: str | None,
        *,
        all_caps: bool = False,
        with_numbers: bool = False,
        camel_case: bool = False,
        snake_case: bool = False,
        show_only_misspelt: bool = True,
    ) -> None:
        self.filter_expression = filter_text or None
        self.all_caps, self.with_numbers = all_caps, with_numbers
        self.camel_case, self.snake_case = camel_case, snake_case
        self.show_only_misspelt = show_only_misspelt
        self.beginResetModel()
        self.do_filter()
        self.do_sort()
        self.endResetModel()

    def sort_key(self, col: int) -> Callable[[WordKey], SupportsRichComparison]:
        if col == 0:
            f = (lambda x: x) if tprefs['spell_check_case_sensitive_sort'] else primary_sort_key

            def key(w: WordKey) -> SupportsRichComparison:
                return f(w[0])

        elif col == 1:

            def key(w: WordKey) -> SupportsRichComparison:
                return len(self.words[w])

        elif col == 2:

            def key(w: WordKey) -> SupportsRichComparison:
                locale = w[1]
                return (calibre_langcode_to_name(locale.langcode) or ''), (locale.countrycode or '')

        else:
            key = self.misspelled_text
        return key

    def do_sort(self) -> None:
        col, reverse = self.sort_on
        self.items.sort(key=self.sort_key(col), reverse=reverse)

    def set_data(self, words: dict[WordKey, list[Location]], spell_map: dict[WordKey, bool]) -> None:
        self.words, self.spell_map = words, spell_map
        self.beginResetModel()
        self.do_filter()
        self.do_sort()
        self.update_counts(emit_signal=False)
        self.endResetModel()

    def update_counts(self, emit_signal: bool = True) -> None:
        self.counts = (len([None for w, recognized in self.spell_map.items() if not recognized]), len(self.words))
        if emit_signal:
            self.counts_changed.emit()

    def filter_item(self, x: WordKey) -> bool:
        if self.show_only_misspelt and self.spell_map[x]:
            return False
        func = contains if tprefs['spell_check_case_sensitive_search'] else primary_contains
        word = x[0]
        if self.filter_expression is not None and not func(self.filter_expression, word):
            return False
        # Words in scripts without case, such as Hebrew or Chinese, are not ALL CAPS
        if self.all_caps and upper(word) == word and lower(word) != word:
            return False
        if self.with_numbers and self.num_pat.search(word) is not None:
            return False
        if self.camel_case and self.camel_case_pat.search(word) is not None:
            return False
        if self.snake_case and self.snake_case_pat.search(word) is not None:
            return False
        return True

    def do_filter(self) -> None:
        self.items = list(filter(self.filter_item, self.words))
        self.counts_changed.emit()

    def toggle_ignored(self, row: int) -> None:
        w = self.word_for_row(row)
        if w is not None:
            ignored = dictionaries.is_word_ignored(*w)
            (dictionaries.unignore_word if ignored else dictionaries.ignore_word)(*w)
            self.spell_map[w] = dictionaries.recognized(*w)
            self.update_word(w)
            self.word_ignored.emit(*w)
            self.update_counts()

    def ignore_words(self, rows: Iterable[int]) -> None:
        words = {w for r in rows if (w := self.word_for_row(r)) is not None}
        for w in words:
            ignored = dictionaries.is_word_ignored(*w)
            (dictionaries.unignore_word if ignored else dictionaries.ignore_word)(*w)
            self.spell_map[w] = dictionaries.recognized(*w)
            self.update_word(w)
            self.word_ignored.emit(*w)
            self.update_counts()

    def add_word(self, row: int, udname: str) -> None:
        w = self.word_for_row(row)
        if w is not None:
            if dictionaries.add_to_user_dictionary(udname, *w):
                self.spell_map[w] = dictionaries.recognized(*w)
                self.update_word(w)
                self.word_ignored.emit(*w)
                self.update_counts()

    def add_words(self, dicname: str, rows: Iterable[int]) -> None:
        words = {w for r in rows if (w := self.word_for_row(r)) is not None}
        for w in words:
            if not dictionaries.add_to_user_dictionary(dicname, *w):
                dictionaries.remove_from_user_dictionary(dicname, [w])
            self.spell_map[w] = dictionaries.recognized(*w)
            self.update_word(w)
            self.word_ignored.emit(*w)
            self.update_counts()

    def remove_word(self, row: int) -> None:
        w = self.word_for_row(row)
        if w is not None:
            if dictionaries.remove_from_user_dictionaries(*w):
                self.spell_map[w] = dictionaries.recognized(*w)
                self.update_word(w)
                self.update_counts()

    def replace_word(self, w: WordKey, new_word: str) -> WordKey:
        # Hack to deal with replacement words that are actually multiple words,
        # ignore all words except the first
        try:
            new_word = split_into_words(new_word)[0]
        except IndexError:
            new_word = ''
        for location in self.words[w]:
            location.replace(new_word)
        if w[0] == new_word:
            return w
        new_key = (new_word, w[1])
        if new_key in self.words:
            self.words[new_key] = merge_locations(self.words[new_key], self.words[w])
            row = self.row_for_word(w)
            self.dataChanged.emit(self.index(row, 1), self.index(row, 1))
        else:
            self.words[new_key] = self.words[w]
            self.spell_map[new_key] = dictionaries.recognized(*new_key)
            self.update_word(new_key)
            self.update_counts()
        row = self.row_for_word(w)
        if row > -1:
            self.beginRemoveRows(QModelIndex(), row, row)
            del self.items[row]
            self.endRemoveRows()
        self.words.pop(w, None)
        return new_key

    def update_word(self, w: WordKey) -> None:
        should_be_filtered = not self.filter_item(w)
        row = self.row_for_word(w)
        if should_be_filtered and row != -1:
            self.beginRemoveRows(QModelIndex(), row, row)
            del self.items[row]
            self.endRemoveRows()
        elif not should_be_filtered and row == -1:
            self.items.append(w)
            self.do_sort()
            row = self.row_for_word(w)
            self.beginInsertRows(QModelIndex(), row, row)
            self.endInsertRows()
        self.dataChanged.emit(self.index(row, 3), self.index(row, 3))

    def word_for_row(self, row: int) -> WordKey | None:
        try:
            return self.items[row]
        except IndexError:
            pass

    def row_for_word(self, word: WordKey) -> int:
        try:
            return self.items.index(word)
        except ValueError:
            return -1


class WordsView(QTableView):
    ignore_all = pyqtSignal()
    add_all = pyqtSignal(object)
    change_to = pyqtSignal(object, object)
    current_changed = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        QTableView.__init__(self, parent)
        self.setSortingEnabled(True), self.setShowGrid(False), self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setTabKeyNavigation(False)
        vh = self.verticalHeader()
        assert vh is not None
        vh.close()

    def change_current_word_by(self, delta: int = 1) -> None:
        wv_model = self.model()
        assert wv_model is not None
        rc = wv_model.rowCount()
        if rc > 0:
            row = self.currentIndex().row()
            row = (row + delta + rc) % rc
            self.highlight_row(row)

    def next_word(self) -> None:
        self.change_current_word_by(1)

    def previous_word(self) -> None:
        self.change_current_word_by(-1)

    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        if e == QKeySequence.StandardKey.Copy:
            self.copy_to_clipboard()
            e.accept()
            return
        before = self.currentIndex()
        ret = QTableView.keyPressEvent(self, e)
        after = self.currentIndex()
        if after.row() != before.row() and after.isValid():
            self.scrollTo(after)
        return ret

    def highlight_row(self, row: int) -> None:
        wv_model = self.model()
        assert wv_model is not None
        idx = wv_model.index(row, 0)
        if idx.isValid():
            self.selectRow(row)
            self.setCurrentIndex(idx)
            self.scrollTo(idx)

    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        assert a0 is not None
        m = QMenu(self)
        wv_model = self.model()
        assert isinstance(wv_model, WordsModel)
        w = wv_model.word_for_row(self.currentIndex().row())
        if w is not None:
            a = m.addAction(_('Change %s to') % w[0])
            assert a is not None
            cm = QMenu(self)
            a.setMenu(cm)
            cm.addAction(_('Specify replacement manually'), partial(self.change_to.emit, w, None))
            cm.addSeparator()
            for s in dictionaries.suggestions(*w):
                cm.addAction(s, partial(self.change_to.emit, w, s))

        m.addAction(_('Ignore/un-ignore all selected words'), self.ignore_all)
        a = m.addAction(_('Add/remove all selected words'))
        assert a is not None
        am = QMenu(self)
        a.setMenu(am)
        for dic in sorted(dictionaries.active_user_dictionaries, key=lambda x: sort_key(x.name)):
            am.addAction(dic.name, partial(self.add_all.emit, dic.name))
        m.addSeparator()
        m.addAction(_('Copy selected words to clipboard'), self.copy_to_clipboard)

        m.exec(a0.globalPos())

    def copy_to_clipboard(self) -> None:
        rows = {i.row() for i in self.selectedIndexes()}
        wv_model2 = self.model()
        assert isinstance(wv_model2, WordsModel)
        words = sorted({w[0] for r in rows if (w := wv_model2.word_for_row(r)) is not None}, key=sort_key)
        if words:
            cb = QApplication.clipboard()
            assert cb is not None
            cb.setText('\n'.join(words))

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:
        self.current_changed.emit(current, previous)

    @property
    def current_word(self) -> WordKey | None:
        wv_model3 = self.model()
        assert isinstance(wv_model3, WordsModel)
        return wv_model3.word_for_row(self.currentIndex().row())


class ManageExcludedFiles(Dialog):
    def __init__(self, parent: QWidget | None, excluded_files: Iterable[str]) -> None:
        self.orig_excluded_files = frozenset(excluded_files)
        super().__init__(_('Exclude files from spell check'), 'spell-check-exclude-files2', parent)

    def sizeHint(self) -> QSize:
        return QSize(500, 600)

    def setup_ui(self) -> None:
        self.la = la = QLabel(
            _(
                'Choose the files to exclude below. In addition to this list any file'
                ' can be permanently excluded by adding the comment {} just under its opening tag.'
            ).format('<!-- calibre-no-spell-check -->')
        )
        la.setWordWrap(True)
        la.setTextFormat(Qt.TextFormat.PlainText)
        self.l = l = QVBoxLayout(self)
        l.addWidget(la)
        self.files = QListWidget(self)
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        cc = current_container()
        for name in sorted(cc.mime_map):
            mt = cc.mime_map[name]
            if mt in OEB_DOCS or mt in (NCX_MIME, OPF_MIME):
                i = QListWidgetItem(self.files)
                i.setText(name)
                if name in self.orig_excluded_files:
                    i.setSelected(True)
        l.addWidget(self.files)
        l.addWidget(self.bb)

    @property
    def excluded_files(self) -> set[str]:
        return {item.text() for item in self.files.selectedItems()}


class SuggestedList(QListWidget):
    def next_word(self) -> None:
        row = (self.currentRow() + 1) % self.count()
        self.setCurrentRow(row)

    def previous_word(self) -> None:
        row = (self.currentRow() - 1 + self.count()) % self.count()
        self.setCurrentRow(row)


class SpellCheck(Dialog):
    work_finished = pyqtSignal(object, object, object)
    find_word = pyqtSignal(object, object)
    refresh_requested = pyqtSignal()
    word_replaced = pyqtSignal(object)
    word_ignored = pyqtSignal(object, object)
    change_requested = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        self.__current_word: WordKey | None = None
        self.refresh_thread: Thread | None = None
        self.cancel = False
        dictionaries.initialize()
        self.current_word_changed_timer = t = QTimer()
        t.timeout.connect(self.do_current_word_changed)
        t.setSingleShot(True), t.setInterval(100)
        self.excluded_files: set[str] = set()
        Dialog.__init__(self, _('Check spelling'), 'spell-check', parent)
        self.work_finished.connect(self.work_done, type=Qt.ConnectionType.QueuedConnection)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.undo_cache: UndoCache = {}
        # The data of the files changed by the last replacement, used to
        # detect edits made after the replacement
        self.undo_file_data: dict[str, bytes] = {}

    def setup_ui(self) -> None:
        self.state_name = 'spell-check-table-state-' + QT_VERSION_STR.partition('.')[0]
        self.setWindowIcon(QIcon.ic('spell-check.png'))
        self.l = l = QVBoxLayout(self)
        self.setLayout(l)
        self.stack = s = QStackedLayout()
        l.addLayout(s)
        # Use a flow layout for the action buttons rather than the button box
        # so that they can wrap, allowing the dialog to be made narrow
        h = QHBoxLayout()
        l.addLayout(h)
        self.action_buttons = ab = FlowLayout()
        h.addLayout(ab, stretch=1)
        h.addWidget(self.bb, alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self.bb.clear()
        self.bb.addButton(QDialogButtonBox.StandardButton.Close)

        def action_button(text: str) -> QPushButton:
            b = QPushButton(text, self)
            b.setAutoDefault(False)
            ab.addWidget(b)
            return b

        b = action_button(_('&Refresh'))
        b.setToolTip('<p>' + _('Re-scan the book for words, useful if you have edited the book since opening this dialog'))
        b.setIcon(QIcon.ic('view-refresh.png'))
        connect_lambda(b.clicked, self, lambda self: self.refresh(change_request=None))
        b = action_button(_('&Undo last change'))
        b.setToolTip(
            '<p>'
            + _(
                'Undo the last spell check word replacement, if any. If the affected files have been edited since'
                ' the replacement, use undo in the editor instead.'
            )
        )
        b.setIcon(QIcon.ic('edit-undo.png'))
        b.clicked.connect(self.undo_last_change)
        b = self.exclude_button = action_button('')
        b.setToolTip('<p>' + _('Exclude some files in the book from spell check'))
        b.setIcon(QIcon.ic('chapters.png'))
        b.clicked.connect(self.change_excluded_files)
        self.update_exclude_button()
        b = self.save_words_button = action_button(_('&Save words'))
        b.setToolTip('<p>' + _('Save the currently displayed list of words in a CSV file'))
        b.setIcon(QIcon.ic('save.png'))
        b.clicked.connect(self.save_words)

        self.progress = p = QWidget(self)
        s.addWidget(p)
        l = QVBoxLayout(p)
        l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress_indicator = pi = ProgressIndicator(self, 256)
        l.addWidget(pi, alignment=Qt.AlignmentFlag.AlignHCenter), l.addSpacing(10)
        la = QLabel(_('Checking, please wait...'))
        la.setStyleSheet('QLabel { font-size: 30pt; font-weight: bold }')
        la.setWordWrap(True), la.setAlignment(Qt.AlignmentFlag.AlignCenter)
        l.addWidget(la)

        self.main = m = QWidget(self)
        s.addWidget(m)
        main_layout = l = QVBoxLayout(m)
        self.filter_text = t = QLineEdit(self)
        t.setPlaceholderText(_('Filter the list of words'))
        t.textChanged.connect(self.do_filter)
        t.setClearButtonEnabled(True)
        l.addWidget(t)
        h = FlowLayout()
        l.addLayout(h)
        h.addWidget(QLabel(_('Also hide words:')))
        any_hide_checked = False

        def hw(name: str, title: str, tooltip: str) -> QCheckBox:
            nonlocal any_hide_checked
            ac = QCheckBox(title)
            pref_name = f'spell-check-hide-words-{name}'
            ac.setObjectName(pref_name)
            defval = name == 'misspelled'
            ac.setChecked(tprefs.get(pref_name, defval))
            if ac.isChecked():
                any_hide_checked = True
            ac.toggled.connect(self.hide_words_toggled)
            ac.setToolTip(tooltip)
            h.addWidget(ac)
            return ac

        self.show_only_misspelt = hw('misspelled', _('&spelled correctly'), _('Hide words that are spelled correctly'))
        self.all_caps = hw('all-caps', _('&ALL CAPS'), _('Hide words with all capital letters'))
        self.with_numbers = hw('with-numbers', _('with &numbers'), _('Hide words that contain numbers'))
        self.camel_case = hw('camel-case', _('ca&melCase'), _('Hide words in camelCase'))
        self.snake_case = hw('snake-case', _('sna&ke_case'), _('Hide words in snake_case'))

        h = QHBoxLayout()
        l.addLayout(h)
        self.words_view = w = WordsView(m)
        set_no_activate_on_click(w)
        w.ignore_all.connect(self.ignore_all)
        w.add_all.connect(self.add_all)
        w.activated.connect(self.word_activated)
        w.change_to.connect(self.change_to)
        w.current_changed.connect(self.current_word_changed)
        state = tprefs.get(self.state_name, None)
        hh = self.words_view.horizontalHeader()
        assert hh is not None
        h.addWidget(w)
        self.words_model = m = WordsModel(self, show_only_misspelt=self.show_only_misspelt.isChecked())
        m.counts_changed.connect(self.update_summary)
        w.setModel(m)
        m.dataChanged.connect(self.current_word_changed)
        m.modelReset.connect(self.current_word_changed)
        m.word_ignored.connect(self.word_ignored)
        if state is not None:
            hh.restoreState(state)
            # Sort by the restored state, if any
            w.sortByColumn(hh.sortIndicatorSection(), hh.sortIndicatorOrder())

        self.ignore_button = b = QPushButton(_('&Ignore'))
        setattr(b, 'ign_text', str(b.text()))
        setattr(b, 'unign_text', _('Un&ignore'))
        setattr(b, 'ign_tt', _('Ignore the current word for the rest of this session'))
        setattr(b, 'unign_tt', _('Stop ignoring the current word'))
        b.clicked.connect(self.toggle_ignore)
        l = QVBoxLayout()
        h.addLayout(l)
        h.setStretch(0, 1)
        l.addWidget(b), l.addSpacing(20)
        self.add_button = b = QPushButton(_('Add word to &dictionary:'))
        setattr(b, 'add_text', str(b.text()))
        setattr(b, 'remove_text', _('Remove from &dictionaries'))
        setattr(b, 'add_tt', _('Add the current word to the specified user dictionary'))
        setattr(b, 'remove_tt', _('Remove the current word from all active user dictionaries'))
        b.clicked.connect(self.add_remove)
        self.user_dictionaries = d = QComboBox(self)
        self.user_dictionaries_missing_label = la = QLabel(
            _(
                'You have no active user dictionaries. You must'
                ' choose at least one active user dictionary via'
                ' Preferences->Editor->Manage spelling dictionaries'
            ),
            self,
        )
        la.setWordWrap(True)
        self.initialize_user_dictionaries()
        d.setMinimumContentsLength(15)
        l.addWidget(b), l.addWidget(d), l.addWidget(la)
        self.next_occurrence = b = QPushButton(_('Show &next occurrence'), self)
        b.setToolTip('<p>' + _('Show the next occurrence of the selected word in the editor, so you can edit it manually'))
        b.clicked.connect(self.show_next_occurrence)
        l.addSpacing(20), l.addWidget(b)
        l.addStretch(1)

        self.change_button = b = QPushButton(_('&Change selected word to:'), self)
        b.clicked.connect(self.change_word)
        l.addWidget(b)
        self.suggested_word = sw = LineEdit(self)
        sw.set_separator(None)
        sw.setPlaceholderText(_('The replacement word'))
        sw.returnPressed.connect(self.change_word)
        l.addWidget(sw)
        self.suggested_list = sl = SuggestedList(self)
        sl.currentItemChanged.connect(self.current_suggestion_changed)
        sl.itemActivated.connect(self.change_word)
        set_no_activate_on_click(sl)
        l.addWidget(sl)

        hh.setSectionHidden(3, self.show_only_misspelt.isChecked())
        self.case_sensitive_sort = cs = QCheckBox(_('Case &sensitive sort'))
        cs.setChecked(tprefs['spell_check_case_sensitive_sort'])
        cs.setToolTip(_('When sorting the list of words, be case sensitive'))
        cs.stateChanged.connect(self.sort_type_changed)
        self.case_sensitive_search = cs2 = QCheckBox(_('Case sensitive sea&rch'))
        cs2.setToolTip(_('When filtering the list of words, be case sensitive'))
        cs2.setChecked(tprefs['spell_check_case_sensitive_search'])
        cs2.stateChanged.connect(self.search_type_changed)
        self.hb = h = FlowLayout()
        main_layout.addLayout(h), h.addWidget(cs), h.addWidget(cs2)
        self.action_next_word = a = QAction(self)
        a.setShortcut(QKeySequence(Qt.Key.Key_Down))
        a.triggered.connect(self.next_word)
        self.addAction(a)
        self.action_previous_word = a = QAction(self)
        a.triggered.connect(self.previous_word)
        a.setShortcut(QKeySequence(Qt.Key.Key_Up))
        self.addAction(a)

        def button_action(sc: str, tt: str, button: QPushButton) -> QAction:
            a = QAction(self)
            self.addAction(a)
            a.setShortcut(QKeySequence(sc, QKeySequence.SequenceFormat.PortableText))
            button.setToolTip(tt + f' [{a.shortcut().toString(QKeySequence.SequenceFormat.NativeText)}]')
            a.triggered.connect(button.click)
            return a

        self.action_change_word = button_action('ctrl+right', _('Change all occurrences of this word'), self.change_button)
        self.action_show_next_occurrence = button_action('alt+right', _('Show next occurrence of this word in the book'), self.next_occurrence)
        if any_hide_checked:
            QTimer.singleShot(0, self.do_filter)

    def hide_words_toggled(self, checked: bool) -> None:
        cb = self.sender()
        assert cb is not None
        pref_name = cb.objectName()
        if 'misspelled' in pref_name:
            hh = self.words_view.horizontalHeader()
            assert hh is not None
            hh.setSectionHidden(3, self.show_only_misspelt.isChecked())
        tprefs.set(pref_name, checked)
        self.do_filter()

    def next_word(self) -> None:
        v = self.suggested_list if self.focusWidget() is self.suggested_list else self.words_view
        v.next_word()

    def previous_word(self) -> None:
        v = self.suggested_list if self.focusWidget() is self.suggested_list else self.words_view
        v.previous_word()

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            a0.accept()
            return
        return Dialog.keyPressEvent(self, a0)

    def save_words(self) -> None:
        dest = choose_save_file(
            self,
            'spellcheck-csv-export',
            _('CSV file'),
            filters=[(_('CSV file'), ['csv'])],
            all_files=False,
            initial_filename=_('Words') + '.csv',
        )
        if dest:
            wv_m = self.words_view.model()
            assert isinstance(wv_m, WordsModel)
            csv = wv_m.to_csv()
            with open(dest, 'wb') as f:
                f.write(csv.encode())

    def change_excluded_files(self) -> None:
        d = ManageExcludedFiles(self, self.excluded_files)
        if d.exec() == QDialog.DialogCode.Accepted:
            new = d.excluded_files
            if new != self.excluded_files:
                self.excluded_files = new
                self.update_exclude_button()
                self.refresh()

    def clear_caches(self) -> None:
        self.excluded_files = set()
        self.update_exclude_button()

    def update_exclude_button(self) -> None:
        t = _('E&xclude files')
        if self.excluded_files:
            t += f' ({len(self.excluded_files)})'
        exclude_button = self.exclude_button
        assert exclude_button is not None
        exclude_button.setText(t)

    def sort_type_changed(self) -> None:
        tprefs['spell_check_case_sensitive_sort'] = bool(self.case_sensitive_sort.isChecked())
        if self.words_model.sort_on[0] == 0:
            with self:
                hh = self.words_view.horizontalHeader()
                assert hh is not None
                wv_model = self.words_view.model()
                assert wv_model is not None
                wv_model.sort(hh.sortIndicatorSection(), hh.sortIndicatorOrder())

    def search_type_changed(self) -> None:
        tprefs['spell_check_case_sensitive_search'] = bool(self.case_sensitive_search.isChecked())
        if str(self.filter_text.text()).strip():
            self.do_filter()

    def show_next_occurrence(self) -> None:
        self.word_activated(self.words_view.currentIndex())

    def word_activated(self, index: QModelIndex) -> None:
        w = self.words_model.word_for_row(index.row())
        if w is None:
            return
        self.find_word.emit(w, self.words_model.words[w])

    def initialize_user_dictionaries(self) -> None:
        ct = str(self.user_dictionaries.currentText()) or _('Default')
        self.user_dictionaries.clear()
        self.user_dictionaries.addItems(sorted((d.name for d in dictionaries.active_user_dictionaries), key=primary_sort_key))
        idx = self.user_dictionaries.findText(ct)
        if idx > -1:
            self.user_dictionaries.setCurrentIndex(idx)
        self.user_dictionaries.setVisible(self.user_dictionaries.count() > 0)
        self.user_dictionaries_missing_label.setVisible(not self.user_dictionaries.isVisible())

    def current_word_changed(self, *args: object) -> None:
        self.current_word_changed_timer.start(self.current_word_changed_timer.interval())

    def do_current_word_changed(self) -> None:
        try:
            b = self.ignore_button
        except AttributeError:
            return
        ignored = recognized = in_user_dictionary = False
        current = self.words_view.currentIndex()
        current_word = ''
        if current.isValid():
            row = current.row()
            w = self.words_model.word_for_row(row)
            if w is not None:
                ignored = dictionaries.is_word_ignored(*w)
                recognized = self.words_model.spell_map[w]
                current_word = w[0]
                if recognized:
                    in_user_dictionary = dictionaries.word_in_user_dictionary(*w)
            assert w is not None
            suggestions = dictionaries.suggestions(*w)
            self.suggested_list.clear()
            word_suggested = False
            seen = set()
            for i, s in enumerate(chain(suggestions, (current_word,))):
                if s in seen:
                    continue
                seen.add(s)
                item = QListWidgetItem(s, self.suggested_list)
                if i == 0:
                    self.suggested_list.setCurrentItem(item)
                    self.suggested_word.setText(s)
                    word_suggested = True
                if s is current_word:
                    f = item.font()
                    f.setItalic(True)
                    item.setFont(f)
                    item.setToolTip(_('The original word'))
            if not word_suggested:
                self.suggested_word.setText(current_word)

        prefix = getattr(b, 'unign_text') if ignored else getattr(b, 'ign_text')
        b.setText(prefix + ' ' + current_word)
        b.setToolTip(getattr(b, 'unign_tt') if ignored else getattr(b, 'ign_tt'))
        b.setEnabled(current.isValid() and (ignored or not recognized))
        if not self.user_dictionaries_missing_label.isVisible():
            b = self.add_button
            b.setText(getattr(b, 'remove_text') if in_user_dictionary else getattr(b, 'add_text'))
            b.setToolTip(getattr(b, 'remove_tt') if in_user_dictionary else getattr(b, 'add_tt'))
            self.user_dictionaries.setVisible(not in_user_dictionary)

    def current_suggestion_changed(self, item: QListWidgetItem | None) -> None:
        if item is not None:
            self.suggested_word.setText(item.text())

    def change_word(self) -> None:
        current = self.words_view.currentIndex()
        if not current.isValid():
            return
        row = current.row()
        w = self.words_model.word_for_row(row)
        if w is None:
            return
        new_word = str(self.suggested_word.text())
        self.change_requested.emit(w, new_word)

    def change_word_after_update(self, w: WordKey, new_word: str) -> None:
        self.refresh(change_request=(w, new_word))

    def change_to(self, w: WordKey, new_word: str | None) -> None:
        if new_word is None:
            self.suggested_word.setFocus(Qt.FocusReason.OtherFocusReason)
            self.suggested_word.clear()
            return
        self.change_requested.emit(w, new_word)

    def do_change_word(self, w: WordKey, new_word: str) -> None:
        current_row = self.words_view.currentIndex().row()
        self.undo_cache.clear()
        container = current_container()
        changed_files = replace_word(container, new_word, self.words_model.words[w], w[1], undo_cache=self.undo_cache)
        self.undo_file_data = {name: container.raw_data(name, decode=False) for name in changed_files}
        if changed_files:
            self.word_replaced.emit(changed_files)
            w = self.words_model.replace_word(w, new_word)
            row = self.words_model.row_for_word(w)
            if row == -1:
                row = self.words_view.currentIndex().row()
                if row < self.words_model.rowCount() - 1 and current_row > 0:
                    row += 1
            if row > -1:
                self.words_view.highlight_row(row)

    def undo_last_change(self) -> int | MessageBox | None:
        if not self.undo_cache:
            return error_dialog(self, _('No changed word'), _('There is no spelling replacement to undo'), show=True)
        # Changes made in the editors since the replacement must not be lost
        self.refresh_requested.emit()
        container = current_container()
        for name, data in self.undo_file_data.items():
            if not container.exists(name) or container.raw_data(name, decode=False) != data:
                return error_dialog(
                    self,
                    _('Cannot undo'),
                    _('{} has been edited since the word was replaced, use undo in the editor instead.').format(name),
                    show=True,
                )
        changed_files = undo_replace_word(container, self.undo_cache)
        self.undo_cache.clear()
        self.undo_file_data = {}
        if changed_files:
            self.word_replaced.emit(changed_files)
            self.refresh()

    def toggle_ignore(self) -> None:
        current = self.words_view.currentIndex()
        if current.isValid():
            self.words_model.toggle_ignored(current.row())

    def ignore_all(self) -> None:
        sm = self.words_view.selectionModel()
        assert sm is not None
        rows = {i.row() for i in sm.selectedRows()}
        rows.discard(-1)
        if rows:
            self.words_model.ignore_words(rows)

    def add_all(self, dicname: str) -> None:
        sm = self.words_view.selectionModel()
        assert sm is not None
        rows = {i.row() for i in sm.selectedRows()}
        rows.discard(-1)
        if rows:
            self.words_model.add_words(dicname, rows)

    def add_remove(self) -> None:
        current = self.words_view.currentIndex()
        if current.isValid():
            if self.user_dictionaries.isVisible():  # add
                udname = str(self.user_dictionaries.currentText())
                self.words_model.add_word(current.row(), udname)
            else:
                self.words_model.remove_word(current.row())

    def __enter__(self) -> None:
        idx = self.words_view.currentIndex().row()
        self.__current_word = self.words_model.word_for_row(idx)

    def __exit__(self, *args: object) -> None:
        if self.__current_word is not None:
            row = self.words_model.row_for_word(self.__current_word)
            self.words_view.highlight_row(max(0, row))
        self.__current_word = None

    def do_filter(self) -> None:
        text = str(self.filter_text.text()).strip()
        with self:
            self.words_model.filter(
                text,
                all_caps=self.all_caps.isChecked(),
                with_numbers=self.with_numbers.isChecked(),
                camel_case=self.camel_case.isChecked(),
                snake_case=self.snake_case.isChecked(),
                show_only_misspelt=self.show_only_misspelt.isChecked(),
            )

    def refresh(self, change_request: ChangeRequest | None = None) -> None:
        if not self.isVisible():
            return
        self.cancel = True
        if (t := self.refresh_thread) is not None:
            t.join()
        self.stack.setCurrentIndex(0)
        self.progress_indicator.startAnimation()
        self.refresh_requested.emit()
        self.refresh_thread = Thread(target=partial(self.get_words, change_request=change_request))
        self.refresh_thread.daemon = True
        self.cancel = False
        self.refresh_thread.start()

    def get_words(self, change_request: ChangeRequest | None = None) -> None:
        try:
            words = get_all_words(current_container(), dictionaries.default_locale, excluded_files=self.excluded_files)
            spell_map = {w: dictionaries.recognized(*w) for w in words}
        except Exception:
            import traceback

            traceback.print_exc()
            words = traceback.format_exc()
            spell_map = {}

        if self.cancel:
            self.end_work()
        else:
            self.work_finished.emit(words, spell_map, change_request)

    def end_work(self) -> None:
        self.stack.setCurrentIndex(1)
        self.progress_indicator.stopAnimation()
        self.words_model.clear()

    def work_done(
        self, words: dict[WordKey, list[Location]] | str, spell_map: dict[WordKey, bool], change_request: ChangeRequest | None
    ) -> int | MessageBox | None:
        row = self.words_view.rowAt(5)
        before_word = self.words_view.current_word
        self.end_work()
        if not isinstance(words, dict):
            return error_dialog(
                self,
                _('Failed to check spelling'),
                _('Failed to check spelling, click "Show details" for the full error information.'),
                det_msg=words,
                show=True,
            )
        if not self.isVisible():
            return
        self.words_model.set_data(words, spell_map)
        wrow = -1 if before_word is None else self.words_model.row_for_word(before_word)
        if 0 <= wrow < self.words_model.rowCount():
            row = wrow
        if row < 0 or row >= self.words_model.rowCount():
            row = 0
        col, reverse = self.words_model.sort_on
        hh = self.words_view.horizontalHeader()
        assert hh is not None
        hh.setSortIndicator(col, Qt.SortOrder.DescendingOrder if reverse else Qt.SortOrder.AscendingOrder)
        self.update_summary()
        self.initialize_user_dictionaries()
        if self.words_model.rowCount() > 0:
            self.words_view.resizeRowToContents(0)
            wv_vh = self.words_view.verticalHeader()
            assert wv_vh is not None
            wv_vh.setDefaultSectionSize(self.words_view.rowHeight(0))
        self.words_view.highlight_row(row)
        if change_request is not None:
            w, new_word = change_request
            if w in self.words_model.words:
                self.do_change_word(w, new_word)
            else:
                error_dialog(
                    self,
                    _('Files edited'),
                    _('The files in the editor were edited outside the spell check dialog, and the word %s no longer exists.') % w[0],
                    show=True,
                )

    def update_summary(self) -> None:
        misspelled, total = self.words_model.counts
        visible = len(self.words_model.items)
        if visible not in (misspelled, total):  # some filter is active
            if self.show_only_misspelt.isChecked():
                self.setWindowTitle(_('Spellcheck showing: {0} of {1} misspelled with {2} total words').format(visible, misspelled, total))
            else:
                self.setWindowTitle(_('Spellcheck showing: {0} of {2} total with {1} misspelled words').format(visible, misspelled, total))
        else:
            self.setWindowTitle(_('Spellcheck showing: {0} misspelled of {1} total words').format(misspelled, total))

    def sizeHint(self) -> QSize:
        return QSize(1000, 650)

    def show(self) -> None:
        Dialog.show(self)
        self.undo_cache.clear()
        self.undo_file_data = {}
        QTimer.singleShot(0, self.refresh)

    def accept(self) -> None:
        hh = self.words_view.horizontalHeader()
        assert hh is not None
        tprefs[self.state_name] = bytearray(hh.saveState())
        Dialog.accept(self)

    def reject(self) -> None:
        hh = self.words_view.horizontalHeader()
        assert hh is not None
        tprefs[self.state_name] = bytearray(hh.saveState())
        Dialog.reject(self)

    @classmethod
    def test(cls) -> None:
        from calibre.ebooks.oeb.polish.container import get_container
        from calibre.gui2.tweak_book import set_current_container

        set_current_container(get_container(sys.argv[-1], tweak_mode=True))
        set_book_locale(current_container().mi.language)
        d = cls()
        QTimer.singleShot(0, d.refresh)
        d.exec()


# }}}

# Find next occurrence {{{


def find_next(
    word: WordKey,
    locations: Iterable[Location],
    current_editor: EditorType | None,
    current_editor_name: str | None,
    gui_parent: QWidget | None,
    show_editor: Callable[[str], object],
    edit_file: Callable[[str], object],
) -> bool:
    files = OrderedDict()
    for l in locations:
        try:
            files[l.file_name].append(l)
        except KeyError:
            files[l.file_name] = [l]

    if current_editor_name is None or current_editor_name not in files:
        current_editor_name = None
        search_locations = [(fname, {l.original_word for l in _locations}, False) for fname, _locations in files.items()]
    else:
        # Re-order the list of locations to search so that we search in the
        # current editor first
        lfiles = list(files)
        idx = lfiles.index(current_editor_name)
        before, after = lfiles[:idx], lfiles[idx + 1 :]
        lfiles = after + before + [current_editor_name]
        search_locations = [(current_editor_name, {l.original_word for l in files[current_editor_name]}, True)]
        for fname in lfiles:
            search_locations.append((fname, {l.original_word for l in files[fname]}, False))

    for file_name, original_words, from_cursor in search_locations:
        ed = editors.get(file_name, None)
        if ed is None:
            edit_file(file_name)
            ed = editors[file_name]
        if ed.find_spell_word(original_words, word[1].langcode, from_cursor=from_cursor):
            show_editor(file_name)
            return True
    return False


def find_next_error(
    current_editor: EditorType | None,
    current_editor_name: str | None,
    gui_parent: QWidget | None,
    show_editor: Callable[[str], object],
    edit_file: Callable[[str], object],
    close_editor: Callable[[str], object],
) -> bool:
    files = get_checkable_file_names(current_container())[0]
    if current_editor_name not in files:
        current_editor_name = None
    else:
        idx = files.index(current_editor_name)
        before, after = files[:idx], files[idx + 1 :]
        files = [current_editor_name] + after + before + [current_editor_name]

    for file_name in files:
        from_cursor = False
        if file_name == current_editor_name:
            from_cursor = True
            current_editor_name = None
        ed = editors.get(file_name, None)
        needs_close = False
        if ed is None:
            edit_file(file_name)
            ed = editors[file_name]
            needs_close = True
        if hasattr(ed, 'highlighter'):
            ed.highlighter.join()
        if ed.editor.find_next_spell_error(from_cursor=from_cursor):
            show_editor(file_name)
            return True
        elif needs_close:
            close_editor(file_name)
    return False


# }}}

if __name__ == '__main__':
    from calibre.gui2 import Application

    app = Application([])
    dictionaries.initialize()
    ManageDictionaries.test()
    del app
