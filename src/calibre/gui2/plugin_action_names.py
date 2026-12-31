#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Toolbar and menu layouts store the names of InterfaceAction objects, which can
differ from the names of the plugins that provide them. The action name is only
known once a plugin has been loaded, so it is remembered here, to be able to
identify the entries of installed plugins that are not currently loaded.
"""

import unittest
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from calibre.customize import PluginInstallationType
from calibre.customize.ui import config, get_system_plugins
from calibre.gui2 import gprefs

if TYPE_CHECKING:
    from collections.abc import Container

    from calibre.customize import Plugin
    from calibre.gui2.ui import Main

PREF_NAME = 'plugin-action-names'


def installed_plugin_names() -> frozenset[str]:
    "The names of all user and system plugins, whether they are loaded or not"
    return frozenset(config['plugins']) | frozenset(get_system_plugins())


def record_action_name(plugin: Plugin, action_name: str) -> None:
    if plugin.installation_type is PluginInstallationType.BUILTIN:
        return
    saved: dict[str, str] = gprefs.get(PREF_NAME, {})
    if saved.get(plugin.name) != action_name:
        gprefs[PREF_NAME] = saved | {plugin.name: action_name}


def installed_action_names() -> frozenset[str]:
    "All names under which the actions of installed plugins could be present in a layout"
    installed = installed_plugin_names()
    saved: dict[str, str] = gprefs.get(PREF_NAME, {})
    return installed | frozenset(action for plugin, action in saved.items() if plugin in installed)


def forget_removed_plugins(loaded_actions: Container[str]) -> None:
    "Remove the actions of plugins that have been uninstalled from all layouts"
    installed = installed_plugin_names()
    saved: dict[str, str] = gprefs.get(PREF_NAME, {})
    removed = {action for plugin, action in saved.items() if plugin not in installed}
    if not removed:
        return
    still_used = installed_action_names()
    removed = {action for action in removed if action not in still_used and action not in loaded_actions}
    for key in tuple(gprefs):
        if key.startswith('action-layout-'):
            layout = tuple(gprefs[key])
            new = tuple(x for x in layout if x not in removed)
            if new != layout:
                if new == gprefs.defaults.get(key):
                    del gprefs[key]
                else:
                    gprefs[key] = new
    gprefs[PREF_NAME] = {plugin: action for plugin, action in saved.items() if plugin in installed}


class TestPluginActionNames(unittest.TestCase):
    ae = unittest.TestCase.assertEqual

    def setUp(self) -> None:
        class Prefs(dict):
            defaults = {'action-layout-toolbar-child': ()}

        self.prefs = Prefs()
        self.plugins = {'Plugin': 'plugin.zip'}
        for p in (
            patch(f'{__name__}.gprefs', self.prefs),
            patch('calibre.gui2.preferences.toolbar.gprefs', self.prefs),
            patch(f'{__name__}.config', {'plugins': self.plugins}),
            patch(f'{__name__}.get_system_plugins', dict),
        ):
            p.start()
            self.addCleanup(p.stop)

    def plugin(self, name: str, installation_type: PluginInstallationType = PluginInstallationType.EXTERNAL) -> Plugin:
        from calibre.customize import Plugin

        ans = Plugin(None)
        ans.name, ans.installation_type = name, installation_type
        return ans

    def test_recording_action_names(self) -> None:
        record_action_name(self.plugin('Builtin', PluginInstallationType.BUILTIN), 'Builtin action')
        self.ae(self.prefs, {})
        record_action_name(self.plugin('Plugin'), 'Old action')
        record_action_name(self.plugin('Plugin'), 'Action')
        self.ae(self.prefs[PREF_NAME], {'Plugin': 'Action'})
        self.ae(installed_action_names(), {'Plugin', 'Action'})
        self.plugins.clear()
        self.ae(installed_action_names(), frozenset())

    def test_forgetting_removed_plugins(self) -> None:
        key = 'action-layout-toolbar-child'
        for name in ('Plugin', 'Removed', 'Replaced builtin'):
            self.plugins[name] = 'plugin.zip'
        record_action_name(self.plugin('Plugin'), 'Action')
        record_action_name(self.plugin('Removed'), 'Removed action')
        record_action_name(self.plugin('Replaced builtin'), 'View')
        del self.plugins['Removed'], self.plugins['Replaced builtin']
        self.prefs[key] = ('Removed action', 'Action', 'View', None)
        forget_removed_plugins({'View'})
        self.ae(self.prefs[key], ('Action', 'View', None))
        self.ae(self.prefs[PREF_NAME], {'Plugin': 'Action'})
        self.prefs[PREF_NAME] = {'Removed': 'Action'}
        self.plugins.clear()
        self.prefs[key] = ('Action',)
        forget_removed_plugins(())
        self.assertNotIn(key, self.prefs, 'A layout equal to the default was stored')

    def test_unloaded_plugins_in_toolbar_editor(self) -> None:
        from calibre.gui2.preferences.toolbar import CurrentModel

        class GUI:
            iactions = {}

        key = 'action-layout-toolbar-child'
        record_action_name(self.plugin('Plugin'), 'Action')
        self.prefs[key] = ('Action', 'Gone')
        model = CurrentModel('toolbar-child', cast('Main', GUI()))
        model.commit()
        self.ae(self.prefs[key], ('Action', 'Gone'), 'An unmodified layout was changed')
        model.add([None])
        model.commit()
        self.ae(self.prefs[key], ('Action', None))


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestPluginActionNames)
