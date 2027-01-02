# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read content from txt file.
"""

import os
import re
from typing import TYPE_CHECKING

import regex

from calibre import prepare_string_for_xml, xml_replace_entities
from calibre.ebooks.conversion.preprocess import DocAnalysis
from calibre.ebooks.metadata.opf2 import OPFCreator
from calibre.utils.cleantext import clean_ascii_chars
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from xml.etree.ElementTree import Element

    from markdown import Extension, Markdown

    from calibre.ebooks.metadata.book.base import Metadata

HTML_TEMPLATE = '<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8"/><title>%s </title></head><body>\n%s\n</body></html>'

# Used to detect Textile images, see Textile.image() for the full syntax. The
# source must look like a path, URL or image file name, as otherwise exclamation
# marks in normal text would match. Repeats are bounded and possessive to keep
# matching time linear in the size of the text.
TEXTILE_IMAGE_PAT = re.compile(
    r'''
    (?<!!)!                 # opening !, not in a run of them
    (?:
        \([^)\n]{1,200}\)   # class
        |\{[^}\n]{1,200}\}  # style
        |\[[^]\n]{1,200}\]  # language
        |[<>=]              # alignment
    ){,8}+
    (?=[^\s(!]*(?:/\w|\.(?i:avif|bmp|gif|jpe?g|jxl|png|svg|tiff?|webp)\b))
    [^\s(!]++               # source
    (?:[ ]?\([^)\n]{1,200}\))?  # title
    !                       # closing !
    ''',
    re.VERBOSE,
)


def clean_txt(txt: str | bytes) -> str:
    """
    Run transformations on the text to put it into
    consistent state.
    """
    if isinstance(txt, bytes):
        txt = txt.decode('utf-8', 'replace')
    # Strip whitespace from the end of the line. Also replace
    # all line breaks with \n.
    txt = '\n'.join([line.rstrip() for line in txt.splitlines()])

    # Replace whitespace at the beginning of the line with &nbsp;
    txt = re.sub(r'(?m)(?<=^)([ ]{2,}|\t+)(?=.)', '&nbsp;' * 4, txt)

    # Condense redundant spaces
    txt = re.sub(r'[ ]{2,}', ' ', txt)

    # Remove blank space from the beginning and end of the document.
    txt = re.sub(r'^\s+(?=.)', '', txt)
    txt = re.sub(r'(?<=.)\s+$', '', txt)
    # Remove excessive line breaks.
    txt = re.sub(r'\n{5,}', '\n\n\n\n', txt)
    # remove ASCII invalid chars : 0 to 8 and 11-14 to 24
    txt = clean_ascii_chars(txt)

    return txt


def split_long_paragraphs(paragraphs: list[str], epub_split_size_kb: int, *, smarten_punctuation: bool = False) -> list[str]:
    """
    Ensure there are split points for converting to EPUB, by splitting those
    paragraphs of escaped text that would prevent the EPUB splitter from
    meeting the size limit. A mis-detected paragraph type can result in the
    entire document being one giant paragraph. In this case the EPUB splitter
    will not be able to determine where to split the file to accommodate the
    EPUB file size limitation and will fail. All other paragraphs are left
    alone, as splitting them is visible to the reader.
    """
    from calibre.ebooks.oeb.transforms.split import MIN_SPLIT_SIZE

    paragraph_markup_size = 32  # <p class="calibre1"></p> and a newline
    page_markup_size = 512  # everything outside <body>

    def size_of(raw: bytes) -> int:
        return len(raw) + paragraph_markup_size + (smartened_growth(raw) if smarten_punctuation else 0)

    limit = epub_split_size_kb * 1024
    pieces = [x.encode('utf-8') for x in paragraphs]
    sizes = [size_of(x) for x in pieces]
    if sum(sizes) + page_markup_size <= limit:
        return paragraphs

    # Leave some space for markup added to very large paragraphs later in the conversion
    max_size = limit - min(32 * 1024, limit // 8)
    # Chunks of this size can always be separated from their neighbors
    chunk_size = min(max_size, limit - 2 * MIN_SPLIT_SIZE) if limit > 2 * MIN_SPLIT_SIZE else limit // 2

    def size_of_inseparable_neighbors(indices: Iterable[int]) -> int:
        # The EPUB splitter does not create files smaller than MIN_SPLIT_SIZE
        ans = 0
        for i in indices:
            if ans + sizes[i] >= MIN_SPLIT_SIZE:
                break
            ans += sizes[i]
        return ans

    def needs_split(i: int) -> bool:
        size = sizes[i]
        if size - paragraph_markup_size <= chunk_size:
            return False
        if size > max_size:
            return True
        before = size_of_inseparable_neighbors(range(i - 1, -1, -1))
        after = size_of_inseparable_neighbors(range(i + 1, len(sizes)))
        return before + size + after + page_markup_size > limit

    # Splitting a paragraph can leave a small chunk next to another paragraph,
    # which must then be checked again.
    i = 0
    while i < len(pieces):
        if needs_split(i):
            chunks = list(split_escaped_text(pieces[i], chunk_size, smarten_punctuation=smarten_punctuation))
            pieces[i : i + 1] = chunks
            sizes[i : i + 1] = map(size_of, chunks)
            # Only the closest paragraph that is large enough to be split can be affected
            i -= 1
            while i > 0 and sizes[i] < MIN_SPLIT_SIZE:
                i -= 1
            i = max(0, i)
        else:
            i += 1
    return [x.decode('utf-8') for x in pieces]


def convert_basic(txt: str | bytes, title: str = '', epub_split_size_kb: int = 0, *, smarten_punctuation: bool = False) -> str:
    """
    Converts plain text to html by putting all paragraphs in
    <p> tags. It condense and retains blank lines when necessary.

    Requires paragraphs to be in single line format.
    """
    txt = clean_txt(txt)

    paragraphs = []
    blank_count = 0
    # Split into paragraphs based on having a blank line between text.
    for line in txt.split('\n'):
        if line.strip():
            blank_count = 0
            paragraphs.append(prepare_string_for_xml(line))
        else:
            blank_count += 1
            if blank_count == 2:
                paragraphs.append('&nbsp;')
    if epub_split_size_kb > 0:
        # The EPUB size limit applies to the escaped HTML, not the input bytes.
        paragraphs = split_long_paragraphs(paragraphs, epub_split_size_kb, smarten_punctuation=smarten_punctuation)

    return HTML_TEMPLATE % (title, '\n'.join(f'<p>{x}</p>' for x in paragraphs))


DEFAULT_MD_EXTENSIONS = ('footnotes', 'tables', 'toc')


def create_markdown_object(extensions: Iterable[str] = DEFAULT_MD_EXTENSIONS) -> Markdown:
    # Need to load markdown extensions without relying on pkg_resources
    import importlib

    from markdown import Extension, Markdown
    from markdown.treeprocessors import Treeprocessor

    class MakeHeadingIdsValid(Treeprocessor):
        """
        The toc extension generates heading ids by dropping all non-ASCII
        characters, so headings in, for example, Chinese get ids such as 7
        or _1, which are not valid. Prefix such ids to make them valid and
        update in document links that point to them.
        """

        def __init__(self, md: Markdown) -> None:
            super().__init__(md)
            self.html_stash = md.htmlStash

        def run(self, root: Element) -> None:
            ids = {eid for el in root.iter() if (eid := el.get('id'))}
            renamed: dict[str, str] = {}
            for el in root.iter():
                eid = el.get('id')
                if el.tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and eid and eid not in renamed and re.match(r'[a-zA-Z]', eid) is None:
                    new_id, n = 'id' + eid, 0
                    while new_id in ids:
                        n += 1
                        new_id = f'id{eid}_{n}'
                    ids.add(new_id)
                    renamed[eid] = el.attrib['id'] = new_id
            if not renamed:
                return
            for el in root.iter('a'):
                href = el.get('href')
                if href and href.startswith('#') and (new_id := renamed.get(href[1:])):
                    el.set('href', '#' + new_id)
            # Links in raw HTML are not part of the tree
            pat = re.compile(r'''(href\s*=\s*["']#)([^"']+)(?=["'])''')
            blocks = self.html_stash.rawHtmlBlocks
            for i, block in enumerate(blocks):
                if isinstance(block, str):
                    blocks[i] = pat.sub(lambda m: m.group(1) + renamed.get(m.group(2), m.group(2)), block)

    class NotBrainDeadMarkdown(Markdown):
        def build_extension(self, ext_name: str, configs: Mapping[str, object]) -> Extension:
            if '.' in ext_name or ':' in ext_name:
                return Markdown.build_extension(self, ext_name, configs)
            ext_name = 'markdown.extensions.' + ext_name
            module = importlib.import_module(ext_name)
            if hasattr(module, 'makeExtension'):
                return module.makeExtension(**configs)
            for name, x in vars(module).items():
                if type(x) is type and issubclass(x, Extension) and x is not Extension:
                    return x(**configs)
            raise ImportError(f'No extension class in {ext_name}')

    from calibre.ebooks.conversion.plugins.txt_input import MD_EXTENSIONS

    extensions = [x.lower() for x in extensions]
    extensions = [x for x in extensions if x in MD_EXTENSIONS]
    md = NotBrainDeadMarkdown(extensions=extensions)
    # Number ordered lists from their first number, instead of from 1
    md.parser.blockprocessors['olist'].LAZY_OL = False  # ty: ignore[missing-attribute]
    if 'toc' in extensions:
        # Run after the toc treeprocessor (priority 5) has assigned the ids
        md.treeprocessors.register(MakeHeadingIdsValid(md), 'calibre_valid_heading_ids', 4)
    return md


def convert_markdown(txt: str, title: str = '', extensions: Iterable[str] = DEFAULT_MD_EXTENSIONS) -> str:
    md = create_markdown_object(extensions)
    return HTML_TEMPLATE % (title, md.convert(txt))


def convert_markdown_with_metadata(txt: str, title: str = '', extensions: Iterable[str] = DEFAULT_MD_EXTENSIONS) -> tuple[Metadata, str]:
    from calibre.db.write import get_series_values
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.date import parse_only_date

    extensions = list(extensions)
    if 'meta' not in extensions:
        extensions.append('meta')
    md = create_markdown_object(extensions)
    html = md.convert(txt)
    mi = Metadata(title or _('Unknown'))
    m = md.Meta  # ty: ignore[missing-attribute]  # set by the meta extension
    for values in m.values():
        values[:] = map(xml_replace_entities, values)
    for k, v in {'date': 'pubdate', 'summary': 'comments'}.items():
        if v not in m and k in m:
            m[v] = m.pop(k)
    for k in 'title authors series tags pubdate comments publisher rating'.split():
        val = m.get(k)
        if val:
            mf = mi.metadata_for_field(k)
            assert mf is not None  # all these are standard fields
            if not mf.get('is_multiple'):
                val = val[0]
            if k == 'series':
                val, si = get_series_values(val)
                mi.series_index = 1 if si is None else si
            if k == 'rating':
                try:
                    val = max(0, min(int(float(val)), 10))
                except Exception:
                    continue
            if mf.get('datatype') == 'datetime':
                try:
                    val = parse_only_date(val, assume_utc=False)  # ty: ignore[invalid-argument-type]
                except Exception:
                    continue
            setattr(mi, k, val)
    return mi, HTML_TEMPLATE % (mi.title, html)


def convert_textile(txt: str, title: str = '') -> str:
    from calibre.ebooks.textile import textile

    html = textile(txt, encoding='utf-8')
    return HTML_TEMPLATE % (title, html)


def normalize_line_endings(txt: str) -> str:
    txt = txt.replace('\r\n', '\n')
    txt = txt.replace('\r', '\n')
    return txt


def separate_paragraphs_single_line(txt: str) -> str:
    txt = txt.replace('\n', '\n\n')
    return txt


# Regex character class contents: a single one of these characters (em quad,
# em space and ideographic space) at the start of a line is a paragraph indent
WIDE_INDENT_CHARS = r'\u2001\u2003\u3000'

# Lines starting with a print paragraph indent. ASCII indents keep their
# historical behavior and match even on whitespace-only lines. Unicode
# horizontal whitespace (\h) must be followed by text, so that lines
# containing only Unicode spaces do not start a paragraph. \x1c-\x1f are
# excluded explicitly as they are line separators for str.isspace() but not
# for regex's \s.
print_indent_pat = regex.compile(rf'''(?mx) ^ (?=
      (?: \t | [ ]{{2}} ) .
    | (?: [{WIDE_INDENT_CHARS}] | \h{{2}} ) \h* [^\s\x1c-\x1f]
)''')


def separate_paragraphs_print_formatted(txt: str) -> str:
    return print_indent_pat.sub('\n', txt)


def separate_hard_scene_breaks(txt: str) -> str:
    def sep_break(line: str) -> str:
        if len(line.strip()) > 0:
            return f'\n{line}\n'
        else:
            return line

    txt = re.sub(r'(?miu)^[ \t-=~\/_]+$', lambda mo: sep_break(mo.group()), txt)
    return txt


# CJK characters (Han, kana, CJK symbols and fullwidth forms) and the general
# punctuation used with them in CJK text. Wrapped CJK lines must be joined
# without a space, provided at least one side of the line break is a CJK
# character rather than shared punctuation.
cjk_chars = r'\p{Han}\u3000-\u30ff\uff00-\uffef'
_cjk_punct = r'\u2014\u2026\u2018\u2019\u201c\u201d'
cjk_line_break_pat = regex.compile(rf'(?<=[{cjk_chars}])\n(?=[{cjk_chars}{_cjk_punct}])|(?<=[{_cjk_punct}])\n(?=[{cjk_chars}])')

# Korean is written with spaces between words, even when it uses Chinese characters
hangul_pat = regex.compile(r'\p{Hangul}')


def block_to_single_line(txt: str) -> str:
    # Check for Korean in each paragraph, as a book can have text in several languages
    paragraphs = re.split(r'(\n{2,})', txt)
    txt = ''.join(p if hangul_pat.search(p) is not None else cjk_line_break_pat.sub('', p) for p in paragraphs)
    txt = re.sub(r'(?<=.)\n(?=.)', ' ', txt)
    return txt


def preserve_spaces(txt: str) -> str:
    """
    Replaces spaces multiple spaces with &nbsp; entities.
    """
    # At the start of a line a leading normal space would be collapsed, so
    # replace the entire run there
    txt = re.sub(r'(?m)^[ ]{2,}', lambda mo: '&nbsp;' * len(mo.group()), txt)
    txt = re.sub(r'(?P<space>[ ]{2,})', lambda mo: ' ' + ('&nbsp;' * (len(mo.group('space')) - 1)), txt)
    txt = txt.replace('\t', '&nbsp;&nbsp;&nbsp;&nbsp;')
    return txt


def remove_indents(txt: str) -> str:
    """
    Remove whitespace at the beginning of each line.
    """
    return regex.sub(r'(?m)^[\h\f\v]+', '', txt)


def opf_writer(path: str, opf_name: str, manifest: Iterable[tuple[str, str | None]], spine: Iterable[str], mi: Metadata) -> None:
    opf = OPFCreator(path, mi)
    opf.create_manifest(manifest)
    opf.create_spine(spine)
    with open(os.path.join(path, opf_name), 'wb') as opffile:
        opf.render(opffile)


def smartened_growth(s: bytes) -> int:
    """The most bytes that smartening punctuation can add to the UTF-8 encoded text s."""
    # Curly quotes and dashes take three bytes
    return 2 * (s.count(b"'") + s.count(b'"')) + s.count(b'--') + s.count(b'``')


def split_escaped_text(s: bytes, max_size: int, *, smarten_punctuation: bool = False) -> Iterator[bytes]:
    """
    Split UTF-8 encoded text from prepare_string_for_xml() into chunks of at
    most max_size bytes, including after smartening punctuation, if that is to
    be done. Prefers to split at the end of a sentence or word and never splits
    inside a character or XML escape.
    """
    if max_size < 15:
        raise ValueError(f'Cannot split into chunks of {max_size} < 15 bytes')
    start = 0
    while True:
        n = max_size
        if smarten_punctuation:
            # Smartening at most triples the size
            n = max(n // 3, n - smartened_growth(s[start : start + n]))
        # When n was reduced, the rest may still fit as is
        if len(s) - start <= max_size and (n == max_size or len(s) - start + smartened_growth(s[start:]) <= max_size):
            break
        end = start + n
        # Prefer the end of a sentence, then a word boundary to avoid
        # turning an apostrophe in a contraction into an opening quote.
        # Only look near the end. Very short fragments can leave the
        # EPUB splitter without a large enough section on either side.
        near_end = end - n // 4
        cut = s.rfind(b'. ', near_end, end + 1)
        if cut < 0:
            cut = max(s.rfind(b' ', near_end, end), s.rfind(b'\t', near_end, end))
        if cut >= 0:
            end = cut + 1
        amp = s.rfind(b'&', end - 4, end)
        if amp > start and s.startswith((b'&amp;', b'&lt;', b'&gt;'), amp) and b';' not in s[amp:end]:
            end = amp
        while (s[end] & 0xC0) == 0x80:
            end -= 1
        yield s[start:end]
        start = end
    yield s[start:]


def detect_paragraph_type(txt: str) -> str:
    """
    Tries to determine the paragraph type of the document.

    block: Paragraphs are separated by a blank line.
    single: Each line is a paragraph.
    print: Each paragraph starts with a 2+ spaces, a tab or a wide space
           and ends when a new paragraph is reached.
    unformatted: most lines have hard line breaks, few/no blank lines or indents

    returns block, single, print, unformatted
    """
    txt = txt.replace('\r\n', '\n')
    txt = txt.replace('\r', '\n')
    txt_line_count = len(re.findall(r'(?mu)^\s*.+$', txt))

    # Check for hard line breaks - true if 55% of the doc breaks in the same region
    docanalysis = DocAnalysis('txt', txt)
    hardbreaks = docanalysis.line_histogram(0.55)

    if hardbreaks:
        # Determine print percentage
        tab_line_count = len(re.findall(rf'(?mu)^(\t|[{WIDE_INDENT_CHARS}]|\s{{2,}}).+$', txt))
        print_percent = tab_line_count / float(txt_line_count)

        # Determine block percentage
        empty_line_count = len(re.findall(r'(?mu)^\s*$', txt))
        block_percent = empty_line_count / float(txt_line_count)

        # Compare the two types - the type with the larger number of instances wins
        # in cases where only one or the other represents the vast majority of the document neither wins
        if print_percent >= block_percent:
            if 0.15 <= print_percent <= 0.75:
                return 'print'
        elif 0.15 <= block_percent <= 0.75:
            return 'block'

        # Assume unformatted text with hardbreaks if nothing else matches
        return 'unformatted'

    # return single if hardbreaks is false
    return 'single'


def detect_formatting_type(txt: str) -> str:
    """
    Tries to determine the formatting of the document.

    markdown: Markdown formatting is used.
    textile: Textile formatting is used.
    heuristic: When none of the above formatting types are
               detected heuristic is returned.
    """
    # Keep a count of the number of format specific object
    # that are found in the text.
    markdown_count = 0
    textile_count = 0

    # Check for markdown
    # Headings
    markdown_count += len(re.findall(r'(?mu)^#+', txt))
    markdown_count += len(re.findall(r'(?mu)^=+$', txt))
    markdown_count += len(re.findall(r'(?mu)^-+$', txt))
    # Images
    markdown_count += len(re.findall(r'(?u)!\[.*?\](\[|\()', txt))
    # Links
    markdown_count += len(re.findall(r'(?u)^|[^!]\[.*?\](\[|\()', txt))

    # Check for textile
    # Headings
    textile_count += len(re.findall(r'(?mu)^h[1-6]\.', txt))
    # Block quote.
    textile_count += len(re.findall(r'(?mu)^bq\.', txt))
    # Images
    textile_count += len(TEXTILE_IMAGE_PAT.findall(txt))
    # Links
    textile_count += len(re.findall(r'"[^"]*":\S+', txt))
    # paragraph blocks
    textile_count += len(re.findall(r'(?mu)^p(<|<>|=|>)?\. ', txt))

    # Decide if either markdown or textile is used in the text
    # based on the number of unique formatting elements found.
    if markdown_count > 5 or textile_count > 5:
        if markdown_count > textile_count:
            return 'markdown'
        else:
            return 'textile'

    return 'heuristic'


def get_images_from_polyglot_text(txt: str, base_dir: str = '', file_ext: str = 'txt') -> set:
    from calibre import guess_type
    from calibre.ebooks.oeb.base import OEB_IMAGES

    if not base_dir:
        base_dir = os.getcwd()
    images = set()

    def check_path(path: str) -> None:
        from calibre.utils.filenames import is_existing_subpath, path_from_root

        if not path or guess_type(path)[0] not in OEB_IMAGES:
            return
        # Only allow images inside base_dir, to prevent malicious text files
        # from reading arbitrary files
        try:
            fullpath = path_from_root(base_dir, path, ignore_redundant_components=True)
        except ValueError:
            return
        # Ignore paths that the filesystem resolves differently, such as those
        # with backslashes on Unix
        if fullpath != os.path.abspath(os.path.join(base_dir, path)):
            return
        if os.path.isfile(fullpath) and is_existing_subpath(fullpath, base_dir):
            # The same image can be referred to in different ways, such as a.png and ./a.png
            images.add(os.path.relpath(fullpath, base_dir).replace(os.sep, '/'))

    if file_ext in ('txt', 'text', 'textile'):
        # Textile
        for m in re.finditer(r'(?mu)(?:[\[{])?\!(?:\. )?(?P<path>[^\s(!]+)\s?(?:\(([^\)]+)\))?\!(?::(\S+))?(?:[\]}]|(?=\s|$))', txt):
            path = m.group('path')
            check_path(path)

    if file_ext in ('txt', 'text', 'md', 'markdown'):
        # Markdown
        from markdown import Markdown

        html = HTML_TEMPLATE % ('', Markdown().convert(txt))
        from html5_parser import parse

        root = parse(html)
        for img in root.iterdescendants('img'):
            path = img.get('src') or ''
            check_path(path)
    return images
