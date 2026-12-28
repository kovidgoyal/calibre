#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

"""
Edit metadata in RTF files.
"""

import codecs
import io
import re
from functools import lru_cache
from typing import IO, TYPE_CHECKING, NamedTuple

from calibre import force_unicode
from calibre.ebooks.metadata import MetaInformation, authors_to_string, null_remover, string_to_authors
from calibre.ebooks.rtf2xml.default_encoding import codec_for_code_page
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection, Iterable

    from calibre.ebooks.metadata.book.base import Metadata

# The control words at the start of the header that set the character set, code
# page, default font, default language and \uc, but not formatting of the text
# that follows when there are no font table and stylesheet
header_pat = re.compile(rb'\{\\rtf1?(?:\\(?:ansi|mac|pca?|fbidis|(?:ansicpg|a?deff|a?deflang(?:fe)?|stshf(?:dbch|loch|hich|bi)|uc)\d+)(?![a-zA-Z0-9])\s?)*')
# The control word that starts a group, ignoring the \* destination marker
group_name_pat = re.compile(r'(?:\\\*)?\\([a-zA-Z]+)')
# A {\upr} group, which holds the two copies of a value, one in the code page
# and one in a {\*\ud} group using \u, once the copies are removed from it
empty_upr_pat = re.compile(r'\{(?:\\\*)?\\upr\s*(?:\{(?:\\\*)?\\ud\s*\}\s*)?\}')
# Runs of raw 8-bit characters and of other characters
raw_bytes_pat = re.compile(r'[\x80-\xff]+|[^\x80-\xff]+')
CONTROL_WORD_TEXT = {
    'tab': '\t',
    'line': '\n',
    'par': '\n',
    'emdash': '\u2014',
    'endash': '\u2013',
    'emspace': '\u2003',
    'enspace': '\u2002',
    'qmspace': '\u2005',
    'bullet': '\u2022',
    'lquote': '\u2018',
    'rquote': '\u2019',
    'ldblquote': '\u201c',
    'rdblquote': '\u201d',
}
CONTROL_SYMBOL_TEXT = {'\\': '\\', '{': '{', '}': '}', '~': '\xa0', '_': '\u2011', '\n': '\n', '\r': '\n'}


@lru_cache(maxsize=8)
def lead_bytes(codec: str) -> frozenset[int]:
    """
    The bytes that start a multi-byte character in codec. The byte after one can
    be an ASCII character, including a backslash or brace.
    """
    ans = set()
    for b in range(0x80, 0x100):
        decoder = codecs.getincrementaldecoder(codec)('replace')
        decoder.decode(bytes((b,)))
        if decoder.getstate()[0]:
            ans.add(b)
    return frozenset(ans)


def get_document_info(stream: IO[bytes]) -> tuple[bytes, int] | tuple[None, int]:
    """
    Extract the \\info block from an RTF file.
    Return the info block as a string and the position in the file at which it
    starts.
    @param stream: File like object pointing to the RTF file.
    """
    block_size = 4096
    stream.seek(0)
    found, block = False, b''
    while not found:
        prefix = block[-6:]
        block = prefix + stream.read(block_size)
        actual_block_size = len(block) - len(prefix)
        if len(block) == len(prefix):
            break
        idx = block.find(rb'{\info')
        if idx >= 0:
            found = True
            pos = stream.tell() - actual_block_size + idx - len(prefix)
            stream.seek(pos)
        elif block.find(rb'\sect') > -1:
            break
    if not found:
        return None, 0
    data: list[bytes] = []
    count = 0
    pos = stream.tell()
    # Older versions of calibre inserted the info block before the code page,
    # but wrote only ASCII characters in it
    stream.seek(0)
    lead = lead_bytes(detect_codepage(stream.read(min(pos, 512))))
    stream.seek(pos)
    while True:
        ch = stream.read(1)
        if not ch:
            # The info block is not closed
            break
        if ch == b'\\' or ch[0] in lead:
            data.append(ch + stream.read(1))
            continue
        if ch == b'{':
            count += 1
        elif ch == b'}':
            count -= 1
        data.append(ch)
        if count == 0:
            break
    return b''.join(data), pos


def detect_codepage(header: bytes) -> str:
    # The code page is set by \ansicpg, or else by the character set, which is
    # \ansi (the default), \mac, \pc or \pca, as in RTF Input
    codec = None
    if (match := re.search(rb'\\ansicpg(\d+)', header)) is not None and int(match.group(1)):
        codec = codec_for_code_page(match.group(1).decode('ascii'))
    if codec is None and (match := re.search(rb'\\(mac|pca|pc)(?![a-zA-Z])', header)) is not None:
        codec = codec_for_code_page({b'mac': '10000', b'pc': '437', b'pca': '850'}[match.group(1)])
    return codec or 'cp1252'


@lru_cache(maxsize=8)
def token_pat(codec: str) -> re.Pattern[str]:
    """
    Control words with an optional numeric parameter and delimiting space, hex
    escapes, control symbols, group delimiters, raw double byte characters, whose
    second byte can be a backslash or brace, and runs of other text.
    """
    lead = re.escape(''.join(chr(b) for b in sorted(lead_bytes(codec))))
    double_byte = f'|([{lead}].)' if lead else '|((?!))'  # (?!) never matches
    return re.compile(rf"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{{2}})|\\(.)|([{{}}]){double_byte}|([^\\{{}}{lead}]+)", re.DOTALL)


def default_uc(header: str, codec: str) -> int:
    """
    Return the number of fallback characters after \\uN set by the last \\ucN
    in header that is not in a group other than the {\\rtf group.
    """
    uc, depth = 1, 0
    lead = ''.join(chr(b) for b in sorted(lead_bytes(codec)))
    pat = r'\\uc(\d+)|\\.|([{}])' + (f'|[{re.escape(lead)}].' if lead else '')
    for m in re.finditer(pat, header, re.DOTALL):
        if m.group(2) == '{':
            depth += 1
        elif m.group(2) == '}':
            depth -= 1
        elif m.group(1) is not None and depth == 1:
            uc = int(m.group(1))
    return uc


def txt2rtf(text: str) -> str:
    buf = io.StringIO()
    for x in text:
        val = ord(x)
        if x in '\\{}':
            buf.write('\\' + x)
        elif val == 160:
            buf.write(r'\~')
        elif val <= 127:
            buf.write(x)
        elif val <= 0xFFFF:
            # \u takes a signed 16-bit value, ? is the single (\uc1) fallback character
            buf.write(f'\\u{val - 0x10000 if val > 0x7FFF else val}?')
        else:
            # Characters outside the BMP are written as a UTF-16 surrogate pair
            val -= 0x10000
            buf.write(f'\\u{(0xD800 | (val >> 10)) - 0x10000}?\\u{(0xDC00 | (val & 0x3FF)) - 0x10000}?')
    return buf.getvalue()


def encode(unistr: str | bytes) -> str:
    if not isinstance(unistr, str):
        unistr = force_unicode(unistr)
    # Raw line endings are ignored by RTF readers. Escape the text first,
    # so a literal backslash followed by "line" stays literal.
    ans = txt2rtf(unistr).replace('\r\n', '\n').replace('\r', '\n').replace('\n', r'\line ')
    # txt2rtf() writes one fallback character after each \u, the file being
    # edited may set \uc to a different number
    return r'\uc1 ' + ans if any(ord(c) > 127 and c != '\xa0' for c in unistr) else ans


def decode(raw: str, codec: str, uc: int = 1) -> str:
    """
    Decode RTF text. Hex escapes and raw 8-bit characters are bytes in the code
    page codec. \\uN is a signed or unsigned UTF-16 code unit, characters outside
    the BMP are surrogate pairs, and it is followed by \\ucN fallback characters
    that are skipped. uc is the number of fallback characters at the start.
    """
    # https://en.wikipedia.org/wiki/Rich_Text_Format#Character_encoding
    ans: list[str] = []
    # Keeps the first byte of a double byte character until the second, which
    # Word writes as an ASCII character, not a hex escape, when it is one
    decoder = codecs.getincrementaldecoder(codec)('replace')
    high_surrogate = 0
    skip = 0
    uc_stack: list[int] = []

    def add_bytes(b: bytes) -> None:
        flush_surrogate()
        ans.append(decoder.decode(b))

    def flush_bytes() -> None:
        ans.append(decoder.decode(b'', True))
        decoder.reset()

    def trail_byte_expected() -> bool:
        return bool(decoder.getstate()[0])

    def flush_surrogate() -> None:
        nonlocal high_surrogate
        if high_surrogate:
            ans.append('\ufffd')
            high_surrogate = 0

    def text(x: str) -> None:
        flush_bytes()
        flush_surrogate()
        ans.append(x)

    def code_unit(val: int) -> None:
        nonlocal high_surrogate
        flush_bytes()
        if 0xDC00 <= val <= 0xDFFF and high_surrogate:
            ans.append(chr(0x10000 + ((high_surrogate - 0xD800) << 10) + (val - 0xDC00)))
            high_surrogate = 0
        elif 0xD800 <= val <= 0xDBFF:
            flush_surrogate()
            high_surrogate = val
        else:
            text('\ufffd' if 0xDC00 <= val <= 0xDFFF else chr(val))

    for match in token_pat(codec).finditer(raw):
        word, param, hexbyte, symbol, delim, double_byte, plain = match.groups()
        if delim:
            # Fallback characters do not extend past the end of a group and
            # \uc applies only to the group it is in
            skip = 0
            if delim == '{':
                uc_stack.append(uc)
            elif uc_stack:
                uc = uc_stack.pop()
            continue
        if plain is not None:
            # Line breaks in RTF are not part of the text
            plain = plain.replace('\r', '').replace('\n', '')
            if skip:
                n = min(skip, len(plain))
                plain, skip = plain[n:], skip - n
            for chunk in raw_bytes_pat.findall(plain):
                if chunk[0] >= '\x80':
                    add_bytes(chunk.encode('latin-1'))
                else:
                    if trail_byte_expected():
                        add_bytes(chunk[0].encode('ascii'))
                        chunk = chunk[1:]
                    if chunk:
                        text(chunk)
            continue
        if double_byte:
            if skip:
                skip -= 1
            else:
                add_bytes(double_byte.encode('latin-1'))
            continue
        if skip:
            # Hex escapes, control words and control symbols each count as one
            # fallback character
            skip -= 1
            continue
        if word is not None:
            if word == 'u' and param is not None:
                val = int(param)
                if 0xFFFF < val <= 0x10FFFF:
                    # Older versions of calibre wrote characters outside the BMP
                    # as a single \\uN
                    text(chr(val))
                else:
                    code_unit(val % 0x10000)
                skip = uc
            elif word == 'uc' and param is not None:
                uc = int(param)
            elif word in CONTROL_WORD_TEXT:
                text(CONTROL_WORD_TEXT[word])
        elif hexbyte is not None:
            add_bytes(bytes((int(hexbyte, 16),)))
        elif symbol in '\\{}' and trail_byte_expected():
            add_bytes(symbol.encode('ascii'))
        elif symbol in CONTROL_SYMBOL_TEXT:
            text(CONTROL_SYMBOL_TEXT[symbol])
    flush_bytes()
    flush_surrogate()
    # Word reads \\line as a vertical tab, which it saves as \\'0b, and it
    # saves newlines in values as raw carriage returns and line feeds in \\'xx
    return ''.join(ans).replace('\r\n', '\n').replace('\r', '\n').replace('\x0b', '\n')


class Group(NamedTuple):
    name: str
    start: int
    content_start: int
    end: int
    parent: str


def groups_in(rtf: str, codec: str) -> list[Group]:
    """
    Return the groups in rtf in document order. The name of a group is the
    control word it starts with and end is the index after its closing brace.
    """
    ans: list[Group] = []
    stack: list[tuple[int, int, str]] = []
    lead = lead_bytes(codec)
    i = 0
    while i < len(rtf):
        c = rtf[i]
        if c == '\\' or ord(c) in lead:
            i += 2
            continue
        if c == '{':
            m = group_name_pat.match(rtf, i + 1)
            stack.append((i, m.end() if m else i + 1, m.group(1) if m else ''))
        elif c == '}' and stack:
            start, content_start, name = stack.pop()
            ans.append(Group(name, start, content_start, i + 1, stack[-1][2] if stack else ''))
        i += 1
    ans.sort(key=lambda g: g.start)
    return ans


def get_field(info: str, name: str, codec: str, uc: int) -> str | None:
    groups = [g for g in groups_in(info, codec) if g.name == name]
    if not groups:
        return None
    # Writers such as LibreOffice put the value in a {\upr} group twice, once
    # in the code page, where characters not in it are lost, and once in a
    # {\*\ud} group using \u
    g = next((g for g in groups if g.parent == 'ud'), groups[0])
    # Strip the white space in the RTF, not in the text, where it can come from
    # \\~, \\tab or \\par
    return decode(info[g.content_start : g.end - 1].strip(' \t\r\n'), codec, uc)


def get_metadata(stream: IO[bytes]) -> Metadata:
    """
    Return metadata as a L{MetaInfo} object
    """
    stream.seek(0)
    if stream.read(5) != rb'{\rtf':
        return MetaInformation(_('Unknown'))
    block, pos = get_document_info(stream)
    if not block:
        return MetaInformation(_('Unknown'))

    codec = info_codec(stream, block, pos)
    stream.seek(0)
    uc = default_uc(stream.read(pos).decode('latin-1'), codec)
    info = block.decode('latin-1')

    def field(name: str) -> str | None:
        return get_field(info, name, codec, uc)

    mi = MetaInformation(field('title') or _('Unknown'))
    if author := field('author'):
        # Older versions of calibre separated authors with commas, but a comma
        # can also be part of the name of a single author, as in Smith, John or
        # King, Jr., which is more common
        mi.authors = string_to_authors(author)
    if comments := field('subject'):
        mi.comments = comments
    if tags := field('category'):
        mi.tags = list(filter(None, (x.strip() for x in tags.split(','))))
    if publisher := field('manager'):
        mi.publisher = publisher
    return mi


def info_codec(stream: IO[bytes], block: bytes, pos: int) -> str:
    stream.seek(0)
    head = stream.read(pos + len(block) + 512)
    # Older versions of calibre inserted the info block before the control
    # words that set the code page
    return detect_codepage((head[:pos] + head[pos + len(block) :])[:512])


def null_if_blank(val: str | bytes | None) -> str | None:
    # The white space at the ends of a value is not read, so a value of only
    # white space is null
    if isinstance(val, bytes):
        val = force_unicode(val)
    return val if val and val.strip(' \t\r\n') else None


def join_tags(tags: Iterable[str] | None) -> str | None:
    # Empty tags are not read
    return null_if_blank(', '.join(t for t in tags or () if t.strip()))


def create_metadata(stream: IO[bytes], options: Metadata) -> None:
    md = [r'{\info']
    if options.title:
        title = encode(options.title)
        md.append(rf'{{\title {title}}}')
    if options.authors:
        au = options.authors
        if not isinstance(au, (str, bytes)):
            au = authors_to_string(au)
        author = encode(au)
        md.append(rf'{{\author {author}}}')
    comp = options.comment if hasattr(options, 'comment') else options.comments
    comp = null_if_blank(comp if isinstance(comp, (str, bytes)) else None)
    if comp:
        comment = encode(comp)
        md.append(rf'{{\subject {comment}}}')
    publisher = null_if_blank(options.publisher)
    if publisher:
        publisher = encode(publisher)
        md.append(rf'{{\manager {publisher}}}')
    tags = join_tags(options.tags)
    if tags:
        tags = encode(tags)
        md.append(rf'{{\category {tags}}}')
    if len(md) > 1:
        md.append('}')
        stream.seek(0)
        src = stream.read()
        # Put the info group after the control words at the start of the
        # header, as the code page is looked for there
        m = header_pat.match(src)
        idx = m.end() if m else 6
        ans = src[:idx] + ''.join(md).encode('ascii') + src[idx:]
        stream.seek(0)
        stream.write(ans)


def remove_spans(text: str, spans: list[tuple[int, int]], start: int, end: int) -> str:
    """
    Return text[start:end] without the spans in it, ignoring spans that are
    inside an earlier one.
    """
    parts: list[str] = []
    prev = start
    for s, e in sorted(spans):
        if s >= prev and e <= end:
            parts.append(text[prev:s])
            prev = e
    parts.append(text[prev:end])
    return ''.join(parts)


def set_metadata(stream: IO[bytes], options: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
    """
    Modify/add RTF metadata in stream
    @param options: Object with metadata attributes title, author, comment, category
    @param apply_null: Remove the fields that are null in options from stream
    @param null_fields: Remove only these fields from stream if they are null in options
    """
    src, pos = get_document_info(stream)
    if src is None:
        create_metadata(stream, options)
        return
    # The info block can contain raw 8-bit characters, keep them unchanged
    info = src.decode('latin-1')
    olen = len(src)
    codec = info_codec(stream, src, pos)
    remove_null = null_remover(apply_null, null_fields)

    def replace_or_create(info: str, name: str, val: str) -> str:
        group = rf'{{\{name} {encode(val)}}}'
        groups = [g for g in groups_in(info, codec) if g.name == name]
        if not groups:
            # Add it before the closing brace of the info group
            return info[:-1] + group + '}' if info.endswith('}') else info + group
        # Replace every copy of the value, such as the two that LibreOffice writes
        for g in reversed(groups):
            info = info[: g.start] + group + info[g.end :]
        return info

    def remove(info: str, name: str) -> str:
        groups = groups_in(info, codec)
        spans = [(g.start, g.end) for g in groups if g.name == name]
        # Remove the {\upr} group that holds the two copies of the value as
        # well, if nothing else is left in it
        for g in groups:
            if g.name == 'upr':
                rest = remove_spans(info, spans, g.start, g.end)
                if rest != info[g.start : g.end] and empty_upr_pat.fullmatch(rest):
                    spans.append((g.start, g.end))
        return remove_spans(info, spans, 0, len(info))

    def set_field(info: str, name: str, field: str, val: str | bytes | None) -> str:
        val = null_if_blank(val)
        if val:
            return replace_or_create(info, name, val)
        return remove(info, name) if remove_null(field) else info

    if options.title is not None:
        info = replace_or_create(info, 'title', options.title)
    info = set_field(info, 'subject', 'comments', options.comments)
    if options.authors is not None:
        info = replace_or_create(info, 'author', authors_to_string(options.authors))
    info = set_field(info, 'category', 'tags', join_tags(options.tags))
    info = set_field(info, 'manager', 'publisher', options.publisher)
    stream.seek(pos + olen)
    after = stream.read()
    stream.seek(pos)
    stream.truncate()
    stream.write(info.encode('latin-1'))
    stream.write(after)


def find_tests() -> unittest.TestSuite:
    import unittest
    from io import BytesIO

    from calibre.ebooks.metadata.book.base import Metadata

    class Test(unittest.TestCase):
        def test_rtf_metadata(self) -> None:
            stream = BytesIO(rb'{\rtf1\ansi\ansicpg1252}')
            m = Metadata('Test ø̄title', ['Author One', 'Author БTwo'])
            m.tags = ['tag1', '見tag2']
            m.comments = '<p>some ⊹comments</p>'
            m.publisher = 'publiSher'
            set_metadata(stream, m)
            stream.seek(0)
            o = get_metadata(stream)
            for attr in 'title authors publisher comments tags'.split():
                self.assertEqual(getattr(m, attr), getattr(o, attr))

        def test_rtf_metadata_line_breaks(self) -> None:
            m = Metadata('Title', ['Writer'])
            m.comments = 'One\r\nTwo\n\nThree\r4. Café {text}\\line'
            for src in (rb'{\rtf1\ansi\pard Body}', rb'{\rtf1\ansi{\info{\subject Old}}\pard Body}'):
                with self.subTest(src=src):
                    stream = BytesIO(src)
                    set_metadata(stream, m)
                    self.assertEqual(get_metadata(stream).comments, 'One\nTwo\n\nThree\n4. Café {text}\\line')
                    self.assertTrue(stream.getvalue().endswith(rb'\pard Body}'))

        def test_rtf_metadata_truncated(self) -> None:
            # A file that ends inside the info block
            self.assertEqual(get_metadata(BytesIO(rb'{\rtf1\ansi{\info{\title Truncated}{\author A')).title, 'Truncated')

        def test_rtf_metadata_read(self) -> None:
            def t(rtf: bytes, title: str, authors: list[str] | None = None) -> None:
                mi = get_metadata(BytesIO(rtf))
                self.assertEqual(mi.title, title)
                if authors is not None:
                    self.assertEqual(mi.authors, authors)

            # LibreOffice: no \ansicpg, so cp1252, and the Unicode copy of values in \upr groups
            t(rb"{\rtf1\ansi{\info{\upr{\title Caf\'e9 \'3f}{\*\ud{\title Caf\u233\'e9 \u1041\'3f}}}{\author Jos\'e9}}}", 'Café Б', ['José'])
            # calibre RTF Output: signed \u, surrogate pairs and authors separated by &
            t(rb'{\rtf1\ansi\ansicpg1252\uc1{\info{\title \u-10916?\u-10179?\u-8704?}{\author A B & C D, Jr.}}}', '한😀', ['A B', 'C D, Jr.'])
            # TextEdit: unsigned \u, \uc0 and line breaks
            t(b"{\\rtf1\\ansi\\ansicpg1252\n{\\info\n{\\title Caf\\'e9 \\uc0\\u38263 \\u55357 \\u56832 }}}", 'Café 長😀')
            # Double byte code pages, \uc2 and raw 8-bit characters
            t(rb"{\rtf1\ansi\ansicpg932{\info{\title \'82\'a0{\uc2\u12356\'82\'a2}}}}", 'あい')
            t(b'{\\rtf1\\ansi\\ansicpg1251{\\info{\\title \xc2\xee\xe9\xed\xe0}}}', 'Война')
            t(rb"{\rtf1\mac{\info{\title Caf\'8e}}}", 'Café')
            # Escapes, symbols and an unpaired surrogate
            t(rb'{\rtf1{\info{\title a\}b\{c\\ It\rquote s\~x\u-10179?}}}', 'a}b{c\\ It\N{RIGHT SINGLE QUOTATION MARK}s\xa0x\ufffd')
            # A comma is part of the name of a single author
            t(rb'{\rtf1{\info{\author King, Jr.}}}', _('Unknown'), ['King, Jr.'])
            # Word: escaped first and ASCII second byte of double byte characters, also raw
            t(rb"{\rtf1\ansi\ansicpg932{\info{\title \'83e\'83X\'83g\'83\\}}}", 'テストソ')
            t(b'{\\rtf1\\ansi\\ansicpg932{\\info{\\title \x83e\x83\\}{\\author \x83}}}}', 'テソ', ['マ'])
            # \uc set in the header, with groups before the info block
            t(rb'{\rtf1\ansi\uc0{\fonttbl{\f0\uc2 X;}}{\info{\title \u38263 X}}}', '\u9577X')
            # A single \uN outside the BMP and white space from control symbols, as older versions of calibre wrote them
            t(rb'{\rtf1{\info{\title  \u128512?\~ }}}', '\U0001f600\xa0')
            # Line breaks as Word saves them
            t(rb"{\rtf1{\info{\title a\'0bb\'0dc\'0ad\'0d\'0ae}}}", 'a\nb\nc\nd\ne')
            # An info block before the code page, as older versions of calibre wrote it
            t(rb'{\rtf1{\info{\title ' + b'x' * 600 + rb"}{\author \'c2}}\ansi\ansicpg1251 text}", 'x' * 600, ['В'])

        def test_rtf_metadata_write(self) -> None:
            m = Metadata('A {b} c\\', ['Martin Luther King, Jr.', 'Ann 😀'])
            m.comments = '<p>\\emph{x} and a { brace</p>'
            for src in (
                rb'{\rtf1\ansi\ansicpg1251\deff0{\fonttbl{\f0 X;}}text}',
                rb"{\rtf1\ansi{\info{\upr{\title Caf\'e9}{\*\ud{\title Caf\u233\'e9}}}}text}",
                b'{\\rtf1\\ansi\\ansicpg1251{\\info{\\title x\\}y}{\\operator \xc2\xee}}text}',
            ):
                stream = BytesIO(src)
                set_metadata(stream, m)
                raw = stream.getvalue()
                o = get_metadata(stream)
                self.assertEqual((o.title, o.authors, o.comments), (m.title, m.authors, m.comments))
                unescaped = re.sub(rb'\\.', b'', raw)
                self.assertEqual(unescaped.count(b'{'), unescaped.count(b'}'))
                self.assertTrue(raw.endswith(b'text}'))
            # Raw 8-bit characters in the rest of the info block are kept
            self.assertIn(b'{\\operator \xc2\xee}', raw)
            # A new info group comes after the control words of the header
            stream = BytesIO(rb'{\rtf1\ansi\ansicpg1251\deff0{\fonttbl{\f0 X;}}text}')
            set_metadata(stream, m)
            self.assertTrue(stream.getvalue().startswith(rb'{\rtf1\ansi\ansicpg1251\deff0{\info{\title '))
            # but before formatting of the text
            stream = BytesIO(rb'{\rtf1\ansi\pard\plain\f0 Hello}')
            set_metadata(stream, m)
            self.assertTrue(stream.getvalue().startswith(rb'{\rtf1\ansi{\info{\title '))
            # A single author with a comma and a title with white space at the ends
            m = Metadata('\xa0x\xa0', ['Martin Luther King, Jr.'])
            stream = BytesIO(rb'{\rtf1\ansi text}')
            set_metadata(stream, m)
            o = get_metadata(stream)
            self.assertEqual((o.title, o.authors), (m.title, m.authors))
            # A raw double byte character with a brace as its second byte is kept
            stream = BytesIO(b'{\\rtf1\\ansi\\ansicpg932{\\info{\\title \x83}}{\\operator \x83\\}}text}')
            set_metadata(stream, m)
            raw = stream.getvalue()
            self.assertTrue(raw.startswith(b'{\\rtf1\\ansi\\ansicpg932{\\info{\\title \\~x\\~}{\\operator \x83\\}{\\author '))
            self.assertTrue(raw.endswith(b'}}text}'))
            o = get_metadata(stream)
            self.assertEqual((o.title, o.authors), (m.title, m.authors))

        def test_rtf_metadata_clear(self) -> None:
            def roundtrip(src: bytes, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> tuple[Metadata, bytes]:
                stream = BytesIO(src)
                set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields)
                return get_metadata(stream), stream.getvalue()

            # A publisher in a {\upr} group, as LibreOffice writes values that are not in the code page
            src = (
                rb'{\rtf1\ansi{\info{\title Old}{\subject Old comments}'
                rb"{\upr{\manager Caf\'e9}{\*\ud{\manager Caf\u233\'e9}}}{\category Alpha, Beta}{\operator Op}}text}"
            )
            mi = Metadata('New', ['New Author'])
            # Null fields are kept, including the tags, which used to be emptied
            o, raw = roundtrip(src, mi)
            self.assertEqual((o.comments, o.publisher, o.tags), ('Old comments', 'Café', ['Alpha', 'Beta']))
            # unless they are in null_fields
            o, raw = roundtrip(src, mi, null_fields=('tags', 'publisher'))
            self.assertEqual((o.comments, o.publisher, o.tags), ('Old comments', None, []))
            # and removed with apply_null
            o, raw = roundtrip(src, mi, apply_null=True)
            self.assertEqual((o.title, o.authors, o.comments, o.publisher, o.tags), ('New', ['New Author'], None, None, []))
            self.assertEqual(raw, rb'{\rtf1\ansi{\info{\title New}{\operator Op}{\author New Author}}text}')
            # Values that are not read back are null
            mi.comments, mi.publisher, mi.tags = ' \n', '', [' ']
            self.assertEqual(roundtrip(src, mi)[1], src.replace(rb'{\title Old}', rb'{\title New}').replace(rb'}text}', rb'{\author New Author}}text}'))
            self.assertEqual(roundtrip(src, mi, apply_null=True)[1], raw)
            # New values are written
            mi.comments, mi.publisher, mi.tags = 'C', 'P', ['T', ' ', 'U']
            o, raw = roundtrip(src, mi, apply_null=True)
            self.assertEqual((o.comments, o.publisher, o.tags), ('C', 'P', ['T', 'U']))
            # A {\upr} group with a group in its value is removed, one that holds other values and an empty one are kept
            mi = Metadata('New', ['New Author'])
            o, raw = roundtrip(
                rb'{\rtf1\ansi{\info{\upr{\manager a{\uc2\u233 xx}} {\*\ud {\manager a}}}{\upr{\subject x}{\title y}}{\upr}}text}', mi, apply_null=True
            )
            self.assertEqual(raw, rb'{\rtf1\ansi{\info{\upr{\title New}}{\upr}{\author New Author}}text}')
            # A raw double byte character with a brace as its second byte
            o, raw = roundtrip(b'{\\rtf1\\ansi\\ansicpg932{\\info{\\subject \x83}}{\\operator \x83\\}}text}', mi, apply_null=True)
            self.assertEqual(raw, b'{\\rtf1\\ansi\\ansicpg932{\\info{\\operator \x83\\}{\\title New}{\\author New Author}}text}')
            # A file without an info block
            o, raw = roundtrip(rb'{\rtf1\ansi text}', mi, apply_null=True)
            self.assertEqual(raw, rb'{\rtf1\ansi {\info{\title New}{\author New Author}}text}')
            # with values that are not read back
            mi.comments, mi.publisher, mi.tags = ' \n', ' ', [' ']
            self.assertEqual(roundtrip(rb'{\rtf1\ansi text}', mi)[1], raw)
            # A {\*\upr} group is removed as well
            mi = Metadata('New', ['New Author'])
            o, raw = roundtrip(rb'{\rtf1\ansi{\info{\*\upr{\manager X}{\*\ud{\manager X}}}{\operator Op}}text}', mi, apply_null=True)
            self.assertEqual(raw, rb'{\rtf1\ansi{\info{\operator Op}{\title New}{\author New Author}}text}')

        def test_ebook_meta_clear_fields(self) -> None:
            from calibre.ebooks.metadata.cli import do_set_metadata, option_parser

            src = rb'{\rtf1\ansi{\info{\title Old}{\subject Old comments}{\manager Pub}{\category Alpha, Beta}}text}'
            stream = BytesIO(src)
            opts = option_parser().parse_args(['x.rtf', '--tags', '', '--publisher', ' ', '--title', 'New'])[0]
            do_set_metadata(opts, get_metadata(stream), stream, 'rtf')
            # The fields set to an empty value are removed, the others are kept
            self.assertEqual(stream.getvalue(), rb'{\rtf1\ansi{\info{\title New}{\subject Old comments}{\author Unknown}}text}')

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
