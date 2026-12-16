#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import re
from collections import defaultdict
from threading import Thread
from typing import TYPE_CHECKING, cast

from qt.core import (
    QCheckBox,
    QDialogButtonBox,
    QHBoxLayout,
    QIcon,
    QInputDialog,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QStackedWidget,
    Qt,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre import prepare_string_for_xml
from calibre.ebooks.oeb.base import OEB_STYLES
from calibre.gui2 import error_dialog
from calibre.gui2.tweak_book import current_container, editors, set_current_container, tprefs
from calibre.gui2.tweak_book.boss import get_boss
from calibre.gui2.tweak_book.widgets import Dialog
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from qt.core import QSize, QUrl

    from calibre.gui2.tweak_book import EditorType


def get_data(name: str) -> str | bytes:
    "Get the data for name. Returns a unicode string if name is a text document/stylesheet"
    if name in editors:
        return editors[name].get_raw_data()
    return current_container().raw_data(name)


def set_data(name: str, val: str | bytes) -> None:
    if name in editors:
        editors[name].replace_data(val, only_if_different=False)
    else:
        with current_container().open(name, 'wb') as f:
            if isinstance(val, str):
                val = val.encode('utf-8')
            f.write(val)
    get_boss().set_modified()


def replace_link(raw: str, href: str, newurl: str, is_css: bool) -> str:
    # Only replace the link where it is delimited as a URL, not other text
    # that happens to contain it
    variants = {href}
    if is_css:
        before, after = r'''(?<=["'(\s])''', r'''(?=["')\s])'''
    else:
        before, after = r'''(?:(?<=["'])|(?<=url\())''', r'''(?=["')])'''
        variants.add(prepare_string_for_xml(href))
        newurl = prepare_string_for_xml(newurl, True)
    for v in variants:
        raw = re.sub(before + re.escape(v) + after, lambda m: newurl, raw)
    return raw


class CheckExternalLinks(Dialog):
    progress_made = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Check external links'), 'check-external-links-dialog', parent)
        self.progress_made.connect(self.on_progress_made, type=Qt.ConnectionType.QueuedConnection)

    def show(self) -> None:
        rb = self.rb
        assert rb is not None
        if rb.isEnabled():
            self.refresh()
        return Dialog.show(self)

    def refresh(self) -> None:
        self.stack.setCurrentIndex(0)
        rb = self.rb
        assert rb is not None
        rb.setEnabled(False)
        t = Thread(name='CheckLinksMaster', target=self.run)
        t.daemon = True
        t.start()

    def setup_ui(self) -> None:
        self.pb = pb = QProgressBar(self)
        pb.setTextVisible(True)
        pb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        pb.setRange(0, 0)
        self.w = w = QWidget(self)
        l = QVBoxLayout(w)
        l.addStretch(), l.addWidget(pb)
        la = QLabel(_('Checking external links, please wait...'))
        la.setStyleSheet('QLabel { font-size: 20px; font-weight: bold }')
        l.addWidget(la, 0, Qt.AlignmentFlag.AlignCenter), l.addStretch()

        self.l = l = QVBoxLayout(self)
        self.results = QTextBrowser(self)
        self.results.setOpenLinks(False)
        self.results.anchorClicked.connect(self.anchor_clicked)
        self.stack = s = QStackedWidget(self)
        s.addWidget(w), s.addWidget(self.results)
        l.addWidget(s)
        self.bh = h = QHBoxLayout()
        self.check_anchors = ca = QCheckBox(_('Check &anchors'))
        ca.setToolTip(
            _('Check HTML anchors in links (the part after the #).\n This can be a little slow, since it requires downloading and parsing all the HTML pages.')
        )
        ca.setChecked(tprefs.get('check_external_link_anchors', True))
        ca.stateChanged.connect(self.anchors_changed)
        h.addWidget(ca), h.addStretch(100), h.addWidget(self.bb)
        l.addLayout(h)
        self.bb.setStandardButtons(QDialogButtonBox.StandardButton.Close)
        self.rb = b = self.bb.addButton(_('&Refresh'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('view-refresh.png'))
        b.clicked.connect(self.refresh)

    def anchors_changed(self) -> None:
        tprefs.set('check_external_link_anchors', self.check_anchors.isChecked())

    def sizeHint(self) -> QSize:
        ans = Dialog.sizeHint(self)
        ans.setHeight(600)
        ans.setWidth(max(ans.width(), 800))
        return ans

    def run(self) -> None:
        from calibre.ebooks.oeb.polish.check.links import check_external_links

        self.tb = None
        self.errors = []
        try:
            self.errors = check_external_links(current_container(), self.progress_made.emit, check_anchors=self.check_anchors.isChecked())
        except Exception:
            import traceback

            self.tb = traceback.format_exc()
        self.progress_made.emit(None, None)

    def on_progress_made(self, curr: int | None, total: int | None) -> int | None:
        if curr is None:
            self.results.setText('')
            self.stack.setCurrentIndex(1)
            self.fixed_errors = set()
            rb = self.rb
            assert rb is not None
            rb.setEnabled(True)
            if self.tb is not None:
                return error_dialog(
                    self,
                    _('Checking failed'),
                    _('There was an error while checking links, click "Show details" for more information'),
                    det_msg=self.tb,
                    show=True,
                )
            if not self.errors:
                self.results.setText(_('No broken links found'))
            else:
                self.populate_results()
        elif total is not None:
            self.pb.setMaximum(total), self.pb.setValue(curr)

    def populate_results(self, preserve_pos: bool = False) -> None:
        num = len(self.errors) - len(self.fixed_errors)
        text = '<h3>{}</h3><ol>'.format(ngettext('Found a broken link', 'Found {} broken links', num).format(num))
        for i, (locations, err, url) in enumerate(self.errors):
            if i in self.fixed_errors:
                continue
            text += '<li><b>{}</b> \xa0<a href="err:{}">[{}]</a><br>{}<br><ul>'.format(url, i, _('Fix this link'), err)
            for name, href, lnum, col in locations:
                text += '<li>{name} \xa0<a href="loc:{lnum},{name}">[{line}: {lnum}]</a></li>'.format(name=name, lnum=lnum, line=_('line number'))
            text += '</ul></li><hr>'
        self.results.setHtml(text)

    def anchor_clicked(self, qurl: QUrl) -> None:
        url = qurl.toString()
        if url.startswith('err:'):
            errnum = int(url[4:])
            err = self.errors[errnum]
            newurl, ok = QInputDialog.getText(self, _('Fix URL'), _('Enter the corrected URL:') + '\xa0' * 40, text=err[2])
            if not ok:
                return
            nmap = defaultdict(set)
            for name, href in {(l[0], l[1]) for l in err[0]}:
                nmap[name].add(href)

            changed = False
            for name, hrefs in nmap.items():
                raw = oraw = get_data(name)
                assert isinstance(raw, str)  # only text files contain links
                is_css = current_container().mime_map.get(name) in OEB_STYLES
                for href in hrefs:
                    raw = replace_link(raw, href, newurl, is_css)
                if raw != oraw:
                    set_data(name, raw)
                    changed = True
            if not changed:
                error_dialog(self, _('Failed to fix link'), _('Could not find the link {} to replace').format(err[2]), show=True)
                return
            self.fixed_errors.add(errnum)
            self.populate_results()
        elif url.startswith('loc:'):
            lnum, name = url[4:].partition(',')[::2]
            lnum = int(lnum or 1)
            editor = cast('EditorType | None', get_boss().edit_file(name))
            if lnum and editor is not None and editor.has_line_numbers:
                editor.current_line = lnum


if __name__ == '__main__':
    import sys

    from calibre.gui2 import Application
    from calibre.gui2.tweak_book.boss import get_container

    app = Application([])
    set_current_container(get_container(sys.argv[-1]))
    d = CheckExternalLinks()
    d.refresh()
    d.exec()
    del app
