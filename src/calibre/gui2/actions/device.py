#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

from typing import TYPE_CHECKING

from qt.core import QIcon, QMenu, QTimer, QToolButton, QUrl, pyqtSignal

from calibre.constants import ismacos
from calibre.gui2 import info_dialog, open_url, question_dialog
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.dialogs.smartdevice import SmartdeviceDialog
from calibre.startup import connect_lambda
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _
from calibre.utils.smtp import config as email_config

if TYPE_CHECKING:
    import unittest

    from qt.core import QAction

    from calibre.devices.interface import DevicePlugin
    from calibre.gui2.device import DeviceAction, DeviceMenu
    from calibre.gui2.keyboard import Manager
    from calibre.gui2.ui import Main


DEFAULT_EMAIL_SHORTCUT_NAME = 'Share/Connect Menu email default'


def update_default_email_shortcut(keyboard: Manager, action: QAction | None) -> None:
    name = DEFAULT_EMAIL_SHORTCUT_NAME
    if action is None:
        if name in keyboard.shortcuts:
            keyboard.unregister_shortcut(name)
            keyboard.finalize()
        return
    if name in keyboard.shortcuts:
        keyboard.replace_action(name, action)
    else:
        keyboard.register_shortcut(
            name,
            _('Email to default email address'),
            description=_('Send the selected books via email to the default email address'),
            action=action,
            group=ConnectShareAction.action_spec[0],
            persist_shortcut=True,
        )
    keyboard.finalize()


def local_url_for_content_server() -> str:
    from calibre.gui2.ui import get_gui

    gui = get_gui()
    server = None if gui is None else gui.content_server
    if server is not None and server.is_running:
        # Use the settings the server is actually running with, which can
        # differ from the saved settings if they were changed after the
        # server was started
        return server.local_url
    from calibre.srv.opts import server_config
    from calibre.utils.network import format_addr_for_url, get_fallback_server_addr

    opts = server_config()
    addr = opts.listen_on or get_fallback_server_addr()
    addr = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(addr, addr)
    protocol = 'https' if opts.ssl_certfile and opts.ssl_keyfile else 'http'
    prefix = opts.url_prefix or ''
    port = opts.port
    return f'{protocol}://{format_addr_for_url(addr)}:{port}{prefix}'


def open_in_browser() -> None:
    open_url(QUrl(local_url_for_content_server()))


class ShareConnMenu(QMenu):  # {{{
    connect_to_folder = pyqtSignal()

    config_email = pyqtSignal()
    share_airdrop = pyqtSignal()
    toggle_server = pyqtSignal()
    control_smartdevice = pyqtSignal()
    server_state_changed_signal = pyqtSignal(object, object)
    dont_add_to = frozenset(('context-menu-device',))

    DEVICE_MSGS = [_('Start wireless device connection'), _('Stop wireless device connection')]

    def __init__(self, parent: Main | None = None) -> None:
        QMenu.__init__(self, parent)
        self.gui: Main | None = parent
        self.ip_text = ''
        mitem = self.addAction(QIcon.ic('devices/folder.png'), _('Connect to folder'))
        assert mitem is not None
        mitem.setEnabled(True)
        connect_lambda(mitem.triggered, self, lambda self: self.connect_to_folder.emit())
        self.connect_to_folder_action = mitem

        self.addSeparator()
        self.toggle_server_action = self.addAction(QIcon.ic('network-server.png'), _('Start Content server'))
        toggle_server_action = self.toggle_server_action
        assert toggle_server_action is not None
        connect_lambda(toggle_server_action.triggered, self, lambda self: self.toggle_server.emit())
        self.open_server_in_browser_action = self.addAction(QIcon.ic('forward.png'), _('Visit Content server in browser'))
        open_server_in_browser_action = self.open_server_in_browser_action
        assert open_server_in_browser_action is not None
        connect_lambda(open_server_in_browser_action.triggered, self, lambda self: open_in_browser())
        open_server_in_browser_action.setVisible(False)
        self.control_smartdevice_action = self.addAction(QIcon.ic('dot_red.png'), self.DEVICE_MSGS[0])
        control_smartdevice_action = self.control_smartdevice_action
        assert control_smartdevice_action is not None
        connect_lambda(control_smartdevice_action.triggered, self, lambda self: self.control_smartdevice.emit())
        self.airdrop_action = None
        if ismacos:
            self.airdrop_action = self.addAction(QIcon.ic('send.png'), _('Send via AirDrop'))
            assert self.airdrop_action is not None
            connect_lambda(self.airdrop_action.triggered, self, lambda self: self.share_airdrop.emit())
        self.addSeparator()

        self.email_actions: list[QAction | None] = []

        if hasattr(parent, 'keyboard'):
            r = parent.keyboard.register_shortcut
            prefix = 'Share/Connect Menu '
            gr = ConnectShareAction.action_spec[0]
            for attr in ('folder',):
                ac = getattr(self, f'connect_to_{attr}_action')
                r(prefix + attr, str(ac.text()), action=ac, group=gr)
            r(prefix + ' content server', _('Start/stop Content server'), action=self.toggle_server_action, group=gr)
            r(
                prefix + ' open server in browser',
                open_server_in_browser_action.text(),
                action=open_server_in_browser_action,
                group=gr,
            )

    def server_state_changed(self, running: bool) -> None:
        from calibre.utils.mdns import get_external_ip, verify_ip_address

        text = _('Start Content server')
        if running:
            from calibre.srv.opts import server_config

            opts = server_config()
            listen_on = verify_ip_address(opts.listen_on) or get_external_ip()
            protocol = 'HTTPS' if opts.ssl_certfile and opts.ssl_keyfile else 'HTTP'
            try:
                ip_text = ' ' + _('[{ip}, port {port}, {protocol}]').format(ip=listen_on, port=opts.port, protocol=protocol)
            except Exception:
                ip_text = f' [{listen_on} {protocol}]'
            self.ip_text = ip_text
            self.server_state_changed_signal.emit(running, ip_text)
            text = _('Stop Content server') + ip_text
        else:
            self.ip_text = ''
        toggle_server_action = self.toggle_server_action
        assert toggle_server_action is not None
        open_server_in_browser_action = self.open_server_in_browser_action
        assert open_server_in_browser_action is not None
        toggle_server_action.setText(text)
        open_server_in_browser_action.setVisible(running)

    def hide_smartdevice_menus(self) -> None:
        control_smartdevice_action = self.control_smartdevice_action
        assert control_smartdevice_action is not None
        control_smartdevice_action.setVisible(False)

    def sync_default_email_shortcut(self, action: QAction | None) -> None:
        from calibre.gui2.ui import get_gui

        gui = self.gui if self.gui is not None and hasattr(self.gui, 'keyboard') else get_gui()
        if gui is not None and hasattr(gui, 'keyboard'):
            update_default_email_shortcut(gui.keyboard, action)

    def build_email_entries(self, sync_menu: DeviceMenu) -> None:
        from calibre.gui2.device import DeviceAction

        for ac in self.email_actions:
            self.removeAction(ac)
        self.email_actions = []
        self.memory: list[DeviceAction] = []
        default_email_action: DeviceAction | None = None
        opts = email_config().parse()
        if opts.accounts:
            self.email_to_menu = QMenu(_('Email to') + '...', self)
            ac = self.addMenu(self.email_to_menu)
            self.email_actions.append(ac)
            self.email_to_and_delete_menu = QMenu(_('Email to and delete from library') + '...', self)
            keys = sorted(opts.accounts.keys())

            def sk(account: str) -> bytes:
                return primary_sort_key(opts.aliases.get(account) or account)

            for account in sorted(keys, key=sk):
                formats, auto, default = opts.accounts[account]
                subject = opts.subjects.get(account, '')
                alias = opts.aliases.get(account, '')
                dest = 'mail:' + account + ';' + formats + ';' + subject
                action1 = DeviceAction(dest, False, False, 'mail.png', alias or account)
                action2 = DeviceAction(dest, True, False, 'mail.png', (alias or account) + ' ' + _('(delete from library)'))
                self.email_to_menu.addAction(action1)
                self.email_to_and_delete_menu.addAction(action2)
                self.memory.append(action1)
                self.memory.append(action2)
                if default:
                    ac = DeviceAction(dest, False, False, 'mail.png', _('Email to') + ' ' + (alias or account))
                    self.addAction(ac)
                    self.email_actions.append(ac)
                    ac.a_s.connect(sync_menu.action_triggered)
                    default_email_action = ac
                action1.a_s.connect(sync_menu.action_triggered)
                action2.a_s.connect(sync_menu.action_triggered)
            action1 = DeviceAction('choosemail:', False, False, 'mail.png', _('Select recipients'))
            action2 = DeviceAction('choosemail:', True, False, 'mail.png', _('Select recipients') + ' ' + _('(delete from library)'))
            self.email_to_menu.addAction(action1)
            self.email_to_and_delete_menu.addAction(action2)
            self.memory.append(action1)
            self.memory.append(action2)
            tac1 = DeviceAction('choosemail:', False, False, 'mail.png', _('Email to selected recipients...'))
            self.addAction(tac1)
            tac1.a_s.connect(sync_menu.action_triggered)
            self.memory.append(tac1)
            self.email_actions.append(tac1)
            ac = self.addMenu(self.email_to_and_delete_menu)
            self.email_actions.append(ac)
            action1.a_s.connect(sync_menu.action_triggered)
            action2.a_s.connect(sync_menu.action_triggered)
        else:
            ac = self.addAction(QIcon.ic('mail.png'), _('Setup email based sharing of books'))
            assert ac is not None
            self.email_actions.append(ac)
            ac.triggered.connect(self.setup_email)
        self.sync_default_email_shortcut(default_email_action)

    def setup_email(self, *args: object) -> None:
        self.config_email.emit()

    def set_state(self, device_connected: str | None, device: DevicePlugin | None) -> None:
        connect_to_folder_action = self.connect_to_folder_action
        assert connect_to_folder_action is not None
        connect_to_folder_action.setEnabled(not device_connected)


# }}}


class SendToDeviceAction(InterfaceAction):
    name = 'Send To Device'
    action_spec = (_('Send to device'), 'sync.png', None, _('D'))
    dont_add_to = frozenset(('menubar', 'toolbar', 'context-menu', 'toolbar-child'))

    def genesis(self) -> None:
        self.qaction.triggered.connect(self.do_sync)
        self.gui.create_device_menu()

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        self.qaction.setEnabled(enabled)
        self.menuless_qaction.setEnabled(enabled)

    def do_sync(self, *args: object) -> None:
        self.gui._sync_action_triggered()


class ConnectShareAction(InterfaceAction):
    name = 'Connect Share'
    action_spec = (
        _('Connect/share'),
        'connect_share.png',
        _('Share books using a web server or email. Connect to special devices, etc.'),
        None,
    )
    popup_type = QToolButton.ToolButtonPopupMode.InstantPopup

    def genesis(self) -> None:
        self.content_server_is_running = False
        self.share_conn_menu = ShareConnMenu(self.gui)
        self.share_conn_menu.aboutToShow.connect(self.set_smartdevice_action_state)
        self.share_conn_menu.toggle_server.connect(self.toggle_content_server)
        self.share_conn_menu.control_smartdevice.connect(self.control_smartdevice)
        connect_lambda(
            self.share_conn_menu.config_email,
            self,
            lambda self: self.gui.iactions['Preferences'].do_config(initial_plugin=('Sharing', 'Email'), close_after_initial=True),
        )
        self.qaction.setMenu(self.share_conn_menu)
        self.share_conn_menu.connect_to_folder.connect(self.gui.connect_to_folder)
        self.share_conn_menu.share_airdrop.connect(self.share_via_airdrop)

    def share_via_airdrop(self) -> None:
        ac = self.gui.iactions.get('AirDrop books')
        if ac is not None:
            ac.airdrop_books()

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        self.qaction.setEnabled(enabled)
        self.menuless_qaction.setEnabled(enabled)

    def set_state(self, device_connected: str | None, device: DevicePlugin | None) -> None:
        self.share_conn_menu.set_state(device_connected, device)

    def build_email_entries(self) -> None:
        m = self.gui.iactions['Send To Device'].qaction.menu()
        self.share_conn_menu.build_email_entries(m)

    def content_server_state_changed(self, running: bool) -> None:
        self.share_conn_menu.server_state_changed(running)
        if running:
            self.content_server_is_running = True
            self.qaction.setIcon(QIcon.ic('connect_share_on.png'))
        else:
            self.content_server_is_running = False
            self.qaction.setIcon(QIcon.ic('connect_share.png'))

    def toggle_content_server(self) -> None:
        if self.gui.content_server is None:
            self.gui.start_content_server()
        else:
            self.gui.content_server.stop()
            self.stopping_msg = info_dialog(
                self.gui,
                _('Stopping'),
                _('Stopping server, this could take up to a minute, please wait...'),
                show_copy_button=False,
            )
            QTimer.singleShot(1000, self.check_exited)
            self.stopping_msg.exec()

    def check_exited(self) -> None:
        if getattr(self.gui.content_server, 'is_running', False):
            QTimer.singleShot(50, self.check_exited)
            return
        self.gui.content_server = None
        self.stopping_msg.accept()

    def control_smartdevice(self) -> None:
        dm = self.gui.device_manager
        running = dm.is_running('smartdevice')
        if running:
            dm.stop_plugin('smartdevice')
            if dm.get_option('smartdevice', 'autostart'):
                if not question_dialog(
                    self.gui,
                    _('Disable autostart'),
                    _('Do you want wireless device connections to be started automatically when calibre starts?'),
                ):
                    dm.set_option('smartdevice', 'autostart', False)
        else:
            sd_dialog = SmartdeviceDialog(self.gui)
            sd_dialog.exec()
        self.set_smartdevice_action_state()

    def check_smartdevice_menus(self) -> None:
        if not self.gui.device_manager.is_enabled('smartdevice'):
            self.share_conn_menu.hide_smartdevice_menus()

    def set_smartdevice_action_state(self) -> None:
        from calibre.gui2.dialogs.smartdevice import get_all_ip_addresses

        dm = self.gui.device_manager

        forced_ip = dm.get_option('smartdevice', 'force_ip_address')
        if forced_ip:
            formatted_addresses = str(forced_ip)
            show_port = True
        else:
            all_ips = get_all_ip_addresses()
            if len(all_ips) == 0:
                formatted_addresses = _('Still looking for IP addresses')
                show_port = False
            elif len(all_ips) > 3:
                formatted_addresses = _('Many IP addresses. See Start/Stop dialog.')
                show_port = False
            else:
                formatted_addresses = ' or '.join(get_all_ip_addresses())
                show_port = True

        running = dm.is_running('smartdevice')
        if not running:
            text = self.share_conn_menu.DEVICE_MSGS[0]
        else:
            use_fixed_port = dm.get_option('smartdevice', 'use_fixed_port')
            port_number = dm.get_option('smartdevice', 'port_number')
            if show_port and use_fixed_port:
                text = self.share_conn_menu.DEVICE_MSGS[1] + f' [{formatted_addresses}, port {port_number}]'
            else:
                text = self.share_conn_menu.DEVICE_MSGS[1] + ' [' + formatted_addresses + ']'

        icon = 'green' if running else 'red'
        ac = self.share_conn_menu.control_smartdevice_action
        assert ac is not None
        ac.setIcon(QIcon.ic(f'dot_{icon}.png'))
        ac.setText(text)


def find_tests() -> unittest.TestSuite:
    import unittest
    from typing import cast

    class FakeKeyboard:
        def __init__(self) -> None:
            self.shortcuts: dict[str, dict] = {}
            self.calls: list[str] = []
            self.finalize_count = 0

        def register_shortcut(
            self,
            unique_name: str,
            name: str,
            default_keys: tuple = (),
            description: str | None = None,
            action: object = None,
            group: str | None = None,
            persist_shortcut: bool = False,
        ) -> None:
            assert unique_name not in self.shortcuts, f'duplicate registration: {unique_name}'
            self.calls.append('register')
            self.shortcuts[unique_name] = {
                'name': name,
                'desc': description,
                'action': action,
                'default_keys': tuple(default_keys),
                'persist_shortcut': persist_shortcut,
                'group': group,
            }

        def replace_action(self, unique_name: str, new_action: object) -> None:
            assert unique_name in self.shortcuts
            self.calls.append('replace')
            self.shortcuts[unique_name]['action'] = new_action

        def unregister_shortcut(self, unique_name: str) -> None:
            self.calls.append('unregister')
            self.shortcuts.pop(unique_name, None)

        def finalize(self) -> None:
            self.finalize_count += 1

    class EmailDefaultShortcutUnitTest(unittest.TestCase):
        def setUp(self) -> None:
            self.kb = FakeKeyboard()

        def update(self, action: object | None) -> None:
            update_default_email_shortcut(cast('Manager', self.kb), cast('QAction', action))

        def test_registers_default_unbound_persistent_shortcut(self) -> None:
            a1 = object()
            self.update(a1)
            sc = self.kb.shortcuts[DEFAULT_EMAIL_SHORTCUT_NAME]
            self.assertIs(sc['action'], a1)
            self.assertTrue(sc['persist_shortcut'])
            self.assertEqual(sc['default_keys'], ())
            self.assertEqual(sc['group'], ConnectShareAction.action_spec[0])
            self.assertEqual(self.kb.calls, ['register'])
            self.assertEqual(self.kb.finalize_count, 1)

        def test_rebuild_replaces_action_without_reregistering(self) -> None:
            a1, a2, a3 = object(), object(), object()
            self.update(a1)
            self.update(a2)
            self.update(a3)
            self.assertEqual(self.kb.calls, ['register', 'replace', 'replace'])
            self.assertIs(self.kb.shortcuts[DEFAULT_EMAIL_SHORTCUT_NAME]['action'], a3)
            self.assertEqual(self.kb.finalize_count, 3)

        def test_unregisters_only_once_when_action_removed(self) -> None:
            self.update(object())
            self.update(None)
            self.update(None)
            self.assertEqual(self.kb.shortcuts, {})
            self.assertEqual(self.kb.calls, ['register', 'unregister'])
            self.assertEqual(self.kb.finalize_count, 2)

    return unittest.defaultTestLoader.loadTestsFromTestCase(EmailDefaultShortcutUnitTest)
