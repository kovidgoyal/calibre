#!/usr/bin/env python
# License: BSD Copyright: 2011, Leigh Parry <leighparry@blueyonder.co.uk>

"""
PyTextile

A Humane Web Text Generator
"""

# Last upstream version basis
# __version__ = '2.1.4'
# __date__ = '2009/12/04'

import re
import uuid
from typing import TYPE_CHECKING, overload
from urllib.parse import urlparse
from urllib.request import urlopen

from calibre.utils.smartypants import smartyPants

if TYPE_CHECKING:
    from collections.abc import Callable


def _normalize_newlines(string: str) -> str:
    out = re.sub(r'\r\n', '\n', string)
    out = re.sub(r'\n{3,}', '\n\n', out)
    out = re.sub(r'\n\s*\n', '\n\n', out)
    out = re.sub(r'"$', '" ', out)
    return out


def getimagesize(url: str) -> str | None:
    '''
    Attempts to determine an image's width and height, and returns a string
    suitable for use in an <img> tag, or None in case of failure.
    Requires that PIL is installed.

    >>> getimagesize("http://www.google.com/intl/en_ALL/images/logo.gif")
    ... #doctest: +ELLIPSIS, +SKIP
    'width="..." height="..."'

    '''

    from PIL import ImageFile

    try:
        p = ImageFile.Parser()
        f = urlopen(url)
        while True:
            s = f.read(1024)
            if not s:
                break
            p.feed(s)
            if p.image:
                return f'width="{p.image.size[0]}" height="{p.image.size[1]}"'
    except OSError, ValueError:
        return None


class Textile:
    # The HTML tags for the inline markers
    span_tags = {'**': 'b', '*': 'strong', '??': 'cite', '-': 'del', '__': 'i', '_': 'em', '%': 'span', '+': 'ins', '~': 'sub', '^': 'sup'}
    # A < that starts one of these tags is not an alignment
    html_tags = '|'.join((*span_tags.values(), 'img', 'code', 'notextile'))
    hlgn = rf'(?:\<(?!>|/?(?:{html_tags})[ >])|(?<!<)\>|\<\>|\=|[()]+(?! ))'
    vlgn = r'[\-^~]'
    clas = r'(?:\([^)]+\))'
    lnge = r'(?:\[[a-zA-Z][-\w]*\])'
    styl = r'(?:\{[^}]+\})'
    cspn = r'(?:\\\d+)'
    rspn = r'(?:\/\d+)'
    a = rf'(?:{hlgn}|{vlgn})*'
    s = rf'(?:{cspn}|{rspn})*'
    c = r'(?:{})*'.format('|'.join([clas, styl, lnge, hlgn]))  # ruff: ignore[unnecessary-str-join]

    pnct = r'[-!"#$%&()*+,/:;<=>?@\'\[\\\]\.^_`{|}~]'
    # urlch = r'[\w"$\-_.+!*\'(),";/?:@=&%#{}|\\^~\[\]`]'
    urlch = r'[\w"$\-_.+*\'(),";\/?:@=&%#{}|\\^~\[\]`]'

    url_schemes = ('http', 'https', 'ftp', 'mailto')

    btag = ('bq', 'bc', 'notextile', 'pre', 'h[1-6]', r'fn\d+', 'p')
    btag_lite = ('bq', 'bc', 'p')

    macro_defaults = [
        (re.compile(r'{(c\||\|c)}'), r'&#162;'),  # cent
        (re.compile(r'{(L-|-L)}'), r'&#163;'),  # pound
        (re.compile(r'{(Y=|=Y)}'), r'&#165;'),  # yen
        (re.compile(r'{\(c\)}'), r'&#169;'),  # copyright
        (re.compile(r'{\(r\)}'), r'&#174;'),  # registered
        (re.compile(r'{(\+_|_\+)}'), r'&#177;'),  # plus-minus
        (re.compile(r'{1/4}'), r'&#188;'),  # quarter
        (re.compile(r'{1/2}'), r'&#189;'),  # half
        (re.compile(r'{3/4}'), r'&#190;'),  # three-quarter
        (re.compile(r'{(A`|`A)}'), r'&#192;'),  # A-acute
        (re.compile(r'{(A\'|\'A)}'), r'&#193;'),  # A-grave
        (re.compile(r'{(A\^|\^A)}'), r'&#194;'),  # A-circumflex
        (re.compile(r'{(A~|~A)}'), r'&#195;'),  # A-tilde
        (re.compile(r'{(A\"|\"A)}'), r'&#196;'),  # A-diaeresis
        (re.compile(r'{(Ao|oA)}'), r'&#197;'),  # A-ring
        (re.compile(r'{(AE)}'), r'&#198;'),  # AE
        (re.compile(r'{(C,|,C)}'), r'&#199;'),  # C-cedilla
        (re.compile(r'{(E`|`E)}'), r'&#200;'),  # E-acute
        (re.compile(r'{(E\'|\'E)}'), r'&#201;'),  # E-grave
        (re.compile(r'{(E\^|\^E)}'), r'&#202;'),  # E-circumflex
        (re.compile(r'{(E\"|\"E)}'), r'&#203;'),  # E-diaeresis
        (re.compile(r'{(I`|`I)}'), r'&#204;'),  # I-acute
        (re.compile(r'{(I\'|\'I)}'), r'&#205;'),  # I-grave
        (re.compile(r'{(I\^|\^I)}'), r'&#206;'),  # I-circumflex
        (re.compile(r'{(I\"|\"I)}'), r'&#207;'),  # I-diaeresis
        (re.compile(r'{(D-|-D)}'), r'&#208;'),  # ETH
        (re.compile(r'{(N~|~N)}'), r'&#209;'),  # N-tilde
        (re.compile(r'{(O`|`O)}'), r'&#210;'),  # O-acute
        (re.compile(r'{(O\'|\'O)}'), r'&#211;'),  # O-grave
        (re.compile(r'{(O\^|\^O)}'), r'&#212;'),  # O-circumflex
        (re.compile(r'{(O~|~O)}'), r'&#213;'),  # O-tilde
        (re.compile(r'{(O\"|\"O)}'), r'&#214;'),  # O-diaeresis
        (re.compile(r'{x}'), r'&#215;'),  # dimension
        (re.compile(r'{(O\/|\/O)}'), r'&#216;'),  # O-slash
        (re.compile(r'{(U`|`U)}'), r'&#217;'),  # U-acute
        (re.compile(r'{(U\'|\'U)}'), r'&#218;'),  # U-grave
        (re.compile(r'{(U\^|\^U)}'), r'&#219;'),  # U-circumflex
        (re.compile(r'{(U\"|\"U)}'), r'&#220;'),  # U-diaeresis
        (re.compile(r'{(Y\'|\'Y)}'), r'&#221;'),  # Y-grave
        (re.compile(r'{sz}'), r'&szlig;'),  # sharp-s
        (re.compile(r'{(a`|`a)}'), r'&#224;'),  # a-grave
        (re.compile(r'{(a\'|\'a)}'), r'&#225;'),  # a-acute
        (re.compile(r'{(a\^|\^a)}'), r'&#226;'),  # a-circumflex
        (re.compile(r'{(a~|~a)}'), r'&#227;'),  # a-tilde
        (re.compile(r'{(a\"|\"a)}'), r'&#228;'),  # a-diaeresis
        (re.compile(r'{(ao|oa)}'), r'&#229;'),  # a-ring
        (re.compile(r'{ae}'), r'&#230;'),  # ae
        (re.compile(r'{(c,|,c)}'), r'&#231;'),  # c-cedilla
        (re.compile(r'{(e`|`e)}'), r'&#232;'),  # e-grave
        (re.compile(r'{(e\'|\'e)}'), r'&#233;'),  # e-acute
        (re.compile(r'{(e\^|\^e)}'), r'&#234;'),  # e-circumflex
        (re.compile(r'{(e\"|\"e)}'), r'&#235;'),  # e-diaeresis
        (re.compile(r'{(i`|`i)}'), r'&#236;'),  # i-grave
        (re.compile(r'{(i\'|\'i)}'), r'&#237;'),  # i-acute
        (re.compile(r'{(i\^|\^i)}'), r'&#238;'),  # i-circumflex
        (re.compile(r'{(i\"|\"i)}'), r'&#239;'),  # i-diaeresis
        (re.compile(r'{(d-|-d)}'), r'&#240;'),  # eth
        (re.compile(r'{(n~|~n)}'), r'&#241;'),  # n-tilde
        (re.compile(r'{(o`|`o)}'), r'&#242;'),  # o-grave
        (re.compile(r'{(o\'|\'o)}'), r'&#243;'),  # o-acute
        (re.compile(r'{(o\^|\^o)}'), r'&#244;'),  # o-circumflex
        (re.compile(r'{(o~|~o)}'), r'&#245;'),  # o-tilde
        (re.compile(r'{(o\"|\"o)}'), r'&#246;'),  # o-diaeresis
        (re.compile(r'{(o\/|\/o)}'), r'&#248;'),  # o-stroke
        (re.compile(r'{(u`|`u)}'), r'&#249;'),  # u-grave
        (re.compile(r'{(u\'|\'u)}'), r'&#250;'),  # u-acute
        (re.compile(r'{(u\^|\^u)}'), r'&#251;'),  # u-circumflex
        (re.compile(r'{(u\"|\"u)}'), r'&#252;'),  # u-diaeresis
        (re.compile(r'{(y\'|\'y)}'), r'&#253;'),  # y-acute
        (re.compile(r'{(y\"|\"y)}'), r'&#255;'),  # y-diaeresis
        (re.compile(r'{(C\ˇ|\ˇC)}'), r'&#268;'),  # C-caron
        (re.compile(r'{(c\ˇ|\ˇc)}'), r'&#269;'),  # c-caron
        (re.compile(r'{(D\ˇ|\ˇD)}'), r'&#270;'),  # D-caron
        (re.compile(r'{(d\ˇ|\ˇd)}'), r'&#271;'),  # d-caron
        (re.compile(r'{(E\ˇ|\ˇE)}'), r'&#282;'),  # E-caron
        (re.compile(r'{(e\ˇ|\ˇe)}'), r'&#283;'),  # e-caron
        (re.compile(r'{(L\'|\'L)}'), r'&#313;'),  # L-acute
        (re.compile(r'{(l\'|\'l)}'), r'&#314;'),  # l-acute
        (re.compile(r'{(L\ˇ|\ˇL)}'), r'&#317;'),  # L-caron
        (re.compile(r'{(l\ˇ|\ˇl)}'), r'&#318;'),  # l-caron
        (re.compile(r'{(N\ˇ|\ˇN)}'), r'&#327;'),  # N-caron
        (re.compile(r'{(n\ˇ|\ˇn)}'), r'&#328;'),  # n-caron
        (re.compile(r'{OE}'), r'&#338;'),  # OE
        (re.compile(r'{oe}'), r'&#339;'),  # oe
        (re.compile(r'{(R\'|\'R)}'), r'&#340;'),  # R-acute
        (re.compile(r'{(r\'|\'r)}'), r'&#341;'),  # r-acute
        (re.compile(r'{(R\ˇ|\ˇR)}'), r'&#344;'),  # R-caron
        (re.compile(r'{(r\ˇ|\ˇr)}'), r'&#345;'),  # r-caron
        (re.compile(r'{(S\^|\^S)}'), r'&#348;'),  # S-circumflex
        (re.compile(r'{(s\^|\^s)}'), r'&#349;'),  # s-circumflex
        (re.compile(r'{(S\ˇ|\ˇS)}'), r'&#352;'),  # S-caron
        (re.compile(r'{(s\ˇ|\ˇs)}'), r'&#353;'),  # s-caron
        (re.compile(r'{(T\ˇ|\ˇT)}'), r'&#356;'),  # T-caron
        (re.compile(r'{(t\ˇ|\ˇt)}'), r'&#357;'),  # t-caron
        (re.compile(r'{(U\°|\°U)}'), r'&#366;'),  # U-ring
        (re.compile(r'{(u\°|\°u)}'), r'&#367;'),  # u-ring
        (re.compile(r'{(Z\ˇ|\ˇZ)}'), r'&#381;'),  # Z-caron
        (re.compile(r'{(z\ˇ|\ˇz)}'), r'&#382;'),  # z-caron
        (re.compile(r'{\*}'), r'&#8226;'),  # bullet
        (re.compile(r'{Fr}'), r'&#8355;'),  # Franc
        (re.compile(r'{(L=|=L)}'), r'&#8356;'),  # Lira
        (re.compile(r'{Rs}'), r'&#8360;'),  # Rupee
        (re.compile(r'{(C=|=C)}'), r'&#8364;'),  # euro
        (re.compile(r'{tm}'), r'&#8482;'),  # trademark
        (re.compile(r'{spades?}'), r'&#9824;'),  # spade
        (re.compile(r'{clubs?}'), r'&#9827;'),  # club
        (re.compile(r'{hearts?}'), r'&#9829;'),  # heart
        (re.compile(r'{diam(onds?|s)}'), r'&#9830;'),  # diamond
        (re.compile(r'{"}'), r'&#34;'),  # double-quote
        (re.compile(r"{'}"), r'&#39;'),  # single-quote
        (re.compile(r"{(’|'/|/')}"), r'&#8217;'),  # closing-single-quote - apostrophe
        (re.compile(r"{(‘|\\'|'\\)}"), r'&#8216;'),  # opening-single-quote
        (re.compile(r'{(”|"/|/")}'), r'&#8221;'),  # closing-double-quote
        (re.compile(r'{(“|\\"|"\\)}'), r'&#8220;'),  # opening-double-quote
    ]
    glyph_defaults = [
        (re.compile(r'(\d+\'?\"?)( ?)x( ?)(?=\d+)'), r'\1\2&#215;\3'),  # dimension sign
        (re.compile(r'(\d+)\'(\s)', re.IGNORECASE), r'\1&#8242;\2'),  # prime
        (re.compile(r'(\d+)\"(\s)', re.IGNORECASE), r'\1&#8243;\2'),  # prime-double
        (
            re.compile(r'\b([A-Z][A-Z0-9]{2,})\b(?:[(]([^)]*)[)])'),
            r'<acronym title="\2">\1</acronym>',
        ),  # 3+ uppercase acronym
        (re.compile(r'\b([A-Z][A-Z\'\-]+[A-Z])(?=[\s.,\)>])'), r'<span class="caps">\1</span>'),  # 3+ uppercase
        (re.compile(r'\b(\s{0,1})?\.{3}'), r'\1&#8230;'),  # ellipsis
        (re.compile(r'^[\*_-]{3,}$', re.MULTILINE), r'<hr />'),  # <hr> scene-break
        (re.compile(r'(^|[^-])--([^-]|$)'), r'\1&#8212;\2'),  # em dash
        (re.compile(r'\s-(?:\s|$)'), r' &#8211; '),  # en dash
        (re.compile(r'\b( ?)[([]TM[])]', re.IGNORECASE), r'\1&#8482;'),  # trademark
        (re.compile(r'\b( ?)[([]R[])]', re.IGNORECASE), r'\1&#174;'),  # registered
        (re.compile(r'\b( ?)[([]C[])]', re.IGNORECASE), r'\1&#169;'),  # copyright
    ]

    def __init__(self, restricted: bool = False, lite: bool = False, noimage: bool = False) -> None:
        """docstring for __init__"""
        self.restricted = restricted
        self.lite = lite
        self.noimage = noimage
        self.get_sizes = False
        self.fn = {}
        self.urlrefs = {}
        self.shelf = {}
        self.rel = ''
        self.html_type = 'xhtml'

    def textile(self, text: str, rel: str | None = None, head_offset: int = 0, html_type: str = 'xhtml') -> str:
        """
        >>> import textile
        >>> textile.textile('some textile')
        '\\t<p>some textile</p>'
        """
        self.html_type = html_type

        # text = str(text)
        text = _normalize_newlines(text)

        if self.restricted:
            text = self.encode_html(text, quotes=False)

        if rel:
            self.rel = f' rel="{rel}"'

        text = self.getRefs(text)
        text = self.block(text, int(head_offset))
        text = self.retrieve(text)
        text = smartyPants(text, 'q')

        return text

    def pba(self, input: str | None, element: str | None = None) -> str:
        '''
        Parse block attributes.

        >>> t = Textile()
        >>> t.pba(r'\3')
        ''
        >>> t.pba(r'\\3', element='td')
        ' colspan="3"'
        >>> t.pba(r'/4', element='td')
        ' rowspan="4"'
        >>> t.pba(r'\\3/4', element='td')
        ' colspan="3" rowspan="4"'

        >>> t.vAlign('^')
        'top'

        >>> t.pba('^', element='td')
        ' style="vertical-align:top;"'

        >>> t.pba('{line-height:18px}')
        ' style="line-height:18px;"'

        >>> t.pba('(foo-bar)')
        ' class="foo-bar"'

        >>> t.pba('(#myid)')
        ' id="myid"'

        >>> t.pba('(foo-bar#myid)')
        ' class="foo-bar" id="myid"'

        >>> t.pba('((((')
        ' style="padding-left:4em;"'

        >>> t.pba(')))')
        ' style="padding-right:3em;"'

        >>> t.pba('[fr]')
        ' lang="fr"'

        '''
        style = []
        aclass = ''
        lang = ''
        colspan = ''
        rowspan = ''
        id = ''

        if not input:
            return ''

        matched = input
        if element == 'td':
            m = re.search(r'\\(\d+)', matched)
            if m:
                colspan = m.group(1)

            m = re.search(r'/(\d+)', matched)
            if m:
                rowspan = m.group(1)

        if element in {'td', 'tr'}:
            m = re.search(rf'({self.vlgn})', matched)
            if m:
                style.append(f'vertical-align:{self.vAlign(m.group(1))};')

        m = re.search(r'\{([^}]*)\}', matched)
        if m:
            style.append(m.group(1).rstrip(';') + ';')
            matched = matched.replace(m.group(0), '')

        m = re.search(r'\[([^\]]+)\]', matched, re.UNICODE)
        if m:
            lang = m.group(1)
            matched = matched.replace(m.group(0), '')

        m = re.search(r'\(([^()]+)\)', matched, re.UNICODE)
        if m:
            aclass = m.group(1)
            matched = matched.replace(m.group(0), '')

        m = re.search(r'([(]+)', matched)
        if m:
            style.append(f'padding-left:{len(m.group(1))}em;')
            matched = matched.replace(m.group(0), '')

        m = re.search(r'([)]+)', matched)
        if m:
            style.append(f'padding-right:{len(m.group(1))}em;')
            matched = matched.replace(m.group(0), '')

        m = re.search(rf'({self.hlgn})', matched)
        if m:
            style.append(f'text-align:{self.hAlign(m.group(1))};')

        m = re.search(r'^(.*)#(.*)$', aclass)
        if m:
            id = m.group(2)
            aclass = m.group(1)

        if self.restricted:
            if lang:
                return ' lang="%s"'
            else:
                return ''

        result = []
        if style:
            result.append(' style="{}"'.format(''.join(style)))
        if aclass:
            result.append(f' class="{aclass}"')
        if lang:
            result.append(f' lang="{lang}"')
        if id:
            result.append(f' id="{id}"')
        if colspan:
            result.append(f' colspan="{colspan}"')
        if rowspan:
            result.append(f' rowspan="{rowspan}"')
        return ''.join(result)

    def hasRawText(self, text: str) -> bool:
        """
        checks whether the text has text not already enclosed by a block tag

        >>> t = Textile()
        >>> t.hasRawText('<p>foo bar biz baz</p>')
        False

        >>> t.hasRawText(' why yes, yes it does')
        True

        """
        r = re.compile(r'<(p|blockquote|div|form|table|ul|ol|pre|h\d)[^>]*?>.*</\1>', re.DOTALL).sub('', text.strip()).strip()
        r = re.compile(r'<(hr|br)[^>]*?/>').sub('', r)
        return '' != r

    def table(self, text: str) -> str:
        r"""
        >>> t = Textile()
        >>> t.table('|one|two|three|\n|a|b|c|')
        '\t<table>\n\t\t<tr>\n\t\t\t<td>one</td>\n\t\t\t<td>two</td>\n\t\t\t<td>three</td>\n\t\t</tr>\n\t\t<tr>\n\t\t\t<td>a</td>\n\t\t\t<td>b</td>\n\t\t\t<td>c</td>\n\t\t</tr>\n\t</table>\n\n'
        """
        text = text + '\n\n'
        pattern = re.compile(rf'^(?:table(_?{self.s}{self.a}{self.c})\. ?\n)?^({self.a}{self.c}\.? ?\|.*\|)\n\n', re.DOTALL | re.MULTILINE | re.UNICODE)
        return pattern.sub(self.fTable, text)

    def fTable(self, match: re.Match[str]) -> str:
        tatts = self.pba(match.group(1), 'table')
        rows = []
        for row in [x for x in match.group(2).split('\n') if x]:
            # The cent macro contains a |, expand it so that it does not split the cell
            row = re.sub(r'{(c\||\|c)}', '&#162;', row)
            rmtch = re.search(rf'^({self.a}{self.c}\. )(.*)', row.lstrip())
            if rmtch:
                ratts = self.pba(rmtch.group(1), 'tr')
                row = rmtch.group(2)
            else:
                ratts = ''

            cells = []
            for cell in row.split('|')[1:-1]:
                ctyp = 'd'
                if re.search(r'^_', cell):
                    ctyp = 'h'
                cmtch = re.search(rf'^(_?{self.s}{self.a}{self.c}\. )(.*)', cell)
                if cmtch:
                    catts = self.pba(cmtch.group(1), 'td')
                    cell = cmtch.group(2)
                else:
                    catts = ''

                cell = self.graf(self.span(cell))
                cells.append(f'\t\t\t<t{ctyp}{catts}>{cell}</t{ctyp}>')
            rows.append('\t\t<tr{}>\n{}\n\t\t</tr>'.format(ratts, '\n'.join(cells)))
            cells = []
            catts = None
        return '\t<table{}>\n{}\n\t</table>\n\n'.format(tatts, '\n'.join(rows))

    def lists(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> t.lists("* one\\n* two\\n* three")
        '\\t<ul>\\n\\t\\t<li>one</li>\\n\\t\\t<li>two</li>\\n\\t\\t<li>three</li>\\n\\t</ul>'
        '''
        pattern = re.compile(rf'^([#*]+{self.c} .*)$(?![^#*])', re.UNICODE | re.MULTILINE | re.DOTALL)
        return pattern.sub(self.fList, text)

    def fList(self, match: re.Match[str]) -> str:
        text = match.group(0).split('\n')
        result = []
        lists = []
        for i, line in enumerate(text):
            try:
                nextline = text[i + 1]
            except IndexError:
                nextline = ''

            m = re.search(rf'^([#*]+)({self.a}{self.c}) (.*)$', line, re.DOTALL)
            if m:
                tl, atts, content = m.groups()
                nl = ''
                nm = re.search(r'^([#*]+)\s.*', nextline)
                if nm:
                    nl = nm.group(1)
                if tl not in lists:
                    lists.append(tl)
                    atts = self.pba(atts)
                    line = f'\t<{self.lT(tl)}l{atts}>\n\t\t<li>{self.graf(content)}'
                else:
                    line = '\t\t<li>' + self.graf(content)

                if len(nl) <= len(tl):
                    line = line + '</li>'
                for k in reversed(lists):
                    if len(k) > len(nl):
                        line = line + f'\n\t</{self.lT(k)}l>'
                        if len(k) > 1:
                            line = line + '</li>'
                        lists.remove(k)

            result.append(line)
        return '\n'.join(result)

    def lT(self, input: str) -> str:
        if re.search(r'^#+', input):
            return 'o'
        else:
            return 'u'

    def doPBr(self, in_: str) -> str:
        return re.compile(r'<(p)([^>]*?)>(.*)(</\1>)', re.DOTALL).sub(self.doBr, in_)

    def doBr(self, match: re.Match[str]) -> str:
        # Only ASCII white space, a line indented with other spaces is still a new line
        if self.html_type == 'html':
            content = re.sub(r'(.+)(?:(?<!<br>)|(?<!<br />))\n(?![#* \t\n\r\f\v|])', '\\1<br>', match.group(3))
        else:
            content = re.sub(r'(.+)(?:(?<!<br>)|(?<!<br />))\n(?![#* \t\n\r\f\v|])', '\\1<br />', match.group(3))
        return f'<{match.group(1)}{match.group(2)}>{content}{match.group(4)}'

    def block(self, text: str, head_offset: int = 0) -> str:
        """
        >>> t = Textile()
        >>> t.block('h1. foobar baby')
        '\\t<h1>foobar baby</h1>'
        """
        if not self.lite:
            tre = '|'.join(self.btag)
        else:
            tre = '|'.join(self.btag_lite)
        paragraphs = text.split('\n\n')

        tag = 'p'
        atts = cite = graf = ext = c1 = ''

        out = []

        anon = False
        for line in paragraphs:
            pattern = rf'^({tre})({self.a}{self.c})\.(\.?)(?::(\S+))? (.*)$'
            match = re.search(pattern, line, re.DOTALL)
            if match:
                if ext:
                    out.append(out.pop() + c1)

                tag, atts, ext, cite, graf = match.groups()
                h_match = re.search(r'h([1-6])', tag)
                if h_match:
                    (head_level,) = h_match.groups()
                    tag = f'h{max(1, min(int(head_level) + head_offset, 6))}'
                o1, o2, content, c2, c1 = self.fBlock(tag, atts, ext, cite, graf)
                # leave off c1 if this block is extended,
                # we'll close it at the start of the next block

                if ext:
                    line = f'{o1}{o2}{content}{c2}'
                else:
                    line = f'{o1}{o2}{content}{c2}{c1}'

            else:
                anon = True
                if ext or not re.search(r'^\s', line):
                    o1, o2, content, c2, c1 = self.fBlock(tag, atts, ext, cite, line)
                    # skip $o1/$c1 because this is part of a continuing
                    # extended block
                    if tag == 'p' and not self.hasRawText(content):
                        line = content
                    else:
                        line = f'{o2}{content}{c2}'
                else:
                    line = self.graf(line)

            line = self.doPBr(line)
            if self.html_type == 'xhtml':
                line = line.replace('<br>', '<br />')

            if ext and anon:
                out.append(out.pop() + '\n' + line)
            else:
                out.append(line)

            if not ext:
                tag = 'p'
                atts = ''
                cite = ''
                graf = ''

        if ext:
            out.append(out.pop() + c1)
        return '\n\n'.join(out)

    def fBlock(self, tag: str, atts: str, ext: str | None, cite: str | None, content: str) -> tuple[str, str, str, str, str]:
        '''
        >>> t = Textile()
        >>> t.fBlock("bq", "", None, "", "Hello BlockQuote")
        ('\\t<blockquote>\\n', '\\t\\t<p>', 'Hello BlockQuote', '</p>', '\\n\\t</blockquote>')

        >>> t.fBlock("bq", "", None, "http://google.com", "Hello BlockQuote")
        ('\\t<blockquote cite="http://google.com">\\n', '\\t\\t<p>', 'Hello BlockQuote', '</p>', '\\n\\t</blockquote>')

        >>> t.fBlock("bc", "", None, "", 'printf "Hello, World";') # doctest: +ELLIPSIS
        ('<pre>', '<code>', ..., '</code>', '</pre>')

        >>> t.fBlock("h1", "", None, "", "foobar")
        ('', '\\t<h1>', 'foobar', '</h1>', '')
        '''
        atts = self.pba(atts)
        o1 = o2 = c2 = c1 = ''

        m = re.search(r'fn(\d+)', tag)
        if m:
            tag = 'p'
            if m.group(1) in self.fn:
                fnid = self.fn[m.group(1)]
            else:
                fnid = m.group(1)
            atts = atts + f' id="fn{fnid}"'
            if atts.find('class=') < 0:
                atts = atts + ' class="footnote"'
            content = (f'<sup>{m.group(1)}</sup>') + content

        if tag == 'bq':
            cite = self.checkRefs(cite)
            if cite:
                cite = f' cite="{cite}"'
            else:
                cite = ''
            o1 = f'\t<blockquote{cite}{atts}>\n'
            o2 = f'\t\t<p{atts}>'
            c2 = '</p>'
            c1 = '\n\t</blockquote>'

        elif tag == 'bc':
            o1 = f'<pre{atts}>'
            o2 = f'<code{atts}>'
            c2 = '</code>'
            c1 = '</pre>'
            content = self.shelve(self.encode_html(content.rstrip('\n') + '\n'))

        elif tag == 'notextile':
            content = self.shelve(content)
            o1 = o2 = ''
            c1 = c2 = ''

        elif tag == 'pre':
            content = self.shelve(self.encode_html(content.rstrip('\n') + '\n'))
            o1 = f'<pre{atts}>'
            o2 = c2 = ''
            c1 = '</pre>'

        else:
            o2 = f'\t<{tag}{atts}>'
            c2 = f'</{tag}>'

        content = self.graf(content)
        return o1, o2, content, c2, c1

    def footnoteRef(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> t.footnoteRef('foo[1] ') # doctest: +ELLIPSIS
        'foo<sup class="footnote"><a href="#fn...">1</a></sup> '
        '''
        return re.sub(r'\b\[([0-9]+)\](\s)?', self.footnoteID, text)

    def footnoteID(self, match: re.Match[str]) -> str:
        id, t = match.groups()
        if id not in self.fn:
            self.fn[id] = str(uuid.uuid4())
        fnid = self.fn[id]
        if not t:
            t = ''
        return f'<sup class="footnote"><a href="#fn{fnid}">{id}</a></sup>{t}'

    def glyphs(self, text: str) -> str:
        '''
        >>> t = Textile()

        >>> t.glyphs("apostrophe's")
        'apostrophe&#8217;s'

        >>> t.glyphs("back in '88")
        'back in &#8217;88'

        >>> t.glyphs('foo ...')
        'foo &#8230;'

        >>> t.glyphs('--')
        '&#8212;'

        >>> t.glyphs('FooBar[tm]')
        'FooBar&#8482;'

        >>> t.glyphs("<p><cite>Cat's Cradle</cite> by Vonnegut</p>")
        '<p><cite>Cat&#8217;s Cradle</cite> by Vonnegut</p>'

        '''
        # fix: hackish
        text = re.sub(r'"\Z', '" ', text)

        result = []
        for line in re.compile(r'(<.*?>)', re.UNICODE).split(text):
            if not re.search(r'<.*>', line):
                rules = []
                if re.search(r'{.+?}', line):
                    rules = self.macro_defaults + self.glyph_defaults
                else:
                    rules = self.glyph_defaults
                for s, r in rules:
                    line = s.sub(r, line)
            result.append(line)
        return ''.join(result)

    def macros_only(self, text: str) -> str:
        # fix: hackish
        text = re.sub(r'"\Z', '" ', text)

        result = []
        for line in re.compile(r'(<.*?>)', re.UNICODE).split(text):
            if not re.search(r'<.*>', line):
                rules = []
                if re.search(r'{.+?}', line):
                    rules = self.macro_defaults
                for s, r in rules:
                    line = s.sub(r, line)
            result.append(line)
        return ''.join(result)

    def vAlign(self, input: str) -> str:
        d = {'^': 'top', '-': 'middle', '~': 'bottom'}
        return d.get(input, '')

    def hAlign(self, input: str) -> str:
        d = {'<': 'left', '=': 'center', '>': 'right', '<>': 'justify'}
        return d.get(input, '')

    def getRefs(self, text: str) -> str:
        """
        what is this for?
        """
        # ignore links and markup in brackets, such as [*bold*]/text, but not
        # aliases that merely start with a markup character, such as [_x]
        pattern = re.compile(
            r'(?:(?<=^)|(?<=\s))\[(?!"|(?P<mark>[*_+\-@%^~?])[^\[\]]*(?P=mark)\])(?P<flag>[^\[\]]+)\](?P<url>(?:http(?:s?)://|/)\S+)(?=\s|$)',
            re.UNICODE,
        )
        text = pattern.sub(self.refs, text)
        return text

    def refs(self, match: re.Match[str]) -> str:
        flag, url = match.group('flag', 'url')
        self.urlrefs[flag] = url
        return ''

    @overload
    def checkRefs(self, url: str) -> str: ...
    @overload
    def checkRefs(self, url: None) -> None: ...
    def checkRefs(self, url: str | None) -> str | None:
        return self.urlrefs.get(url, url)

    def isRelURL(self, url: str) -> bool:
        '''
        Identify relative urls.

        >>> t = Textile()
        >>> t.isRelURL("http://www.google.com/")
        False
        >>> t.isRelURL("/foo")
        True

        '''
        scheme, netloc = urlparse(url)[0:2]
        return not scheme and not netloc

    def relURL(self, url: str) -> str:
        scheme = urlparse(url)[0]
        if self.restricted and scheme and scheme not in self.url_schemes:
            return '#'
        return url

    def shelve(self, text: str) -> str:
        # No hyphens, as they would stop -deleted text- containing the id from matching
        id = uuid.uuid4().hex + 'c'
        self.shelf[id] = text
        return id

    def retrieve(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> id = t.shelve("foobar")
        >>> t.retrieve(id)
        'foobar'
        '''
        while True:
            old = text
            for k, v in self.shelf.items():
                text = text.replace(k, v)
            if text == old:
                break
        return text

    def encode_html(self, text: str, quotes: bool = True) -> str:
        a = (('&', '&#38;'), ('<', '&#60;'), ('>', '&#62;'))

        if quotes:
            a = a + (("'", '&#39;'), ('"', '&#34;'))

        for k, v in a:
            text = text.replace(k, v)
        return text

    def graf(self, text: str) -> str:
        if not self.lite:
            text = self.noTextile(text)
            text = self.code(text)

        text = self.links(text)

        if not self.noimage:
            text = self.image(text)

        if not self.lite:
            text = self.lists(text)
            text = self.table(text)

        text = self.span(text)
        text = self.footnoteRef(text)
        text = self.glyphs(text)

        return text.rstrip('\n')

    def links(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> t.links('fooobar "Google":http://google.com/foobar/ and hello world "flickr":http://flickr.com/photos/jsamsa/ ') # doctest: +ELLIPSIS
        'fooobar ... and hello world ...'

        >>> Textile().textile('["link":http://google.com]s')
        '\\t<p><a href="http://google.com">link</a>s</p>'
        '''

        text = self.macros_only(text)
        punct = '!"#$%&\'*+,-./:;=?@\\^_`|~'

        pattern = rf'''
            (?P<pre>    [\s\[{{(]|[{re.escape(punct)}]   )?
            "                          # start
            (?P<atts>   {self.c}       )
            (?P<text>   [^"]+?   )
            \s?
            (?:   \(([^)]+?)\)(?=")   )?     # $title
            ":
            (?P<url>    (?:ftp|https?)? (?: :// )? [-A-Za-z0-9+&@#/?=~_()|!:,.;]*[-A-Za-z0-9+&@#/=~_()|]   )
            (?P<post>   [^\w\/;]*?   )
            (?=<|\s|$)
        '''

        # links in brackets can be directly followed by other text
        bracketed_pattern = rf'''
            \["
            (?P<atts>   {self.c}   )
            (?P<text>   [^"]+?   )
            \s?
            (?:   \(([^)]+?)\)(?=")   )?     # $title
            ":
            (?P<url>    [^\s\[\]]+   )
            \]
        '''

        text = re.compile(bracketed_pattern, re.VERBOSE).sub(self.fBracketedLink, text)
        text = re.compile(pattern, re.VERBOSE).sub(self.fLink, text)

        return text

    def fLink(self, match: re.Match[str]) -> str:
        pre, atts, text, title, url, post = match.groups()

        if pre is None:
            pre = ''

        # assume ) at the end of the url is not actually part of the url
        # unless the url also contains a (
        if url.endswith(')') and not url.find('(') > -1:
            post = url[-1] + post
            url = url[:-1]

        return pre + self.format_link(atts, text, title, url) + post

    def fBracketedLink(self, match: re.Match[str]) -> str:
        return self.format_link(*match.groups())

    def format_link(self, atts: str, text: str, title: str | None, url: str) -> str:
        url = self.checkRefs(url)

        atts = self.pba(atts)
        if title:
            # A " can only be in the title as an entity
            atts = atts + ' title="{}"'.format(self.encode_html(title.replace('&quot;', '"')))

        if not self.noimage:
            text = self.image(text)

        text = self.span(text)
        text = self.glyphs(text)

        url = self.relURL(url)
        out = f'<a href="{self.encode_html(url)}"{atts}{self.rel}>{text}</a>'
        return self.shelve(out)

    def span(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> t.span(r"hello %(bob)span *strong* and **bold**% goodbye")
        'hello <span class="bob">span <strong>strong</strong> and <b>bold</b></span> goodbye'
        '''
        qtags = (r'\*\*', r'\*', r'\?\?', r'\-', r'__', r'_', r'%', r'\+', r'~', r'\^')
        pnct = ".,\"'?!;:"

        for qtag in qtags:
            pattern = re.compile(
                rf'''
                (?:^|(?<=[\s>{pnct}\(])|\[|([\]}}]))
                ({qtag})(?!{qtag})
                ({self.c})
                (?::(\S+))?
                ([^\s{qtag}]+|\S[^{qtag}\n]*[^\s{qtag}\n])
                ([{pnct}]*)
                {qtag}
                (?:$|([\]}}])|(?={self.pnct}{{1,2}}|\s))
            ''',
                re.VERBOSE,
            )
            text = pattern.sub(self.fSpan, text)
        return text

    def fSpan(self, match: re.Match[str]) -> str:
        _, tag, atts, cite, content, end, _ = match.groups()

        tag = self.span_tags[tag]
        atts = self.pba(atts)
        if cite:
            atts = atts + f'cite="{cite}"'

        content = self.span(content)

        out = f'<{tag}{atts}>{content}{end}</{tag}>'
        return out

    def image(self, text: str) -> str:
        '''
        >>> t = Textile()
        >>> t.image('!/imgs/myphoto.jpg!:http://jsamsa.com')
        '<a href="http://jsamsa.com"><img src="/imgs/myphoto.jpg" alt="" /></a>'
        '''
        pattern = re.compile(
            rf'''
            (?:[\[{{])?          # pre
            \!                 # opening !
            ({self.c})               # optional style,class atts
            (?:\. )?           # optional dot-space
            ([^\s(!]+)         # presume this is the src
            \s?                # optional space
            (?:\(([^\)]+)\))?  # optional title
            \!                 # closing
            (?::(\S+))?        # optional href
            (?:[\]}}]|(?=\s|$)) # lookahead: space or end of string
        ''',
            re.UNICODE | re.VERBOSE,
        )
        return pattern.sub(self.fImage, text)

    def fImage(self, match: re.Match[str]) -> str:
        # (None, '', '/imgs/myphoto.jpg', None, None)
        atts, url, title, href = match.groups()
        atts = self.pba(atts)

        if title:
            title = title.replace('"', '&#34;')  # a " would end the attribute
            atts = atts + f' title="{title}" alt="{title}"'
        else:
            atts = atts + ' alt=""'

        if not self.isRelURL(url) and self.get_sizes:
            size = getimagesize(url)
            if size:
                atts += f' {size}'

        if href:
            href = self.checkRefs(href)

        url = self.checkRefs(url)
        url = self.relURL(url)

        out = []
        if href:
            out.append(f'<a href="{href}" class="img">')
        if self.html_type == 'html':
            out.append(f'<img src="{url}"{atts}>')
        else:
            out.append(f'<img src="{url}"{atts} />')
        if href:
            out.append('</a>')

        return ''.join(out)

    def code(self, text: str) -> str:
        text = self.doSpecial(text, '<code>', '</code>', self.fCode)
        text = self.doSpecial(text, '@', '@', self.fCode)
        text = self.doSpecial(text, '<pre>', '</pre>', self.fPre)
        return text

    def fCode(self, match: re.Match[str]) -> str:
        before, text, after = match.groups()
        if after is None:
            after = ''
        # text needs to be escaped
        if not self.restricted:
            text = self.encode_html(text)
        return ''.join([before, self.shelve(f'<code>{text}</code>'), after])

    def fPre(self, match: re.Match[str]) -> str:
        before, text, after = match.groups()
        if after is None:
            after = ''
        # text needs to be escapedd
        if not self.restricted:
            text = self.encode_html(text)
        return ''.join([before, '<pre>', self.shelve(text), '</pre>', after])

    def doSpecial(self, text: str, start: str, end: str, method: Callable[[re.Match[str]], str] | None = None) -> str:
        if method is None:
            method = self.fSpecial
        pattern = re.compile(rf'(^|\s|[\[({{>]){re.escape(start)}(.*?){re.escape(end)}(\s|$|[\])}}])?', re.MULTILINE | re.DOTALL)
        return pattern.sub(method, text)

    def fSpecial(self, match: re.Match[str]) -> str:
        """
        special blocks like notextile or code
        """
        before, text, after = match.groups()
        if after is None:
            after = ''
        return ''.join([before, self.shelve(self.encode_html(text)), after])

    def noTextile(self, text: str) -> str:
        text = self.doSpecial(text, '<notextile>', '</notextile>', self.fTextile)
        return self.doSpecial(text, '==', '==', self.fTextile)

    def fTextile(self, match: re.Match[str]) -> str:
        before, notextile, after = match.groups()
        if after is None:
            after = ''
        return ''.join([before, self.shelve(notextile), after])


def textile(text: str, head_offset: int = 0, html_type: str = 'xhtml', encoding: str | None = None, output: str | None = None) -> str:
    """
    this function takes additional parameters:
    head_offset - offset to apply to heading levels (default: 0)
    html_type - 'xhtml' or 'html' style tags (default: 'xhtml')
    """
    return Textile().textile(text, head_offset=head_offset, html_type=html_type)


def textile_restricted(text: str, lite: bool = True, noimage: bool = True, html_type: str = 'xhtml') -> str:
    """
    Restricted version of Textile designed for weblog comments and other
    untrusted input.

    Raw HTML is escaped.
    Style attributes are disabled.
    rel='nofollow' is added to external links.

    When lite=True is set (the default):
    Block tags are restricted to p, bq, and bc.
    Lists and tables are disabled.

    When noimage=True is set (the default):
    Image tags are disabled.

    """
    return Textile(restricted=True, lite=lite, noimage=noimage).textile(text, rel='nofollow', html_type=html_type)
