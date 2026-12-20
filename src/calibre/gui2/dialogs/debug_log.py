#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import shutil
import sys
import traceback

from qt.core import QApplication, QDialogButtonBox, QFontDatabase, QIcon, QLabel, QSize, Qt, QTextBrowser, QTextCursor, QVBoxLayout, QWidget

from calibre.gui2 import choose_save_file, error_dialog, open_local_file
from calibre.gui2.widgets2 import Dialog
from calibre.utils.localization import _


def read_log(path: str) -> str:
    with open(path, 'rb') as f:
        raw = f.read()
    return raw.decode('utf-8', 'replace')


class DebugLogViewer(Dialog):
    def __init__(self, path: str, parent: QWidget | None = None) -> None:
        self.log_path = path
        super().__init__(_('calibre debug log'), 'debug-log-viewer', parent=parent, default_buttons=QDialogButtonBox.StandardButton.Close)
        self.setWindowIcon(QIcon.ic('debug.png'))
        self.text.setPlainText(read_log(path))
        self.text.moveCursor(QTextCursor.MoveOperation.End)
        self.text.ensureCursorVisible()

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.path_label = la = QLabel(_('The debug log is stored in the file: {}').format(self.log_path))
        la.setWordWrap(True)
        la.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        l.addWidget(la)

        self.text = t = QTextBrowser(self)
        t.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        t.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)
        t.setOpenLinks(False)
        l.addWidget(t)

        self.status_label = sl = QLabel('')
        sl.setWordWrap(True)
        l.addWidget(sl)

        bb = self.bb
        self.copy_button = b = bb.addButton(_('&Copy to clipboard'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('edit-copy.png'))
        b.clicked.connect(self.copy_to_clipboard)
        self.save_button = b = bb.addButton(_('&Save as...'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('save.png'))
        b.clicked.connect(self.save_as)
        self.external_button = b = bb.addButton(_('&Open in external viewer'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('document_open.png'))
        b.clicked.connect(self.open_externally)
        l.addWidget(bb)

    def sizeHint(self) -> QSize:
        return QSize(900, 650)

    def copy_to_clipboard(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is None:
            self.status_label.setText(_('Could not access the clipboard'))
            return
        clipboard.setText(self.text.toPlainText())
        self.status_label.setText(_('Copied to clipboard. Paste it somewhere before closing this window.'))

    def save_as(self) -> None:
        dest = choose_save_file(
            self,
            'save-calibre-debug-log',
            _('Save debug log as'),
            filters=[(_('Text files'), ['txt'])],
            all_files=True,
            initial_filename=os.path.basename(self.log_path),
        )
        if not dest:
            return
        try:
            shutil.copyfile(self.log_path, dest)
        except OSError as err:
            error_dialog(self, _('Failed to save'), _('Failed to save the debug log to: {}').format(dest), det_msg=traceback.format_exc(), show=True)
            self.status_label.setText(str(err))
            return
        self.status_label.setText(_('Debug log saved to: {}').format(dest))

    def open_externally(self) -> None:
        try:
            open_local_file(self.log_path)
        except Exception:
            error_dialog(self, _('Failed to open'), _('Failed to open the debug log in an external viewer'), det_msg=traceback.format_exc(), show=True)


def show_debug_log(path: str) -> None:
    try:
        d = DebugLogViewer(path)
    except Exception:
        traceback.print_exc()
        sys.stdout.flush()
        open_local_file(path)
        return
    d.exec()


if __name__ == '__main__':
    from calibre.gui2 import Application

    app = Application([])
    show_debug_log(sys.argv[-1])
    del app
