#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Keep track of confirmation prompts the user has chosen not to see again and
allow them to be re-enabled individually.

calibre has several ways of remembering that a prompt should not be shown
again, see the PromptKind enum. Each prompt is stored in a config store
belonging to a program (calibre, the viewer or the editor). When a prompt is
disabled, a human readable description of it is saved alongside the disabled
flag, in the same store, so that it can be presented to the user later.
"""

import os
import shutil
import tempfile
import unittest
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, cast

from qt.core import QDialogButtonBox, QHBoxLayout, QIcon, QLabel, QPushButton, QSize, Qt, QTreeWidget, QTreeWidgetItem, QVBoxLayout

from calibre import confirm_config_name, prepare_string_for_xml
from calibre.gui2.widgets2 import Dialog
from calibre.utils.config import DynamicConfig, XMLConfig
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from qt.core import QWidget

ConfigStore = DynamicConfig | XMLConfig
DESCRIPTIONS_KEY = 'disabled_confirmation_descriptions'
QUESTIONS_KEY = 'questions_to_auto_skip'
DIFF_PREFIX = 'skip_ask_to_show_current_diff_for_'
AGAIN_SUFFIX = confirm_config_name('')
MAX_MESSAGE_LENGTH = 1000


class PromptKind(Enum):
    # confirm() from confirm_delete.py: '<name>_again' is False when disabled
    again = 'again'
    # question_dialog(): name is present in the questions_to_auto_skip list
    question = 'question'
    # Edit book's ask_to_show_current_diff(): '<prefix><name>' is True when disabled
    diff = 'diff'


def description_key(kind: PromptKind, name: str) -> str:
    if kind is PromptKind.again:
        return confirm_config_name(name)
    if kind is PromptKind.diff:
        return DIFF_PREFIX + name
    return 'question:' + name


BLOCK_TAGS = frozenset('br p div li ul ol table tr td th h1 h2 h3 h4 h5 h6 blockquote pre hr'.split())


def html_to_plain_text(msg: str) -> str:
    if '<' in msg or '&' in msg:
        from lxml import etree

        from calibre.utils.xml_parse import fragment_fromstring

        root = fragment_fromstring('<div>' + msg + '</div>')
        for elem in root.iter():
            if isinstance(elem.tag, str) and elem.tag.lower() in BLOCK_TAGS:
                elem.tail = ' ' + (elem.tail or '')
        msg = etree.tostring(root, method='text', encoding='unicode')
    return ' '.join(msg.split())


def _descriptions(store: ConfigStore) -> dict[str, dict[str, str]]:
    raw = store.get(DESCRIPTIONS_KEY)
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): {'title': str(v.get('title') or ''), 'message': str(v.get('message') or '')}
        for k, v in cast('dict[object, object]', raw).items()
        if isinstance(v, dict)
    }


def remember_disabled_confirmation(store: ConfigStore, kind: PromptKind, name: str, title: str, message: str) -> None:
    """Save a human readable description of a prompt that has just been
    disabled. message may be HTML or plain text."""
    try:
        plain = html_to_plain_text(message)
    except Exception:
        import traceback

        traceback.print_exc()
        plain = message
    if len(plain) > MAX_MESSAGE_LENGTH:
        plain = plain[: MAX_MESSAGE_LENGTH - 1] + '…'
    d = _descriptions(store)
    d[description_key(kind, name)] = {'title': ' '.join(title.split()), 'message': plain}
    store[DESCRIPTIONS_KEY] = d


def forget_disabled_confirmation(store: ConfigStore, kind: PromptKind, name: str) -> None:
    d = _descriptions(store)
    if d.pop(description_key(kind, name), None) is not None:
        store[DESCRIPTIONS_KEY] = d


def humanize_name(name: str) -> str:
    "Make an internal prompt name presentable, used for prompts disabled before descriptions were recorded"
    words = name.replace('-', ' ').replace('_', ' ').split()
    return ' '.join(words).capitalize() or name


@dataclass(frozen=True)
class ConfirmationSource:
    label: str
    store: ConfigStore
    has_again: bool = True
    has_questions: bool = False
    has_diffs: bool = False


@dataclass(frozen=True)
class DisabledConfirmation:
    source: ConfirmationSource
    kind: PromptKind
    name: str
    title: str
    message: str

    @property
    def display_title(self) -> str:
        return self.title or humanize_name(self.name)


def _question_names(store: ConfigStore) -> list[str]:
    raw = store.get(QUESTIONS_KEY)
    if not isinstance(raw, (list, tuple)):
        return []
    return [x for x in cast('Sequence[object]', raw) if isinstance(x, str)]


def disabled_confirmations(source: ConfirmationSource) -> list[DisabledConfirmation]:
    store = source.store
    found: list[tuple[PromptKind, str]] = []
    for key in tuple(store.keys()):
        if not isinstance(key, str):
            continue
        if source.has_again and key.endswith(AGAIN_SUFFIX) and store.get(key) is False:
            found.append((PromptKind.again, key[: -len(AGAIN_SUFFIX)]))
        elif source.has_diffs and key.startswith(DIFF_PREFIX) and store.get(key) is True:
            found.append((PromptKind.diff, key[len(DIFF_PREFIX) :]))
    if source.has_questions:
        found.extend((PromptKind.question, name) for name in _question_names(store))
    descriptions = _descriptions(store)
    ans = []
    for kind, name in found:
        desc = descriptions.get(description_key(kind, name), {})
        ans.append(DisabledConfirmation(source, kind, name, desc.get('title', ''), desc.get('message', '')))
    ans.sort(key=lambda x: x.display_title.lower())
    return ans


def reenable_confirmations(entries: Iterable[DisabledConfirmation]) -> int:
    "Re-enable the specified prompts, returns the number re-enabled"
    count = 0
    questions_to_remove: dict[int, tuple[ConfirmationSource, set[str]]] = {}
    for e in entries:
        store = e.source.store
        if e.kind is PromptKind.question:
            questions_to_remove.setdefault(id(store), (e.source, set()))[1].add(e.name)
            continue
        key = description_key(e.kind, e.name)
        if e.kind is PromptKind.again:
            if store.get(key) is False:
                # DynamicConfig does not commit on delete, so set rather than delete
                store[key] = True
                count += 1
        elif store.get(key):
            store[key] = False
            count += 1
        forget_disabled_confirmation(store, e.kind, e.name)
    for source, names in questions_to_remove.values():
        current = _question_names(source.store)
        remaining = [x for x in current if x not in names]
        if len(remaining) != len(current):
            count += len(current) - len(remaining)
            source.store[QUESTIONS_KEY] = remaining
        for name in names:
            forget_disabled_confirmation(source.store, PromptKind.question, name)
    return count


def calibre_sources() -> list[ConfirmationSource]:
    "The confirmation stores for all calibre programs, for use from the main calibre GUI"
    from calibre.gui2 import dynamic, gprefs
    from calibre.gui2.tweak_book import tprefs
    from calibre.gui2.viewer.config import vprefs

    # The viewer and editor run in their own processes, make sure we see
    # their latest state
    vprefs.refresh()
    tprefs.refresh()
    return [
        ConfirmationSource('calibre', dynamic),
        ConfirmationSource('calibre', gprefs, has_again=False, has_questions=True),
        ConfirmationSource(_('E-book viewer'), vprefs),
        ConfirmationSource(_('Edit book'), tprefs, has_questions=True, has_diffs=True),
    ]


def editor_sources() -> list[ConfirmationSource]:
    "The confirmation stores used by the Edit book program"
    from calibre.gui2.tweak_book import tprefs

    return [ConfirmationSource(_('Edit book'), tprefs, has_questions=True, has_diffs=True)]


class ManageDisabledConfirmations(Dialog):
    def __init__(self, sources: Sequence[ConfirmationSource], parent: QWidget | None = None) -> None:
        self.entries: list[DisabledConfirmation] = []
        seen: set[tuple[int, PromptKind, str]] = set()
        for source in sources:
            for e in disabled_confirmations(source):
                k = id(source.store), e.kind, e.name
                if k not in seen:
                    seen.add(k)
                    self.entries.append(e)
        labels = list(dict.fromkeys(s.label for s in sources))
        self.entries.sort(key=lambda e: (labels.index(e.source.label), e.display_title.lower()))
        self.num_reenabled = 0
        Dialog.__init__(self, _('Manage disabled confirmations'), 'manage-disabled-confirmations', parent=parent)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.la = la = QLabel(self)
        la.setWordWrap(True)
        l.addWidget(la)
        self.tree = t = QTreeWidget(self)
        t.setColumnCount(2)
        t.setHeaderLabels([_('Prompt'), _('Message')])
        t.setRootIsDecorated(True)
        t.setUniformRowHeights(True)
        t.itemChanged.connect(self.item_changed)
        l.addWidget(t)

        groups: dict[str, QTreeWidgetItem] = {}
        for i, e in enumerate(self.entries):
            group = groups.get(e.source.label)
            if group is None:
                group = groups[e.source.label] = QTreeWidgetItem(t, [e.source.label])
                group.setFlags(Qt.ItemFlag.ItemIsEnabled)
                f = group.font(0)
                f.setBold(True)
                group.setFont(0, f)
            item = QTreeWidgetItem(group, [e.display_title, e.message])
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
            item.setCheckState(0, Qt.CheckState.Unchecked)
            item.setData(0, Qt.ItemDataRole.UserRole, i)
            tooltip = e.message or _('No description is available for this prompt, it was disabled with an older version of calibre')
            tooltip = '<p>' + prepare_string_for_xml(tooltip)
            item.setToolTip(0, tooltip), item.setToolTip(1, tooltip)
        t.expandAll()
        t.resizeColumnToContents(0)
        t.setColumnWidth(0, min(t.columnWidth(0), 350))

        h = QHBoxLayout()
        self.check_all_button = b = QPushButton(_('&Check all'), self)
        b.clicked.connect(lambda: self.set_all_checked(True))
        h.addWidget(b)
        self.uncheck_all_button = b = QPushButton(_('&Uncheck all'), self)
        b.clicked.connect(lambda: self.set_all_checked(False))
        h.addWidget(b)
        h.addStretch(10)
        h.addWidget(self.bb)
        l.addLayout(h)
        ok = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        assert ok is not None
        ok.setText(_('&Re-enable checked'))
        ok.setIcon(QIcon.ic('ok.png'))

        if self.entries:
            intro = _(
                'The confirmation prompts below have been disabled. Check the ones you want to see again and click'
                ' "Re-enable checked". Hover over a prompt to see its full message.'
            )
            warning = _('Close all running instances of the calibre E-book viewer and Edit book programs first, otherwise they may undo the changes made here.')
            la.setText(f'<p>{prepare_string_for_xml(intro)}</p><p><b>{prepare_string_for_xml(warning)}</b></p>')
        else:
            la.setText(_('There are no disabled confirmation prompts.'))
            t.setVisible(False)
            self.check_all_button.setVisible(False)
            self.uncheck_all_button.setVisible(False)
        self.item_changed()

    def sizeHint(self) -> QSize:
        return QSize(800, 500)

    def leaf_items(self) -> Iterable[QTreeWidgetItem]:
        root = self.tree.invisibleRootItem()
        assert root is not None
        for i in range(root.childCount()):
            group = root.child(i)
            assert group is not None
            for j in range(group.childCount()):
                item = group.child(j)
                assert item is not None
                yield item

    def set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for item in self.leaf_items():
            item.setCheckState(0, state)

    @property
    def checked_entries(self) -> list[DisabledConfirmation]:
        ans = []
        for item in self.leaf_items():
            if item.checkState(0) == Qt.CheckState.Checked:
                ans.append(self.entries[int(item.data(0, Qt.ItemDataRole.UserRole))])
        return ans

    def item_changed(self, *args: object) -> None:
        ok = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        assert ok is not None
        ok.setEnabled(bool(self.checked_entries))

    def accept(self) -> None:
        self.num_reenabled = reenable_confirmations(self.checked_entries)
        super().accept()


def manage_disabled_confirmations(sources: Sequence[ConfirmationSource], parent: QWidget | None = None) -> int:
    """Show the dialog to manage disabled confirmations, returns the number of
    prompts that were re-enabled"""
    d = ManageDisabledConfirmations(sources, parent)
    d.exec()
    return d.num_reenabled


def reenabled_message(count: int) -> str:
    return ngettext('One confirmation prompt was re-enabled', '{} confirmation prompts were re-enabled', count).format(count)


class TestDisabledConfirmations(unittest.TestCase):
    def setUp(self) -> None:
        self.tdir = tempfile.mkdtemp()
        self.dynamic = DynamicConfig('')  # an empty name means it is never written to disk
        self.store = XMLConfig('test', base_path=self.tdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tdir, ignore_errors=True)

    def test_disabled_confirmations(self) -> None:
        dyn = ConfirmationSource('a', self.dynamic)
        js = ConfirmationSource('b', self.store, has_questions=True, has_diffs=True)
        self.dynamic['delete_books_again'] = False
        self.dynamic['still_shown_again'] = True
        self.dynamic['old-prompt_again'] = False
        remember_disabled_confirmation(self.dynamic, PromptKind.again, 'delete_books', 'Delete  books?', 'Really <b>delete</b>\n books?')
        self.store['some_pref'] = False
        self.store[QUESTIONS_KEY] = ['q1', 'q2']
        remember_disabled_confirmation(self.store, PromptKind.question, 'q1', 'Question one', 'msg one')
        self.store[DIFF_PREFIX + 'polish'] = True
        self.store[DIFF_PREFIX + 'other'] = False

        d = disabled_confirmations(dyn)
        self.assertEqual(
            [(e.kind, e.name, e.display_title) for e in d],
            [(PromptKind.again, 'delete_books', 'Delete books?'), (PromptKind.again, 'old-prompt', 'Old prompt')],
        )
        self.assertEqual(d[0].message, 'Really delete books?')
        b = {(e.kind, e.name): e for e in disabled_confirmations(js)}
        self.assertEqual(set(b), {(PromptKind.question, 'q1'), (PromptKind.question, 'q2'), (PromptKind.diff, 'polish')})
        self.assertEqual(b[PromptKind.question, 'q1'].display_title, 'Question one')

        self.assertEqual(reenable_confirmations([d[0], b[PromptKind.question, 'q1'], b[PromptKind.diff, 'polish']]), 3)
        self.assertIs(self.dynamic['delete_books_again'], True)
        self.assertEqual(self.store[QUESTIONS_KEY], ['q2'])
        self.assertFalse(self.store[DIFF_PREFIX + 'polish'])
        self.assertEqual(_descriptions(self.dynamic), {})
        self.assertEqual(_descriptions(self.store), {})
        self.assertEqual([e.name for e in disabled_confirmations(dyn)], ['old-prompt'])
        self.assertEqual([e.name for e in disabled_confirmations(js)], ['q2'])
        # re-enabling something already enabled is a no-op
        self.assertEqual(reenable_confirmations([d[0]]), 0)

    def test_forget_and_truncate(self) -> None:
        remember_disabled_confirmation(self.store, PromptKind.again, 'x', 't', 'a' * (2 * MAX_MESSAGE_LENGTH))
        self.assertEqual(len(_descriptions(self.store)['x_again']['message']), MAX_MESSAGE_LENGTH)
        forget_disabled_confirmation(self.store, PromptKind.again, 'x')
        self.assertEqual(_descriptions(self.store), {})
        self.assertTrue(os.path.exists(self.store.file_path))
        # corrupt data must not cause errors
        self.store[DESCRIPTIONS_KEY] = ['garbage']
        self.store[QUESTIONS_KEY] = 'garbage'
        self.assertEqual(disabled_confirmations(ConfirmationSource('x', self.store, has_questions=True)), [])


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestDisabledConfirmations)


if __name__ == '__main__':
    from calibre.gui2 import Application

    app = Application([])
    print(manage_disabled_confirmations(calibre_sources()))
