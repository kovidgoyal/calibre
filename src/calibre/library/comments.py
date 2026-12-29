#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid at kovidgoyal.net>

import re
from typing import TYPE_CHECKING, cast

from calibre import prepare_string_for_xml
from calibre.constants import preferred_encoding
from calibre.ebooks.BeautifulSoup import BeautifulSoup, CData, Comment, Declaration, NavigableString, ProcessingInstruction, Tag
from calibre.utils.html2text import html2text

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable

# Hackish - ignoring sentences ending or beginning in numbers to avoid
# confusion with decimal points.
lost_cr_pat = re.compile(r'([a-z])([\.\?!])([A-Z])')
lost_cr_exception_pat = re.compile(r'(Ph\.D)|(D\.Phil)|((Dr|Mr|Mrs|Ms)\.[A-Z])')
sanitize_pat = re.compile(r'<script|<table|<tr|<td|<th|<style|<iframe', re.IGNORECASE)


def comments_to_html(comments: str | bytes | None) -> str:
    """
    Convert random comment text to normalized, xml-legal block of <p>s
    'plain text' returns as
    <p>plain text</p>

    'plain text with <i>minimal</i> <b>markup</b>' returns as
    <p>plain text with <i>minimal</i> <b>markup</b></p>

    '<p>pre-formatted text</p> returns untouched

    'A line of text\n\nFollowed by a line of text' returns as
    <p>A line of text</p>
    <p>Followed by a line of text</p>

    'A line of text.\nA second line of text.\rA third line of text' returns as
    <p>A line of text.<br />A second line of text.<br />A third line of text.</p>

    '...end of a paragraph.Somehow the break was lost...' returns as
    <p>...end of a paragraph.</p>
    <p>Somehow the break was lost...</p>

    Deprecated HTML returns as HTML via BeautifulSoup()

    """
    if not comments:
        return '<p></p>'
    if not isinstance(comments, str):
        comments = comments.decode(preferred_encoding, 'replace')

    if comments.lstrip().startswith('<'):
        # Comment is already HTML do not mess with it
        return comments

    if '<' not in comments:
        comments = prepare_string_for_xml(comments)
        parts = ['<p class="description">{}</p>'.format(x.replace('\n', '<br />')) for x in comments.split('\n\n')]
        return '\n'.join(parts)

    if sanitize_pat.search(comments) is not None:
        try:
            return sanitize_comments_html(comments)
        except Exception:
            import traceback

            traceback.print_exc()
            return '<p></p>'

    # Explode lost CRs to \n\n
    comments = lost_cr_exception_pat.sub(lambda m: m.group().replace('.', '.\r'), comments)
    for lost_cr in lost_cr_pat.finditer(comments):
        comments = comments.replace(lost_cr.group(), f'{lost_cr.group(1)}{lost_cr.group(2)}\n\n{lost_cr.group(3)}')

    comments = comments.replace('\r', '')
    # Convert \n\n to <p>s
    comments = comments.replace('\n\n', '<p>')
    # Convert solo returns to <br />
    comments = comments.replace('\n', '<br />')
    # Convert two hyphens to emdash
    comments = comments.replace('--', '&mdash;')

    soup = BeautifulSoup('<div>' + comments + '</div>').find('div')
    result = BeautifulSoup('<div>')
    container = result.find('div')
    # both documents are created above with a <div> so these always exist
    assert isinstance(soup, Tag) and isinstance(container, Tag)
    rtc = 0
    open_pTag = False

    all_tokens = list(soup.contents)
    inline_tags = ('br', 'b', 'i', 'em', 'strong', 'span', 'font', 'a', 'hr')
    for token in all_tokens:
        if isinstance(token, (CData, Comment, Declaration, ProcessingInstruction)):
            continue
        if isinstance(token, NavigableString):
            if not open_pTag:
                pTag = result.new_tag('p')
                open_pTag = True
                ptc = 0
            pTag.insert(ptc, token)
            ptc += 1
        elif cast('Tag', token).name in inline_tags:  # CData etc. and NavigableString are handled above
            if not open_pTag:
                pTag = result.new_tag('p')
                open_pTag = True
                ptc = 0
            pTag.insert(ptc, token)
            ptc += 1
        else:
            if open_pTag:
                container.insert(rtc, pTag)
                rtc += 1
                open_pTag = False
                ptc = 0
            container.insert(rtc, token)
            rtc += 1

    if open_pTag:
        container.insert(rtc, pTag)

    for p in container.findAll('p'):
        p['class'] = 'description'

    return container.decode_contents()


def markdown(val: str) -> str:
    from markdown import Markdown

    md = Markdown()
    val = md.convert(val)
    # The Qt Rich text widgets display <p><br></p> as two blank lines instead
    # of one so fix that here.
    return re.sub(r'<p(|\s+[^>]*?)>\s*<br\s*/?>\s*</p>', '<p\\1>\xa0</p>', val)


def merge_comments(one: str | bytes | None, two: str | bytes | None) -> str:
    return comments_to_html(one) + '\n\n' + comments_to_html(two)


# The elements and attributes that are allowed to remain in sanitized comments
safe_tags = {
    'a': ('href', 'title'),
    'img': ('src', 'alt', 'title'),
    'ol': ('start',),
    **dict.fromkeys(('b', 'blockquote', 'br', 'code', 'div', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'i', 'li', 'p'), ()),
    **dict.fromkeys(('pre', 's', 'span', 'strong', 'sub', 'sup', 'u', 'ul'), ()),
}
# The elements that are removed along with their contents. All other unknown
# elements are replaced by their contents.
unsafe_content_tags = frozenset('embed iframe math noembed noframes noscript object script style svg template textarea title xmp'.split())
safe_url_schemes = frozenset(('calibre', 'data', 'ftp', 'http', 'https', 'mailto'))


def is_safe_url(url: str, is_link: bool = True) -> bool:
    # Browsers ignore whitespace and control characters in URL schemes
    match = re.match(r'([a-z][a-z0-9+.-]*):', re.sub(r'[\x00-\x20]+', '', url), flags=re.IGNORECASE)
    if match is None:
        return True  # relative URL
    scheme = match.group(1).lower()
    # data: URLs are only safe as image sources, not as link targets
    return scheme in safe_url_schemes and not (is_link and scheme == 'data')


def filter_html(
    html: str,
    remove_tags: frozenset[str],
    keep_tag: Callable[[str], bool],
    keep_attribute: Callable[[str, str, str], bool],
) -> str:
    """
    Parse the HTML fragment, filter it and serialize it again. Elements in
    remove_tags are removed along with their contents, other elements for which
    keep_tag() returns False are replaced by their contents and attributes are
    removed if keep_attribute(tag, name, value) returns False.
    """
    from html5_parser import parse
    from lxml.html import tostring

    root = parse(f'<body>{html}', treebuilder='lxml_html', namespace_elements=False, sanitize_names=True)
    body = root.find('body')
    assert body is not None  # the HTML5 parsing algorithm always creates a <body>
    # Process descendants before their ancestors
    for elem in reversed(tuple(body.iterdescendants())):
        # The tag of comments and processing instructions is not a string
        if not isinstance(elem.tag, str) or elem.tag in remove_tags:
            elem.drop_tree()
            continue
        if not keep_tag(elem.tag):
            elem.drop_tag()
            continue
        for name, value in elem.items():
            if not keep_attribute(elem.tag, name, value):
                del elem.attrib[name]
    # Serialize only the contents of <body>, not the <body> tag itself
    ans = prepare_string_for_xml(body.text or '') + ''.join(tostring(child, encoding='unicode') for child in body)
    return ans.strip()


def remove_active_content(html: str) -> str:
    "Remove everything except a small set of inert elements and attributes from the HTML fragment"

    def keep_attribute(tag: str, name: str, value: str) -> bool:
        return name in safe_tags[tag] and (name not in ('href', 'src') or is_safe_url(value, name == 'href'))

    return filter_html(html, unsafe_content_tags, safe_tags.__contains__, keep_attribute)


# The elements that are removed along with their contents by remove_scripts()
script_tags = frozenset('applet base embed frame frameset iframe link math meta noembed noframes noscript object plaintext script svg template xmp'.split())
url_attributes = frozenset('action background cite data formaction href longdesc lowsrc poster src srcset'.split())
image_url_attributes = frozenset(('background', 'poster', 'src', 'srcset'))


def remove_scripts(html: str) -> str:
    """
    Remove scripts, event handlers and unsafe URLs from the HTML fragment,
    preserving all other formatting.
    """

    def keep_attribute(tag: str, name: str, value: str) -> bool:
        # xmlns would change the meaning of elements when parsed as XML. Note
        # that namespace prefixes are already removed by the parser.
        if name.startswith(('on', 'xmlns')):
            return False
        return name not in url_attributes or is_safe_url(value, name not in image_url_attributes)

    return filter_html(html, script_tags, lambda tag: True, keep_attribute)


def sanitize_comments_html(html: str) -> str:
    from markdown import Markdown

    text = html2text(html, single_line_break=False)
    md = Markdown()
    # html2text decodes entities and Markdown passes through raw HTML, so the
    # output of Markdown must be sanitized
    return remove_active_content(md.convert(text))


def comments_as_markdown(x: str | None) -> str:
    return html2text(comments_to_html(x or ''), single_line_break=False)


def find_tests() -> unittest.TestSuite:
    import unittest

    class Test(unittest.TestCase):
        def test_comments_to_html(self) -> None:
            for pat, val in [
                (b'lineone\n\nlinetwo', '<p class="description">lineone</p>\n<p class="description">linetwo</p>'),
                ('a <b>b&c</b>\nf', '<p class="description">a <b>b&amp;c</b><br/>f</p>'),
                ('a <?xml asd> b\n\ncd', '<p class="description">a  b</p><p class="description">cd</p>'),
            ]:
                try:
                    cval = comments_to_html(pat)
                except DeprecationWarning:
                    pass  # new lxml + old Beautiful soup == deprecation warning
                else:
                    self.assertEqual(cval, val)

        def test_sanitize_comments_html(self) -> None:
            for src, expected in {
                '&lt;script&gt;alert(1)&lt;/script&gt;a': '<p>a</p>',
                '<p>&lt;img src=x onerror=alert(1)&gt;</p>': '<p><img src="x"></p>',
                '<p>&lt;x onclick=alert(1)&gt;a&lt;/x&gt;</p>': '<p>a</p>',
                '<p>&lt;svg onload=alert(1)&gt;&lt;/svg&gt;&lt;!--b--&gt;a</p>': '<p>a</p>',
                '<p>&lt;body onload=alert(1)&gt;a</p>': 'a',
                '<a href="javascript:alert(1)">a</a>': '<p><a>a</a></p>',
                '[a](JavaScript:alert(1))': '<p><a>a</a></p>',
                '&lt;a href="java&amp;#9;script:alert(1)"&gt;a&lt;/a&gt;': '<p><a>a</a></p>',
                '<a href="data:text/html,x">a</a>': '<p><a>a</a></p>',
                '<p><b>a</b> &amp; <a href="https://a.com/?b=1&amp;c=2">d</a></p>': '<p><strong>a</strong> &amp; <a href="https://a.com/?b=1&amp;c=2">d</a></p>',
            }.items():
                self.assertEqual(sanitize_comments_html(src), expected, src)

        def test_remove_scripts(self) -> None:
            formatting = '<div class="a" style="color: red"><table><tbody><tr><td><font size="2">a</font></td></tr></tbody></table></div>'
            for src, expected in {
                formatting: formatting,
                '<style>p { color: red }</style><p>a</p>': '<style>p { color: red }</style><p>a</p>',
                '<p>a<script>b</script><!--c--><iframe></iframe><svg onload="d"></svg></p>': '<p>a</p>',
                '<p OnClick="a" onload="b">c</p><img src="x" onerror="d">': '<p>c</p><img src="x">',
                '<a href=" JavaScript:a">b</a><a href="java&#9;script:a">c</a>': '<a>b</a><a>c</a>',
                '<form action="javascript:a"><button formaction="vbscript:b">c</button></form>': '<form><button>c</button></form>',
                '<img src="data:image/png;base64,a"><a href="data:text/html,b">c</a>': '<img src="data:image/png;base64,a"><a>c</a>',
                '<x:script xmlns:x="http://www.w3.org/1999/xhtml">a</x:script>': '<x_script>a</x_script>',
                '<p xmlns="http://www.w3.org/2000/svg">a</p>': '<p>a</p>',
            }.items():
                self.assertEqual(remove_scripts(src), expected, src)

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
