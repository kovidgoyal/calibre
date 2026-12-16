#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

from collections import defaultdict
from operator import itemgetter
from typing import TYPE_CHECKING, NamedTuple

from lxml import etree
from qt.core import QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QIcon, QLabel, QLineEdit, QSpinBox, Qt, QToolButton

from calibre.gui2 import choose_files, error_dialog
from calibre.utils.icu import sort_key
from calibre.utils.localization import _
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable, Iterator

    from qt.core import QWidget


class Group(NamedTuple):
    title: str
    feeds: tuple[tuple[str | None, str], ...]


def uniq[T](vals: Iterable[T] | None, kmap: Callable[[T], Hashable] = lambda x: x) -> tuple[T, ...]:
    """Remove all duplicates from vals, while preserving order. kmap must be a
    callable that returns a hashable value for every item in vals"""
    vals = vals or ()
    lvals = (kmap(x) for x in vals)
    seen = set()
    seen_add = seen.add
    return tuple(x for x, k in zip(vals, lvals) if k not in seen and not seen_add(k))  # ty: ignore[redundant-condition]


def import_opml(raw: bytes, preserve_groups: bool = True) -> Iterator[Group]:
    root = safe_xml_fromstring(raw)
    groups: defaultdict[str, list[tuple[str | None, str]]] = defaultdict(list)
    ax = etree.XPath('ancestor::outline[@title or @text]')
    for outline in root.xpath('//outline[@type="rss" and @xmlUrl]'):
        url = outline.get('xmlUrl')
        parent = outline.get('title', '') or url
        title = parent if ('title' in outline.attrib and parent) else None
        if preserve_groups:
            for ancestor in ax(outline):
                if ancestor.get('type', None) != 'rss':
                    text = ancestor.get('title') or ancestor.get('text')
                    if text:
                        parent = text
                        break
        groups[parent].append((title, url))

    for title in sorted(groups, key=sort_key):
        yield Group(title, uniq(groups[title], kmap=itemgetter(1)))


class ImportOPML(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent=parent)
        self.l = l = QFormLayout(self)
        self.setLayout(l)
        self.setWindowTitle(_('Import OPML file'))
        self.setWindowIcon(QIcon.ic('mimetypes/opml.png'))

        self.h = h = QHBoxLayout()
        self.path = p = QLineEdit(self)
        p.setMinimumWidth(300)
        p.setPlaceholderText(_('Path to OPML file'))
        h.addWidget(p)
        self.cfb = b = QToolButton(self)
        b.setIcon(QIcon.ic('document_open.png'))
        b.setToolTip(_('Browse for OPML file'))
        b.clicked.connect(self.choose_file)
        h.addWidget(b)
        l.addRow(_('&OPML file:'), h)
        lbl = l.labelForField(h)
        assert isinstance(lbl, QLabel)
        lbl.setBuddy(p)
        b.setFocus(Qt.FocusReason.OtherFocusReason)

        self._articles_per_feed = a = QSpinBox(self)
        a.setMinimum(1), a.setMaximum(1000), a.setValue(100)
        a.setToolTip(_('Maximum number of articles to download per RSS feed'))
        l.addRow(_('&Maximum articles per feed:'), a)

        self._oldest_article = o = QSpinBox(self)
        o.setMinimum(1), o.setMaximum(3650), o.setValue(7)
        o.setSuffix(_(' days'))
        o.setToolTip(_('Articles in the RSS feeds older than this will be ignored'))
        l.addRow(_('&Oldest article:'), o)

        self.preserve_groups = g = QCheckBox(_('Preserve groups in the OPML file'))
        g.setToolTip(
            '<p>'
            + _(
                'If enabled, every group of feeds in the OPML file will be converted into a single recipe.'
                ' Otherwise every feed becomes its own recipe, except that feeds with the same title are combined into one recipe'
            )
        )
        g.setChecked(True)
        l.addRow(g)

        self._replace_existing = r = QCheckBox(_('Replace existing recipes'))
        r.setToolTip(
            '<p>'
            + _(
                'If enabled, any existing recipes with the same titles as entries in the OPML file will be replaced.'
                ' Otherwise, new entries with modified titles will be created'
            )
        )
        r.setChecked(True)
        l.addRow(r)

        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept), bb.rejected.connect(self.reject)
        l.addRow(bb)

        self.recipes: tuple[Group, ...] = ()

    @property
    def articles_per_feed(self) -> int:
        return self._articles_per_feed.value()

    @property
    def oldest_article(self) -> int:
        return self._oldest_article.value()

    @property
    def replace_existing(self) -> bool:
        return self._replace_existing.isChecked()

    def choose_file(self) -> None:
        opml_files = choose_files(
            self,
            'opml-select-dialog',
            _('Select OPML file'),
            filters=[(_('OPML files'), ['opml'])],
            all_files=False,
            select_only_single_file=True,
        )
        if opml_files:
            self.path.setText(opml_files[0])

    def accept(self) -> None:
        path = str(self.path.text())
        if not path:
            error_dialog(self, _('Path not specified'), _('You must specify the path to the OPML file to import'), show=True)
            return
        with open(path, 'rb') as f:
            raw = f.read()
        self.recipes = tuple(import_opml(raw, self.preserve_groups.isChecked()))
        if len(self.recipes) == 0:
            error_dialog(self, _('No feeds found'), _('No importable RSS feeds found in the OPML file'), show=True)
            return

        QDialog.accept(self)


if __name__ == '__main__':
    import sys

    with open(sys.argv[-1], 'rb') as f:
        raw = f.read()
    for group in import_opml(raw):
        print(group.title)
        for title, url in group.feeds:
            print(f'\t{title} - {url}')
        print()
