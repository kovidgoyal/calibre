#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import json
import re
from functools import lru_cache
from math import ceil
from typing import TYPE_CHECKING

from calibre import as_unicode, entity_regex, xml_replace_entities
from calibre import xml_entity_to_unicode as convert_entities

if TYPE_CHECKING:
    from collections.abc import Callable
    from optparse import Values

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.utils.logging import Log

    type Rule = tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]

XMLDECL_RE = re.compile(r'^\s*<[?]xml.*?[?]>')
TAG_RE = re.compile(r'(<[^>]*>)')
SVG_NS = 'http://www.w3.org/2000/svg'
XLINK_NS = 'http://www.w3.org/1999/xlink'

_span_pat = re.compile(r'<span.*?</span>', re.DOTALL | re.IGNORECASE)
# matches the id attribute of opening tags
id_attr_pat = re.compile(r'<[a-z][^>]*?(?<![-\w])id\s*=\s*(["\'])(.*?)\1', re.IGNORECASE | re.DOTALL)


def anchors_for_ids(markup: str) -> str:
    """
    Return empty <a> tags carrying the ids of the opening tags in markup, used
    to preserve link targets, such as the page anchors used by the Table of
    Contents in PDF conversion, when heuristic processing removes markup.
    """
    return ''.join(f'<a id={m.group(1)}{m.group(2)}{m.group(1)}></a>' for m in id_attr_pat.finditer(markup))


LIGATURES = {
    # 'Æ': 'AE',
    # 'æ': 'ae',
    # 'Œ': 'OE',
    # 'œ': 'oe',
    # 'Ĳ': 'IJ',
    # 'ĳ': 'ij',
    # 'ᵫ': 'ue',
    'ﬀ': 'ff',
    'ﬁ': 'fi',
    'ﬂ': 'fl',
    'ﬃ': 'ffi',
    'ﬄ': 'ffl',
    'ﬅ': 'st',
    'ﬆ': 'st',
}

LIGATURE_ENTITIES = {
    'fflig': 'ﬀ',
    'filig': 'ﬁ',
    'fllig': 'ﬂ',
    'ffilig': 'ﬃ',
    'ffllig': 'ﬄ',
}
# Match ligatures as literal characters as well as numeric and named character references
_ligpat = re.compile(
    '|'.join(LIGATURES)
    + '|&#(?:0*(?P<dec>{})|[xX]0*(?P<hex>(?i:{})));'.format('|'.join(str(ord(x)) for x in LIGATURES), '|'.join(f'{ord(x):x}' for x in LIGATURES))
    + '|&(?P<name>{});'.format('|'.join(LIGATURE_ENTITIES))
)


def expand_ligature(m: re.Match[str]) -> str:
    if (dec := m.group('dec')) is not None:
        return LIGATURES[chr(int(dec))]
    if (hx := m.group('hex')) is not None:
        return LIGATURES[chr(int(hx, 16))]
    if (name := m.group('name')) is not None:
        return LIGATURES[LIGATURE_ENTITIES[name]]
    return LIGATURES[m.group()]


def sanitize_head(match: re.Match[str]) -> str:
    x = match.group(1).strip()
    x = _span_pat.sub('', x)
    return f'<head>\n{x}\n</head>'


def chap_head(match: re.Match[str]) -> str:
    chap = match.group('chap')
    title = match.group('title')
    if not title:
        return '<h1>' + chap + '</h1><br/>\n'
    else:
        return '<h1>' + chap + '</h1>\n<h3>' + title + '</h3>\n'


def wrap_lines(match: re.Match[str]) -> str:
    ital = match.group('ital')
    if not ital:
        return ' '
    else:
        return ital + ' '


def smarten_punctuation(html: str, log: Log | None = None) -> str:
    from calibre.ebooks.conversion.utils import HeuristicProcessor
    from calibre.utils.smartypants import smartyPants

    preprocessor = HeuristicProcessor(log=log)
    from uuid import uuid4

    start = 'calibre-smartypants-' + str(uuid4())
    stop = 'calibre-smartypants-' + str(uuid4())
    html = html.replace('<!--', start)
    html = html.replace('-->', stop)
    html = preprocessor.fix_nbsp_indents(html)
    html = smartyPants(html)
    html = html.replace(start, '<!--')
    html = html.replace(stop, '-->')
    return xml_replace_entities(html)


class DocAnalysis:
    """
    Provides various text analysis functions to determine how the document is structured.
    format is the type of document analysis will be done against.
    raw is the raw text to determine the line length to use for wrapping.
    Blank lines are excluded from analysis
    """

    def __init__(self, format: str = 'html', raw: str = '') -> None:
        raw = raw.replace('&nbsp;', ' ')
        if format == 'html':
            linere = re.compile(r'(?<=<p)(?![^>]*>\s*</p>).*?(?=</p>)', re.DOTALL)
        elif format == 'pdf':
            linere = re.compile(r'(?<=<br>)(?!\s*<br>).*?(?=<br>)', re.DOTALL)
        elif format == 'spanned_html':
            linere = re.compile(r'(?<=<span).*?(?=</span>)', re.DOTALL)
        elif format == 'txt':
            linere = re.compile(r'.*?\n')
        self.lines = linere.findall(raw)

    def line_length(self, percent: float) -> int:
        """
        Analyses the document to find the median line length.
        percentage is a decimal number, 0 - 1 which is used to determine
        how far in the list of line lengths to use. The list of line lengths is
        ordered smallest to largest and does not include duplicates. 0.5 is the
        median value.
        """
        lengths = []
        for line in self.lines:
            if len(line) > 0:
                lengths.append(len(line))

        if not lengths:
            return 0

        lengths = list(set(lengths))
        total = sum(lengths)
        avg = total / len(lengths)
        max_line = ceil(avg * 2)

        lengths = sorted(lengths)
        for i in range(len(lengths) - 1, -1, -1):
            if lengths[i] > max_line:
                del lengths[i]

        percent = min(max(percent, 0), 1)

        index = int(len(lengths) * percent) - 1

        return lengths[index]

    def line_histogram(self, percent: float) -> bool:
        """
        Creates a broad histogram of the document to determine whether it incorporates hard
        line breaks.  Lines are sorted into 20 'buckets' based on length.
        percent is the percentage of lines that should be in a single bucket to return true
        The majority of the lines will exist in 1-2 buckets in typical docs with hard line breaks
        """
        minLineLength = 20  # Ignore lines under 20 chars (typical of spaces)
        maxLineLength = 1900  # Discard larger than this to stay in range
        buckets = 20  # Each line is divided into a bucket based on length

        # print('there are '+str(len(lines))+' lines')
        # max = 0
        # for line in self.lines:
        #     l = len(line)
        #     if l > max:
        #         max = l
        # print('max line found is '+str(max))
        # Build the line length histogram
        hRaw = [0 for i in range(buckets)]
        for line in self.lines:
            l = len(line)
            if l > minLineLength and l < maxLineLength:
                l = int(l // 100)
                # print('adding '+str(l))
                hRaw[l] += 1

        # Normalize the histogram into percents
        totalLines = len(self.lines)
        if totalLines > 0:
            h = [float(count) / totalLines for count in hRaw]
        else:
            h = []
        # print('\nhRaw histogram lengths are: '+str(hRaw))
        # print('              percents are: '+str(h)+'\n')

        # Find the biggest bucket
        maxValue = 0
        for i in range(len(h)):
            maxValue = max(maxValue, h[i])

        if maxValue < percent:
            # print('Line lengths are too variable. Not unwrapping.')
            return False
        else:
            # print(str(maxValue)+' of the lines were in one bucket')
            return True


class SpellingDictionary:
    """
    The spelling dictionary for the language of a document, used by the
    Dehyphenator for words that appear nowhere else in the document. As the
    language is usually not known, it is the dictionary that recognizes most
    of the frequent words of the document. It is chosen only once, from the
    first text that has enough distinct words, so share one instance between
    all the dehyphenation passes and files of a conversion, as choosing loads
    every dictionary, and the same dictionary is then used everywhere.
    """

    # The number of the most frequent words of the text that are looked up
    SAMPLE_WORDS = 500
    # Texts with fewer distinct words, such as a title page, are too small to
    # tell the language from
    MIN_SAMPLE_WORDS = 50
    # The fraction of the sample a dictionary must recognize
    MIN_RECOGNIZED = 0.8

    def __init__(self, log: Log | None = None) -> None:
        from calibre.utils.logging import default_log

        self.log = default_log if log is None else log
        self.searched = False
        self.recognized: Callable[[str], bool] | None = None

    def __call__(self, text: str, is_markup: bool) -> Callable[[str], bool] | None:
        if not self.searched:
            sample = self.sample(text, is_markup)
            if len(sample) < self.MIN_SAMPLE_WORDS:
                return None
            self.searched = True
            from calibre.spell.dictionary import dictionary_recognizing_words

            if (d := dictionary_recognizing_words(sample, self.MIN_RECOGNIZED, self.log)) is not None:
                self.recognized = d.obj.recognized
        return self.recognized

    def sample(self, text: str, is_markup: bool) -> list[str]:
        if is_markup:
            text = re.sub(r'(?is)<(head|style|script)\b.*?</\1\s*>', ' ', text)
            text = re.sub(r'&#?\w+;', ' ', re.sub(r'<[^>]*>', ' ', text))
        counts: dict[str, int] = {}
        for w in re.findall(r'\w+', text):
            if w.isalpha():
                w = w.lower()
                counts[w] = counts.get(w, 0) + 1
        return sorted(counts, key=lambda w: (-counts[w], w))[: self.SAMPLE_WORDS]


# Text that continues the line after a word, up to the start of the next line
# when that line starts with a hyphen before a letter, as in a list, in plain
# text and in markup
TXT_NEXT_LINE_STARTS_WITH_HYPHEN = re.compile(r'([^\n]*)\n[ \t]*[-‐](?=[^\W\d_])')
HTML_NEXT_LINE_STARTS_WITH_HYPHEN = re.compile(
    r'((?:[^<]|<(?!/?(?:p|div)\b))*)(?:</(?:p|div)>\s*)?<(?:p|div)\b[^>]*>\s*(?:<[^>]*>\s*)*[-‐](?=[^\W\d_])', re.IGNORECASE
)
LINE_END_HYPHEN = re.compile(r'[^\W\d_][-‐]$')


def repeated_hyphen_joins(firstpart: str, secondpart: str) -> bool:
    """
    Whether a line that ends with firstpart and a hyphen, and the next line
    that starts with a hyphen and secondpart, are the two parts of a
    hyphenated word wrapped at its hyphen, with the hyphen repeated on the
    next line, as in Polish. The second part of such a word starts with a
    lowercase letter, unless both parts are capitalized, as in a name such as
    Bielsko-Biała. Otherwise the next line is probably dialogue that starts
    with a dash.
    """
    first, second = firstpart[:1], secondpart[:1]
    return second.islower() or (first.isupper() and second.isupper())


class Dehyphenator:
    """
    Analyzes words to determine whether hyphens should be retained/removed.  Uses the document
    itself is as a dictionary. This method handles all languages along with uncommon, made-up, and
    scientific words. A word split over two lines that appears nowhere else in the document is
    looked up in the spelling dictionary that recognizes most of the words of the document, if any.
    """

    def __init__(self, verbose: int = 0, log: Log | None = None, spelling_dictionary: SpellingDictionary | None = None) -> None:
        self.log = log
        self.verbose = verbose
        self.spelling_dictionary = SpellingDictionary(log) if spelling_dictionary is None else spelling_dictionary
        # Add common suffixes to the regex below to increase the likelihood of a match -
        # don't add suffixes which are also complete words, such as 'able' or 'sex'
        # only remove if it's not already the point of hyphenation
        self.suffix_string = (
            "((ed)?ly|'?e?s||a?(t|s)?ion(s|al(ly)?)?|ings?|er|(i)?ous|"
            "(i|a)ty|(it)?ies|ive|gence|istic(ally)?|(e|a)nce|m?ents?|ism|ated|"
            "(e|u)ct(ed)?|ed|(i|ed)?ness|(e|a)ncy|ble|ier|al|ex|ian)$"
        )
        self.suffixes = re.compile(rf'^{self.suffix_string}', re.IGNORECASE)
        self.removesuffixes = re.compile(rf'{self.suffix_string}', re.IGNORECASE)
        # remove prefixes if the prefix was not already the point of hyphenation
        self.prefix_string = '^(dis|re|un|in|ex)'
        self.prefixes = re.compile(rf'{self.prefix_string}$', re.IGNORECASE)
        self.removeprefix = re.compile(rf'{self.prefix_string}', re.IGNORECASE)

    def dehyphenate(self, match: re.Match[str]) -> str:
        firsthalf = match.group('firstpart')
        secondhalf = match.group('secondpart')
        # The regexes for some formats have no wraptags or repeated group
        wraptags = match.groupdict().get('wraptags') or ''
        # The ids of tags removed when joining the halves may be link targets
        anchors = anchors_for_ids(wraptags)
        hyphenated = str(firsthalf) + '-' + str(secondhalf)
        dehyphenated = str(firsthalf) + str(secondhalf)
        if match.groupdict().get('repeated'):
            # Some languages, such as Polish, repeat the hyphen of a hyphenated word wrapped at it on the next line
            if self.is_repeated_hyphen(match, wraptags):
                return anchors + firsthalf + match.group('hyphen') + secondhalf
            return match.group(0)
        if self.suffixes.match(secondhalf) is None:
            lookupword = self.removesuffixes.sub('', dehyphenated)
        else:
            lookupword = dehyphenated
        if len(firsthalf) > 4 and self.prefixes.match(firsthalf) is None:
            lookupword = self.removeprefix.sub('', lookupword)
        assert self.log is not None
        if self.verbose > 2:
            log = self.log or print
        else:

            def log(*a: object) -> None:
                pass

        log('lookup word is: ' + lookupword + ', orig is: ' + hyphenated)
        try:
            searchresult = self.html.find(lookupword.lower())
        except Exception:
            return anchors + hyphenated
        if self.format in {'html_cleanup', 'txt_cleanup'}:
            if self.html.find(lookupword) != -1 or searchresult != -1:
                log('    Cleanup:returned dehyphenated word: ' + dehyphenated)
                return anchors + dehyphenated
            elif self.html.find(hyphenated) != -1:
                log('        Cleanup:returned hyphenated word: ' + hyphenated)
                return anchors + hyphenated
            else:
                log('            Cleanup:returning original text ' + firsthalf + ' + linefeed ' + secondhalf)
                return firsthalf + '—' + wraptags + secondhalf

        else:
            if self.format == 'individual_words' and len(firsthalf) + len(secondhalf) <= 6:
                log('too short, returned hyphenated word: ' + hyphenated)
                return anchors + hyphenated
            if len(firsthalf) <= 2 and len(secondhalf) <= 2:
                log('too short, returned hyphenated word: ' + hyphenated)
                return anchors + hyphenated
            if self.html.find(lookupword) != -1 or searchresult != -1:
                log('     returned dehyphenated word: ' + dehyphenated)
                return anchors + dehyphenated
            elif self.format in ('html', 'pdf', 'txt') and self.in_spelling_dictionary(dehyphenated):
                log('     returned dehyphenated word found in the spelling dictionary: ' + dehyphenated)
                return anchors + dehyphenated
            else:
                log('          returned hyphenated word: ' + hyphenated)
                return anchors + hyphenated

    def is_repeated_hyphen(self, match: re.Match[str], wraptags: str) -> bool:
        # Whether the next line starts with the hyphen of a hyphenated word
        # wrapped at its hyphen, rather than a dash that starts dialogue or an
        # item of a list
        if not repeated_hyphen_joins(match.group('firstpart'), match.group('secondpart')):
            return False
        is_txt = self.format in {'txt', 'txt_cleanup'}
        # In plain text a blank line separates paragraphs. In markup, empty
        # paragraphs are often left over from page breaks, so do not count.
        if is_txt and '\n\n' in re.sub(r'[ \t]', '', wraptags):
            return False
        # A list, unless the next line also ends with a hyphenated word wrapped at its hyphen
        if (m := (TXT_NEXT_LINE_STARTS_WITH_HYPHEN if is_txt else HTML_NEXT_LINE_STARTS_WITH_HYPHEN).match(match.string, match.end())) is not None:
            rest_of_line = match.group('secondpart') + (m.group(1) if is_txt else re.sub(r'<[^>]*>', '', m.group(1)))
            return LINE_END_HYPHEN.search(rest_of_line.rstrip()) is not None
        return True

    def in_spelling_dictionary(self, word: str) -> bool:
        # Words that occur only once are not found in the document, so use a dictionary as the PDF engine does
        if not self.spelling_dictionary_checked:
            # Once per text, as a text too small to choose the dictionary from
            # would otherwise be sampled again for every word
            self.spelling_dictionary_checked = True
            self.recognized_by_dictionary = self.spelling_dictionary(self.html, self.format != 'txt')
        if self.recognized_by_dictionary is None:
            return False
        try:
            return self.recognized_by_dictionary(word)
        except Exception as e:
            self.spelling_dictionary.log.warning(f'Could not look up {word!r} in the spelling dictionary: {e}')
            return False

    def __call__(self, html: str, format: str, length: int = 1) -> str:
        self.html = html
        self.format = format
        self.spelling_dictionary_checked = False
        self.recognized_by_dictionary: Callable[[str], bool] | None = None
        if format == 'html':
            intextmatch = re.compile(
                (
                    r'(?<=.{%i})(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)\s*(?=<)(?P<wraptags>(</span>)?'  # ruff: ignore[printf-string-formatting]
                    r'\s*(</[iubp]>\s*){1,2}(?P<up2threeblanks><(p|div)[^>]*>\s*(<p[^>]*>\s*</p>\s*)'
                    r'?</(p|div)>\s+){0,3}\s*(<[iubp][^>]*>\s*){1,2}(<span[^>]*>)?)\s*(?P<repeated>[-‐](?=[^\W\d_]))?(?P<secondpart>[\w\d]+)'
                )
                % length
            )
        elif format == 'pdf':
            intextmatch = re.compile(
                (
                    r'(?<=.{%i})(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)\s*(?P<wraptags><p>|'  # ruff: ignore[printf-string-formatting]
                    r'</[iub]>\s*<p>\s*<[iub]>)\s*(?P<repeated>[-‐](?=[^\W\d_]))?(?P<secondpart>[\w\d]+)'
                )
                % length
            )
        elif format == 'txt':
            intextmatch = re.compile(
                (
                    r'(?<=.{%i})(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)( |\t)*(?P<wraptags>(\n( |\t)*)+)'  # ruff: ignore[printf-string-formatting]
                    r'(?P<repeated>[-‐](?=[^\W\d_]))?(?P<secondpart>[\w\d]+)'
                )
                % length
            )
        elif format == 'individual_words':
            intextmatch = re.compile(r'(?!<)(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)\s*(?P<secondpart>\w+)(?![^<]*?>)', re.UNICODE)
        elif format == 'html_cleanup':
            intextmatch = re.compile(
                r'(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)\s*(?=<)(?P<wraptags></span>\s*(</[iubp]>'
                r'\s*<[iubp][^>]*>\s*)?<span[^>]*>|</[iubp]>\s*<[iubp][^>]*>)?\s*(?P<repeated>[-‐](?=[^\W\d_]))?(?P<secondpart>[\w\d]+)'
            )
        elif format == 'txt_cleanup':
            intextmatch = re.compile(r'(?P<firstpart>[^\W\-]+)(?P<hyphen>-|‐)(?P<wraptags>\s+)(?P<repeated>[-‐](?=[^\W\d_]))?(?P<secondpart>[\w\d]+)')

        html = intextmatch.sub(self.dehyphenate, html)
        return html


class CSSPreProcessor:
    # Remove some of the broken CSS Microsoft products
    # create
    MS_PAT = re.compile(
        r'''
        (?P<start>^|;|\{{)\s*    # The end of the previous rule or block start
        ({}).+?                 # The invalid selectors
        (?P<end>$|;|\}})         # The end of the declaration
        '''.format('mso-|panose-|text-underline|tab-interval'),
        re.MULTILINE | re.IGNORECASE | re.VERBOSE,
    )

    def ms_sub(self, match: re.Match[str]) -> str:
        end = match.group('end')
        try:
            start = match.group('start')
        except Exception:
            start = ''
        if end == ';':
            end = ''
        return start + end

    def __call__(self, data: str, add_namespace: bool = False) -> str:
        from calibre.ebooks.oeb.base import XHTML_CSS_NAMESPACE

        data = self.MS_PAT.sub(self.ms_sub, data)
        if not add_namespace:
            return data

        # Remove comments as the following namespace logic will break if there
        # are commented lines before the first @import or @charset rule. Since
        # the conversion will remove all stylesheets anyway, we don't lose
        # anything
        data = re.sub(r'/\*.*?\*/', '', data, flags=re.DOTALL)

        ans, namespaced = [], False
        for line in data.splitlines():
            ll = line.lstrip()
            if not (namespaced or ll.startswith(('@import', '@charset')) or not ll):
                ans.append(XHTML_CSS_NAMESPACE.strip())
                namespaced = True
            ans.append(line)

        return '\n'.join(ans)


def accent_regex(accent_maps: dict[str, str], letter_before: bool = False) -> tuple[re.Pattern[str], Callable[[re.Match[str]], str]]:
    accent_cat: set[str] = set()
    letters: set[str] = set()
    lmaps: dict[str, dict[str, str]] = {}

    for accent in tuple(accent_maps):
        accent_cat.add(accent)
        k, v = accent_maps[accent].split(':', 1)
        if len(k) != len(v):
            raise ValueError(f'Invalid mapping for: {k} -> {v}')
        lmaps[accent] = lmap = dict(zip(k, v))
        letters |= set(lmap)

    if letter_before:
        args = ''.join(letters), ''.join(accent_cat)
        accent_group, letter_group = 2, 1
    else:
        args = ''.join(accent_cat), ''.join(letters)
        accent_group, letter_group = 1, 2

    pat = re.compile(r'([{}])\s*(?:<br[^>]*>){{0,1}}\s*([{}])'.format(*args), re.UNICODE)

    def sub(m: re.Match[str]) -> str:
        lmap = lmaps[m.group(accent_group)]
        return lmap.get(m.group(letter_group)) or m.group()

    return pat, sub


@lru_cache(maxsize=2)
def html_preprocess_rules() -> tuple[Rule, ...]:
    return (
        # Remove huge block of contiguous spaces as they slow down
        # the following regexes pretty badly
        (re.compile(r'\s{10000,}'), ''),
        # Some idiotic HTML generators (Frontpage I'm looking at you)
        # Put all sorts of crap into <head>. This messes up lxml
        (re.compile(r'<head[^>]*>(.*?)</head>', re.IGNORECASE | re.DOTALL), sanitize_head),
        # Convert all entities, since lxml doesn't handle them well
        (entity_regex(), convert_entities),
        # Remove the <![if/endif tags inserted by everybody's darling, MS Word
        (re.compile(r'</{0,1}!\[(end){0,1}if\]{0,1}>', re.IGNORECASE), ''),
    )


@lru_cache(maxsize=2)
def pdftohtml_rules() -> tuple[Rule, ...]:
    return (
        accent_regex({
            '¨': 'aAeEiIoOuU:äÄëËïÏöÖüÜ',
            '`': 'aAeEiIoOuU:àÀèÈìÌòÒùÙ',
            '´': 'aAcCeEiIlLoOnNrRsSuUzZ:áÁćĆéÉíÍĺĹóÓńŃŕŔśŚúÚźŹ',
            'ˆ': 'aAeEiIoOuU:âÂêÊîÎôÔûÛ',
            '¸': 'cC:çÇ',
            '˛': 'aAeE:ąĄęĘ',
            '˙': 'zZ:żŻ',
            'ˇ': 'cCdDeElLnNrRsStTzZ:čČďĎěĚľĽňŇřŘšŠťŤžŽ',
            '°': 'uU:ůŮ',
        }),
        accent_regex({'`': 'aAeEiIoOuU:àÀèÈìÌòÒùÙ'}, letter_before=True),
        # If pdf printed from a browser then the header/footer has a reliable pattern
        (
            re.compile(r'((?<=</a>)\s*file:/{2,4}[A-Z].*<br>|file:////?[A-Z].*<br>(?=\s*<hr>))', re.IGNORECASE),
            lambda match: '',
        ),
        # Center separator lines
        (
            re.compile(r'<br>\s*(?P<break>([*#•✦=] *){3,})\s*<br>'),
            lambda match: '<p>\n<p style="text-align:center">' + match.group('break') + '</p>',
        ),
        # Remove <hr> tags
        (re.compile(r'<hr.*?>', re.IGNORECASE), ''),
        # Remove gray background
        (re.compile(r'<BODY[^<>]+>'), '<BODY>'),
        # Convert line breaks to paragraphs
        (re.compile(r'<br[^>]*>\s*'), '</p>\n<p>'),
        (re.compile(r'<body[^>]*>\s*'), '<body>\n<p>'),
        (re.compile(r'\s*</body>'), '</p>\n</body>'),
        # Clean up spaces
        (re.compile(r'(?<=[\.,;\?!”"\'])[\s^ ]*(?=<)'), ' '),
        # Add space before and after italics
        (re.compile(r'(?<!“)<i>'), ' <i>'),
        (re.compile(r'</i>(?=\w)'), '</i> '),
    )


@lru_cache(maxsize=2)
def book_designer_rules() -> tuple[Rule, ...]:
    return (
        # HR
        (re.compile(r'<hr>', re.IGNORECASE), lambda match: '<span style="page-break-after:always"> </span>'),
        # Create header tags
        (
            re.compile(r'<h2[^><]*?id=BookTitle[^><]*?(align=)*(?(1)(\w+))*[^><]*?>[^><]*?</h2>', re.IGNORECASE),
            lambda match: '<h1 id="BookTitle" align="{}">{}</h1>'.format(match.group(2) or 'center', match.group(3)),
        ),
        (
            re.compile(r'<h2[^><]*?id=BookAuthor[^><]*?(align=)*(?(1)(\w+))*[^><]*?>[^><]*?</h2>', re.IGNORECASE),
            lambda match: '<h2 id="BookAuthor" align="{}">{}</h2>'.format(match.group(2) or 'center', match.group(3)),
        ),
        (
            re.compile(r'<span[^><]*?id=title[^><]*?>(.*?)</span>', re.IGNORECASE | re.DOTALL),
            lambda match: f'<h2 class="title">{match.group(1)}</h2>',
        ),
        (
            re.compile(r'<span[^><]*?id=subtitle[^><]*?>(.*?)</span>', re.IGNORECASE | re.DOTALL),
            lambda match: f'<h3 class="subtitle">{match.group(1)}</h3>',
        ),
    )


class HTMLPreProcessor:
    def __init__(
        self,
        log: Log | None = None,
        extra_opts: Values | OptionValues | None = None,
        regex_wizard_callback: Callable[[str | None, str], object] | None = None,
    ) -> None:
        self.log = log
        self.extra_opts = extra_opts
        self.regex_wizard_callback = regex_wizard_callback
        self.current_href: str | None = None
        # Shared by all the files of the book and all dehyphenation passes, so
        # that the dictionary is chosen only once
        self.spelling_dictionary = SpellingDictionary(log)

    def is_baen(self, src: str) -> bool:
        return re.compile(r'<meta\s+name="Publisher"\s+content=".*?Baen.*?"', re.IGNORECASE).search(src) is not None

    def is_book_designer(self, raw: str) -> bool:
        return re.search(r'<H2[^><]*id=BookTitle', raw) is not None

    def is_pdftohtml(self, src: str) -> bool:
        return "<!-- created by calibre's pdftohtml -->" in src[:1000]

    def __call__(self, html: str, remove_special_chars: re.Pattern[str] | None = None, get_preprocess_html: bool = False) -> str:
        if remove_special_chars is not None:
            html = remove_special_chars.sub('', html)
        html = html.replace('\0', '')
        is_pdftohtml = self.is_pdftohtml(html)
        if self.is_baen(html):
            rules = []
        elif self.is_book_designer(html):
            rules = list(book_designer_rules())
        elif is_pdftohtml:
            rules = list(pdftohtml_rules())
        else:
            rules = []

        start_rules = []

        if not getattr(self.extra_opts, 'keep_ligatures', False):
            html = _ligpat.sub(expand_ligature, html)

        user_sr_rules = {}
        # Function for processing search and replace

        def do_search_replace(search_pattern: str, replace_txt: str) -> None:
            from calibre.ebooks.conversion.search_replace import compile_regular_expression

            try:
                search_re = compile_regular_expression(search_pattern)
                if not replace_txt:
                    replace_txt = ''
                rules.insert(0, (search_re, replace_txt))
                user_sr_rules[(search_re, replace_txt)] = search_pattern
            except Exception as e:
                assert self.log is not None
                self.log.error(f'Failed to parse {search!r} regexp because {as_unicode(e)}')

        # search / replace using the sr?_search / sr?_replace options
        for i in range(1, 4):
            search, replace = f'sr{i}_search', f'sr{i}_replace'
            search_pattern = getattr(self.extra_opts, search, '')
            replace_txt = getattr(self.extra_opts, replace, '')
            if search_pattern:
                do_search_replace(search_pattern, replace_txt)

        # multi-search / replace using the search_replace option
        search_replace = getattr(self.extra_opts, 'search_replace', None)
        if search_replace:
            search_replace = json.loads(search_replace)
            for search_pattern, replace_txt in reversed(search_replace):
                do_search_replace(search_pattern, replace_txt)

        end_rules = []
        # delete soft hyphens - moved here so it's executed after header/footer removal
        if is_pdftohtml:
            # unwrap/delete soft hyphens
            end_rules.append((re.compile(r'[­](</p>\s*<p>\s*)+\s*(?=[\[a-z\d])'), lambda match: ''))
            # unwrap/delete soft hyphens with formatting
            end_rules.append((
                re.compile(r'[­]\s*(</(i|u|b)>)+(</p>\s*<p>\s*)+\s*(<(i|u|b)>)+\s*(?=[\[a-z\d])'),
                lambda match: '',
            ))

        length = -1
        if getattr(self.extra_opts, 'unwrap_factor', 0.0) > 0.01:
            docanalysis = DocAnalysis('pdf', html)
            length = docanalysis.line_length(getattr(self.extra_opts, 'unwrap_factor'))
            if length:
                # print('The pdf line length returned is ' + str(length))
                # unwrap em/en dashes
                end_rules.append((re.compile(r'(?<=.{%i}[–—])\s*<p>\s*(?=[\[a-z\d])' % length), lambda match: ''))  # ruff: ignore[printf-string-formatting]
                end_rules.append(
                    # Un wrap using punctuation
                    (
                        re.compile(
                            (
                                r'(?<=.{%i}([a-zäëïöüàèìòùáćéíĺóŕńśúýâêîôûçąężıãõñæøþðßěľščťžňďřů,:)\\IAß]'  # ruff: ignore[printf-string-formatting]
                                r'|(?<!\&\w{4});))\s*(?P<ital></(i|b|u)>)?\s*(</p>\s*<p>\s*)+\s*(?=(<(i|b|u)>)?'
                                r'\s*[\w\d$(])'
                            )
                            % length,
                            re.UNICODE,
                        ),
                        wrap_lines,
                    ),
                )

        for rule in list(html_preprocess_rules()) + start_rules:
            html = rule[0].sub(rule[1], html)

        if self.regex_wizard_callback is not None:
            self.regex_wizard_callback(self.current_href, html)

        if get_preprocess_html:
            return html

        def dump(raw: str, where: str) -> None:
            import os

            dp = getattr(self.extra_opts, 'debug_pipeline', None)
            if dp and os.path.exists(dp):
                odir = os.path.join(dp, 'input')
                if os.path.exists(odir):
                    odir = os.path.join(odir, where)
                    if not os.path.exists(odir):
                        os.makedirs(odir)
                    name, i = None, 0
                    while not name or os.path.exists(os.path.join(odir, name)):
                        i += 1
                        name = f'{i:04}.html'
                    with open(os.path.join(odir, name), 'wb') as f:
                        f.write(raw.encode('utf-8'))

        # dump(html, 'pre-preprocess')

        for rule in rules + end_rules:
            try:
                html = rule[0].sub(rule[1], html)
            except Exception as e:
                if rule in user_sr_rules:
                    assert self.log is not None
                    self.log.error(f'User supplied search & replace rule: {user_sr_rules[rule]} -> {rule[1]} failed with error: {e}, ignoring.')
                else:
                    raise

        if is_pdftohtml and length > -1:
            # Dehyphenate
            assert self.extra_opts is not None
            dehyphenator = Dehyphenator(self.extra_opts.verbose, self.log, self.spelling_dictionary)
            html = dehyphenator(html, 'html', length)

        if is_pdftohtml:
            from calibre.ebooks.conversion.utils import HeuristicProcessor

            pdf_markup = HeuristicProcessor(self.extra_opts, None)
            totalwords = 0
            if pdf_markup.get_word_count(html) > 7000:
                html = pdf_markup.markup_chapters(html, totalwords, True)

        # dump(html, 'post-preprocess')

        # Handle broken XHTML w/ SVG (ugh)
        if 'svg:' in html and SVG_NS not in html:
            html = html.replace('<html', f'<html xmlns:svg="{SVG_NS}"', 1)
        if 'xlink:' in html and XLINK_NS not in html:
            html = html.replace('<html', f'<html xmlns:xlink="{XLINK_NS}"', 1)

        html = XMLDECL_RE.sub('', html)

        if getattr(self.extra_opts, 'asciiize', False):
            from calibre.utils.localization import get_udc
            from calibre.utils.mreplace import MReplace

            unihandecoder = get_udc()
            mr = MReplace(data={'«': '&lt;' * 3, '»': '&gt;' * 3})
            # Only transliterate text outside of tags so that link targets,
            # ids and other attribute values are not changed, which could make
            # distinct values identical
            parts = TAG_RE.split(html)
            for i in range(0, len(parts), 2):
                parts[i] = unihandecoder.decode(mr.mreplace(parts[i]))
            html = ''.join(parts)

        if getattr(self.extra_opts, 'enable_heuristics', False):
            from calibre.ebooks.conversion.utils import HeuristicProcessor

            preprocessor = HeuristicProcessor(self.extra_opts, self.log, self.spelling_dictionary)
            html = preprocessor(html)

        if is_pdftohtml:
            html = html.replace("<!-- created by calibre's pdftohtml -->", '')

        if getattr(self.extra_opts, 'smarten_punctuation', False):
            html = smarten_punctuation(html, self.log)

        if self.extra_opts is not None:
            try:
                unsupported_unicode_chars = self.extra_opts.output_profile.unsupported_unicode_chars
            except AttributeError:
                unsupported_unicode_chars = ''
            if unsupported_unicode_chars:
                from calibre.utils.localization import get_udc

                unihandecoder = get_udc()
                for char in unsupported_unicode_chars:
                    asciichar = unihandecoder.decode(char)
                    html = html.replace(char, asciichar)

        return html
