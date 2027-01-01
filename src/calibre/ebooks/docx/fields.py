#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import re
from typing import TYPE_CHECKING, cast

from calibre.ebooks.docx.index import polish_index_markup, process_index

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Mapping
    from typing import TypedDict

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.names import DOCXNamespace
    from calibre.utils.logging import Log

    #: The result of parsing field instructions, maps option names to values
    type ParsedField = dict[str | None, str | None]
    type FieldParser = Callable[[str, Log | None], ParsedField]
    #: A parsed XE field, with some extra keys added by Fields.parse_xe()
    XEField = TypedDict(
        'XEField',
        {
            'text': str,
            'bold': None,
            'italic': None,
            'entry-type': str | None,
            'page-range-bookmark': str | None,
            'page-number-text': str | None,
            'yomi': str | None,
            'anchor': str,
            'start_elem': _Element,
        },
        total=False,
    )


class Field:
    def __init__(self, start: _Element) -> None:
        self.start = start
        self.end: _Element | None = None
        self.contents: list[_Element] = []
        self.buf: list[str] = []
        self.instructions: str | None = None
        self.name: str | None = None

    def add_instr(self, elem: _Element) -> None:
        self.add_raw(elem.text)

    def add_raw(self, raw: str | None) -> None:
        if not raw:
            return
        if self.name is None:
            # There are cases where partial index entries end with
            # a significant space, along the lines of
            # <>Summary <>  ...  <>Hearing<>.
            # No known examples of starting with a space yet.
            # self.name, raw = raw.strip().partition(' ')[0::2]
            self.name, raw = raw.lstrip().partition(' ')[0::2]
        self.buf.append(raw)

    def finalize(self) -> None:
        self.instructions = ''.join(self.buf)
        del self.buf


WORD, FLAG = 0, 1
scanner = re.Scanner(  # type: ignore
    [
        (r'\\\S{1}', lambda s, t: (t, FLAG)),  # A flag of the form \x
        (r'"[^"]*"', lambda s, t: (t[1:-1], WORD)),  # Quoted word
        (
            r'[^\s\\"]\S*',
            lambda s, t: (t, WORD),
        ),  # A non-quoted word, must not start with a backslash or a space or a quote
        (r'\s+', None),
    ],
    flags=re.DOTALL,
)

null = object()


def parser(name: str, field_map_spec: str, default_field_name: str | None = None) -> FieldParser:

    field_map = dict(x.split(':') for x in field_map_spec.split())

    def parse(raw: str, log: Log | None = None) -> ParsedField:
        ans: dict[object, str | None] = {}
        last_option: object = None
        raw = raw.replace('\\\\', '\x01').replace('\\"', '\x02')
        for token, token_type in scanner.scan(raw)[0]:
            token = token.replace('\x01', '\\').replace('\x02', '"')
            if token_type is FLAG:
                last_option = field_map.get(token[1], null)
                if last_option is not None:
                    ans[last_option] = None
            elif token_type is WORD:
                if last_option is None:
                    ans[default_field_name] = token
                else:
                    ans[last_option] = token
                    last_option = None
        ans.pop(null, None)
        return cast('ParsedField', ans)  # null has been removed

    parse.__name__ = str('parse_' + name)

    return parse


parse_hyperlink = parser('hyperlink', 'l:anchor m:image-map n:target o:title t:target', 'url')

parse_xe = parser('xe', 'b:bold i:italic f:entry-type r:page-range-bookmark t:page-number-text y:yomi', 'text')

parse_index = parser(
    'index',
    'b:bookmark c:columns-per-page d:sequence-separator e:first-page-number-separator'
    ' f:entry-type g:page-range-separator h:heading k:crossref-separator'
    ' l:page-number-separator p:letter-range s:sequence-name r:run-together y:yomi z:langcode',
)

parse_ref = parser('ref', 'd:separator f:footnote h:hyperlink n:number p:position r:relative-number t:suppress w:number-full-context')

parse_noteref = parser('noteref', 'f:footnote h:hyperlink p:position')


class Fields:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.namespace = namespace
        self.fields: list[Field] = []
        self.index_bookmark_counter = 0
        self.index_bookmark_prefix = 'index-'
        self.hyperlink_fields: list[tuple[ParsedField, list[_Element]]] = []
        self.xe_fields: list[XEField] = []
        self.index_fields: list[tuple[ParsedField, list[_Element]]] = []

    def __call__(self, doc: _Element, log: Log) -> None:
        all_ids = frozenset(self.namespace.XPath('//*/@w:id')(doc))
        c = 0
        while self.index_bookmark_prefix in all_ids:
            c += 1
            self.index_bookmark_prefix = self.index_bookmark_prefix.replace('-', f'{c}-')
        stack: list[Field] = []
        for elem in self.namespace.XPath(
            '//*[self::w:p or self::w:r or self::w:instrText or self::w:fldSimple or self::w:fldChar[@w:fldCharType="begin" or @w:fldCharType="end"]]'
        )(doc):
            if elem.tag.endswith('}fldChar'):
                typ = self.namespace.get(elem, 'w:fldCharType')
                if typ == 'begin':
                    stack.append(Field(elem))
                    self.fields.append(stack[-1])
                else:
                    try:
                        stack.pop().end = elem
                    except IndexError:
                        pass
            elif elem.tag.endswith('}instrText'):
                if stack:
                    stack[-1].add_instr(elem)
            elif elem.tag.endswith('}fldSimple'):
                field = Field(elem)
                instr = self.namespace.get(elem, 'w:instr')
                if instr:
                    field.add_raw(instr)
                    self.fields.append(field)
                    for r in self.namespace.XPath('descendant::w:r')(elem):
                        field.contents.append(r)
            elif stack:
                stack[-1].contents.append(elem)

        field_types = ('hyperlink', 'xe', 'index', 'ref', 'noteref')
        parsers = {x.upper(): getattr(self, 'parse_' + x) for x in field_types}
        parsers.update({x: getattr(self, 'parse_' + x) for x in field_types})
        field_parsers: dict[str | None, FieldParser] = {f.upper(): globals()[f'parse_{f}'] for f in field_types}
        field_parsers.update({f: globals()[f'parse_{f}'] for f in field_types})

        for f in field_types:
            setattr(self, f'{f}_fields', [])
        unknown_fields = {'TOC', 'toc', 'PAGEREF', 'pageref'}  # The TOC and PAGEREF fields are handled separately

        for field in self.fields:
            field.finalize()
            if field.instructions:
                func = parsers.get(field.name)
                if func is not None:
                    func(field, field_parsers[field.name], log)
                elif field.name not in unknown_fields:
                    log.warn(f'Encountered unknown field: {field.name}, ignoring it.')
                    unknown_fields.add(field.name)

    def get_runs(self, field: Field) -> list[list[_Element]]:
        all_runs: list[list[_Element]] = []
        current_runs: list[_Element] = []
        # We only handle spans in a single paragraph
        # being wrapped in <a>
        for x in field.contents:
            tag = x.tag
            assert isinstance(tag, str)  # contents are selected by element name XPaths
            if tag.endswith('}p'):
                if current_runs:
                    all_runs.append(current_runs)
                current_runs = []
            elif tag.endswith('}r'):
                current_runs.append(x)
        if current_runs:
            all_runs.append(current_runs)
        return all_runs

    def parse_hyperlink(self, field: Field, parse_func: FieldParser, log: Log) -> None:
        # Parse hyperlink fields
        hl = parse_func(cast('str', field.instructions), log)  # only called for fields with instructions
        if hl:
            if 'target' in hl and hl['target'] is None:
                hl['target'] = '_blank'
            for runs in self.get_runs(field):
                self.hyperlink_fields.append((hl, runs))

    def parse_ref(self, field: Field, parse_func: FieldParser, log: Log) -> None:
        ref = parse_func(cast('str', field.instructions), log)  # only called for fields with instructions
        dest = ref.get(None, None)
        if dest is not None and 'hyperlink' in ref:
            for runs in self.get_runs(field):
                self.hyperlink_fields.append(({'anchor': dest}, runs))
        else:
            log.warn(f'Unsupported reference field ({field.name}), ignoring: {ref!r}')

    parse_noteref = parse_ref

    def parse_xe(self, field: Field, parse_func: FieldParser, log: Log) -> None:
        # Parse XE fields
        if None in (field.start, field.end):
            return
        assert field.end is not None
        xe = cast('XEField', parse_func(cast('str', field.instructions), log))  # only called for fields with instructions
        if xe:
            # We insert a synthetic bookmark around this index item so that we
            # can link to it later
            def WORD(x: str) -> str:
                return self.namespace.expand('w:' + x)

            self.index_bookmark_counter += 1
            bmark = xe['anchor'] = f'{self.index_bookmark_prefix}{self.index_bookmark_counter}'
            p = field.start.getparent()
            assert p is not None  # fldChar elements are always inside a run
            bm = p.makeelement(WORD('bookmarkStart'))
            bm.set(WORD('id'), bmark), bm.set(WORD('name'), bmark)
            p.insert(p.index(field.start), bm)
            p = field.end.getparent()
            assert p is not None
            bm = p.makeelement(WORD('bookmarkEnd'))
            bm.set(WORD('id'), bmark)
            p.insert(p.index(field.end) + 1, bm)
            xe['start_elem'] = field.start
            self.xe_fields.append(xe)

    def parse_index(self, field: Field, parse_func: FieldParser, log: Log) -> None:
        if not field.contents:
            return
        idx = parse_func(cast('str', field.instructions), log)  # only called for fields with instructions
        hyperlinks, blocks = process_index(field, idx, self.xe_fields, log, self.namespace.XPath, self.namespace.expand)
        if not blocks:
            return
        for anchor, run in hyperlinks:
            self.hyperlink_fields.append(({'anchor': anchor}, [run]))

        self.index_fields.append((idx, blocks))

    def polish_markup(self, object_map: Mapping[HtmlElement, _Element]) -> None:
        if not self.index_fields:
            return
        rmap = {v: k for k, v in object_map.items()}
        for idx, blocks in self.index_fields:
            polish_index_markup(idx, [rmap[b] for b in blocks])


def test_parse_fields(return_tests: bool = False) -> unittest.TestSuite | None:
    import unittest

    class TestParseFields(unittest.TestCase):
        def test_hyperlink(self) -> None:
            def ae(x: str, y: ParsedField) -> None:
                return self.assertEqual(parse_hyperlink(x, None), y)

            ae(r'\l anchor1', {'anchor': 'anchor1'})
            ae(r'www.calibre-ebook.com', {'url': 'www.calibre-ebook.com'})
            ae(
                r'www.calibre-ebook.com \t target \o tt',
                {'url': 'www.calibre-ebook.com', 'target': 'target', 'title': 'tt'},
            )
            ae(r'"c:\\Some Folder"', {'url': 'c:\\Some Folder'})
            ae(r'xxxx \y yyyy', {'url': 'xxxx'})

        def test_xe(self) -> None:
            def ae(x: str, y: ParsedField) -> None:
                return self.assertEqual(parse_xe(x, None), y)

            ae(r'"some name"', {'text': 'some name'})
            ae(r'name \b \i', {'text': 'name', 'bold': None, 'italic': None})
            ae(r'xxx \y a', {'text': 'xxx', 'yomi': 'a'})

        def test_index(self) -> None:
            def ae(x: str, y: ParsedField) -> None:
                return self.assertEqual(parse_index(x, None), y)

            ae(r'', {})
            ae(r'\b \c 1', {'bookmark': None, 'columns-per-page': '1'})

        def test_polish_index_markup(self) -> None:
            from lxml import html

            entries = ('A:Ab', 'A:Dogs', 'A:Dogs', 'A:Y:Ab')
            body = html.fromstring('<div>' + ''.join(f'<p><a href="#{i}">{t}</a></p>' for i, t in enumerate(entries)) + '</div>')
            # Blocks are passed in reverse order
            polish_index_markup(None, list(body)[::-1])
            self.assertEqual(len(body), 1, 'blocks for the same top level entry not merged')

            def entry_for_link(a: HtmlElement) -> str:
                # The text of the entry a link is under and of its parent entries
                span = a.getparent()
                assert span is not None
                level = float(span.get('style', '').rpartition(' ')[2][:-2])
                ans = [a.text or '']
                for s in span.itersiblings(preceding=True):
                    slevel = float(s.get('style', '').rpartition(' ')[2][:-2])
                    if slevel < level:
                        ans.insert(0, s.text or '')
                        level = slevel
                return ':'.join(ans)

            self.assertEqual({a.get('href'): entry_for_link(a) for a in body.iter('a')}, {f'#{i}': t for i, t in enumerate(entries)})
            self.assertEqual([s.text for s in body[0]], ['A', None, None, 'Y', None])
            # Each entry ends with a line break, with references to the same entry on one line
            self.assertEqual([s[-1].tag for s in body[0]], ['br'] * 5)
            self.assertEqual(len(body[0][2].xpath('descendant::br')), 1)

        def test_polish_index_markup_edge_cases(self) -> None:
            from lxml import html

            def polish(*entries: tuple[str, str]) -> HtmlElement:
                # entries are (entry text, extra markup after the link), in sorted order
                body = html.fromstring('<div>' + ''.join(f'<p><a href="#{i}">{t}</a>{extra}</p>' for i, (t, extra) in enumerate(entries)) + '</div>')
                polish_index_markup(None, list(body)[::-1])
                self.assertEqual({a.get('href') for a in body.iter('a')}, {f'#{i}' for i in range(len(entries))}, 'links lost')
                return body

            # Entry with a trailing colon has no sub-entries
            body = polish(('B:x', ''), ('B:', ''))
            self.assertEqual(len(body), 1)
            self.assertEqual([s.text_content() for s in body[0]], ['B', 'x'])
            # Page number text stays with its link
            body = polish(('C', '<span> [See D]</span>'), ('C', '<span> [See E]</span>'), ('D', ''))
            self.assertEqual(len(body), 2)
            self.assertEqual([s.text_content() for s in body[0]], ['C [See D], C [See E]'])
            # Sub-entries still match an entry that has page number text
            body = polish(('A:Dogs', '<span> [See Cats]</span>'), ('A:Dogs:X', ''))
            self.assertEqual(len(body), 1)
            self.assertEqual([s.text_content() for s in body[0]], ['A', 'Dogs [See Cats]', 'X'])
            # Entries with no text other than colons
            body = polish((':', ''), (':', ''), ('Z', ''))
            self.assertEqual(len(body), 2)
            # Blocks without links are left alone
            body = html.fromstring('<div><p>X</p><p><a href="#1">X</a></p></div>')
            polish_index_markup(None, list(body)[::-1])
            self.assertEqual(len(body), 2)

        def test_index_bookmark_filter(self) -> None:
            from lxml import etree

            from calibre.ebooks.docx.index import get_applicable_xe_fields
            from calibre.ebooks.docx.names import DOCXNamespace

            ns = DOCXNamespace()
            w = ns.namespaces['w']
            doc = etree.fromstring(f'''
            <w:document xmlns:w="{w}">
              <w:body>
                <w:p>
                  <w:r><w:fldChar w:id="xe-before" w:fldCharType="begin"/></w:r>
                </w:p>
                <w:p>
                  <w:bookmarkStart w:id="1" w:name="ch1"/>
                  <w:r><w:fldChar w:id="xe-in-p1" w:fldCharType="begin"/></w:r>
                  <w:bookmarkStart w:id="2" w:name="inner"/>
                  <w:r><w:fldChar w:id="xe-in-both" w:fldCharType="begin"/></w:r>
                  <w:bookmarkEnd w:id="2"/>
                </w:p>
                <w:tbl><w:tr><w:tc><w:p>
                  <w:r><w:fldChar w:id="xe-in-tbl" w:fldCharType="begin"/></w:r>
                </w:p></w:tc></w:tr></w:tbl>
                <w:p>
                  <w:r><w:fldChar w:id="xe-in-p2" w:fldCharType="begin"/></w:r>
                  <w:bookmarkEnd w:id="1"/>
                  <w:r><w:fldChar w:id="xe-after" w:fldCharType="begin"/></w:r>
                </w:p>
              </w:body>
            </w:document>
            ''')
            id_attr = ns.expand('w:id')
            xe_fields: list[XEField] = [{'text': elem.get(id_attr, ''), 'anchor': '', 'start_elem': elem} for elem in ns.XPath('//w:fldChar')(doc)]

            def selected(idx: ParsedField, fields: list[XEField] = xe_fields) -> list[str]:
                return [xe['text'] for xe in get_applicable_xe_fields(idx, fields, ns.XPath, ns.expand)]

            self.assertEqual(selected({'bookmark': 'ch1'}), ['xe-in-p1', 'xe-in-both', 'xe-in-tbl', 'xe-in-p2'])
            self.assertEqual(selected({'bookmark': 'inner'}), ['xe-in-both'])
            self.assertEqual(selected({'bookmark': 'INNER'}), ['xe-in-both'])
            self.assertEqual(selected({'bookmark': 'missing'}), [])
            self.assertEqual(selected({'bookmark': 'ch1'}, []), [])
            self.assertEqual(selected({'bookmark': 'ch1', 'entry-type': 'other'}), [])

        def test_index_empty_xe_text(self) -> None:
            from lxml import etree

            from calibre.ebooks.docx.index import get_applicable_xe_fields, process_index
            from calibre.ebooks.docx.names import DOCXNamespace
            from calibre.utils.logging import Log

            ns = DOCXNamespace()
            w = ns.namespaces['w']
            doc = etree.fromstring(f'''
            <w:document xmlns:w="{w}">
              <w:body>
                <w:p>
                  <w:r><w:fldChar w:fldCharType="begin"/></w:r>
                  <w:r><w:t>cached</w:t></w:r>
                  <w:r><w:fldChar w:fldCharType="end"/></w:r>
                </w:p>
              </w:body>
            </w:document>
            ''')
            fld_chars = ns.XPath('//w:fldChar')(doc)
            xe_fields: list[XEField] = [
                {'anchor': 'a1', 'start_elem': fld_chars[0]},
                {'text': '', 'anchor': 'a2', 'start_elem': fld_chars[0]},
                {'text': 'Beta', 'anchor': 'a3', 'start_elem': fld_chars[0]},
                {'text': 'Delta', 'anchor': 'a4', 'start_elem': fld_chars[0]},
            ]
            selected = get_applicable_xe_fields({'letter-range': 'A-C'}, xe_fields, ns.XPath, ns.expand)
            self.assertEqual([xe.get('text') for xe in selected], ['Beta'])

            indices: tuple[ParsedField, ...] = ({}, {'heading': 'A'})
            for idx in indices:
                tree = etree.fromstring(f'''
                <w:document xmlns:w="{w}">
                  <w:body>
                    <w:p>
                      <w:r><w:fldChar w:fldCharType="begin"/></w:r>
                      <w:r><w:t>cached</w:t></w:r>
                      <w:r><w:fldChar w:fldCharType="end"/></w:r>
                    </w:p>
                  </w:body>
                </w:document>
                ''')
                fc = ns.XPath('//w:fldChar')(tree)
                field = Field(fc[0])
                field.end = fc[1]
                hyperlinks, blocks = process_index(field, idx, xe_fields, Log(), ns.XPath, ns.expand)
                self.assertEqual(len(blocks), 4)
                self.assertEqual({anchor for anchor, _ in hyperlinks}, {'a1', 'a2', 'a3', 'a4'})

    suite = unittest.TestLoader().loadTestsFromTestCase(TestParseFields)
    if return_tests:
        return suite
    unittest.TextTestRunner(verbosity=4).run(suite)


if __name__ == '__main__':
    test_parse_fields()
