#!/usr/bin/env python
# License: GPLv3 Copyright: 2012, Kovid Goyal <kovid@kovidgoyal.net>

import re
from functools import partial
from typing import TYPE_CHECKING, NamedTuple, cast
from xml.sax.saxutils import escape

from lxml import etree

from calibre import my_unichr
from calibre.ebooks.mobi.utils import PolyglotDict, to_base
from calibre.ebooks.oeb.base import EPUB, EPUB_NS, XHTML_NS, extract
from polyglot.builtins import as_bytes

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Iterable

    from lxml.etree import _Element, _Entity

    from calibre.ebooks.oeb.base import Manifest, OEBBook

CHUNK_SIZE = 8192
# epub:type is kept, as kindlegen does, so that semantics such as footnotes
# survive. The epub namespace is declared once on the root, see render()
EPUB_TYPE = EPUB('type')
EPUB_NS_DECL = f' xmlns:epub="{EPUB_NS}"'

# References in links are stored with 10 digits
to_href = partial(to_base, base=32, min_num_digits=10)

# Tags to which kindlegen adds the aid attribute
aid_able_tags = {
    'a',
    'abbr',
    'address',
    'article',
    'aside',
    'audio',
    'b',
    'bdo',
    'blockquote',
    'body',
    'button',
    'cite',
    'code',
    'dd',
    'del',
    'details',
    'dfn',
    'div',
    'dl',
    'dt',
    'em',
    'fieldset',
    'figcaption',
    'figure',
    'footer',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'header',
    'hgroup',
    'i',
    'ins',
    'kbd',
    'label',
    'legend',
    'li',
    'map',
    'mark',
    'meter',
    'nav',
    'ol',
    'output',
    'p',
    'pre',
    'progress',
    'q',
    'rp',
    'rt',
    'samp',
    'section',
    'select',
    'small',
    'span',
    'strong',
    'sub',
    'summary',
    'sup',
    'textarea',
    'time',
    'ul',
    'var',
    'video',
}

_self_closing_pat = re.compile(
    rb'<(?P<tag>%s)(?=[\s/])(?P<arg>[^>]*)/>' % ('|'.join(aid_able_tags | {'script', 'style', 'title', 'head'})).encode('ascii'),
    re.IGNORECASE,
)


def close_self_closing_tags(raw: bytes) -> bytes:
    return _self_closing_pat.sub(rb'<\g<tag>\g<arg>></\g<tag>>', raw)


def tostring(raw: _Element, xml_declaration: bool = False, encoding: str = 'UTF-8', with_tail: bool = True) -> bytes:
    """lxml *sometimes* represents non-ascii characters as hex entities in
    attribute values. I can't figure out exactly what circumstances cause it.
    It seems to happen when serializing a part of a larger tree. Since we need
    serialization to be the same when serializing full and partial trees, we
    manually replace all hex entities with their unicode codepoints."""

    ans = etree.tostring(raw, encoding=str, with_tail=with_tail)
    # lxml declares the epub namespace on the top element of every serialized
    # sub tree, remove it so that full and partial serializations match.
    ans = ans.replace(EPUB_NS_DECL, '')
    if xml_declaration:
        ans = f'<?xml version="1.0" encoding="{encoding}"?>\n' + ans
    return re.sub(r'&#x([0-9A-Fa-f]+);', lambda m: my_unichr(int(m.group(1), 16)), ans).encode(encoding)


class Chunk:
    def __init__(self, raw: bytes, selector: tuple[str, str | None]) -> None:
        self.raw = raw
        self.starts_tags: list[str | None] = []
        self.ends_tags: list[str | None] = []
        self.insert_pos: int | None = None
        self.is_first_chunk = False
        self.selector = "{}-//*[@aid='{}']".format(*selector)

    def __len__(self) -> int:
        return len(self.raw)

    def merge(self, chunk: Chunk) -> None:
        self.raw += chunk.raw
        self.ends_tags = chunk.ends_tags

    def __repr__(self) -> str:
        return f'Chunk(len={len(self.raw)!r} insert_pos={self.insert_pos!r} starts_tags={self.starts_tags!r} ends_tags={self.ends_tags!r})'

    __str__ = __repr__


# Chunker.Chunk shadows Chunk inside the Chunker class body
type TextChunk = Chunk


class Skeleton:
    start_pos: int

    class Metric(NamedTuple):
        start: int
        end: int

    def __init__(self, file_number: int, item: Manifest.Item, root: _Element, chunks: list[Chunk]) -> None:
        self.file_number, self.item = file_number, item
        self.chunks = chunks

        self.skeleton = self.render(root)
        self.body_offset = self.skeleton.find(b'<body')
        self.calculate_metrics(root)

        self.calculate_insert_positions()

    def render(self, root: _Element) -> bytes:
        raw = tostring(root, xml_declaration=True)
        raw = raw.replace(b'<html', (f'<html xmlns="{XHTML_NS}"{EPUB_NS_DECL}').encode('ascii'), 1)
        raw = close_self_closing_tags(raw)
        return raw

    def calculate_metrics(self, root: _Element) -> None:
        self.metrics = {}
        for tag in root.xpath('//*[@aid]'):
            text = (tag.text or '').encode('utf-8')
            raw = close_self_closing_tags(tostring(tag, with_tail=True))
            start_length = len(raw.partition(b'>')[0]) + len(text) + 1
            end_length = len(raw.rpartition(b'<')[-1]) + 1
            self.metrics[tag.get('aid')] = Skeleton.Metric(start_length, end_length)

    def calculate_insert_positions(self) -> None:
        pos = self.body_offset
        for chunk in self.chunks:
            for tag in chunk.starts_tags:
                pos += self.metrics[tag].start
            chunk.insert_pos = pos
            pos += len(chunk)
            for tag in chunk.ends_tags:
                pos += self.metrics[tag].end

    def rebuild(self) -> bytes:
        ans = self.skeleton
        for chunk in self.chunks:
            i = chunk.insert_pos
            ans = ans[:i] + chunk.raw + ans[i:]
        return ans

    def __len__(self) -> int:
        return len(self.skeleton) + sum(len(x.raw) for x in self.chunks)

    @property
    def raw_text(self) -> bytes:
        return b''.join([self.skeleton] + [x.raw for x in self.chunks])


class Chunker:
    class Skel(NamedTuple):
        file_number: int
        name: str
        chunk_count: int
        start_pos: int
        length: int

    class Chunk(NamedTuple):
        insert_pos: int
        selector: str
        file_number: int
        sequence_number: int
        start_pos: int
        length: int

    def __init__(self, oeb: OEBBook, data_func: Callable[[Manifest.Item], _Element], placeholder_map: dict[str, str | None]) -> None:
        self.oeb, self.log = oeb, oeb.log
        self.data = data_func
        self.placeholder_map = placeholder_map

        self.skeletons = []

        # Set this to a list to enable dumping of the original and rebuilt
        # html files for debugging
        orig_dumps = None

        for i, item in enumerate(self.oeb.spine):
            root = self.remove_namespaces(self.data(item))
            # Not //* as libxml2 can take quadratic time to sort its results
            for child in root.xpath('/descendant::*[@aid]'):
                child.set('aid', child.attrib.pop('aid'))  # kindlegen always puts the aid last
            body = root.xpath('//body')[0]
            body.tail = '\n'

            if orig_dumps is not None:
                orig_dumps.append(tostring(root, xml_declaration=True, with_tail=True))
                orig_dumps[-1] = close_self_closing_tags(orig_dumps[-1].replace(b'<html', (f'<html xmlns="{XHTML_NS}"').encode('ascii'), 1))

            # First pass: break up document into rendered strings of length no
            # more than CHUNK_SIZE
            chunks = []
            self.step_into_tag(body, chunks)

            # Second pass: Merge neighboring small chunks within the same
            # skeleton tag so as to have chunks as close to the CHUNK_SIZE as
            # possible.
            chunks = self.merge_small_chunks(chunks)

            # Third pass: Create the skeleton and calculate the insert position
            # for all chunks
            self.skeletons.append(Skeleton(i, item, root, chunks))

        if orig_dumps:  # ty: ignore[redundant-condition]
            self.dump(orig_dumps)

        # Create the SKEL and Chunk tables
        self.skel_table = []
        self.chunk_table = []
        self.create_tables()

        # Set internal links
        text = b''.join(x.raw_text for x in self.skeletons)
        self.text = self.set_internal_links(text, b''.join(x.rebuild() for x in self.skeletons))

    def remove_namespaces(self, root: _Element) -> _Element:
        lang = None
        for attr, val in root.attrib.items():
            if attr.rpartition('}')[-1] == 'lang':
                lang = val

        # Remove all namespace information from the tree. This means namespaced
        # tags have their namespaces removed and all namespace declarations are
        # removed. We have to do this manual cloning of the tree as there is no
        # other way to remove namespace declarations in lxml. This is done so
        # that serialization creates clean HTML 5 markup with no namespaces. We
        # insert the XHTML namespace manually after serialization. The
        # preceding layers should have removed svg and any other non html
        # namespaced tags.
        attrib = {'lang': lang} if lang else {}
        if 'class' in root.attrib:
            attrib['class'] = root.attrib['class']
        if 'style' in root.attrib:
            attrib['style'] = root.attrib['style']
        nroot = etree.Element('html', attrib=attrib, nsmap={'epub': EPUB_NS})
        nroot.text = root.text
        nroot.tail = '\n'

        # Remove Comments and ProcessingInstructions as kindlegen seems to
        # remove them as well
        for tag in root.iterdescendants():
            if tag.tag in {etree.Comment, etree.ProcessingInstruction}:
                extract(tag)

        clones = {root: nroot}
        for tag in root.iterdescendants():
            if tag.tag == etree.Entity:
                elem = etree.Entity(cast('_Entity', tag).name)
            else:
                tn = tag.tag
                assert isinstance(tn, str)  # comments and PIs were removed above and entities are handled separately
                tn = tn.rpartition('}')[-1]
                attrib = {(k if k == EPUB_TYPE else k.rpartition('}')[-1]): v for k, v in tag.attrib.items()}
                try:
                    elem = nroot.makeelement(tn, attrib=attrib)
                except ValueError:
                    if ':' in tn:
                        tn = tn.replace(':', '-')
                    attrib = {k: v for k, v in attrib.items() if k == EPUB_TYPE or ':' not in k}
                    elem = nroot.makeelement(tn, attrib=attrib)
                elem.text = tag.text
            elem.tail = tag.tail
            # descendants of root always have a parent
            clones[cast('_Element', tag.getparent())].append(elem)
            clones[tag] = elem

        return nroot

    def step_into_tag(self, tag: _Element, chunks: list[TextChunk]) -> None:
        aid = tag.get('aid')
        self.chunk_selector = ('P', aid)

        first_chunk_idx = len(chunks)

        # First handle any text
        if tag.text and tag.text.strip():  # Leave pure whitespace in the skel
            chunks.extend(self.chunk_up_text(tag.text))
            tag.text = None

        # Now loop over children
        for child in list(tag):
            raw = tostring(child, with_tail=False)
            if child.tag == etree.Entity:
                chunks.append(Chunk(raw, self.chunk_selector))
                if child.tail:
                    chunks.extend(self.chunk_up_text(child.tail))
                tag.remove(child)
                continue
            raw = close_self_closing_tags(raw)
            if len(raw) > CHUNK_SIZE and child.get('aid', None):
                self.step_into_tag(child, chunks)
                if child.tail and child.tail.strip():  # Leave pure whitespace
                    chunks.extend(self.chunk_up_text(child.tail))
                    child.tail = None
            else:
                if len(raw) > CHUNK_SIZE:
                    self.log.warn(f'Tag {child.tag} has no aid and a too large chunk size. Adding anyway.')
                chunks.append(Chunk(raw, self.chunk_selector))
                if child.tail:
                    chunks.extend(self.chunk_up_text(child.tail))
                tag.remove(child)

        if len(chunks) <= first_chunk_idx and chunks:
            raise ValueError('Stepped into a tag that generated no chunks.')

        # Mark the first and last chunks of this tag
        if chunks:
            chunks[first_chunk_idx].starts_tags.append(aid)
            chunks[-1].ends_tags.append(aid)
            my_chunks = chunks[first_chunk_idx:]
            if my_chunks:
                my_chunks[0].is_first_chunk = True
        self.chunk_selector = ('S', aid)

    def chunk_up_text(self, text: str) -> list[TextChunk]:
        btext = escape(text).encode('utf-8')
        ans = []

        def split_multibyte_text(raw: bytes) -> tuple[bytes, bytes]:
            if len(raw) <= CHUNK_SIZE:
                return raw, b''
            l = raw[:CHUNK_SIZE]
            l = l.decode('utf-8', 'ignore').encode('utf-8')
            return l, raw[len(l) :]

        start, rest = split_multibyte_text(btext)
        ans.append(start)
        while rest:
            start, rest = split_multibyte_text(rest)
            ans.append(b'<span class="AmznBigTextBlock">' + start + b'</span>')
        return [Chunk(x, self.chunk_selector) for x in ans]

    def merge_small_chunks(self, chunks: list[TextChunk]) -> list[TextChunk]:
        ans = chunks[:1]
        for chunk in chunks[1:]:
            prev = ans[-1]
            if (
                chunk.starts_tags  # Starts a tag in the skel
                or len(chunk) + len(prev) > CHUNK_SIZE  # Too large
                or prev.ends_tags  # Prev chunk ended a tag
            ):
                ans.append(chunk)
            else:
                prev.merge(chunk)
        return ans

    def create_tables(self) -> None:
        sp = 0
        for s in self.skeletons:
            s.start_pos = sp
            sp += len(s)
        self.skel_table = [Chunker.Skel(s.file_number, f'SKEL{s.file_number:010}', len(s.chunks), s.start_pos, len(s.skeleton)) for s in self.skeletons]

        num = 0
        for skel in self.skeletons:
            cp = 0
            for chunk in skel.chunks:
                assert chunk.insert_pos is not None  # set in Skeleton.calculate_insert_positions()
                self.chunk_table.append(Chunker.Chunk(chunk.insert_pos + skel.start_pos, chunk.selector, skel.file_number, num, cp, len(chunk.raw)))
                cp += len(chunk.raw)
                num += 1

    def set_internal_links(self, text: bytes, rebuilt_text: bytes) -> bytes:
        """Update the internal link placeholders to point to the correct
        location, based on the chunk table."""
        # A kindle:pos:fid:off link contains two base 32 numbers of the form
        # XXXX:YYYYYYYYYY
        # The first number is an index into the chunk table and the second is
        # an offset from the start of the chunk to the start of the tag pointed
        # to by the link.
        aid_map = PolyglotDict()  # Map of aid to (fid, offset_from_start_of_chunk, offset_from_start_of_text)
        chunk_table = self.chunk_table
        last = len(chunk_table) - 1
        # The offsets only increase and a chunk that ends at or before one
        # offset also ends before all later ones, so each search can resume at
        # the chunk the previous aid was found in instead of at the start.
        first = 0
        for match in re.finditer(rb'<[^>]+? [ac]id=[\'"]([cA-Z0-9]+)[\'"]', rebuilt_text):
            offset = match.start()
            pos_fid = None
            for i in range(first, len(chunk_table)):
                chunk = chunk_table[i]
                if chunk.insert_pos <= offset < chunk.insert_pos + chunk.length:
                    pos_fid = (chunk.sequence_number, offset - chunk.insert_pos, offset)
                    first = i
                    break
                if chunk.insert_pos > offset:
                    # This aid is in the skeleton, not in a chunk, so we use
                    # the chunk immediately after
                    pos_fid = (chunk.sequence_number, 0, offset)
                    first = i
                    break
                if i == last:
                    # This can happen for aids very close to the end of the
                    # text (https://bugs.launchpad.net/bugs/1011330)
                    pos_fid = (chunk.sequence_number, offset - chunk.insert_pos, offset)
                    first = i
                    break
            if pos_fid is None:
                raise ValueError(f'Could not find chunk for aid: {match.group(1)!r}')
            aid_map[match.group(1)] = pos_fid

        self.aid_offset_map = aid_map

        def to_placeholder(aid: str | None) -> bytes:
            # aid is only None if the link target has no aid, which cannot happen as <body> always gets an aid
            pos, fid, _ = aid_map[cast('str', aid)]
            pos, fid = to_base(pos, min_num_digits=4), to_href(fid)
            return f'{pos}:off:{fid}'.encode('utf-8')

        placeholder_map = {as_bytes(k): to_placeholder(v) for k, v in self.placeholder_map.items()}

        # Now update the links
        def sub(match: re.Match[bytes]) -> bytes:
            raw = match.group()
            pl = match.group(1)
            try:
                return raw[:-19] + placeholder_map[pl]
            except KeyError:
                pass
            return raw

        return re.sub(rb'<[^>]+(kindle:pos:fid:0000:off:[0-9A-Za-z]{10})', sub, text)

    def dump(self, orig_dumps: list[bytes]) -> None:
        import os
        import shutil
        import tempfile

        tdir = os.path.join(tempfile.gettempdir(), 'skeleton')
        self.log('Skeletons dumped to:', tdir)
        if os.path.exists(tdir):
            shutil.rmtree(tdir)
        orig = os.path.join(tdir, 'orig')
        rebuilt = os.path.join(tdir, 'rebuilt')
        chunks = os.path.join(tdir, 'chunks')
        for x in (orig, rebuilt, chunks):
            os.makedirs(x)
        error = False
        for i, skeleton in enumerate(self.skeletons):
            for j, chunk in enumerate(skeleton.chunks):
                with open(os.path.join(chunks, f'file-{i}-chunk-{j}.html'), 'wb') as f:
                    f.write(chunk.raw)
            oraw, rraw = orig_dumps[i], skeleton.rebuild()
            with open(os.path.join(orig, f'{i:04}.html'), 'wb') as f:
                f.write(oraw)
            with open(os.path.join(rebuilt, f'{i:04}.html'), 'wb') as f:
                f.write(rraw)
            if oraw != rraw:
                error = True
        if error:
            raise ValueError('The before and after HTML differs. Run a diff tool on the orig and rebuilt directories')
        else:
            self.log('Skeleton HTML before and after is identical.')


def find_tests() -> unittest.TestSuite:
    import random
    import unittest

    def make_chunker(spans: Iterable[tuple[int, int]], placeholder_map: dict[str, str | None] | None = None) -> Chunker:
        # Bypass __init__ as it needs a full OEBBook, set_internal_links()
        # only uses the chunk table and the placeholder map
        c = Chunker.__new__(Chunker)
        c.chunk_table = [Chunker.Chunk(insert_pos, f'P-{i}', 0, i, 0, length) for i, (insert_pos, length) in enumerate(spans)]
        c.placeholder_map = placeholder_map or {}
        return c

    def make_text(aids: dict[int, str], size: int) -> bytes:
        # Place a tag with the specified aid at each specified offset
        ans = bytearray(b'x' * size)
        for offset, aid in aids.items():
            tag = f'<p aid="{aid}">'.encode()
            ans[offset : offset + len(tag)] = tag
        return bytes(ans)

    def reference_lookup(chunk_table: list[Chunker.Chunk], offset: int) -> tuple[int, int, int]:
        # Straightforward full scan of the chunk table, used to check the
        # incremental search in set_internal_links()
        for i, chunk in enumerate(chunk_table):
            if chunk.insert_pos <= offset < chunk.insert_pos + chunk.length:
                return chunk.sequence_number, offset - chunk.insert_pos, offset
            if chunk.insert_pos > offset:
                return chunk.sequence_number, 0, offset
            if i == len(chunk_table) - 1:
                return chunk.sequence_number, offset - chunk.insert_pos, offset
        raise ValueError(f'No chunk for offset: {offset}')

    class TestSetInternalLinks(unittest.TestCase):
        def test_aid_positions(self) -> None:
            c = make_chunker([(100, 100), (300, 100), (500, 50)])
            aids = {
                0: 'A',  # in skeleton before first chunk
                120: 'B',  # inside first chunk
                150: 'C',  # inside the same chunk as the previous aid
                250: 'D',  # in skeleton between chunks
                300: 'E',  # at the start of a chunk
                400: 'F',  # at the end (exclusive) of a chunk
                600: 'G',  # past the last chunk
                650: 'H',  # past the last chunk again
            }
            c.set_internal_links(b'', make_text(aids, 700))
            self.assertEqual(
                {k.decode(): v for k, v in c.aid_offset_map.items()},
                {
                    'A': (0, 0, 0),
                    'B': (0, 20, 120),
                    'C': (0, 50, 150),
                    'D': (1, 0, 250),
                    'E': (1, 0, 300),
                    'F': (2, 0, 400),
                    'G': (2, 100, 600),
                    'H': (2, 150, 650),
                },
            )

        def test_no_chunks(self) -> None:
            c = make_chunker([])
            with self.assertRaises(ValueError):
                c.set_internal_links(b'', make_text({0: 'A'}, 50))

        def test_links_are_replaced(self) -> None:
            placeholder = f'kindle:pos:fid:0000:off:{to_href(1)}'
            unknown = f'kindle:pos:fid:0000:off:{to_href(2)}'
            c = make_chunker([(0, 100), (100, 100)], {placeholder: 'B'})
            c.set_internal_links(b'', make_text({10: 'A', 150: 'B'}, 200))
            text = f'<a href="{placeholder}">x</a><a href="{unknown}">y</a>'.encode()
            expected = f'<a href="kindle:pos:fid:{to_base(1, min_num_digits=4)}:off:{to_href(50)}">x</a><a href="{unknown}">y</a>'.encode()
            self.assertEqual(c.set_internal_links(text, make_text({10: 'A', 150: 'B'}, 200)), expected)

        def test_matches_full_scan(self) -> None:
            rng = random.Random(1011330)
            for _ in range(200):
                spans, pos = [], rng.randint(0, 50)
                for _ in range(rng.randint(1, 10)):
                    length = rng.randint(1, 60)
                    spans.append((pos, length))
                    pos += length + rng.choice((0, 0, rng.randint(1, 50)))
                size = pos + 100
                offsets = sorted(rng.sample(range(0, size - 20, 20), rng.randint(1, size // 40)))
                aids = {offset: to_base(i) for i, offset in enumerate(offsets)}
                c = make_chunker(spans)
                c.set_internal_links(b'', make_text(aids, size))
                expected = {aid: reference_lookup(c.chunk_table, offset) for offset, aid in aids.items()}
                self.assertEqual({k.decode(): v for k, v in c.aid_offset_map.items()}, expected)

    class TestRemoveNamespaces(unittest.TestCase):
        def test_epub_type_is_kept(self) -> None:
            from calibre.utils.xml_parse import safe_xml_fromstring

            root = safe_xml_fromstring(
                f'<html xmlns="{XHTML_NS}" xmlns:epub="{EPUB_NS}" xml:lang="en"><body>'
                '<section epub:type="chapter"><p><a type="text/html" epub:type="noteref" href="#n1">1</a></p>'
                '<aside epub:type="footnote" id="n1">Note</aside></section></body></html>'
            )
            nroot = Chunker.__new__(Chunker).remove_namespaces(root)
            a = nroot.xpath('//a')[0]
            self.assertEqual((a.get('type'), a.get(EPUB_TYPE)), ('text/html', 'noteref'))
            self.assertEqual(nroot.get('lang'), 'en')
            # Partial serializations must match the full one, so the namespace
            # is declared only on the root by render()
            self.assertNotIn(b'xmlns', tostring(nroot.xpath('//section')[0]))
            raw = Skeleton.__new__(Skeleton).render(nroot)
            self.assertEqual(raw.count(b'xmlns:epub'), 1)
            parsed = safe_xml_fromstring(raw)
            self.assertEqual([e.get(EPUB_TYPE) for e in parsed.iter('*') if e.get(EPUB_TYPE)], ['chapter', 'noteref', 'footnote'])

        def test_structure_is_kept(self) -> None:
            from calibre.utils.xml_parse import safe_xml_fromstring

            root = safe_xml_fromstring(
                f'<html xmlns="{XHTML_NS}"><head/><!-- c --><body>a<p>b<i>c<b>d</b>e</i>f<i/></p>\n<?pi x?>g<p/>h<p>i<b>j</b></p></body></html>'
            )
            root[-1][-1].append(etree.Entity('nbsp'))
            nroot = Chunker.__new__(Chunker).remove_namespaces(root)
            self.assertEqual(
                tostring(nroot, with_tail=False),
                b'<html><head/><body>a<p>b<i>c<b>d</b>e</i>f<i/></p>\ng<p/>h<p>i<b>j</b>&nbsp;</p></body></html>',
            )

    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestSetInternalLinks)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestRemoveNamespaces))
    return ans


if __name__ == '__main__':
    import unittest

    unittest.TextTestRunner(verbosity=2).run(find_tests())
