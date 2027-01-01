#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import re
from collections import defaultdict
from typing import TYPE_CHECKING, cast

from lxml.html.builder import DIV, OL, SPAN, UL

from calibre.ebooks.docx.block_styles import ParagraphStyle, binary_property
from calibre.ebooks.docx.char_styles import RunStyle, inherit
from calibre.ebooks.docx.footnotes import format_note_number

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.images import Images
    from calibre.ebooks.docx.names import DOCXNamespace
    from calibre.ebooks.docx.styles import Styles
    from calibre.utils.logging import Log

STYLE_MAP = {
    'aiueo': 'hiragana',
    'aiueoFullWidth': 'hiragana',
    'hebrew1': 'hebrew',
    'iroha': 'katakana-iroha',
    'irohaFullWidth': 'katakana-iroha',
    'lowerLetter': 'lower-alpha',
    'lowerRoman': 'lower-roman',
    'none': 'none',
    'upperLetter': 'upper-alpha',
    'upperRoman': 'upper-roman',
    'chineseCounting': 'cjk-ideographic',
    'decimalZero': 'decimal-leading-zero',
}


def position_label(label: HtmlElement, item: HtmlElement, lvl: Level, style: ParagraphStyle) -> None:
    "Position the custom label of a list item the way Word does, using a hanging indent"
    css = ['display:inline-block', 'text-indent:0']
    text_indent = style.numbering_text_indent
    if isinstance(text_indent, str):
        # Indents are lengths such as -18pt or 2em, see read_indent()
        first, unit = float(text_indent[:-2]), text_indent[-2:]
        start, end = ('right', 'left') if item.get('dir') == 'rtl' else ('left', 'right')
        margin = style.css.get(f'margin-{start}', '')
        # The label is aligned at this distance from the page margin
        position = max(0, (float(margin[:-2]) if margin.endswith(unit) else 0) + first)
        hanging = max(0, -first)
        tabbed = lvl.suffix == 'tab' and hanging > 0
        width = hanging if tabbed else 0
        offset = gap = 0.0
        if lvl.justification in ('right', 'end') and position > 0:
            # A box from the page margin to the alignment position
            width = offset = position
            gap = hanging if tabbed else 0
            css.append(f'text-align:{end}')
            # The separator must come after the box, to not move the label
            text = label.text or ''
            label.text = stripped = text.rstrip('\xa0')
            if not tabbed:
                label.tail = text[len(stripped) :] + (label.tail or '')
        elif lvl.justification == 'center' and tabbed and position > 0:
            # A box centered on the alignment position. Without a tab, the text
            # would not follow the label, so that is not supported.
            offset = min(hanging, position)
            width, gap = 2 * offset, hanging - offset
            css.append('text-align:center')
        style.css['text-indent'] = f'{first - offset:.4g}{unit}'
        if width:
            css.append(f'min-width:{width:.4g}{unit}')
        if gap:
            css.append(f'margin-{end}:{gap:.4g}{unit}')
    label.set('style', '; '.join(css))


class Level:
    def __init__(self, namespace: DOCXNamespace, lvl: _Element | None = None) -> None:
        self.namespace = namespace
        self.restart: int | None = None
        self.start = 0
        self.fmt = 'decimal'
        self.num_fmt = 'decimal'
        self.is_legal = False
        self.para_link: str | None = None
        self.paragraph_style: ParagraphStyle | None = None
        self.character_style: RunStyle | None = None
        self.is_numbered = False
        self.num_template: str | None = None
        self.bullet_template: str | None = None
        self.pic_id: str | None = None
        self.suffix = 'tab'
        self.justification = 'left'

        if lvl is not None:
            self.read_from_xml(lvl)

    def copy(self) -> Level:
        ans = Level(self.namespace)
        for x in (
            'restart',
            'pic_id',
            'suffix',
            'justification',
            'start',
            'fmt',
            'num_fmt',
            'is_legal',
            'para_link',
            'paragraph_style',
            'character_style',
            'is_numbered',
            'num_template',
            'bullet_template',
        ):
            setattr(ans, x, getattr(self, x))
        return ans

    def format_template(self, counter: Mapping[int, int], ilvl: int, template: str, levels: Mapping[int, Level]) -> str:
        def sub(m: re.Match[str]) -> str:
            x = int(m.group(1)) - 1
            if x > ilvl or x not in counter:
                return ''
            val = counter[x] - (0 if x == ilvl else 1)
            # Every number uses the number format of its own level, except in
            # legal numbering, where all numbers are decimal
            num_fmt = levels[x].num_fmt if x in levels else 'decimal'
            if num_fmt in ('none', 'bullet'):
                return ''  # these levels have no number
            if self.is_legal and num_fmt != 'decimalZero':
                num_fmt = 'decimal'
            return format_note_number(val, num_fmt)

        separator = '' if self.suffix == 'nothing' else '\xa0'
        return re.sub(r'%(\d+)', sub, template).rstrip() + separator

    def read_from_xml(self, lvl: _Element) -> None:
        XPath, get = self.namespace.XPath, self.namespace.get
        for lr in XPath('./w:lvlRestart[@w:val]')(lvl):
            try:
                self.restart = int(get(lr, 'w:val', ''))
            except TypeError, ValueError:
                pass

        for lr in XPath('./w:start[@w:val]')(lvl):
            try:
                self.start = int(get(lr, 'w:val', ''))
            except TypeError, ValueError:
                pass

        for rPr in XPath('./w:rPr')(lvl):
            ps = RunStyle(self.namespace, rPr)
            if self.character_style is None:
                self.character_style = ps
            else:
                self.character_style.update(ps)

        for lr in XPath('./w:suff[@w:val]')(lvl):
            self.suffix = get(lr, 'w:val', 'tab')

        for lr in XPath('./w:lvlJc[@w:val]')(lvl):
            self.justification = get(lr, 'w:val', 'left')

        lt = None
        for lr in XPath('./w:lvlText[@w:val]')(lvl):
            lt = get(lr, 'w:val')

        is_legal = binary_property(lvl, 'isLgl', XPath, get)
        if is_legal is not inherit:
            self.is_legal = is_legal is True

        val = 'decimal'  # the number format of levels that do not specify one
        for lr in XPath('./w:numFmt[@w:val]')(lvl):
            val = get(lr, 'w:val', 'decimal')
        self.num_fmt = val
        if val == 'bullet':
            self.is_numbered = False
            cs = self.character_style
            if lt in {'\uf0a7', 'o'} or (
                cs is not None and cs.font_family is not inherit and isinstance(cs.font_family, str) and cs.font_family.lower() in {'wingdings', 'symbol'}
            ):
                self.fmt = {'\uf0a7': 'square', 'o': 'circle'}.get(lt, 'disc')
            else:
                self.bullet_template = lt
            for lpid in XPath('./w:lvlPicBulletId[@w:val]')(lvl):
                self.pic_id = get(lpid, 'w:val')
        else:
            self.is_numbered = True
            self.fmt = STYLE_MAP.get(val, 'decimal')
            if lt and re.match(r'%\d+\.$', lt) is None:
                self.num_template = lt
        if not lt:
            self.fmt = 'none'  # Word shows no label for such levels

        for lr in XPath('./w:pStyle[@w:val]')(lvl):
            self.para_link = get(lr, 'w:val')

        for pPr in XPath('./w:pPr')(lvl):
            ps = ParagraphStyle(self.namespace, pPr)
            if self.paragraph_style is None:
                self.paragraph_style = ps
            else:
                self.paragraph_style.update(ps)

    def css(self, images: Images, pic_map: Mapping[str | None, str | None], rid_map: dict[str, str]) -> dict[str, str]:
        fmt = self.fmt
        if self.is_legal and self.is_numbered and fmt != 'none' and self.num_fmt != 'decimalZero':
            fmt = 'decimal'
        ans = {'list-style-type': fmt}
        if self.pic_id:
            rid = pic_map.get(self.pic_id, None)
            if rid:
                try:
                    fname = images.generate_filename(rid, rid_map=rid_map, max_width=20, max_height=20)
                except Exception:
                    fname = None
                else:
                    ans['list-style-image'] = f'url("images/{fname}")'
        return ans

    def char_css(self) -> dict[str, str]:
        character_style = self.character_style
        if character_style is None:
            return {}
        try:
            css = character_style.css
        except AttributeError:
            css = {}
        css.pop('font-family', None)
        return css


class NumberingDefinition:
    def __init__(self, namespace: DOCXNamespace, parent: _Element | None = None, an_id: str | None = None) -> None:
        self.namespace = namespace
        XPath, get = self.namespace.XPath, self.namespace.get
        self.levels: dict[int, Level] = {}
        self.abstract_numbering_definition_id = an_id
        if parent is not None:
            for lvl in XPath('./w:lvl')(parent):
                try:
                    ilvl = int(get(lvl, 'w:ilvl', 0))
                except TypeError, ValueError:
                    ilvl = 0
                self.levels[ilvl] = Level(namespace, lvl)

    def copy(self) -> NumberingDefinition:
        ans = NumberingDefinition(self.namespace, an_id=self.abstract_numbering_definition_id)
        for l, lvl in self.levels.items():
            ans.levels[l] = lvl.copy()
        return ans


class ListState:
    """The numbering state of a list, which all instances of an abstract
    numbering definition share. Follows the rules observed in Microsoft Word."""

    def __init__(self) -> None:
        # The next number of the levels that have been numbered since they last restarted
        self.values: dict[int, int] = {}
        # The numbers at which restarted levels resume
        self.restarts: dict[int, int] = {}
        # The (num_id, level) pairs whose start override must no longer be applied
        self.started: set[tuple[str, int]] = set()

    def enter(self, num_id: str, ilvl: int, starts: Mapping[int, int], unoverridden_starts: Mapping[int, int], initial_starts: Mapping[int, int]) -> None:
        "Set the numbers of a paragraph at level ilvl of the list instance num_id"
        if ilvl in unoverridden_starts and (num_id, ilvl) not in self.started:
            self.values[ilvl] = starts[ilvl]
            # This also uses up the start overrides of all higher levels
            self.started.update((num_id, x) for x in range(ilvl))
        elif ilvl not in self.values:
            # Word ignores the start of an overriding level until the level restarts
            self.values[ilvl] = self.restarts.get(ilvl, initial_starts.get(ilvl, 0))
        self.started.add((num_id, ilvl))
        # A skipped level is shown with its starting number, which is thereby used up
        for x, start in starts.items():
            if x < ilvl and x not in self.values:
                self.values[x] = self.restarts.get(x, unoverridden_starts.get(x, start)) + 1

    def leave(self, num_id: str, ilvl: int, levels: Mapping[int, Level]) -> None:
        "Advance the numbering after a paragraph at level ilvl of the list instance num_id"
        self.values[ilvl] += 1
        for x, level in levels.items():
            # The restart level is one-based and defaults to the previous level,
            # with zero meaning never. Using any higher level also restarts.
            restart = x if level.restart is None else min(x, level.restart)
            if ilvl < restart:
                self.values.pop(x, None)
                self.restarts[x] = level.start
                self.started.add((num_id, x))
            elif restart <= 0 and x > ilvl:
                # A level that never restarts is not used up by being skipped
                self.values.setdefault(x, level.start)


class Numbering:
    def __init__(self, namespace: DOCXNamespace, log: Log | None = None) -> None:
        self.namespace = namespace
        self.log = log
        self.definitions: dict[str | None, NumberingDefinition] = {}
        self.instances: dict[str | None, NumberingDefinition] = {}
        self.lists: defaultdict[str | None, ListState] = defaultdict(ListState)
        self.starts: dict[str | None, dict[int, int]] = {}
        # For the levels with a start override, their starting number without it
        self.unoverridden_starts: dict[str | None, dict[int, int]] = {}
        # The starting numbers of the levels in the definition of each instance
        self.initial_starts: dict[str | None, dict[int, int]] = {}
        self.pic_map: dict[str | None, str | None] = {}

    def __call__(self, root: _Element, styles: Styles, rid_map: dict[str, str]) -> None:
        "Read all numbering style definitions"
        XPath, get = self.namespace.XPath, self.namespace.get
        self.rid_map = rid_map
        for npb in XPath('./w:numPicBullet[@w:numPicBulletId]')(root):
            npbid = get(npb, 'w:numPicBulletId')
            for idata in XPath('descendant::v:imagedata[@r:id]')(npb):
                rid = get(idata, 'r:id')
                self.pic_map[npbid] = rid
        lazy_load: dict[str | None, str | None] = {}
        for an in XPath('./w:abstractNum[@w:abstractNumId]')(root):
            an_id = get(an, 'w:abstractNumId')
            nsl = XPath('./w:numStyleLink[@w:val]')(an)
            if nsl:
                lazy_load[an_id] = get(nsl[0], 'w:val')
            else:
                nd = NumberingDefinition(self.namespace, an, an_id=an_id)
                self.definitions[an_id] = nd

        def create_instance(n: _Element, definition: NumberingDefinition) -> NumberingDefinition:
            nd = definition.copy()
            start_overrides: dict[int | None, int] = {}
            replaced: dict[int, bool] = {}  # the replaced levels, and whether they specify a start
            for lo in XPath('./w:lvlOverride')(n):
                try:
                    ilvl = int(get(lo, 'w:ilvl', ''))
                except ValueError, TypeError:
                    ilvl = None
                for so in XPath('./w:startOverride[@w:val]')(lo):
                    try:
                        start_override = int(get(so, 'w:val', ''))
                    except TypeError, ValueError:
                        pass
                    else:
                        start_overrides[ilvl] = start_override
                for lvl in XPath('./w:lvl')(lo)[:1]:
                    if ilvl is None:
                        try:
                            ilvl = int(get(lvl, 'w:ilvl', ''))
                        except ValueError, TypeError:
                            pass
                    alvl = nd.levels.get(ilvl, None) if ilvl is not None else None
                    # An overriding level replaces the whole level, but Word
                    # keeps its restart and paragraph style link
                    level = Level(self.namespace)
                    if alvl is not None:
                        level.para_link = alvl.para_link
                    level.read_from_xml(lvl)
                    if alvl is not None:
                        level.restart = alvl.restart  # Word ignores w:lvlRestart in overrides
                    if ilvl is not None:
                        replaced[ilvl] = bool(XPath('./w:start[@w:val]')(lvl))
                        nd.levels[ilvl] = level
            unoverridden = self.unoverridden_starts[get(n, 'w:numId')] = {}
            for ilvl, so in start_overrides.items():
                # Word prefers the start of a replacing level to w:startOverride
                if ilvl is not None and ilvl in nd.levels and not replaced.get(ilvl):
                    unoverridden[ilvl] = so if ilvl in replaced else nd.levels[ilvl].start
                    nd.levels[ilvl].start = so
            if start_overrides:
                # Word then treats the starts of all replacing levels as overrides
                unoverridden.update({ilvl: nd.levels[ilvl].start for ilvl, has_start in replaced.items() if has_start})
            self.initial_starts[get(n, 'w:numId')] = {ilvl: level.start for ilvl, level in definition.levels.items()}
            return nd

        next_pass: dict[str | None, tuple[str | None, _Element]] = {}
        for n in XPath('./w:num[@w:numId]')(root):
            an_id = None
            num_id = get(n, 'w:numId')
            for an in XPath('./w:abstractNumId[@w:val]')(n):
                an_id = get(an, 'w:val')
            d = self.definitions.get(an_id, None)
            if d is None:
                next_pass[num_id] = (an_id, n)
                continue
            self.instances[num_id] = create_instance(n, d)

        numbering_links = styles.numbering_style_links
        for an_id, style_link in lazy_load.items():
            linked = self.instances.get(numbering_links.get(style_link))
            if linked is None:
                # Like Word, leave paragraphs using such a list unnumbered
                if self.log is not None:
                    self.log.warn(f'Ignoring list linked to missing list style: {style_link}')
                continue
            nd = self.definitions[an_id] = linked.copy()
            # Word numbers a list linked to a list style separately from the style
            nd.abstract_numbering_definition_id = an_id

        for num_id, (an_id, n) in next_pass.items():
            d = self.definitions.get(an_id, None)
            if d is not None:
                self.instances[num_id] = create_instance(n, d)

        for num_id, d in self.instances.items():
            self.starts[num_id] = {lvl: d.levels[lvl].start for lvl in d.levels}

    def get_pstyle(self, num_id: str | None, style_id: str | None) -> int | None:
        d = self.instances.get(num_id, None)
        if d is not None:
            for ilvl, lvl in d.levels.items():
                if lvl.para_link == style_id:
                    return ilvl

    def get_para_style(self, num_id: str | None, lvl: int) -> ParagraphStyle | None:
        d = self.instances.get(num_id, None)
        if d is not None:
            level = d.levels.get(lvl, None)
            return getattr(level, 'paragraph_style', None)

    def apply_markup(
        self,
        items: Iterable[tuple[HtmlElement, str, int]],
        body: HtmlElement,
        styles: Styles,
        object_map: Mapping[HtmlElement, _Element],
        images: Images,
    ) -> None:
        for p, num_id, ilvl in items:
            d = self.instances.get(num_id, None)
            if d is not None:
                lvl = d.levels.get(ilvl, None)
                if lvl is not None:
                    state = self.lists[d.abstract_numbering_definition_id]
                    state.enter(num_id, ilvl, self.starts[num_id], self.unoverridden_starts[num_id], self.initial_starts[num_id])
                    counter = state.values
                    p.tag = 'li'
                    p.set('value', f'{counter[ilvl]}')
                    p.set('list-lvl', str(ilvl))
                    p.set('list-id', num_id)
                    if lvl.num_template is not None:
                        val = lvl.format_template(counter, ilvl, lvl.num_template, d.levels)
                        p.set('list-template', val)
                    elif lvl.bullet_template is not None:
                        val = lvl.format_template(counter, ilvl, lvl.bullet_template, d.levels)
                        p.set('list-template', val)
                    state.leave(num_id, ilvl, d.levels)

        def commit(current_run: list[HtmlElement]) -> None:
            if not current_run:
                return
            start = current_run[0]
            parent = start.getparent()
            assert parent is not None  # li elements are always inside body
            idx = parent.index(start)

            # these attributes are set on all li elements above
            list_id, list_lvl = cast('str', start.get('list-id')), cast('str', start.get('list-lvl'))
            d = self.instances[list_id]
            ilvl = int(list_lvl)
            lvl = d.levels[ilvl]
            has_template = 'list-template' in start.attrib
            # Lists with custom labels are not HTML lists, as CSS cannot create their labels
            wrap = (DIV if has_template else OL if lvl.is_numbered else UL)('\n\t')
            if not has_template:
                wrap.set('class', styles.register(lvl.css(images, self.pic_map, self.rid_map), 'list'))
            ccss = lvl.char_css()
            ccss_class = styles.register(ccss, 'bullet') if ccss else ''
            # Without this, list items are aligned according to the direction of the list, not their own
            if start.get('dir') == 'rtl':
                wrap.set('dir', 'rtl')
            parent.insert(idx, wrap)
            last_val = None
            for child in current_run:
                wrap.append(child)
                child.tail = '\n\t'
                if has_template:
                    label = SPAN(cast('str', child.get('list-template')))  # has_template is True
                    if ccss_class:
                        label.set('class', ccss_class)
                    label.tail, child.text = child.text, None
                    position_label(label, child, lvl, styles.para_cache[object_map[child]])
                    if child.get('dir') == 'rtl':
                        # Otherwise cleanup_markup() marks the label as left-to-right
                        label.set('dir', 'rtl')
                    child.insert(0, label)
                for attr in ('list-lvl', 'list-id', 'list-template'):
                    child.attrib.pop(attr, None)
                val = int(cast('str', child.get('value')))  # set on all li elements above
                if has_template or last_val == val - 1 or wrap.tag == 'ul' or (last_val is None and val == 1):
                    child.attrib.pop('value')
                last_val = val
                if has_template:
                    child.tag = 'div'
            current_run[-1].tail = '\n'
            del current_run[:]

        parents: set[HtmlElement] = set()
        for child in body.iterdescendants('li'):
            parents.add(cast('HtmlElement', child.getparent()))  # descendants of body always have a parent

        for parent in parents:
            current_run: list[HtmlElement] = []
            for child in parent:
                if child.tag == 'li':
                    if current_run:
                        last = current_run[-1]
                        if any(last.get(x) != child.get(x) for x in ('list-id', 'list-lvl', 'dir')):
                            commit(current_run)
                    current_run.append(child)
                else:
                    commit(current_run)
            commit(current_run)
