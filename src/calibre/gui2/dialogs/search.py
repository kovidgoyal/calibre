# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import copy
import re
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.dialogs.template_line_editor import TemplateLineEditor

from qt.core import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSize,
    QSpinBox,
    Qt,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from calibre import strftime
from calibre.gui2 import gprefs
from calibre.gui2.complete2 import EditWithComplete
from calibre.library.caches import CONTAINS_MATCH, EQUALS_MATCH, REGEXP_MATCH
from calibre.startup import connect_lambda
from calibre.utils.config import tweaks
from calibre.utils.date import now
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, localize_user_manual_link
from calibre.utils.search_query_parser import escape_search_value

box_values = {}
last_matchkind = CONTAINS_MATCH


# UI {{{
def init_dateop(cb: QComboBox) -> None:
    for op, desc in [
        ('=', _('equal to')),
        ('<', _('before')),
        ('>', _('after')),
        ('<=', _('before or equal to')),
        ('>=', _('after or equal to')),
        ('s', _('is set')),
        ('u', _('is unset')),
    ]:
        cb.addItem(desc, op)


def current_dateop(cb: QComboBox) -> str:
    return str(cb.itemData(cb.currentIndex()) or '')


def create_msg_label(self: SearchDialog) -> QFrame:
    self.frame = f = QFrame(self)
    f.setFrameShape(QFrame.Shape.StyledPanel)
    f.setFrameShadow(QFrame.Shadow.Raised)
    l = QVBoxLayout(f)
    la = QLabel(
        _(
            '<p>You can also perform other kinds of advanced searches, for example checking'
            ' for books that have no covers, combining multiple search expression using Boolean'
            ' operators and so on. See <a href="%s">The search interface</a> for more information.'
        )
        % localize_user_manual_link('https://manual.calibre-ebook.com/gui.html#the-search-interface')
    )
    la.setMinimumSize(QSize(150, 0))
    la.setWordWrap(True)
    la.setOpenExternalLinks(True)
    l.addWidget(la)
    return f


def parse_template_search(text: str) -> tuple[str, str, str] | None:
    """Return the template, the comparison type and the value if text is a
    single template search, otherwise None."""
    text = text.strip()
    if m := re.fullmatch(r'template:"""((?:(?!""").)*)"""', text, flags=re.DOTALL):
        expr = m.group(1)
    elif m := re.fullmatch(r'template:"((?:[^"\\]|\\.)*)"', text, flags=re.DOTALL):
        expr = re.sub(r'\\(.)', r'\1', m.group(1), flags=re.DOTALL)
    else:
        return None
    parts = re.split(r'#@#:([tdnb]):', expr, flags=re.IGNORECASE)
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def create_match_kind(self: SearchDialog) -> QHBoxLayout:
    self.cmk_label = la = QLabel(_('What &kind of match to use:'))
    self.matchkind = m = QComboBox(self)
    la.setBuddy(m)
    m.addItems([
        _('Contains: the word or phrase matches anywhere in the metadata field'),
        _('Equals: the word or phrase must match the entire metadata field'),
        _('Regular expression: the expression must match anywhere in the metadata field'),
        _("Character variant: 'contains' with accents ignored and punctuation significant"),
    ])
    l = QHBoxLayout()
    l.addWidget(la), l.addWidget(m)
    return l


def create_button_box(self: SearchDialog) -> QDialogButtonBox:
    self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    self.clear_button = bb.addButton(_('&Clear'), QDialogButtonBox.ButtonRole.ResetRole)
    assert self.clear_button is not None
    self.clear_button.clicked.connect(self.clear_button_pushed)
    bb.accepted.connect(self.accept)
    bb.rejected.connect(self.reject)
    return bb


def create_adv_tab(self: SearchDialog) -> None:
    self.adv_tab = w = QWidget(self.tab_widget)
    self.tab_widget.addTab(w, _('A&dvanced search'))

    g1 = QGroupBox(_('Find entries that have...'), w)
    g2 = QGroupBox(_("But don't show entries that have..."), w)
    l = QVBoxLayout(w)
    l.addWidget(g1), l.addWidget(g2), l.addStretch(10)

    l = QFormLayout(g1)
    l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    for key, text in (
        ('all', _('A&ll these words:')),
        ('phrase', _('&This exact phrase:')),
        ('any', _('O&ne or more of these words:')),
    ):
        le = QLineEdit(w)
        le.setClearButtonEnabled(True)
        setattr(self, key, le)
        l.addRow(text, le)

    l = QFormLayout(g2)
    l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    self.none = le = QLineEdit(w)
    le.setClearButtonEnabled(True)
    l.addRow(_('Any of these &unwanted words:'), le)


def create_simple_tab(self: SearchDialog, db: LibraryDatabase) -> None:
    self.simple_tab = w = QWidget(self.tab_widget)
    self.tab_widget.addTab(w, _('Titl&e/author/series...'))

    l = QFormLayout(w)
    l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

    self.title_box = le = QLineEdit(w)
    le.setClearButtonEnabled(True)
    le.setObjectName('title_box')
    le.setPlaceholderText(_('The title to search for'))
    l.addRow(_('&Title:'), le)

    self.authors_box = le = EditWithComplete(self)
    authors_le = le.lineEdit()
    assert authors_le is not None
    authors_le.setPlaceholderText(_('The author to search for'))
    le.setObjectName('authors_box')
    le.setEditText('')
    le.set_separator('&')
    le.set_space_before_sep(True)
    le.set_add_separator(tweaks['authors_completer_append_separator'])
    le.update_items_cache(db.new_api.all_field_names('authors'))
    l.addRow(_('&Author:'), le)

    self.series_box = le = EditWithComplete(self)
    series_le = le.lineEdit()
    assert series_le is not None
    series_le.setPlaceholderText(_('The series to search for'))
    le.setObjectName('series_box')
    le.set_separator(None)
    le.update_items_cache(db.new_api.all_field_names('series'))
    le.show_initial_value('')
    l.addRow(_('&Series:'), le)

    self.tags_box = le = EditWithComplete(self)
    le.setObjectName('tags_box')
    tags_le = le.lineEdit()
    assert tags_le is not None
    tags_le.setPlaceholderText(_('The tags to search for'))
    self.tags_box.update_items_cache(db.new_api.all_field_names('tags'))
    l.addRow(_('Ta&gs:'), le)

    searchables = sorted(db.field_metadata.searchable_fields(), key=lambda x: sort_key(x if x[0] != '#' else x[1:]))
    self.general_combo = QComboBox(w)
    self.general_combo.addItems(searchables)
    self.box_last_values = copy.deepcopy(box_values)
    self.general_box = le = QLineEdit(self)
    le.setClearButtonEnabled(True)
    le.setObjectName('general_box')
    l.addRow(self.general_combo, le)
    if self.box_last_values:
        for k, v in self.box_last_values.items():
            if k == 'general_index':
                continue
            getattr(self, k).setText(v)
        self.general_combo.setCurrentIndex(self.general_combo.findText(self.box_last_values['general_index']))


def toggle_date_conditions_visibility(self: SearchDialog) -> None:
    dcl = self.date_condition_layouts
    op = current_dateop(self.dateop_date)
    visible = op not in 'su'
    for l in dcl:
        for i in range(l.count()):
            x = l.itemAt(i)
            w = x.widget()
            if w is not None:
                w.setVisible(visible)


def create_date_tab(self: SearchDialog, db: LibraryDatabase) -> None:
    self.date_tab = w = QWidget(self.tab_widget)
    self.date_condition_layouts = dcl = []
    self.tab_widget.addTab(w, _('&Date search'))
    l = QVBoxLayout(w)

    def a[W: QWidget](widget: W) -> W:
        h.addWidget(widget)
        return widget

    def add[W: QWidget](text: str, widget: W) -> W:
        la = QLabel(text)
        h.addWidget(la), h.addWidget(widget)
        la.setBuddy(widget)
        return widget

    h = QHBoxLayout()
    l.addLayout(h)
    self.date_field = df = add(_('&Search the'), QComboBox(w))
    vals = [
        ((v['search_terms'] or [k])[0], v['name'] or k)
        for k, v in db.field_metadata.iter_items()
        if v.get('datatype', None) == 'datetime' or (v.get('datatype', None) == 'composite' and v.get('display', {}).get('composite_sort', None) == 'date')
    ]
    for k, v in sorted(vals, key=lambda k_v: sort_key(k_v[1])):
        df.addItem(v, k)
    h.addWidget(df)
    self.dateop_date = dd = add(_('date column for books whose &date is '), QComboBox(w))
    init_dateop(dd)
    connect_lambda(dd.currentIndexChanged, self, toggle_date_conditions_visibility)
    la3 = QLabel('...')
    h.addWidget(la3)
    h.addStretch(10)

    h = QHBoxLayout()
    dcl.append(h)
    l.addLayout(h)
    self.sel_date = a(QRadioButton(_('&year'), w))
    self.date_year = dy = a(QSpinBox(w))
    dy.setRange(102, 10000)
    dy.setValue(now().year)
    self.date_month = dm = add(_('mo&nth'), QComboBox(w))
    for val, text in [(0, '')] + [(i, strftime('%B', date(2010, i, 1).timetuple())) for i in range(1, 13)]:
        dm.addItem(text, val)
    self.date_day = dd = add(_('&day'), QSpinBox(w))
    dd.setRange(0, 31)
    dd.setSpecialValueText(' \xa0')
    h.addStretch(10)

    h = QHBoxLayout()
    dcl.append(h)
    l.addLayout(h)
    self.sel_daysago = a(QRadioButton('', w))
    self.date_daysago = da = a(QSpinBox(w))
    da.setRange(0, 9999999)
    self.date_ago_type = dt = a(QComboBox(w))
    dt.addItems([_('days'), _('weeks'), _('months'), _('years')])
    a(QLabel(' ' + _('ago')))
    h.addStretch(10)

    h = QHBoxLayout()
    l.addLayout(h)
    dcl.append(h)
    self.sel_human = a(QRadioButton('', w))
    self.date_human = dh = a(QComboBox(w))
    for val, text in [
        ('today', _('Today')),
        ('yesterday', _('Yesterday')),
        ('thismonth', _('This month')),
        ('lastmonth', _('Last month')),
        ('thisyear', _('This year')),
        ('lastyear', _('Last year')),
    ]:
        dh.addItem(text, val)
    connect_lambda(self.date_year.valueChanged, self, lambda self: self.sel_date.setChecked(True))
    connect_lambda(self.date_month.currentIndexChanged, self, lambda self: self.sel_date.setChecked(True))
    connect_lambda(self.date_day.valueChanged, self, lambda self: self.sel_date.setChecked(True))
    connect_lambda(self.date_daysago.valueChanged, self, lambda self: self.sel_daysago.setChecked(True))
    connect_lambda(self.date_human.currentIndexChanged, self, lambda self: self.sel_human.setChecked(True))
    self.sel_date.setChecked(True)
    h.addStretch(10)

    l.addStretch(10)
    toggle_date_conditions_visibility(self)


def create_template_tab(self: SearchDialog) -> None:
    self.simple_tab = w = QWidget(self.tab_widget)
    self.tab_widget.addTab(w, _('&Template search'))

    l = QFormLayout(w)
    l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

    self.template_value_box = le = QLineEdit(w)
    le.setClearButtonEnabled(True)
    le.setObjectName('template_value_box')
    le.setPlaceholderText(_('The value to search for'))
    le.setToolTip(
        '<p>'
        + _(
            "You can use the search specifications described "
            "in the calibre documentation. For example, with Number "
            "comparisons you can use the relational operators like '>=' etc. "
            "With Text comparisons you can use contains (T), exact (=T), "
            "or regular expression matches (~T), where T is your text. "
            "With Date you can use 'today', 'yesterday', etc. When checking for "
            "Set use 'true' or 'yes'. When checking for Not set use 'false' "
            "or 'no'"
        )
        + '</p>'
    )
    l.addRow(_('Template &value:'), le)

    self.template_test_type_box = le = QComboBox(w)
    le.setObjectName('template_test_type_box')
    for op, desc in [('t', _('Text')), ('d', _('Date')), ('n', _('Number')), ('b', _('Set/Not set'))]:
        le.addItem(desc, op)
    le.setToolTip(_('How the template result will be compared to the value'))
    l.addRow(_('C&omparison type:'), le)

    from calibre.gui2.dialogs.template_line_editor import TemplateLineEditor

    self.template_program_box = le = TemplateLineEditor(self.tab_widget)
    le.setObjectName('template_program_box')
    le.setPlaceholderText(_('The template that generates the value'))
    le.setToolTip(
        '<p>'
        + _(
            'Right click to open a template editor. <br>'
            'Technical note: the set of book ids to be checked by this '
            'search term is passed to the template in the global variables '
            'dictionary with the key "{0}". After AND these are the books '
            'matched by the previous search terms, after OR the books not '
            'matched by them. You can use the set to limit any work the '
            'template does, possibly improving performance.'
        ).format('_candidates')
        + '</p>'
    )
    lo = QHBoxLayout()
    lo.addWidget(le)
    self.edit_template_button = tb = QToolButton()
    tb.setIcon(QIcon.ic('edit_input.png'))
    tb.setToolTip(_('Open template editor'))
    lo.addWidget(tb)
    self.template_layout_label = tll = QLabel(_('&Template:'))
    tll.setBuddy(le)
    l.addRow(tll, lo)

    self.copy_current_template_search_button = le = QPushButton(_('&Copy the current search into the boxes'))
    le.setObjectName('copy_current_template_search_button')
    le.setToolTip(_('Use this button to retrieve and edit the current search'))
    l.addRow('', le)


def setup_ui(self: SearchDialog, db: LibraryDatabase) -> None:
    self.setWindowTitle(_('Advanced search'))
    self.setWindowIcon(QIcon.ic('search.png'))
    self.l = l = QVBoxLayout(self)
    self.h = h = QHBoxLayout()
    self.v = v = QVBoxLayout()
    l.addLayout(h)
    h.addLayout(v)
    h.addWidget(create_msg_label(self))
    l.addWidget(create_button_box(self))
    v.addLayout(create_match_kind(self))
    self.tab_widget = tw = QTabWidget(self)
    v.addWidget(tw)
    create_adv_tab(self)
    create_simple_tab(self, db)
    create_date_tab(self, db)
    create_template_tab(self)


# }}}


class SearchDialog(QDialog):
    mc: str = ''
    l: QVBoxLayout
    h: QHBoxLayout
    v: QVBoxLayout
    frame: QFrame
    cmk_label: QLabel
    bb: QDialogButtonBox
    clear_button: QPushButton | None
    adv_tab: QWidget
    simple_tab: QWidget
    template_layout_label: QLabel
    tab_widget: QTabWidget
    matchkind: QComboBox
    template_program_box: TemplateLineEditor
    template_value_box: QLineEdit
    template_test_type_box: QComboBox
    current_template_search: tuple[str, str, str] | None
    copy_current_template_search_button: QPushButton
    edit_template_button: QToolButton
    date_tab: QWidget
    date_condition_layouts: list
    sel_date: QRadioButton
    date_year: QSpinBox
    date_month: QComboBox
    date_day: QSpinBox
    sel_daysago: QRadioButton
    date_daysago: QSpinBox
    date_ago_type: QComboBox
    date_field: QComboBox
    dateop_date: QComboBox
    sel_human: QRadioButton
    date_human: QComboBox
    title_box: QLineEdit
    authors_box: EditWithComplete
    series_box: EditWithComplete
    tags_box: EditWithComplete
    general_box: QLineEdit
    general_combo: QComboBox
    box_last_values: dict[str, str]
    all: QLineEdit
    phrase: QLineEdit
    any: QLineEdit
    none: QLineEdit

    def __init__(self, parent: QWidget | None, db: LibraryDatabase) -> None:
        QDialog.__init__(self, parent)
        setup_ui(self, db)

        # Get metadata of some of the selected books to give to the template
        # dialog to help test the template
        from calibre.gui2.ui import get_gui

        view = get_gui(fail_if_absent=True).library_view
        rows = view.selectionModel().selectedRows()[0:10]  # Maximum of 10 books
        mi = [db.new_api.get_proxy_metadata(db.data.index_to_id(x.row())) for x in rows]
        self.template_program_box.set_mi(mi)

        current_tab = gprefs.get('advanced search dialog current tab', 0)
        self.tab_widget.setCurrentIndex(current_tab)
        if current_tab == 1:
            self.matchkind.setCurrentIndex(last_matchkind)
            focused_field = gprefs.get('advanced_search_simple_tab_focused_field', 'title_box')
            w = getattr(self, focused_field, None)
            if w is not None:
                w.setFocus(Qt.FocusReason.OtherFocusReason)
        elif current_tab == 3:
            self.template_program_box.setText(gprefs.get('advanced_search_template_tab_program_field', ''))
            self.template_value_box.setText(gprefs.get('advanced_search_template_tab_value_field', ''))
            self.template_test_type_box.setCurrentIndex(int(gprefs.get('advanced_search_template_tab_test_field', '0')))
        self.current_template_search = parse_template_search(get_gui(fail_if_absent=True).search.current_text)
        b = self.copy_current_template_search_button
        b.setEnabled(self.current_template_search is not None)
        if self.current_template_search is None:
            b.setToolTip(
                b.toolTip()
                + '. '
                + _(
                    'Only available when the current search is a single template search.'
                    ' Searches that combine a template search with other searches can be edited in the search bar.'
                )
            )
        self.copy_current_template_search_button.clicked.connect(self.retrieve_template_search)
        self.edit_template_button.clicked.connect(self.open_template_program_box_editor)
        self.resize(self.sizeHint())

    def open_template_program_box_editor(self) -> None:
        self.template_program_box.open_editor()

    def retrieve_template_search(self) -> None:
        if self.current_template_search is None:
            return
        template, sep, query = self.current_template_search
        self.template_value_box.setText(query)
        cb = self.template_test_type_box
        for idx in range(cb.count()):
            if sep == str(cb.itemData(idx)):
                cb.setCurrentIndex(idx)
                break
        self.template_program_box.setText(template)

    def save_state(self) -> None:
        gprefs['advanced search dialog current tab'] = self.tab_widget.currentIndex()
        if self.tab_widget.currentIndex() == 1:
            fw = self.tab_widget.focusWidget()
            if fw:
                gprefs.set('advanced_search_simple_tab_focused_field', fw.objectName())
        elif self.tab_widget.currentIndex() == 3:
            gprefs.set('advanced_search_template_tab_program_field', str(self.template_program_box.text()))
            gprefs.set('advanced_search_template_tab_value_field', str(self.template_value_box.text()))
            gprefs.set('advanced_search_template_tab_test_field', str(self.template_test_type_box.currentIndex()))

    def accept(self) -> None:
        self.save_state()
        return QDialog.accept(self)

    def reject(self) -> None:
        self.save_state()
        return QDialog.reject(self)

    def clear_button_pushed(self) -> None:
        w = self.tab_widget.currentWidget()
        assert w is not None
        for c in w.findChildren(QComboBox):
            c.setCurrentIndex(0)
        if w is self.date_tab:
            for c in w.findChildren(QSpinBox):
                c.setValue(c.minimum())
            self.sel_date.setChecked(True)
            self.date_year.setValue(now().year)
        else:
            for c in w.findChildren(QLineEdit):
                c.setText('')
            for c in w.findChildren(EditWithComplete):
                c.setText('')

    def tokens(self, raw: str) -> list[str]:
        phrases = re.findall(r'\s*".*?"\s*', raw)
        for f in phrases:
            raw = raw.replace(f, ' ')
        phrases = [t.strip('" ') for t in phrases]
        return ['"' + self.mc + t + '"' for t in phrases + [r.strip() for r in raw.split()]]

    def search_string(self) -> str:
        i = self.tab_widget.currentIndex()
        return (self.adv_search_string, self.box_search_string, self.date_search_string, self.template_search_string)[i]()

    def template_search_string(self) -> str:
        template = str(self.template_program_box.text())
        value = str(self.template_value_box.text())
        cb = self.template_test_type_box
        op = str(cb.itemData(cb.currentIndex()))
        l = f'{template}#@#:{op}:{value}'
        # Use docstring quoting (super-quoting) to avoid problems with escaping
        return 'template:"""' + l + '"""'

    def date_search_string(self) -> str:
        field = str(self.date_field.itemData(self.date_field.currentIndex()) or '')
        op = current_dateop(self.dateop_date)
        if op in 'su':
            return f'{field}:{"true" if op == "s" else "false"}'
        prefix = f'{field}:{op}'
        if self.sel_date.isChecked():
            ans = f'{prefix}{self.date_year.value()}'
            m = self.date_month.itemData(self.date_month.currentIndex())
            if m > 0:
                ans += f'-{m}'
                d = self.date_day.value()
                if d > 0:
                    ans += f'-{d}'
            return ans
        if self.sel_daysago.isChecked():
            val = self.date_daysago.value()
            # Months and years use calendar months and years, like the Last month and Last year choices
            idx = self.date_ago_type.currentIndex()
            if idx == 2:
                return f'{prefix}{val}monthsago'
            if idx == 3:
                return f'{prefix}{val}yearsago'
            val *= 7 if idx == 1 else 1
            return f'{prefix}{val}daysago'
        return '{}{}'.format(prefix, str(self.date_human.itemData(self.date_human.currentIndex()) or ''))

    def adv_search_string(self) -> str:
        mk = self.matchkind.currentIndex()
        if mk == CONTAINS_MATCH:
            self.mc = ''
        elif mk == EQUALS_MATCH:
            self.mc = '='
        elif mk == REGEXP_MATCH:
            self.mc = '~'
        else:
            self.mc = '^'
        all, any, phrase, none = (str(x.text()) for x in (self.all, self.any, self.phrase, self.none))
        all, any, none = map(self.tokens, (all, any, none))
        phrase = phrase.strip()
        all = ' and '.join(all)
        any = ' or '.join(any)
        none = ' and not '.join(none)
        ans = ''
        if phrase:
            ans += f'"{self.mc}{escape_search_value(phrase)}"'
        if all:
            ans += (' and ' if ans else '') + all
        if none:
            ans += (' and not ' if ans else 'not ') + none
        if any:
            if ans:
                ans += ' and (' + any + ')'
            else:
                ans = any
        return ans

    def box_search_string(self) -> str:
        mk = self.matchkind.currentIndex()
        if mk == CONTAINS_MATCH:
            self.mc = ''
        elif mk == EQUALS_MATCH:
            self.mc = '='
        elif mk == REGEXP_MATCH:
            self.mc = '~'
        else:
            self.mc = '^'

        ans = []
        self.box_last_values = {}
        title = str(self.title_box.text()).strip()
        self.box_last_values['title_box'] = title
        if title:
            ans.append('title:"' + self.mc + escape_search_value(title) + '"')
        author = str(self.authors_box.text()).strip()
        self.box_last_values['authors_box'] = author
        if author:
            ans.append('author:"' + self.mc + escape_search_value(author) + '"')
        series = str(self.series_box.text()).strip()
        self.box_last_values['series_box'] = series
        if series:
            ans.append('series:"' + self.mc + escape_search_value(series) + '"')

        tags = str(self.tags_box.text())
        self.box_last_values['tags_box'] = tags
        tags = [t.strip() for t in tags.split(',') if t.strip()]
        if tags:
            tags = ['tags:"' + self.mc + escape_search_value(t) + '"' for t in tags]
            ans.append('(' + ' or '.join(tags) + ')')
        general = str(self.general_box.text())
        self.box_last_values['general_box'] = general
        general_index = str(self.general_combo.currentText())
        self.box_last_values['general_index'] = general_index
        global box_values
        global last_matchkind
        box_values = copy.deepcopy(self.box_last_values)
        last_matchkind = mk
        if general:
            ans.append(str(self.general_combo.currentText()) + ':"' + self.mc + escape_search_value(general) + '"')
        if ans:
            return ' and '.join(ans)
        return ''


if __name__ == '__main__':
    from calibre.library import db

    db = db()
    from calibre.gui2 import Application

    app = Application([])
    d = SearchDialog(None, db)
    d.exec()

    print(d.search_string())
