#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
import re
import traceback
from contextlib import closing, suppress
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from qt.core import QAbstractListModel, QDir, QIcon, QItemSelection, QItemSelectionModel, Qt, QWizard, QWizardPage, pyqtSignal

from calibre import __appname__
from calibre.constants import filesystem_encoding, isportable, iswindows
from calibre.gui2 import choose_dir, error_dialog
from calibre.gui2.wizard.device_ui import Ui_WizardPage as DeviceUI
from calibre.gui2.wizard.finish_ui import Ui_WizardPage as FinishUI
from calibre.gui2.wizard.kindle_ui import Ui_WizardPage as KindleUI
from calibre.gui2.wizard.library_ui import Ui_WizardPage as LibraryUI
from calibre.gui2.wizard.send_email import smtp_prefs
from calibre.gui2.wizard.stanza_ui import Ui_WizardPage as StanzaUI
from calibre.utils.config import dynamic, prefs
from calibre.utils.localization import _, localize_user_manual_link, localize_website_link

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import EllipsisType

    from qt.core import QModelIndex, QWidget

# Devices {{{


def gettext(name: str) -> tuple[str, str]:
    return name, __builtins__['_'](name)


class Device:
    output_profile = 'generic_eink'
    output_format = 'EPUB'
    untranslated_name, name = gettext('Generic e-ink device')
    manufacturer = 'Generic'
    id = 'default'
    supports_color = False

    @classmethod
    def set_output_profile(cls) -> None:
        if cls.output_profile:
            from calibre.ebooks.conversion.config import load_defaults, save_defaults

            recs = load_defaults('page_setup')
            recs['output_profile'] = cls.output_profile
            save_defaults('page_setup', recs)

    @classmethod
    def set_output_format(cls) -> None:
        if cls.output_format:
            prefs.set('output_format', cls.output_format.lower())

    @classmethod
    def commit(cls) -> None:
        cls.set_output_profile()
        cls.set_output_format()
        if cls.supports_color:
            from calibre.ebooks.conversion.config import load_defaults, save_defaults

            recs = load_defaults('comic_input')
            recs['dont_grayscale'] = True
            save_defaults('comic_input', recs)


class Smartphone(Device):
    id = 'smartphone'
    untranslated_name, name = gettext('Smartphone')
    supports_color = True


class Tablet(Device):
    id = 'tablet'
    untranslated_name, name = gettext('iPad like tablet')
    output_profile = 'tablet'
    supports_color = True


class Kindle(Device):
    output_profile = 'kindle'
    output_format = 'AZW3'
    untranslated_name, name = gettext('Kindle Basic (all models)')
    manufacturer = 'Amazon'
    id = 'kindle'


class JetBook(Device):
    output_profile = 'jetbook5'
    output_format = 'EPUB'
    untranslated_name = name = 'JetBook'
    manufacturer = 'Ectaco'
    id = 'jetbook'


class JetBookMini(Device):
    output_profile = 'jetbook5'
    output_format = 'FB2'
    untranslated_name = name = 'JetBook Mini'
    manufacturer = 'Ectaco'
    id = 'jetbookmini'


class KindleDX(Kindle):
    output_profile = 'kindle_dx'
    output_format = 'AZW3'
    untranslated_name = name = 'Kindle DX'
    id = 'kindledx'


class KindleFire(KindleDX):
    untranslated_name, name = gettext('Kindle Fire and Fire HD')
    id = 'kindle_fire'
    output_profile = 'kindle_fire'
    supports_color = True


class KindlePW(Kindle):
    untranslated_name = name = 'Kindle PaperWhite'
    id = 'kindle_pw'
    output_profile = 'kindle_pw3'


class KindleVoyage(Kindle):
    untranslated_name = name = 'Kindle Voyage/Oasis'
    id = 'kindle_voyage'
    output_profile = 'kindle_voyage'


class KindleScribe(Kindle):
    untranslated_name = name = 'Kindle Scribe'
    id = 'kindle_scribe'
    output_profile = 'kindle_scribe'


class Sony505(Device):
    output_profile = 'sony'
    untranslated_name, name = gettext('All other SONY devices')
    output_format = 'EPUB'
    manufacturer = 'SONY'
    id = 'prs505'


class Kobo(Device):
    untranslated_name, name = gettext('Kobo and Kobo Touch Readers')
    manufacturer = 'Kobo'
    output_profile = 'kobo'
    output_format = 'EPUB'
    id = 'kobo'


class KoboVox(Kobo):
    untranslated_name, name = gettext('Kobo Vox, Aura and Glo families')
    output_profile = 'tablet'
    id = 'kobo_vox'


class Booq(Device):
    untranslated_name = name = 'bq Classic'
    manufacturer = 'Booq'
    output_profile = 'sony'
    output_format = 'EPUB'
    id = 'booq'


class TheBook(Device):
    untranslated_name = name = 'The Book'
    manufacturer = 'Augen'
    output_profile = 'sony'
    output_format = 'EPUB'
    id = 'thebook'


class Avant(Booq):
    untranslated_name = name = 'bq Avant'


class AvantXL(Booq):
    untranslated_name = name = 'bq Avant XL'
    output_profile = 'ipad'


class BooqPocketPlus(Booq):
    untranslated_name = name = 'bq Pocket Plus'
    output_profile = 'sony300'


class BooqCervantes(Booq):
    untranslated_name = name = 'bq Cervantes'


class BOOX(Device):
    untranslated_name, name = gettext('BOOX MAX, N96, i86, C67ML, M96, etc.')
    manufacturer = 'Onyx'
    output_profile = 'generic_eink_hd'
    output_format = 'EPUB'
    id = 'boox_eink'


class Sony300(Sony505):
    untranslated_name = name = 'SONY Reader Pocket Edition'
    id = 'prs300'
    output_profile = 'sony300'


class Sony900(Sony505):
    untranslated_name = name = 'SONY Reader Daily Edition'
    id = 'prs900'
    output_profile = 'sony900'


class SonyT3(Sony505):
    untranslated_name = name = 'SONY Reader T3'
    id = 'prst3'
    output_profile = 'sonyt3'


class Nook(Sony505):
    id = 'nook'
    untranslated_name, name = gettext('Nook and Nook Simple Reader')
    manufacturer = 'Barnes & Noble'
    output_profile = 'nook'


class NookColor(Nook):
    id = 'nook_color'
    untranslated_name = name = 'Nook Color'
    output_profile = 'nook_color'
    supports_color = True


class NookTablet(NookColor):
    id = 'nook_tablet'
    untranslated_name = name = 'Nook Tablet/HD'
    output_profile = 'nook_hd_plus'


class CybookG3(Device):
    untranslated_name = name = 'Cybook Gen 3'
    output_format = 'MOBI'
    output_profile = 'cybookg3'
    manufacturer = 'Bookeen'
    id = 'cybookg3'


class CybookOpus(CybookG3):
    untranslated_name = name = 'Cybook Opus'
    output_format = 'EPUB'
    output_profile = 'cybook_opus'
    id = 'cybook_opus'


class CybookOrizon(CybookOpus):
    untranslated_name = name = 'Cybook Orizon'
    id = 'cybook_orizon'


class CybookOdyssey(CybookOpus):
    untranslated_name = name = 'Cybook Odyssey'
    id = 'cybook_odyssey'


class CybookMuse(CybookOpus):
    untranslated_name = name = 'Cybook Muse'
    id = 'cybook_muse'
    output_profile = 'tablet'


class BookeenDiva(CybookOpus):
    untranslated_name = name = 'Bookeen Diva HD'
    id = 'bookeen_diva'
    output_profile = 'tablet'


class PocketBook360(CybookOpus):
    manufacturer = 'PocketBook'
    untranslated_name, name = gettext('PocketBook 360 and newer models')
    id = 'pocketbook360'
    output_profile = 'cybook_opus'


class PocketBook(CybookG3):
    manufacturer = 'PocketBook'
    untranslated_name = name = 'PocketBook 301/302'
    id = 'pocketbook'
    output_profile = 'cybookg3'


class PocketBook900(PocketBook):
    untranslated_name = name = 'PocketBook 900'
    id = 'pocketbook900'
    output_profile = 'pocketbook_900'


class PocketBookPro912(PocketBook):
    untranslated_name = name = 'PocketBook Pro 912'
    id = 'pocketbookpro912'
    output_profile = 'pocketbook_pro_912'


class PocketBookLux(PocketBook):
    untranslated_name, name = gettext('PocketBook Lux (1-5) and Basic 4')
    id = 'pocketbooklux'
    short_name = 'pocketbook_lux'


class PocketBookHD(PocketBook):
    untranslated_name = name = 'PocketBook PocketBook HD Touch (1-3)'
    id = 'pocketbookhd'
    short_name = 'pocketbook_hd'


class PocketBookInkpad3(PocketBook):
    untranslated_name, name = gettext('PocketBook Inkpad 3 (Pro) and X')
    id = 'pocketbookinkpad3'
    short_name = 'pocketbook_inkpad3'


class Vivlio(PocketBook360):
    manufacturer = 'Vivlio'
    untranslated_name, name = gettext('Vivlio e-readers (Light, Touch Lux, InkPad, Color, Muse)')
    id = 'vivlio'
    # The lineup spans 6" 600x800 up to 10.3" high-resolution screens, so use
    # the InkPad 3 profile rather than the 6" 600x800 cybook_opus one: images
    # are then not downscaled for the larger models.
    output_profile = 'pocketbook_inkpad3'


class iPhone(Device):
    untranslated_name = name = 'iPhone/iPad/iPod Touch'
    output_format = 'EPUB'
    manufacturer = 'Apple'
    id = 'iphone'
    supports_color = True
    output_profile = 'ipad3'


class Android(Device):
    untranslated_name, name = gettext('Android phone')
    output_format = 'EPUB'
    manufacturer = 'Android'
    id = 'android'
    supports_color = True

    @classmethod
    def commit(cls) -> None:
        from calibre.customize.ui import device_plugins

        super().commit()
        for plugin in device_plugins(include_disabled=True):
            if (configure := getattr(plugin, 'configure_for_generic_epub_app', None)) is not None:
                configure()


class AndroidTablet(Android):
    untranslated_name, name = gettext('Android tablet')
    id = 'android_tablet'
    output_profile = 'tablet'


class AndroidPhoneWithKindle(Android):
    untranslated_name, name = gettext('Android phone with Kindle reader')
    output_format = 'MOBI'
    id = 'android_phone_with_kindle'
    output_profile = 'kindle'

    @classmethod
    def commit(cls) -> None:
        from calibre.customize.ui import device_plugins

        super(Android, cls).commit()
        for plugin in device_plugins(include_disabled=True):
            if (configure := getattr(plugin, 'configure_for_kindle_app', None)) is not None:
                configure()


class AndroidTabletWithKindle(AndroidPhoneWithKindle):
    untranslated_name, name = gettext('Android tablet with Kindle reader')
    id = 'android_tablet_with_kindle'
    output_profile = 'kindle_fire'


class HanlinV3(Device):
    untranslated_name = name = 'Hanlin V3'
    output_format = 'EPUB'
    output_profile = 'hanlinv3'
    manufacturer = 'Jinke'
    id = 'hanlinv3'


class HanlinV5(HanlinV3):
    untranslated_name = name = 'Hanlin V5'
    output_profile = 'hanlinv5'
    id = 'hanlinv5'


class BeBook(HanlinV3):
    untranslated_name = name = 'BeBook'
    manufacturer = 'BeBook'
    id = 'bebook'


class BeBookMini(HanlinV5):
    untranslated_name = name = 'BeBook Mini'
    manufacturer = 'BeBook'
    id = 'bebook_mini'


class EZReader(HanlinV3):
    untranslated_name = name = 'EZReader'
    manufacturer = 'Astak'
    id = 'ezreader'


class EZReaderPP(HanlinV5):
    untranslated_name = name = 'EZReader Pocket Pro'
    manufacturer = 'Astak'
    id = 'ezreader_pp'


# }}}


def get_devices() -> Iterator[type[Device]]:
    for x in globals().values():
        if isinstance(x, type) and issubclass(x, Device):
            yield x


def get_manufacturers() -> list[str]:
    mans: set[str] = set()
    for x in get_devices():
        mans.add(x.manufacturer)
    mans.discard(Device.manufacturer)
    return [Device.manufacturer] + sorted(mans)


def get_devices_of(manufacturer: str | None) -> list[type[Device]]:
    ans = [d for d in get_devices() if d.manufacturer == manufacturer]
    return sorted(ans, key=lambda x: x.name)


class ManufacturerModel(QAbstractListModel):
    def __init__(self) -> None:
        QAbstractListModel.__init__(self)
        self.manufacturers = get_manufacturers()

    def rowCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return len(self.manufacturers)

    def columnCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return 1

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> str | None:
        if role == Qt.ItemDataRole.DisplayRole:
            ans = self.manufacturers[index.row()]
            if ans == Device.manufacturer:
                ans = _('Generic')
            return ans
        if role == Qt.ItemDataRole.UserRole:
            return self.manufacturers[index.row()]
        return None

    def index_of(self, man: str) -> QModelIndex | None:
        for i, x in enumerate(self.manufacturers):
            if x == man:
                return self.index(i)
        return None


class DeviceModel(QAbstractListModel):
    def __init__(self, manufacturer: str | None) -> None:
        QAbstractListModel.__init__(self)
        self.devices = get_devices_of(manufacturer)

    def rowCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return len(self.devices)

    def columnCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return 1

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> str | type[Device] | None:
        if role == Qt.ItemDataRole.DisplayRole:
            return self.devices[index.row()].name
        if role == Qt.ItemDataRole.UserRole:
            return self.devices[index.row()]
        return None

    def index_of(self, dev: type[Device]) -> QModelIndex | None:
        for i, device in enumerate(self.devices):
            if device is dev:
                return self.index(i)
        return None


class KindlePage(QWizardPage, KindleUI):
    ID = 3

    def __init__(self) -> None:
        QWizardPage.__init__(self)
        self.setupUi(self)
        with suppress(Exception):
            self.email_title_label.setText(self.email_title_label.text().format('https://gmx.com'))

    def initializePage(self) -> None:
        opts = smtp_prefs().parse()
        accs = []
        has_default = False
        from calibre.gui2.email import is_for_kindle

        for x, ac in opts.accounts.items():
            default = ac[2]
            if is_for_kindle(x.strip()):
                accs.append((x, default))
                if default:
                    has_default = True
        if has_default:
            accs = [x for x in accs if x[1]]
        if accs:
            self.to_address.setText(accs[0][0])

        def x() -> str | None:
            t = str(self.to_address.text())
            if t.strip():
                return t.strip()
            return None

        self.send_email_widget.initialize(x)

    def commit(self) -> None:
        x = str(self.to_address.text()).strip()
        parts = x.split('@')

        if len(parts) >= 2 and parts[0] and self.send_email_widget.set_email_settings(True):
            conf = smtp_prefs()
            accounts = conf.parse().accounts
            if not accounts:
                accounts = {}
            for y in accounts.values():
                y[2] = False
            accounts[x] = ['EPUB', True, True]
            conf.set('accounts', accounts)

    def nextId(self) -> int:
        return FinishPage.ID

    def retranslateUi(self, WizardPage: QWizardPage) -> None:
        KindleUI.retranslateUi(self, WizardPage)
        if hasattr(self, 'send_email_widget'):
            self.send_email_widget.retranslateUi(self.send_email_widget)


class StanzaPage(QWizardPage, StanzaUI):
    ID = 5

    def __init__(self) -> None:
        QWizardPage.__init__(self)
        self.setupUi(self)
        try:
            self.instructions.setText(
                self.instructions.text()
                % localize_user_manual_link('https://manual.calibre-ebook.com/faq.html#how-do-i-use-calibre-with-my-ipad-iphone-ipod-touch')
            )
        except TypeError:
            pass  # user manual link was already replaced
        self.instructions.setOpenExternalLinks(True)
        self.content_server.stateChanged[(int)].connect(self.set_port)

    def initializePage(self) -> None:
        from calibre.gui2 import config

        yes = config['autolaunch_server']
        self.content_server.setChecked(yes)
        self.set_port()

    def nextId(self) -> int:
        return FinishPage.ID

    def commit(self) -> None:
        p = self.set_port()
        if p is not None:
            from calibre.srv.opts import change_settings

            change_settings(port=p)

    def set_port(self, *args: object) -> int | None:
        if not self.content_server.isChecked():
            return None
        import socket

        s = socket.socket()
        with closing(s):
            for p in range(8080, 8100):
                try:
                    s.bind(('0.0.0.0', p))
                    t = str(self.instructions.text())
                    t = re.sub(r':\d+', ':' + str(p), t)
                    self.instructions.setText(t)
                    return p
                except Exception:
                    continue
        return None


class DevicePage(QWizardPage, DeviceUI):
    ID = 2

    def __init__(self) -> None:
        QWizardPage.__init__(self)
        self.setupUi(self)
        self.registerField('manufacturer', self.manufacturer_view)
        self.registerField('device', self.device_view)

    def initializePage(self) -> None:
        self.label.setText(_('Choose your e-book device. If your device is not in the list, choose a "Generic" device.'))
        self.man_model = ManufacturerModel()
        self.manufacturer_view.setModel(self.man_model)
        previous = dynamic.get('welcome_wizard_device', False)
        if previous:
            previous = [x for x in get_devices() if x.id == previous]
            if not previous:
                previous = [Device]
            previous = previous[0]
        else:
            previous = Device
        idx = self.man_model.index_of(previous.manufacturer)
        if idx is None:
            idx = self.man_model.index_of(Device.manufacturer)
            previous = Device
        assert idx is not None
        man_sel_model = self.manufacturer_view.selectionModel()
        assert man_sel_model is not None
        man_sel_model.select(idx, QItemSelectionModel.SelectionFlag.Select)
        self.dev_model = DeviceModel(self.man_model.data(idx, Qt.ItemDataRole.UserRole))
        idx = self.dev_model.index_of(previous)
        assert idx is not None
        self.device_view.setModel(self.dev_model)
        dev_sel_model = self.device_view.selectionModel()
        assert dev_sel_model is not None
        dev_sel_model.select(idx, QItemSelectionModel.SelectionFlag.Select)
        man_sel_model.selectionChanged[(QItemSelection, QItemSelection)].connect(self.manufacturer_changed)

    def manufacturer_changed(self, current: QItemSelection, previous: QItemSelection) -> None:
        new = list(current.indexes())[0]
        man = self.man_model.data(new, Qt.ItemDataRole.UserRole)
        self.dev_model = DeviceModel(man)
        self.device_view.setModel(self.dev_model)
        dev_sel_model = self.device_view.selectionModel()
        assert dev_sel_model is not None
        dev_sel_model.select(self.dev_model.index(0), QItemSelectionModel.SelectionFlag.Select)

    def commit(self) -> None:
        dev_sel_model = self.device_view.selectionModel()
        assert dev_sel_model is not None
        idx = list(dev_sel_model.selectedIndexes())[0]
        dev = self.dev_model.data(idx, Qt.ItemDataRole.UserRole)
        assert isinstance(dev, type)
        dev.commit()
        dynamic.set('welcome_wizard_device', dev.id)

    def nextId(self) -> int:
        dev_sel_model = self.device_view.selectionModel()
        assert dev_sel_model is not None
        idx = list(dev_sel_model.selectedIndexes())[0]
        dev = self.dev_model.data(idx, Qt.ItemDataRole.UserRole)
        if dev in (Kindle, KindleDX, KindleFire, KindlePW, KindleVoyage, KindleScribe):
            return KindlePage.ID
        if dev is iPhone:
            return StanzaPage.ID
        return FinishPage.ID


class LibraryPage(QWizardPage, LibraryUI):
    ID = 1
    retranslate = pyqtSignal()

    def __init__(self) -> None:
        QWizardPage.__init__(self)
        self.made_dirs: list[str] = []
        self.initial_library_location: str | None = None
        self.setupUi(self)
        self.registerField('library_location', self.location)
        self.button_change.clicked.connect(self.change)
        self.init_languages()
        self.language.currentIndexChanged.connect(self.change_language)
        self.location.textChanged.connect(self.location_text_changed)
        self.set_move_lib_label_text()

    def makedirs(self, x: str) -> None:
        self.made_dirs.append(x)
        os.makedirs(x)

    def location_text_changed(self, newtext: str) -> None:
        self.completeChanged.emit()

    def set_move_lib_label_text(self) -> None:
        self.move_lib_label.setText(
            _('If you are moving calibre from an old computer to a new one, please read <a href="{0}">the instructions</a>.').format(
                localize_user_manual_link('https://manual.calibre-ebook.com/faq.html#how-do-i-move-my-calibre-data-from-one-computer-to-another')
            )
        )

    def retranslateUi(self, WizardPage: QWizardPage) -> None:
        LibraryUI.retranslateUi(self, WizardPage)
        self.set_move_lib_label_text()

    def init_languages(self) -> None:
        self.language.blockSignals(True)
        self.language.clear()
        from calibre.utils.localization import available_translations, get_lang, get_language, get_lc_messages_path

        lang = get_lang()
        lang = get_lc_messages_path(lang) if lang else lang
        if lang is None or lang not in available_translations():
            lang = 'en'

        def get_esc_lang(l: str) -> str:
            if l == 'en':
                return 'English'
            return get_language(l)

        self.language.addItem(get_esc_lang(lang), (lang))
        items = [(l, get_esc_lang(l)) for l in available_translations() if l != lang]
        if lang != 'en':
            items.append(('en', get_esc_lang('en')))
        items.sort(key=lambda x: x[1])
        for item in items:
            self.language.addItem(item[1], (item[0]))
        self.language.blockSignals(False)
        prefs['language'] = str(self.language.itemData(self.language.currentIndex()) or '')

    def change_language(self, idx: int) -> None:
        prefs['language'] = str(self.language.itemData(self.language.currentIndex()) or '')
        import builtins

        builtins.__dict__['_'] = lambda x: x
        from calibre.ebooks.metadata.book.base import reset_field_metadata
        from calibre.gui2 import qapplication_or_fail
        from calibre.utils.localization import set_translators

        set_translators()
        qapplication_or_fail().load_translations()
        self.retranslate.emit()
        self.init_languages()
        reset_field_metadata()
        try:
            lang = prefs['language'].lower()[:2]
            metadata_plugins = {
                'zh': ('Douban Books',),
                'fr': ('Nicebooks',),
                'ru': ('OZON.ru',),
            }.get(lang, [])
            from calibre.customize.ui import enable_plugin

            for name in metadata_plugins:
                enable_plugin(name)
        except Exception:
            pass
        lp = self.location.text()
        if lp == self.initial_library_location:
            self.set_initial_library_location()
        for x in globals().values():
            if type(x) is type and hasattr(x, 'untranslated_name'):
                x.name = __builtins__['_'](x.untranslated_name)

    def is_library_dir_suitable(self, x: str) -> bool | str:
        from calibre.db.legacy import LibraryDatabase

        try:
            return LibraryDatabase.exists_at(x) or not os.listdir(x)
        except Exception:
            return False

    def validatePage(self) -> bool:
        newloc = str(self.location.text())
        if not self.is_library_dir_suitable(newloc):
            self.show_library_dir_error(newloc)
            return False
        return True

    def change(self) -> int | None:
        from calibre.db.legacy import LibraryDatabase

        x = choose_dir(self, 'database location dialog', _('Select location for books'))
        if x:
            if iswindows and len(x) > LibraryDatabase.WINDOWS_LIBRARY_PATH_LIMIT:
                return error_dialog(
                    self,
                    _('Too long'),
                    _('Path to library too long. It must be less than %d characters.') % (LibraryDatabase.WINDOWS_LIBRARY_PATH_LIMIT),
                    show=True,
                )
            if not os.path.exists(x):
                try:
                    self.makedirs(x)
                except Exception:
                    return error_dialog(
                        self,
                        _('Bad location'),
                        _('Failed to create a folder at %s') % x,
                        det_msg=traceback.format_exc(),
                        show=True,
                    )

            if self.is_library_dir_suitable(x):
                self.location.setText(x)
            else:
                self.show_library_dir_error(x)
        return None

    def show_library_dir_error(self, x: str | bytes) -> None:
        if not isinstance(x, str):
            try:
                x = x.decode(filesystem_encoding)
            except Exception:
                x = str(repr(x))
        error_dialog(
            self,
            _('Bad location'),
            _('You must choose an empty folder for the calibre library. %s is not empty.') % x,
            show=True,
        )

    def set_initial_library_location(self) -> None:
        lp = prefs['library_path']
        self.default_library_name = None
        if not lp:
            fname = _('Calibre Library')
            try:
                base = os.path.expanduser('~')
            except ValueError:
                base = QDir.homePath().replace('/', os.sep)

            lp = os.path.join(base, fname)
            self.default_library_name = lp
            if not os.path.exists(lp):
                try:
                    self.makedirs(lp)
                except Exception:
                    traceback.print_exc()
                    try:
                        lp = os.path.expanduser('~')
                    except ValueError:
                        lp = QDir.homePath().replace('/', os.sep)
        self.location.setText(lp)
        self.initial_library_location = lp

    def initializePage(self) -> None:
        self.set_initial_library_location()
        # Hide the library location settings if we are a portable install
        for x in ('location', 'button_change', 'libloc_label1', 'libloc_label2'):
            getattr(self, x).setVisible(not isportable)

    def isComplete(self) -> bool:
        try:
            lp = str(self.location.text())
            ans = bool(lp) and os.path.exists(lp) and os.path.isdir(lp) and os.access(lp, os.W_OK)
        except Exception:
            ans = False
        return ans

    def commit(self) -> None:
        newloc = str(self.location.text())
        try:
            dln = self.default_library_name
            if dln and os.path.exists(dln) and not os.listdir(dln) and newloc != dln:
                os.rmdir(dln)
        except Exception:
            pass
        # don't leave behind any empty dirs
        for x in self.made_dirs:
            with suppress(OSError):
                os.rmdir(x)
        if not os.path.exists(newloc):
            os.makedirs(newloc)
        prefs['library_path'] = newloc

    def nextId(self) -> int:
        return DevicePage.ID


class FinishPage(QWizardPage, FinishUI):
    ID = 4

    def __init__(self) -> None:
        QWizardPage.__init__(self)
        self.setupUi(self)
        with suppress(Exception):  # link already localized
            self.demo_label.setText(self.demo_label.text().format(localize_website_link('https://calibre-ebook.com/demo')))
            self.um_label.setText(self.um_label.text() % localize_user_manual_link('https://manual.calibre-ebook.com'))

    def nextId(self) -> int:
        return -1

    def commit(self) -> None:
        pass


@runtime_checkable
class _WizardPageWithMethods(Protocol):
    def commit(self) -> None: ...
    def retranslateUi(self, page: object) -> None: ...


class Wizard(QWizard):
    BUTTON_TEXTS = {'Next': '&Next >', 'Back': '< &Back', 'Cancel': 'Cancel', 'Finish': '&Finish', 'Commit': 'Commit'}
    # The latter is simply to mark the texts for translation
    if False:
        _('&Next >')
        _('< &Back')
        _('Cancel')
        _('&Finish')
        _('Commit')

    def __init__(self, parent: QWidget | None) -> None:
        QWizard.__init__(self, parent)
        self.setWindowTitle(__appname__ + ' ' + _('Welcome wizard'))
        self.setPixmap(QWizard.WizardPixmap.LogoPixmap, QIcon.ic('library.png').pixmap(48, 48))
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.device_page = DevicePage()
        self.library_page = LibraryPage()
        self.library_page.retranslate.connect(self.retranslate)
        self.finish_page = FinishPage()
        self.set_finish_text()
        self.kindle_page = KindlePage()
        self.stanza_page = StanzaPage()
        self.setPage(self.library_page.ID, self.library_page)
        self.setPage(self.device_page.ID, self.device_page)
        self.setPage(self.finish_page.ID, self.finish_page)
        self.setPage(self.kindle_page.ID, self.kindle_page)
        self.setPage(self.stanza_page.ID, self.stanza_page)

        self.device_extra_page = None
        self.set_button_texts()
        self.resize(600, 520)

    def set_button_texts(self) -> None:
        for but, text in self.BUTTON_TEXTS.items():
            self.setButtonText(getattr(QWizard.WizardButton, but + 'Button'), _(text))

    def retranslate(self) -> None:
        for pid in self.pageIds():
            page = self.page(pid)
            assert page is not None
            assert isinstance(page, _WizardPageWithMethods)
            page.retranslateUi(page)
        self.set_button_texts()
        self.set_finish_text()

    def accept(self) -> None:
        pages = map(self.page, self.visitedIds())
        for page in pages:
            assert page is not None
            assert isinstance(page, _WizardPageWithMethods)
            page.commit()
        QWizard.accept(self)

    def set_finish_text(self, *args: object) -> None:
        bt = str('<em>' + self.buttonText(QWizard.WizardButton.FinishButton) + '</em>').replace('&', '')
        t = str(self.finish_page.finish_text.text())
        if '%s' in t:
            self.finish_page.finish_text.setText(t % bt)


def wizard(parent: QWidget | None = None) -> Wizard:
    w = Wizard(parent)
    return w


if __name__ == '__main__':
    from calibre.gui2 import Application

    app = Application([])
    wizard().exec()
