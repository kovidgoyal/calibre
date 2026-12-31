#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

from collections import deque
from typing import TYPE_CHECKING, NamedTuple, cast

from calibre.ebooks.docx.writer.styles import border_edges
from calibre.ebooks.docx.writer.styles import read_css_block_borders as rcbb
from calibre.ebooks.docx.writer.utils import convert_color

if TYPE_CHECKING:
    from collections.abc import Callable

    from lxml.etree import _Element

    from calibre.ebooks.docx.names import DOCXNamespace
    from calibre.ebooks.docx.writer.from_html import Block
    from calibre.ebooks.oeb.stylizer import Style


class Dummy:
    pass


class Border(NamedTuple):
    css_style: str
    style: str
    width: int
    color: str | None
    level: int


border_style_weight = {x: 100 - i for i, x in enumerate(('double', 'solid', 'dashed', 'dotted', 'ridge', 'outset', 'groove', 'inset'))}


class SpannedCell:
    def __init__(self, spanning_cell: Cell | SpannedCell, horizontal: bool = True) -> None:
        self.spanning_cell = spanning_cell
        self.horizontal = horizontal
        self.row_span = self.col_span = 1
        self.row: Row | None = None  # only set for the parts merged with the one above
        self.offset = 0  # the column within the merged cell

    def resolve_borders(self) -> None:
        pass

    def serialize(self, tr: _Element, makeelement: Callable[..., _Element]) -> None:
        tc = makeelement(tr, 'w:tc')
        tcPr = makeelement(tc, 'w:tcPr')
        makeelement(tcPr, 'w:{}Merge'.format('h' if self.horizontal else 'v'), w_val='continue')
        if self.col_span > 1:  # a row covered by a cell that spans both rows and columns
            makeelement(tcPr, 'w:hMerge', w_val='restart')
        cell = self.spanning_cell
        if isinstance(cell, Cell):
            # Word draws the borders of every part of a merged cell separately
            edges = []
            if self.row is not None:
                if self.offset == 0:  # this stands for the whole width of the cell in this row
                    edges += ['left', 'right']
                if self.row is cell.bottom_row:
                    edges.append('bottom')
            if self.offset and self.offset == cell.col_span - 1:
                edges.append('right')
            serialize_cell_borders(tcPr, {edge: cell.borders[edge] for edge in edges}, makeelement)
        makeelement(tc, 'w:p')

    def applicable_borders(self, edge: str) -> set[Border]:
        return self.spanning_cell.applicable_borders(edge)


def serialize_cell_borders(tcPr: _Element, borders: dict[str, Border | None], makeelement: Callable[..., _Element]) -> None:
    b = makeelement(tcPr, 'w:tcBorders', append=False)
    for edge, border in borders.items():
        if border is not None and border.width > 0 and border.style != 'none':
            makeelement(b, 'w:' + edge, w_val=border.style, w_sz=str(border.width), w_color=border.color)
    if len(b) > 0:
        tcPr.append(b)


def read_css_block_borders(self: Cell | Row | Table, css: Style | None) -> None:
    obj = Dummy()
    rcbb(obj, css, store_css_style=True)
    for edge in border_edges:
        setattr(
            self,
            'border_' + edge,
            Border(
                getattr(obj, f'border_{edge}_css_style'),
                getattr(obj, f'border_{edge}_style'),
                getattr(obj, f'border_{edge}_width'),
                getattr(obj, f'border_{edge}_color'),
                self.BLEVEL,
            ),
        )
        setattr(self, 'padding_' + edge, getattr(obj, 'padding_' + edge))


def as_percent(x: str | None) -> float | None:
    if x and x.endswith('%'):
        try:
            return float(x.rstrip('%'))
        except Exception:
            pass
    return None


def convert_width(tag_style: Style | None) -> tuple[str, int]:
    if tag_style is not None:
        w = tag_style._get('width')
        wp = as_percent(cast('str', w))  # css values and the default for width are str
        if w == 'auto':
            return ('auto', 0)
        elif wp is not None:
            return ('pct', int(wp * 50))
        else:
            try:
                return ('dxa', int(float(tag_style.width) * 20))
            except Exception:
                pass
    return ('auto', 0)


class Cell:
    BLEVEL = 2

    def __init__(self, row: Row, html_tag: _Element, tag_style: Style | None = None) -> None:
        self.row = row
        self.bottom_row = row  # the last row covered by this cell
        self.table = self.row.table
        self.html_tag = html_tag
        try:
            self.row_span = max(0, int(html_tag.get('rowspan', 1)))
        except Exception:
            self.row_span = 1
        try:
            self.col_span = max(0, int(html_tag.get('colspan', 1)))
        except Exception:
            self.col_span = 1
        if tag_style is None:
            self.valign = 'center'
        else:
            self.valign = {'top': 'top', 'bottom': 'bottom', 'middle': 'center'}.get(tag_style._get('vertical-align'))
        self.items: list[Block | Table] = []
        self.width = convert_width(tag_style)
        self.background_color = None if tag_style is None else convert_color(tag_style.backgroundColor)
        read_css_block_borders(self, tag_style)

    def horizontal_parts(self) -> list[SpannedCell]:
        "The cells to the right of this one, in its row, that it is merged with"
        ans = []
        for offset in range(1, self.col_span):
            sc = SpannedCell(self, horizontal=True)
            sc.offset = offset
            ans.append(sc)
        return ans

    def add_block(self, block: Block) -> None:
        self.items.append(block)
        block.parent_items = self.items

    def add_table(self, table: Table) -> Table:
        self.items.append(table)
        return table

    def serialize(self, parent: _Element, makeelement: Callable[..., _Element]) -> None:
        tc = makeelement(parent, 'w:tc')
        tcPr = makeelement(tc, 'w:tcPr')
        makeelement(tcPr, 'w:tcW', w_type=self.width[0], w_w=str(self.width[1]))
        # For some reason, Word 2007 refuses to honor <w:shd> at the table or row
        # level, despite what the specs say, so we inherit and apply at the
        # cell level
        bc = self.background_color or self.row.background_color or self.row.table.background_color
        if bc:
            makeelement(tcPr, 'w:shd', w_val='clear', w_color='auto', w_fill=bc)

        serialize_cell_borders(tcPr, self.borders, makeelement)

        m = makeelement(tcPr, 'w:tcMar', append=False)
        for edge in border_edges:
            padding = getattr(self, 'padding_' + edge)
            if edge in {'top', 'bottom'} or (edge == 'left' and self is self.row.first_cell) or (edge == 'right' and self is self.row.last_cell):
                padding += getattr(self.row, 'padding_' + edge)
            if padding > 0:
                makeelement(m, 'w:' + edge, w_type='dxa', w_w=str(int(padding * 20)))
        if len(m) > 0:
            tcPr.append(m)

        if self.valign is not None:
            makeelement(tcPr, 'w:vAlign', w_val=self.valign)

        if self.row_span > 1:
            makeelement(tcPr, 'w:vMerge', w_val='restart')
        if self.col_span > 1:
            makeelement(tcPr, 'w:hMerge', w_val='restart')

        item = None
        for item in self.items:
            item.serialize(tc)
        if item is None or isinstance(item, Table):
            # Word 2007 requires the last element in a table cell to be a paragraph
            makeelement(tc, 'w:p')

    def applicable_borders(self, edge: str) -> set[Border]:
        if edge == 'left':
            items = {self.table, self.row, self} if self.row.first_cell is self else {self}
        elif edge == 'top':
            items = ({self.table} if self.table.first_row is self.row else set()) | {self, self.row}
        elif edge == 'right':
            last = self.row.last_cell
            items = {self.table, self, self.row} if getattr(last, 'spanning_cell', last) is self else {self}
        elif edge == 'bottom':
            items = ({self.table} if self.table.last_row is self.bottom_row else set()) | {self, self.bottom_row}
        return {getattr(x, 'border_' + edge) for x in items}

    def resolve_border(self, edge: str) -> Border | None:
        # In Word cell borders override table borders, and Word ignores row
        # borders, so we consolidate all borders as cell borders
        # In HTML the priority is as described here:
        # http://www.w3.org/TR/CSS21/tables.html#border-conflict-resolution
        neighbor = self.neighbor(edge)
        borders = self.applicable_borders(edge)
        if neighbor is not None:
            nedge = {'left': 'right', 'top': 'bottom', 'right': 'left', 'bottom': 'top'}[edge]
            borders |= neighbor.applicable_borders(nedge)

        for b in borders:
            if b.css_style == 'hidden':
                return None

        def weight(border: Border) -> tuple[int, int, int, int]:
            return (
                0 if border.css_style == 'none' else 1,
                border.width,
                border_style_weight.get(border.css_style, 0),
                border.level,
            )

        border = max(borders, key=weight)
        return border

    def resolve_borders(self) -> None:
        self.borders = {edge: self.resolve_border(edge) for edge in border_edges}

    def neighbor(self, edge: str) -> Cell | SpannedCell | None:
        idx = self.row.cells.index(self)
        ans: Cell | SpannedCell | None = None
        if edge == 'left':
            ans = self.row.cells[idx - 1] if idx > 0 else None
        elif edge == 'right':
            ans = self.row.cells[idx + 1] if (idx + 1) < len(self.row.cells) else None
        elif edge == 'top':
            ridx = self.table.rows.index(self.row)
            if ridx > 0 and idx < len(self.table.rows[ridx - 1].cells):
                ans = self.table.rows[ridx - 1].cells[idx]
        elif edge == 'bottom':
            ridx = self.table.rows.index(self.bottom_row)
            if ridx + 1 < len(self.table.rows) and idx < len(self.table.rows[ridx + 1].cells):
                ans = self.table.rows[ridx + 1].cells[idx]
        return getattr(ans, 'spanning_cell', ans)


class Row:
    BLEVEL = 1

    def __init__(self, table: Table, html_tag: _Element, tag_style: Style | None = None) -> None:
        self.table = table
        self.html_tag = html_tag
        self.orig_tag_style = tag_style
        self.cells: list[Cell | SpannedCell] = []
        self.current_cell: Cell | None = None
        self.spans_table = False  # True for rows created to hold content that is not in any row
        self.background_color = None if tag_style is None else convert_color(tag_style.backgroundColor)
        read_css_block_borders(self, tag_style)

    @property
    def first_cell(self) -> Cell | SpannedCell | None:
        return self.cells[0] if self.cells else None

    @property
    def last_cell(self) -> Cell | SpannedCell | None:
        return self.cells[-1] if self.cells else None

    def start_new_cell(self, html_tag: _Element, tag_style: Style | None) -> None:
        self.end_current_cell()
        self.current_cell = Cell(self, html_tag, tag_style)

    def end_current_cell(self) -> None:
        if self.current_cell is not None:
            self.cells.append(self.current_cell)
            self.current_cell = None

    def finish_tag(self, html_tag: _Element) -> None:
        if self.current_cell is not None and html_tag is self.current_cell.html_tag:
            self.end_current_cell()

    def add_block(self, block: Block) -> None:
        if self.current_cell is None:
            self.start_new_cell(self.html_tag, self.orig_tag_style)
        assert self.current_cell is not None
        self.current_cell.add_block(block)

    def add_table(self, table: Table) -> Table:
        if self.current_cell is None:
            self.current_cell = Cell(self, self.html_tag, self.orig_tag_style)
        return self.current_cell.add_table(table)

    def serialize(self, parent: _Element, makeelement: Callable[..., _Element]) -> None:
        tr = makeelement(parent, 'w:tr')
        for cell in self.cells:
            cell.serialize(tr, makeelement)


class Table:
    BLEVEL = 0

    def __init__(self, namespace: DOCXNamespace, html_tag: _Element, tag_style: Style | None = None) -> None:
        self.namespace = namespace
        self.html_tag = html_tag
        self.orig_tag_style = tag_style
        self.rows: list[Row] = []
        self.current_row: Row | None = None
        self.page_break_after = False
        self.width = convert_width(tag_style)
        self.background_color = None if tag_style is None else convert_color(tag_style.backgroundColor)
        self.jc: str | None = None
        self.float: str | None = None
        self.margin_left = self.margin_right = self.margin_top = self.margin_bottom = None
        if tag_style is not None:
            ml, mr = tag_style._get('margin-left'), tag_style.get('margin-right')
            if ml == 'auto':
                self.jc = 'center' if mr == 'auto' else 'right'
            float_val = tag_style['float']
            # only the keywords left and right are used, see serialize()
            self.float = float_val if isinstance(float_val, str) else None
            for edge in border_edges:
                setattr(self, 'margin_' + edge, tag_style['margin-' + edge])
        read_css_block_borders(self, tag_style)

    @property
    def has_rows(self) -> bool:
        return bool(self.rows) or self.current_row is not None

    @property
    def needs_new_cell(self) -> bool:
        return self.current_row is None or self.current_row.current_cell is None

    @property
    def first_row(self) -> Row | None:
        return self.rows[0] if self.rows else None

    @property
    def last_row(self) -> Row | None:
        return self.rows[-1] if self.rows else None

    def finish_tag(self, html_tag: _Element) -> bool:
        if self.current_row is not None:
            self.current_row.finish_tag(html_tag)
            if self.current_row.html_tag is html_tag:
                self.rows.append(self.current_row)
                self.current_row = None
        table_ended = self.html_tag is html_tag
        if table_ended:
            self.expand_spanned_cells()
            for row in self.rows:
                for cell in row.cells:
                    cell.resolve_borders()
        return table_ended

    def expand_spanned_cells(self) -> None:
        # Lay the cells out on a grid, as a browser does. Columns covered by a
        # cell with a rowspan are skipped when placing the cells of later rows.
        covered: dict[int, tuple[Cell, int, int]] = {}  # column -> (cell, offset in the cell, rows left)
        for row in self.rows:
            cells = deque(row.cells)
            grid: list[Cell | SpannedCell] = []
            next_covered: dict[int, tuple[Cell, int, int]] = {}
            while cells or any(col >= len(grid) for col in covered):
                col = len(grid)
                if col in covered:
                    cell, offset, rows_left = covered[col]
                    sc = SpannedCell(cell, horizontal=offset > 0)
                    sc.row, sc.offset = row, offset
                    cell.bottom_row = row
                    if offset == 0:
                        sc.col_span = cell.col_span
                    grid.append(sc)
                    if rows_left > 1:
                        next_covered[col] = cell, offset, rows_left - 1
                elif cells:
                    cell = cast('Cell', cells.popleft())  # spanned cells are only created here
                    width = 1
                    while width < cell.col_span and col + width not in covered:
                        width += 1
                    cell.col_span = width
                    grid.append(cell)
                    grid.extend(cell.horizontal_parts())
                    if cell.row_span > 1:
                        for offset in range(width):
                            next_covered[col + offset] = cell, offset, cell.row_span - 1
                elif grid:
                    # A short row, stretch its last cell up to the covered column
                    grid.append(SpannedCell(grid[-1], horizontal=True))
                else:
                    # Nothing to put before the covered columns in an empty row, so leave it empty
                    next_covered = {col: (cell, offset, rows_left - 1) for col, (cell, offset, rows_left) in covered.items() if rows_left > 1}
                    break
            row.cells = grid
            covered = next_covered

        width = max((len(row.cells) for row in self.rows), default=0)
        for row in self.rows:
            if row.spans_table and len(row.cells) == 1 and width > 1:
                cell = row.cells[0]
                cell.col_span = width
                row.cells.extend(cast('Cell', cell).horizontal_parts())

    def start_new_row(self, html_tag: _Element, html_style: Style | None) -> None:
        if self.current_row is not None:
            self.current_row.end_current_cell()
            self.rows.append(self.current_row)
        self.current_row = Row(self, html_tag, html_style)

    def start_new_cell(self, html_tag: _Element, html_style: Style | None) -> None:
        if self.current_row is None:
            self.start_new_row(html_tag, None)
        assert self.current_row is not None
        self.current_row.start_new_cell(html_tag, html_style)

    def add_block(self, block: Block) -> None:
        if self.current_row is None:
            self.start_new_row(self.html_tag, None)
            assert self.current_row is not None
            self.current_row.spans_table = True
        self.current_row.add_block(block)

    def add_table(self, table: Table) -> Table:
        if self.current_row is None:
            self.current_row = Row(self, self.html_tag, self.orig_tag_style)
            self.current_row.spans_table = True
        return self.current_row.add_table(table)

    def serialize(self, parent: _Element) -> None:
        makeelement = self.namespace.makeelement
        rows = [r for r in self.rows if r.cells]
        if not rows:
            return
        tbl = makeelement(parent, 'w:tbl')
        tblPr = makeelement(tbl, 'w:tblPr')
        makeelement(tblPr, 'w:tblW', w_type=self.width[0], w_w=str(self.width[1]))
        if self.float in {'left', 'right'}:
            kw = {'w_vertAnchor': 'text', 'w_horzAnchor': 'text', 'w_tblpXSpec': self.float}
            for edge in border_edges:
                val = getattr(self, 'margin_' + edge) or 0
                if {self.float, edge} == {'left', 'right'}:
                    val = max(val, 2)
                kw['w_' + edge + 'FromText'] = str(max(0, int(val * 20)))
            makeelement(tblPr, 'w:tblpPr', append=True, **kw)
        if self.jc is not None:
            makeelement(tblPr, 'w:jc', w_val=self.jc)
        for row in rows:
            row.serialize(tbl, makeelement)
