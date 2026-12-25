#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import os
from typing import TYPE_CHECKING

from qt.core import QDialog, QFormLayout, QInputDialog, Qt, QVBoxLayout

from calibre.gui2 import choose_dir, error_dialog, gprefs, question_dialog
from calibre.gui2.auto_add import AUTO_ADDED, blocked_auto_formats, needed_access, normalize_extension
from calibre.gui2.preferences import AbortCommit, CommaSeparatedList, ConfigWidgetBase, test_widget
from calibre.gui2.preferences.adding_ui import Ui_Form
from calibre.gui2.widgets import FilenamePattern
from calibre.utils.config import prefs
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Collection

    from calibre.gui2.ui import Main


class ConfigWidget(ConfigWidgetBase, Ui_Form):
    def genesis(self, gui: Main) -> None:
        self.gui = gui

        r = self.register

        r('read_file_metadata', prefs)
        r('swap_author_names', prefs)
        r('add_formats_to_existing', prefs)
        r('check_for_dupes_on_ctl', prefs)
        r('preserve_date_on_ctl', gprefs)
        r('manual_add_auto_convert', gprefs)
        choices = [
            (_('Ignore duplicate incoming formats'), 'ignore'),
            (_('Overwrite existing duplicate formats'), 'overwrite'),
            (_('Create new record if there are duplicate formats'), 'new record'),
        ]
        r('automerge', gprefs, choices=choices)
        r('new_book_tags', prefs, setting=CommaSeparatedList)
        r('add_new_book_tags_when_importing_books', prefs)
        r('mark_new_books', prefs)
        r('auto_add_path', gprefs, restart_required=True)
        r('auto_add_everything', gprefs, restart_required=True)
        r('auto_add_delete_files', gprefs)
        r('auto_add_check_for_duplicates', gprefs)
        r('auto_add_auto_convert', gprefs)
        r('auto_convert_same_fmt', gprefs)

        self.filename_pattern = FilenamePattern(self)
        self.filename_pattern.get_swap_author_names = self.opt_swap_author_names.isChecked
        mb_layout = QVBoxLayout(self.metadata_box)
        mb_layout.insertWidget(0, self.filename_pattern)
        self.filename_pattern.changed_signal.connect(self.changed_signal.emit)
        self.auto_add_browse_button.clicked.connect(self.choose_aa_path)
        for signal in ('Activated', 'Changed', 'DoubleClicked', 'Clicked'):
            signal = getattr(self.opt_blocked_auto_formats, 'item' + signal)
            signal.connect(self.blocked_auto_formats_changed)
        self.tag_map_rules = self.add_filter_rules = self.author_map_rules = None
        self.tag_map_rules_button.clicked.connect(self.change_tag_map_rules)
        self.author_map_rules_button.clicked.connect(self.change_author_map_rules)
        self.add_filter_rules_button.clicked.connect(self.change_add_filter_rules)
        self.tabWidget.setCurrentIndex(0)
        at_layout = self.actions_tab.layout()
        assert isinstance(at_layout, QFormLayout)
        at_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.ignore_another_button.clicked.connect(self.add_another_ignored_format)

    def change_tag_map_rules(self) -> None:
        from calibre.gui2.tag_mapper import RulesDialog

        d = RulesDialog(self)
        if gprefs.get('tag_map_on_add_rules'):
            d.rules = gprefs['tag_map_on_add_rules']
        if d.exec() == QDialog.DialogCode.Accepted:
            self.tag_map_rules = d.rules
            self.changed_signal.emit()

    def change_author_map_rules(self) -> None:
        from calibre.gui2.author_mapper import RulesDialog

        d = RulesDialog(self)
        if gprefs.get('author_map_on_add_rules'):
            d.rules = gprefs['author_map_on_add_rules']
        if d.exec() == QDialog.DialogCode.Accepted:
            self.author_map_rules = d.rules
            self.changed_signal.emit()

    def change_add_filter_rules(self) -> None:
        from calibre.gui2.add_filters import RulesDialog

        d = RulesDialog(self)
        if gprefs.get('add_filter_rules'):
            d.rules = gprefs['add_filter_rules']
        if d.exec() == QDialog.DialogCode.Accepted:
            self.add_filter_rules = d.rules
            self.changed_signal.emit()

    def choose_aa_path(self) -> None:
        path = choose_dir(self, 'auto add path choose', _('Choose a folder'))
        if path:
            self.opt_auto_add_path.setText(path)
            self.opt_auto_add_path.save_history()

    def initialize(self) -> None:
        ConfigWidgetBase.initialize(self)
        self.filename_pattern.blockSignals(True)
        self.filename_pattern.initialize()
        self.filename_pattern.blockSignals(False)
        self.init_blocked_auto_formats()
        self.opt_automerge.setEnabled(self.opt_add_formats_to_existing.isChecked())
        self.tag_map_rules = self.add_filter_rules = self.author_map_rules = None

    # Blocked auto formats {{{
    def blocked_auto_formats_changed(self, *args: object) -> None:
        fmts = self.current_blocked_auto_formats
        old = gprefs['blocked_auto_formats']
        if set(fmts) != set(old):
            self.changed_signal.emit()

    def init_blocked_auto_formats(self, defaults: bool = False) -> None:
        if defaults:
            fmts = gprefs.defaults['blocked_auto_formats']
        else:
            fmts = gprefs['blocked_auto_formats']
        self.set_blocked_auto_formats(blocked_auto_formats(fmts))

    def set_blocked_auto_formats(self, fmts: Collection[str]) -> None:
        exts = set(AUTO_ADDED) | set(fmts)
        viewer = self.opt_blocked_auto_formats
        viewer.blockSignals(True)
        viewer.clear()
        for ext in sorted(exts):
            viewer.addItem(ext)
            item = viewer.item(viewer.count() - 1)
            assert item is not None
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if ext in fmts else Qt.CheckState.Unchecked)
        viewer.blockSignals(False)

    def add_another_ignored_format(self) -> None:
        fmt, ok = QInputDialog.getText(self, _('Add a file extension to ignore'), _('The file extension to ignore (for example: abc or .abc):'))
        if ok:
            fmt = normalize_extension(fmt)
            if not fmt:
                error_dialog(self, _('No file extension'), _('You must specify a file extension to ignore.'), show=True)
                return
            viewer = self.opt_blocked_auto_formats
            existing = set(self.current_blocked_auto_formats)
            existing.add(fmt)
            self.set_blocked_auto_formats(existing)
            for i in range(viewer.count()):
                _vi = viewer.item(i)
                assert _vi is not None
                if _vi.text() == fmt:
                    viewer.scrollToItem(_vi)
                    break
            self.changed_signal.emit()

    @property
    def current_blocked_auto_formats(self) -> list[str]:
        fmts = []
        viewer = self.opt_blocked_auto_formats
        for i in range(viewer.count()):
            _item = viewer.item(i)
            assert _item is not None
            if _item.checkState() == Qt.CheckState.Checked:
                fmts.append(str(_item.text()))
        return fmts

    # }}}

    def restore_defaults(self, *args: object) -> None:
        ConfigWidgetBase.restore_defaults(self)
        self.filename_pattern.initialize(defaults=True)
        self.init_blocked_auto_formats(defaults=True)
        self.tag_map_rules = []
        self.author_map_rules = []
        self.add_filter_rules = []

    def commit(self, *args: object) -> bool:
        path = str(self.opt_auto_add_path.text()).strip()
        delete_files = self.opt_auto_add_delete_files.isChecked()
        path_changed = path != gprefs['auto_add_path']
        if path_changed:
            if path:
                path = os.path.abspath(path)
                bname = os.path.basename(path)
                self.opt_auto_add_path.setText(path)
                if not os.path.isdir(path):
                    error_dialog(
                        self,
                        _('Invalid folder'),
                        _('You must specify an existing folder as your auto-add folder. %s does not exist.') % path,
                        show=True,
                    )
                    raise AbortCommit('invalid auto-add folder')
                if bname and bname[0] in '._':
                    error_dialog(
                        self,
                        _('Invalid folder'),
                        _('Cannot use folders whose names start with a period or underscore: %s') % os.path.basename(path),
                        show=True,
                    )
                    raise AbortCommit('invalid auto-add folder')
        if path and (path_changed or (delete_files and not gprefs['auto_add_delete_files'])):
            if not os.access(path, needed_access(delete_files)):
                if delete_files:
                    msg = _('You do not have read/write permissions for the folder: %s')
                else:
                    msg = _('You do not have permission to read the folder: %s')
                error_dialog(self, _('Invalid folder'), msg % path, show=True)
                raise AbortCommit('invalid auto-add folder')
            if delete_files and not question_dialog(
                self,
                _('Are you sure?'),
                _(
                    '<b>WARNING:</b> Any files you place in %s will be automatically deleted after being added to calibre.'
                    ' This includes files you choose not to add when asked about duplicates.'
                    ' Place only copies of your files in this folder. Are you sure?'
                )
                % path,
            ):
                return False
        pattern = self.filename_pattern.commit()
        prefs['filename_pattern'] = pattern
        fmts = self.current_blocked_auto_formats
        old = gprefs['blocked_auto_formats']
        changed = set(fmts) != set(old)
        if changed:
            gprefs['blocked_auto_formats'] = self.current_blocked_auto_formats
        if self.tag_map_rules is not None:
            if self.tag_map_rules:
                gprefs['tag_map_on_add_rules'] = self.tag_map_rules
            else:
                gprefs.pop('tag_map_on_add_rules', None)
        if self.author_map_rules is not None:
            if self.author_map_rules:
                gprefs['author_map_on_add_rules'] = self.author_map_rules
            else:
                gprefs.pop('author_map_on_add_rules', None)
        if self.add_filter_rules is not None:
            if self.add_filter_rules:
                gprefs['add_filter_rules'] = self.add_filter_rules
            else:
                gprefs.pop('add_filter_rules', None)
        ret = ConfigWidgetBase.commit(self)
        return changed or ret

    def refresh_gui(self, gui: Main) -> None:
        # Ensure worker process reads updated settings
        pool = gui.spare_pool()
        if pool is not None:
            pool.shutdown()
        # Update rules used int he auto adder
        gui.auto_adder.read_rules()


if __name__ == '__main__':
    from calibre.gui2 import Application

    app = Application([])
    test_widget('Import/Export', 'Adding')
