#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING, cast

from lxml.html.builder import TABLE, TD, TR

from calibre.ebooks.docx.block_styles import Inherit, ParagraphStyle, binary_property, border_props, border_to_css, inherit, read_border
from calibre.ebooks.docx.block_styles import read_shd as rs
from calibre.ebooks.docx.char_styles import RunStyle

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from typing import Required, TypedDict

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.names import AttrGetter, DOCXNamespace, XPathFunc
    from calibre.ebooks.docx.styles import PageProperties, Styles

    class _TableStyles(TypedDict, total=False):
        table: Required[TableStyle]
        paragraph: ParagraphStyle
        run: RunStyle


# Read from XML {{{
read_shd = rs
edges = ('left', 'top', 'right', 'bottom')


def _read_width(elem: _Element, get: AttrGetter) -> str | Inherit:
    ans: str | Inherit = inherit
    try:
        w = int(get(elem, 'w:w', ''))
    except TypeError, ValueError:
        w = 0
    typ = get(elem, 'w:type', 'auto')
    if typ == 'nil':
        ans = '0'
    elif typ == 'auto':
        ans = 'auto'
    elif typ == 'dxa':
        ans = f'{w / 20:.3g}pt'
    elif typ == 'pct':
        ans = f'{w / 50:.3g}%'
    return ans


def read_width(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for tblW in XPath('./w:tblW')(parent):
        ans = _read_width(tblW, get)
    dest.width = ans


def read_cell_width(parent: _Element, dest: CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for tblW in XPath('./w:tcW')(parent):
        ans = _read_width(tblW, get)
    dest.width = ans


def read_padding(parent: _Element, dest: TableStyle | CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    tag = parent.tag
    assert isinstance(tag, str)  # parent is a w:tblPr or w:tcPr element
    name = 'tblCellMar' if tag.endswith('}tblPr') else 'tcMar'
    ans: dict[str, str | Inherit] = {x: inherit for x in edges}
    for mar in XPath(f'./w:{name}')(parent):
        for x in edges:
            for edge in XPath(f'./w:{x}')(mar):
                ans[x] = _read_width(edge, get)
    for x in edges:
        setattr(dest, f'cell_padding_{x}', ans[x])


def read_justification(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    left = right = inherit
    for jc in XPath('./w:jc[@w:val]')(parent):
        val = get(jc, 'w:val')
        if not val:
            continue
        if val == 'left':
            right = 'auto'
        elif val == 'right':
            left = 'auto'
        elif val == 'center':
            left = right = 'auto'
    dest.margin_left = left
    dest.margin_right = right


def read_spacing(parent: _Element, dest: TableStyle | RowStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for cs in XPath('./w:tblCellSpacing')(parent):
        ans = _read_width(cs, get)
    dest.spacing = ans


def read_float(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for x in XPath('./w:tblpPr')(parent):
        ans = {k.rpartition('}')[-1]: v for k, v in x.attrib.items()}
    dest.float = ans


def read_indent(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for cs in XPath('./w:tblInd')(parent):
        ans = _read_width(cs, get)
    dest.indent = ans


border_edges = ('left', 'top', 'right', 'bottom', 'insideH', 'insideV')


def read_borders(parent: _Element, dest: TableStyle | CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    tag = parent.tag
    assert isinstance(tag, str)  # parent is a w:tblPr or w:tcPr element
    name = 'tblBorders' if tag.endswith('}tblPr') else 'tcBorders'
    read_border(parent, dest, XPath, get, border_edges, name)


def read_height(parent: _Element, dest: RowStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for rh in XPath('./w:trHeight')(parent):
        rule = get(rh, 'w:hRule', 'auto')
        if rule in {'auto', 'atLeast', 'exact'}:
            val = get(rh, 'w:val')
            ans = (rule, val)
    dest.height = ans


def read_vertical_align(parent: _Element, dest: CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for va in XPath('./w:vAlign')(parent):
        val = get(va, 'w:val')
        ans = {'center': 'middle', 'top': 'top', 'bottom': 'bottom'}.get(val, 'middle')
    dest.vertical_align = ans


def read_col_span(parent: _Element, dest: CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans = inherit
    for gs in XPath('./w:gridSpan')(parent):
        try:
            ans = int(get(gs, 'w:val', ''))
        except TypeError, ValueError:
            continue
    dest.col_span = ans


def read_merge(parent: _Element, dest: CellStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    for x in ('hMerge', 'vMerge'):
        ans = inherit
        for m in XPath(f'./w:{x}')(parent):
            ans = get(m, 'w:val', 'continue')
        setattr(dest, x, ans)


def read_band_size(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    for x in ('Col', 'Row'):
        ans: int | Inherit = inherit
        for y in XPath(f'./w:tblStyle{x}BandSize')(parent):
            try:
                val = int(get(y, 'w:val', ''))
            except TypeError, ValueError:
                continue
            if val > 0:  # the band size is used as a divisor
                ans = val
        setattr(dest, f'{x.lower()}_band_size', ans)


# The bits of the hexadecimal w:val attribute of w:tblLook, newer documents use
# a separate attribute for each of them instead of, or as well as, w:val
table_look_flags = {'firstRow': 0x0020, 'lastRow': 0x0040, 'firstColumn': 0x0080, 'lastColumn': 0x0100, 'noHBand': 0x0200, 'noVBand': 0x0400}


def read_look(parent: _Element, dest: TableStyle, XPath: XPathFunc, get: AttrGetter) -> None:
    ans: int | Inherit = inherit
    for x in XPath('./w:tblLook')(parent):
        try:
            ans = int(get(x, 'w:val', ''), 16)
        except ValueError, TypeError:
            ans = 0
        for name, bit in table_look_flags.items():
            val = get(x, f'w:{name}')
            if val is not None:
                ans = ans | bit if val in {'on', '1', 'true'} else ans & ~bit
    dest.look = ans


# }}}


def clone[T: (ParagraphStyle, RunStyle)](style: T | None) -> T | None:
    if style is None:
        return None
    try:
        ans = type(style)(style.namespace)
    except TypeError:
        return None
    ans.update(style)  # ty: ignore[invalid-argument-type]  # ans has the same type as style
    return ans


class Style:
    is_bidi = False
    all_properties: tuple[str, ...] = ()
    spacing: str | Inherit = inherit

    def update(self, other: Style) -> None:
        for prop in self.all_properties:
            nval = getattr(other, prop)
            if nval is not inherit:
                setattr(self, prop, nval)

    def apply_bidi(self) -> None:
        self.is_bidi = True

    def convert_spacing(self) -> dict[str, str]:
        ans: dict[str, str] = {}
        if self.spacing is not inherit:
            if self.spacing in {'auto', '0'}:
                ans['border-collapse'] = 'collapse'
            else:
                ans['border-collapse'] = 'separate'
                ans['border-spacing'] = cast('str', self.spacing)  # spacing is not inherit here
        return ans

    def convert_border(self) -> dict[str, str]:
        c: dict[str, str] = {}
        for x in edges:
            border_to_css(x, self, c)
            val = getattr(self, f'padding_{x}')
            if val is not inherit:
                c[f'padding-{x}'] = f'{val:.3g}pt'
        if self.is_bidi:
            for a in ('padding-%s', 'border-%s-style', 'border-%s-color', 'border-%s-width'):
                left, right = a % 'left', a % 'right'
                l, r = c.pop(left, None), c.pop(right, None)
                if l is not None:
                    c[right] = l
                if r is not None:
                    c[left] = r
        return c


class RowStyle(Style):
    all_properties = (
        'height',
        'cantSplit',
        'hidden',
        'spacing',
    )
    height: tuple[str, str | None] | Inherit
    cantSplit: bool | Inherit
    hidden: bool | Inherit
    height = cantSplit = hidden = spacing = inherit

    def __init__(self, namespace: DOCXNamespace, trPr: _Element | None = None) -> None:
        self.namespace = namespace
        if trPr is None:
            for p in self.all_properties:
                setattr(self, p, inherit)
        else:
            for p in ('hidden', 'cantSplit'):
                setattr(self, p, binary_property(trPr, p, namespace.XPath, namespace.get))
            for p in ('spacing', 'height'):
                f = globals()[f'read_{p}']
                f(trPr, self, namespace.XPath, namespace.get)
        self._css: dict[str, str] | None = None

    @property
    def css(self) -> dict[str, str]:
        if self._css is None:
            c = self._css = {}
            if self.hidden is True:
                c['display'] = 'none'
            if self.cantSplit is True:
                c['page-break-inside'] = 'avoid'
            height = self.height
            if isinstance(height, tuple):
                rule, val = height
                if rule != 'auto' and isinstance(val, str):
                    try:
                        c['min-height' if rule == 'atLeast' else 'height'] = f'{int(val) / 20:.3g}pt'
                    except ValueError:
                        pass
            c.update(self.convert_spacing())
        return self._css


class CellStyle(Style):
    all_properties = (
        'background_color',
        'cell_padding_left',
        'cell_padding_right',
        'cell_padding_top',
        'cell_padding_bottom',
        'width',
        'vertical_align',
        'col_span',
        'vMerge',
        'hMerge',
        'row_span',
    ) + tuple(k % edge for edge in border_edges for k in border_props)
    background_color: str | Inherit
    width: str | Inherit
    vertical_align: str | Inherit
    col_span: int | Inherit
    vMerge: str | Inherit
    hMerge: str | Inherit
    row_span: int | Inherit
    cell_padding_left: str | Inherit
    cell_padding_right: str | Inherit
    cell_padding_top: str | Inherit
    cell_padding_bottom: str | Inherit
    background_color = width = vertical_align = inherit
    col_span = vMerge = hMerge = row_span = inherit
    cell_padding_left = cell_padding_right = inherit
    cell_padding_top = cell_padding_bottom = inherit

    def __init__(self, namespace: DOCXNamespace, tcPr: _Element | None = None) -> None:
        self.namespace = namespace
        if tcPr is None:
            for p in self.all_properties:
                setattr(self, p, inherit)
        else:
            for x in ('borders', 'shd', 'padding', 'cell_width', 'vertical_align', 'col_span', 'merge'):
                f = globals()[f'read_{x}']
                f(tcPr, self, namespace.XPath, namespace.get)
            self.row_span = inherit
        self._css: dict[str, str] | None = None

    @property
    def css(self) -> dict[str, str]:
        if self._css is None:
            self._css = c = {}
            if self.background_color is not inherit:
                c['background-color'] = self.background_color
            if self.width not in (inherit, 'auto'):
                c['width'] = self.width
            c['vertical-align'] = 'top' if self.vertical_align is inherit else self.vertical_align
            for x in edges:
                val = getattr(self, f'cell_padding_{x}')
                if val not in (inherit, 'auto'):
                    c[f'padding-{x}'] = val
                elif val is inherit and x in {'left', 'right'}:
                    c[f'padding-{x}'] = f'{115 / 20:.3g}pt'
            # In Word, tables are apparently rendered with some default top and
            # bottom padding irrespective of the cellMargin values. Simulate
            # that here.
            for x in ('top', 'bottom'):
                if c.get(f'padding-{x}', '0pt') == '0pt':
                    c[f'padding-{x}'] = '0.5ex'
            c.update(self.convert_border())

        return self._css


class TableStyle(Style):
    all_properties = (
        'width',
        'float',
        'cell_padding_left',
        'cell_padding_right',
        'cell_padding_top',
        'cell_padding_bottom',
        'margin_left',
        'margin_right',
        'background_color',
        'spacing',
        'indent',
        'overrides',
        'col_band_size',
        'row_band_size',
        'look',
        'bidi',
    ) + tuple(k % edge for edge in border_edges for k in border_props)
    width: str | Inherit
    float: dict[str, str] | Inherit
    cell_padding_left: str | Inherit
    cell_padding_right: str | Inherit
    cell_padding_top: str | Inherit
    cell_padding_bottom: str | Inherit
    margin_left: str | Inherit
    margin_right: str | Inherit
    background_color: str | Inherit
    indent: str | Inherit
    col_band_size: int | Inherit
    row_band_size: int | Inherit
    look: int | Inherit
    bidi: bool | Inherit
    width = float = cell_padding_left = cell_padding_right = inherit
    cell_padding_top = cell_padding_bottom = inherit
    margin_left = margin_right = background_color = inherit
    spacing = indent = inherit
    col_band_size = row_band_size = look = bidi = inherit
    overrides: dict | Inherit = inherit
    page: PageProperties | None = None

    def __init__(self, namespace: DOCXNamespace, tblPr: _Element | None = None) -> None:
        self.namespace = namespace
        if tblPr is None:
            for p in self.all_properties:
                setattr(self, p, inherit)
        else:
            self.overrides = inherit
            self.bidi = binary_property(tblPr, 'bidiVisual', namespace.XPath, namespace.get)
            for x in (
                'width',
                'float',
                'padding',
                'shd',
                'justification',
                'spacing',
                'indent',
                'borders',
                'band_size',
                'look',
            ):
                f = globals()[f'read_{x}']
                f(tblPr, self, self.namespace.XPath, self.namespace.get)
            parent = tblPr.getparent()
            if parent is not None and self.namespace.is_tag(parent, 'w:style'):
                self.overrides = {}
                for tblStylePr in self.namespace.XPath('./w:tblStylePr[@w:type]')(parent):
                    otype = self.namespace.get(tblStylePr, 'w:type')
                    orides = self.overrides[otype] = {}
                    for tblPr in self.namespace.XPath('./w:tblPr')(tblStylePr):
                        orides['table'] = TableStyle(self.namespace, tblPr)
                    for trPr in self.namespace.XPath('./w:trPr')(tblStylePr):
                        orides['row'] = RowStyle(self.namespace, trPr)
                    for tcPr in self.namespace.XPath('./w:tcPr')(tblStylePr):
                        orides['cell'] = CellStyle(self.namespace, tcPr)
                    for pPr in self.namespace.XPath('./w:pPr')(tblStylePr):
                        orides['para'] = ParagraphStyle(self.namespace, pPr)
                    for rPr in self.namespace.XPath('./w:rPr')(tblStylePr):
                        orides['run'] = RunStyle(self.namespace, rPr)
        self._css: dict[str, str] | None = None

    def resolve_based_on(self, parent: TableStyle) -> None:
        for p in self.all_properties:
            val = getattr(self, p)
            if val is inherit:
                setattr(self, p, getattr(parent, p))

    @property
    def css(self) -> dict[str, str]:
        if self._css is None:
            c = self._css = {}
            if self.width not in (inherit, 'auto'):
                c['width'] = self.width
            for x in ('background_color', 'margin_left', 'margin_right'):
                val = getattr(self, x)
                if val is not inherit:
                    c[x.replace('_', '-')] = val
            if self.indent not in (inherit, 'auto') and self.margin_left != 'auto':
                c['margin-left'] = self.indent
            float_val = self.float
            if isinstance(float_val, dict):
                for x in ('left', 'top', 'right', 'bottom'):
                    raw_fval = float_val.get(f'{x}FromText', 0)
                    try:
                        val = f'{int(str(raw_fval)) / 20:.3g}pt'
                    except ValueError, TypeError:
                        val = '0'
                    c[f'margin-{x}'] = val
                tblpXSpec = float_val.get('tblpXSpec')
                if tblpXSpec is not None:
                    c['float'] = 'right' if tblpXSpec in {'right', 'outside'} else 'left'
                else:
                    page = self.page
                    assert page is not None
                    page_width = page.width - page.margin_left - page.margin_right
                    try:
                        x = int(str(float_val.get('tblpX', 0))) / 20
                    except ValueError, TypeError:
                        x = 0
                    c['float'] = 'left' if (x / page_width) < 0.65 else 'right'
            c.update(self.convert_spacing())
            if 'border-collapse' not in c:
                c['border-collapse'] = 'collapse'
            c.update(self.convert_border())

        return self._css


def is_blank(p: HtmlElement) -> bool:
    # Runs without any text leave behind empty spans
    return not ''.join(p.itertext()).strip() and all(x.tag == 'span' for x in p.iterdescendants())


class Table:
    def __init__(self, namespace: DOCXNamespace, tbl: _Element, styles: Styles, para_map: dict[_Element, Table], is_sub_table: bool = False) -> None:
        self.namespace = namespace
        self.tbl = tbl
        self.styles = styles
        self.is_sub_table = is_sub_table

        # Read Table Style
        style: _TableStyles = {'table': TableStyle(self.namespace)}
        # Defaults for values that are specified neither by the table style nor
        # by the tblPr element, which some programs do not create at all
        style['table'].col_band_size = style['table'].row_band_size = 1
        style['table'].look = 0
        for tblPr in self.namespace.XPath('./w:tblPr')(tbl):
            for ts in self.namespace.XPath('./w:tblStyle[@w:val]')(tblPr):
                style_id = self.namespace.get(ts, 'w:val')
                s = styles.get(style_id)
                if s is not None:
                    if s.table_style is not None:
                        style['table'].update(s.table_style)
                    if s.paragraph_style is not None:
                        if 'paragraph' in style:
                            style['paragraph'].update(s.paragraph_style)
                        else:
                            style['paragraph'] = s.paragraph_style
                    if s.character_style is not None:
                        if 'run' in style:
                            style['run'].update(s.character_style)
                        else:
                            style['run'] = s.character_style
            style['table'].update(TableStyle(self.namespace, tblPr))
        self.table_style, self.paragraph_style = style['table'], style.get('paragraph', None)
        self.run_style = style.get('run', None)
        raw_overrides = self.table_style.overrides
        self.overrides = raw_overrides if isinstance(raw_overrides, dict) else {}
        whole_table_ovr = self.overrides.get('wholeTable')
        if isinstance(whole_table_ovr, dict):
            table_style_ovr = whole_table_ovr.get('table')
            if table_style_ovr is not None:
                self.table_style.update(table_style_ovr)
        if self.bidi:
            self.table_style.apply_bidi()

        self.style_map = {}
        self.paragraphs = []

        rows = self.namespace.XPath('./w:tr')(tbl)
        for r, tr in enumerate(rows):
            overrides = self.get_overrides(r, None, len(rows), None)
            self.resolve_row_style(tr, overrides)
            cells = self.namespace.XPath('./w:tc')(tr)
            for c, tc in enumerate(cells):
                overrides = self.get_overrides(r, c, len(rows), len(cells))
                self.resolve_cell_style(tc, overrides, r, c, len(rows), len(cells))
                for p in self.namespace.XPath('./w:p')(tc):
                    para_map[p] = self
                    self.paragraphs.append(p)
                    self.resolve_para_style(p, overrides)

        self.leading_columns: dict[_Element, int] = {}
        self.merged_into: dict[_Element, _Element] = {}
        self.handle_merged_cells(rows)
        self.sub_tables = {x: Table(namespace, x, styles, para_map, is_sub_table=True) for x in self.namespace.XPath('./w:tr/w:tc/w:tbl')(tbl)}

    @property
    def bidi(self) -> bool:
        return self.table_style.bidi is True

    def override_allowed(self, name: str) -> bool:
        "Check if the named override is allowed by the tblLook element"
        if name.endswith('Cell') or name == 'wholeTable':
            return True
        look = self.table_style.look
        assert isinstance(look, int)
        if (
            (look & 0x0020 and name == 'firstRow')
            or (look & 0x0040 and name == 'lastRow')
            or (look & 0x0080 and name == 'firstCol')
            or (look & 0x0100 and name == 'lastCol')
        ):
            return True
        if name.startswith('band'):
            if name.endswith('Horz'):
                return not bool(look & 0x0200)
            if name.endswith('Vert'):
                return not bool(look & 0x0400)
        return False

    def get_overrides(self, r: int, c: int | None, num_of_rows: int, num_of_cols_in_row: int | None) -> tuple[str, ...]:
        "List of possible overrides for the given para"
        overrides = ['wholeTable']

        def divisor(m: int, n: int) -> int:
            return (m - (m % n)) // n

        if c is not None:
            col_band_size = self.table_style.col_band_size
            assert isinstance(col_band_size, int)
            odd_column_band = (divisor(c, col_band_size) % 2) == 1
            overrides.append(f'band{1 if odd_column_band else 2}Vert')
        row_band_size = self.table_style.row_band_size
        assert isinstance(row_band_size, int)
        odd_row_band = (divisor(r, row_band_size) % 2) == 1
        overrides.append(f'band{1 if odd_row_band else 2}Horz')

        # According to the OOXML spec columns should have higher override
        # priority than rows, but Word seems to do it the other way around.
        if c is not None:
            assert num_of_cols_in_row is not None  # c and num_of_cols_in_row are either both None or both not None
            if c == 0:
                overrides.append('firstCol')
            if c >= num_of_cols_in_row - 1:
                overrides.append('lastCol')
        if r == 0:
            overrides.append('firstRow')
        if r >= num_of_rows - 1:
            overrides.append('lastRow')
        if c is not None:
            assert num_of_cols_in_row is not None
            if r == 0:
                if c == 0:
                    overrides.append('nwCell')
                if c == num_of_cols_in_row - 1:
                    overrides.append('neCell')
            if r == num_of_rows - 1:
                if c == 0:
                    overrides.append('swCell')
                if c == num_of_cols_in_row - 1:
                    overrides.append('seCell')
        return tuple(filter(self.override_allowed, overrides))

    def resolve_row_style(self, tr: _Element, overrides: Iterable[str]) -> None:
        rs = RowStyle(self.namespace)
        for o in overrides:
            ovr = self.overrides.get(o)
            if isinstance(ovr, dict):
                ors = ovr.get('row', None)
                if ors is not None:
                    rs.update(ors)

        for trPr in self.namespace.XPath('./w:trPr')(tr):
            rs.update(RowStyle(self.namespace, trPr))
        if self.bidi:
            rs.apply_bidi()
        self.style_map[tr] = rs

    def resolve_cell_style(self, tc: _Element, overrides: Iterable[str], row: int, col: int, rows: int, cols_in_row: int) -> None:
        cs = CellStyle(self.namespace)
        for o in overrides:
            ovr = self.overrides.get(o)
            if isinstance(ovr, dict):
                ors = ovr.get('cell', None)
                if ors is not None:
                    cs.update(ors)

        for tcPr in self.namespace.XPath('./w:tcPr')(tc):
            cs.update(CellStyle(self.namespace, tcPr))

        for x in edges:
            p = f'cell_padding_{x}'
            val = getattr(cs, p)
            if val is inherit:
                setattr(cs, p, getattr(self.table_style, p))

            is_inside_edge = (
                (x == 'left' and col > 0) or (x == 'top' and row > 0) or (x == 'right' and col < cols_in_row - 1) or (x == 'bottom' and row < rows - 1)
            )
            inside_edge = ('insideH' if x in {'top', 'bottom'} else 'insideV') if is_inside_edge else None
            for prop in border_props:
                if not prop.startswith('border'):
                    continue
                eprop = prop % x
                iprop = (prop % inside_edge) if inside_edge else None
                val = getattr(cs, eprop)
                if val is inherit and iprop is not None:
                    # Use the insideX borders if the main cell borders are not
                    # specified
                    val = getattr(cs, iprop)
                    if val is inherit:
                        val = getattr(self.table_style, iprop)
                if not is_inside_edge and val == 'none':
                    # Cell borders must override table borders even when the
                    # table border is not null and the cell border is null.
                    val = 'hidden'
                setattr(cs, eprop, val)

        if self.bidi:
            cs.apply_bidi()
        self.style_map[tc] = cs

    def resolve_para_style(self, p: _Element, overrides: Iterable[str]) -> None:
        text_styles = [clone(self.paragraph_style), clone(self.run_style)]

        for o in overrides:
            ovr = self.overrides.get(o)
            if isinstance(ovr, dict):
                for i, name in enumerate(('para', 'run')):
                    ops = ovr.get(name, None)
                    if ops is not None:
                        cur = text_styles[i]
                        if cur is None:
                            text_styles[i] = ops
                        else:
                            assert isinstance(cur, (ParagraphStyle, RunStyle))
                            cur.update(ops)
        self.style_map[p] = text_styles

    def handle_merged_cells(self, rows: Iterable[_Element]) -> None:
        # A vertical merge can continue only across the same grid columns in
        # consecutive rows. A cell's position among its siblings is not its column.
        previous: dict[tuple[int, int], _Element] = {}
        # The grid bounds the number of columns a row can skip. Some documents
        # have no grid, fall back to the maximum number of columns in Word.
        grid_size = len(self.namespace.XPath('./w:tblGrid/w:gridCol')(self.tbl)) or 63
        for row in rows:
            # Resolve legacy horizontal merges first, so each remaining cell
            # has a single width, just as if it had used gridSpan.
            start: _Element | None = None
            cells = self.namespace.XPath('./w:tc')(row)
            for cell in cells:
                s = self.style_map[cell]
                if s.col_span is not inherit:
                    start = None
                elif s.hMerge == 'restart':
                    start = cell
                elif s.hMerge == 'continue' and start is not None:
                    anchor = self.style_map[start]
                    anchor.col_span = anchor.col_span + 1 if isinstance(anchor.col_span, int) else 2
                    self.merged_into[cell] = start
                else:
                    start = None

            column = 0
            for before in self.namespace.XPath('./w:trPr/w:gridBefore')(row):
                try:
                    skipped = int(self.namespace.get(before, 'w:val', '0'))
                except TypeError, ValueError:
                    continue
                if 0 < skipped <= grid_size:
                    self.leading_columns[row] = column = skipped
            current: dict[tuple[int, int], _Element] = {}
            for cell in cells:
                if cell in self.merged_into:
                    continue
                s = self.style_map[cell]
                width = max(s.col_span, 1) if isinstance(s.col_span, int) else 1
                key = column, width
                column += width
                if s.vMerge == 'restart':
                    current[key] = cell
                elif s.vMerge == 'continue' and key not in previous:
                    # As in Word, a continuation with nothing to continue starts a merge
                    current[key] = cell
                elif s.vMerge == 'continue':
                    start = current[key] = previous[key]
                    anchor = self.style_map[start]
                    anchor.row_span = anchor.row_span + 1 if isinstance(anchor.row_span, int) else 2
                    self.merged_into[cell] = start
            previous = current

    def __iter__(self) -> Iterator[_Element]:
        yield from self.paragraphs
        for t in self.sub_tables.values():
            yield from t

    def continuation_paragraphs(self) -> Iterator[_Element]:
        "The paragraphs from cells that are merged into other cells"
        for tc in self.merged_into:
            yield from self.namespace.XPath('./w:p')(tc)
        for t in self.sub_tables.values():
            yield from t.continuation_paragraphs()

    def apply_markup(self, rmap: dict[_Element, HtmlElement], page: PageProperties, parent: HtmlElement | None = None) -> None:
        table = TABLE('\n\t\t')
        if self.bidi:
            table.set('dir', 'rtl')
        self.table_style.page = page
        style_map = {}
        if parent is None:
            try:
                first_para = rmap[next(iter(self))]
            except StopIteration:
                return
            parent = first_para.getparent()
            assert parent is not None  # first_para has been inserted into the HTML body
            idx = parent.index(first_para)
            parent.insert(idx, table)
        else:
            parent.append(table)
        html_cells: dict[_Element, HtmlElement] = {}
        for row in self.namespace.XPath('./w:tr')(self.tbl):
            tr = TR('\n\t\t\t')
            style_map[tr] = self.style_map[row]
            tr.tail = '\n\t\t'
            table.append(tr)
            # HTML has no gridBefore. Reserve the skipped columns so that cells
            # following a vertical continuation stay in their original columns.
            if skipped := self.leading_columns.get(row):
                tr.append(TD(colspan=str(skipped)))
            for tc in self.namespace.XPath('./w:tc')(row):
                origin = self.merged_into.get(tc)
                if origin is None:
                    td = TD()
                    style_map[td] = s = self.style_map[tc]
                    if s.col_span is not inherit:
                        td.set('colspan', str(s.col_span))
                    if s.row_span is not inherit:
                        td.set('rowspan', str(s.row_span))
                    td.tail = '\n\t\t\t'
                    tr.append(td)
                else:
                    td = html_cells[origin]
                html_cells[tc] = td
                for x in self.namespace.XPath('./w:p|./w:tbl')(tc):
                    if x.tag.endswith('}p'):
                        td.append(rmap[x])
                    else:
                        self.sub_tables[x].apply_markup(rmap, page, parent=td)
            if len(tr):
                tr[-1].tail = '\n\t\t'
        if len(table):
            table[-1].tail = '\n\t'

        table_style = self.table_style.css
        if table_style:
            table.set('class', self.styles.register(table_style, 'table'))
        for elem, style in style_map.items():
            css = style.css
            if css:
                tag = elem.tag
                assert isinstance(tag, str)  # elem is a table, tr or td HTML element created above
                elem.set('class', self.styles.register(css, tag))


class Tables:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.tables: list[Table] = []
        self.para_map: dict[_Element, Table] = {}
        self.sub_tables: set[_Element] = set()
        self.placeholders: set[HtmlElement] = set()
        self.namespace = namespace

    def register(self, tbl: _Element, styles: Styles) -> None:
        if tbl in self.sub_tables:
            return
        self.tables.append(Table(self.namespace, tbl, styles, self.para_map))
        self.sub_tables |= set(self.tables[-1].sub_tables)

    def apply_markup(self, object_map: dict[HtmlElement, _Element], page_map: dict[_Element, PageProperties]) -> None:
        rmap = {v: k for k, v in object_map.items()}
        for table in self.tables:
            table.apply_markup(rmap, page_map[table.tbl])
        # Word ignores the empty paragraphs of merged away cells, in particular,
        # they do not use up list numbers
        self.placeholders = {p for table in self.tables for p in map(rmap.__getitem__, table.continuation_paragraphs()) if is_blank(p)}

    def remove_merge_placeholders(self) -> None:
        # Even empty paragraphs must stay attached until frames and lists have
        # been processed. Keep content, bookmarks and any generated structure.
        for p in self.placeholders:
            # Headings included, so that no empty entries are added to the ToC
            if p.tag in {'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'} and not any(x.get('id') for x in p.iter()):
                parent = p.getparent()
                if parent is not None and parent.tag == 'td':
                    parent.remove(p)

    def para_style(self, p: _Element | None) -> ParagraphStyle | None:
        table = self.para_map.get(p, None)
        if table is not None:
            return table.style_map.get(p, (None, None))[0]

    def run_style(self, p: _Element | None) -> RunStyle | None:
        table = self.para_map.get(p, None)
        if table is not None:
            return table.style_map.get(p, (None, None))[1]
