#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal kovid@kovidgoyal.net

"""
Provides abstraction for metadata reading.writing from a variety of ebook formats.
"""

import os
import re
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, cast, overload
from urllib.parse import quote, urlparse

from calibre import force_unicode, guess_type, prints, relpath
from calibre.utils.config_base import tweaks
from calibre.utils.localization import _
from polyglot.builtins import as_unicode
from polyglot.urllib import unquote

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.metadata.opf2 import OPF

try:
    _author_pat = re.compile(tweaks['authors_split_regex'])
except Exception:
    prints('Author split regexp:', tweaks['authors_split_regex'], 'is invalid, using default')
    _author_pat = re.compile(r'(?i),?\s+(and|with)\s+')


def string_to_authors(raw: str | None) -> list[str]:
    if not raw:
        return []
    raw = raw.replace('&&', '\uffff')
    raw = _author_pat.sub('&', raw)
    authors = [a.strip().replace('\uffff', '&') for a in raw.split('&')]
    return [a for a in authors if a]


def authors_to_string(authors: Iterable[str | None] | None) -> str:
    if authors is not None:
        return ' & '.join([a.replace('&', '&&') for a in authors if a])
    else:
        return ''


def remove_bracketed_text(src: str | bytes, brackets: dict[str, str] | None = None) -> str:
    if brackets is None:
        brackets = {'(': ')', '[': ']', '{': '}'}
    from collections import Counter

    counts: Counter[str] = Counter()
    total = 0
    buf = []
    src = force_unicode(src)
    rmap = {v: k for k, v in brackets.items()}
    for char in src:
        if char in brackets:
            counts[char] += 1
            total += 1
        elif char in rmap:
            idx = rmap[char]
            if counts[idx] > 0:
                counts[idx] -= 1
                total -= 1
        elif total < 1:
            buf.append(char)
    return ''.join(buf)


def author_to_author_sort(
    author: str | None,
    method: str | None = None,
    copywords: Iterable[str] | None = None,
    use_surname_prefixes: bool | None = None,
    surname_prefixes: Iterable[str] | None = None,
    name_prefixes: Iterable[str] | None = None,
    name_suffixes: Iterable[str] | None = None,
) -> str:
    if not author:
        return ''

    if method is None:
        method = tweaks['author_sort_copy_method']
    if method == 'copy':
        return author

    sauthor = remove_bracketed_text(author).strip()
    if method == 'comma' and ',' in sauthor:
        return author

    tokens = sauthor.split()
    if len(tokens) < 2:
        return author

    ltoks = frozenset(x.lower() for x in tokens)
    copy_words = frozenset(x.lower() for x in (tweaks['author_name_copywords'] if copywords is None else copywords))
    if ltoks.intersection(copy_words):
        return author

    author_use_surname_prefixes = tweaks['author_use_surname_prefixes'] if use_surname_prefixes is None else use_surname_prefixes
    if author_use_surname_prefixes:
        author_surname_prefixes = frozenset(
            force_unicode(x).lower() for x in (tweaks['author_surname_prefixes'] if surname_prefixes is None else surname_prefixes)
        )
        if len(tokens) == 2 and tokens[0].lower() in author_surname_prefixes:
            return author

    prefixes = {force_unicode(y).lower() for y in (tweaks['author_name_prefixes'] if name_prefixes is None else name_prefixes)}
    prefixes |= {y + '.' for y in prefixes}

    for first in range(len(tokens)):
        if tokens[first].lower() not in prefixes:
            break
    else:
        return author

    suffixes = {force_unicode(y).lower() for y in (tweaks['author_name_suffixes'] if name_suffixes is None else name_suffixes)}
    suffixes |= {y + '.' for y in suffixes}

    for last in range(len(tokens) - 1, first - 1, -1):
        if tokens[last].lower() not in suffixes:
            break
    else:
        return author

    suffix = ' '.join(tokens[last + 1 :])

    if author_use_surname_prefixes:
        if last > first and tokens[last - 1].lower() in author_surname_prefixes:
            tokens[last - 1] += ' ' + tokens[last]
            last -= 1

    atokens = tokens[last : last + 1] + tokens[first:last]
    num_toks = len(atokens)
    if suffix:
        atokens.append(suffix)

    if method != 'nocomma' and num_toks > 1:
        atokens[0] += ','

    return ' '.join(atokens)


def authors_to_sort_string(authors: Iterable[str]) -> str:
    return ' & '.join(map(author_to_author_sort, authors))


_title_pats: dict[str | None, re.Pattern[str]] = {}


def get_title_sort_pat(lang: str | None = None) -> re.Pattern[str]:
    ans = _title_pats.get(lang)
    if ans is not None:
        return ans
    q = lang
    from calibre.utils.localization import canonicalize_lang, get_lang

    if lang is None:
        q = tweaks['default_language_for_title_sort']
        if q is None:
            q = get_lang()
    q = canonicalize_lang(q) if q else q
    data = tweaks['per_language_title_sort_articles']
    try:
        ans = data.get(q, None)
    except AttributeError:
        ans = None  # invalid tweak value
    try:
        ans = frozenset(ans) if ans is not None else frozenset(data['eng'])
    except Exception:
        ans = frozenset((r'A\s+', r'The\s+', r'An\s+'))
    if ans:
        ans = '|'.join(ans)
        ans = f'^({ans})'
        try:
            ans = re.compile(ans, re.IGNORECASE)
        except Exception:
            ans = re.compile(r'^(A|The|An)\s+', re.IGNORECASE)
    else:
        ans = re.compile(r'^$')  # matches only the empty string
    _title_pats[lang] = ans
    return ans


quote_pairs = {
    # https://en.wikipedia.org/wiki/Quotation_mark
    '"': ('"',),
    "'": ("'",),
    '“': ('”', '“'),
    '”': ('”', '”'),
    '„': ('”', '“'),
    '‚': ('’', '‘'),
    '’': ('’', '‘'),
    '‘': ('’', '‘'),
    '‹': ('›',),
    '›': ('‹',),
    '《': ('》',),
    '〈': ('〉',),
    '»': ('«', '»'),
    '«': ('«', '»'),
    '「': ('」',),
    '『': ('』',),
}


def remove_surrounding_quotes(title: str) -> str:
    '''
    Remove a quote at the start of title, along with the matching quote at the end, if any. The quote at
    the end is kept when it belongs to a second quoted part, as in: "A" and "B"
    '''
    if not title or title[0] not in quote_pairs:
        return title
    q = title[0]
    title = title[1:]
    if title and title[-1] in quote_pairs[q]:
        inner = title[:-1]
        closers = ''.join(quote_pairs[q])
        # A closing quote followed by another opening quote. Quotes between letters are apostrophes.
        if not re.search(rf'[{closers}](?!\w).*(?<!\w){q}(?=\w)', inner):
            title = inner
    return title


def title_sort(title: str, order: str | None = None, lang: str | None = None) -> str:
    if order is None:
        order = tweaks['title_series_sorting']
    title = title.strip()
    if order == 'strictly_alphabetic':
        return title
    title = remove_surrounding_quotes(title)
    match = get_title_sort_pat(lang).search(title)
    if match:
        try:
            prep = match.group(1)
        except IndexError:
            pass
        else:
            if prep:
                title = remove_surrounding_quotes(title[len(prep) :]) + ', ' + prep
    return title.strip()


coding = list(
    zip(
        [1000, 900, 500, 400, 100, 90, 50, 40, 10, 9, 5, 4, 1],
        ['M', 'CM', 'D', 'CD', 'C', 'XC', 'L', 'XL', 'X', 'IX', 'V', 'IV', 'I'],
    )
)


def roman(num: int) -> str:
    if num <= 0 or num >= 4000 or int(num) != num:
        return str(num)
    result = []
    for d, r in coding:
        while num >= d:
            result.append(r)
            num -= d
    return ''.join(result)


def fmt_sidx(i: float | str | None, fmt: str = '%.2f', use_roman: bool = False) -> str:
    if i is None or i == '':
        i = 1
    try:
        i = float(i)
    except Exception:
        return str(i)
    if int(i) == i:
        return roman(int(i)) if use_roman else str(int(i))
    ans = fmt % i
    if '.' in ans:
        ans = ans.rstrip('0').rstrip('.')
    return ans


class Resource:
    """
    Represents a resource (usually a file on the filesystem or a URL pointing
    to the web. Such resources are commonly referred to in OPF files.

    They have the interface:

    :member:`path`
    :member:`mime_type`
    :method:`href`

    """

    def __init__(self, href_or_path: str, basedir: str = os.getcwd(), is_path: bool = True) -> None:
        self._href: str | None = None
        self._basedir = basedir
        self.path: str | None = None
        self.fragment = ''
        try:
            self.mime_type = guess_type(href_or_path)[0]
        except Exception:
            self.mime_type = None
        if self.mime_type is None:
            self.mime_type = 'application/octet-stream'
        if is_path:
            path = href_or_path
            if not os.path.isabs(path):
                path = os.path.abspath(os.path.join(basedir, path))
            if isinstance(path, bytes):
                path = path.decode(sys.getfilesystemencoding())
            self.path = path
        else:
            url = urlparse(href_or_path)
            if url[0] not in ('', 'file'):
                self._href = href_or_path
            else:
                pc = url[2]
                if isinstance(pc, str):
                    pc = pc.encode('utf-8')
                pc = unquote(pc).decode('utf-8')
                self.path = os.path.abspath(os.path.join(basedir, pc.replace('/', os.sep)))
                self.fragment = unquote(url[-1])

    def href(self, basedir: str | None = None) -> str:
        """
        Return a URL pointing to this resource. If it is a file on the filesystem
        the URL is relative to `basedir`.

        `basedir`: If None, the basedir of this resource is used (see :method:`set_basedir`).
        If this resource has no basedir, then the current working directory is used as the basedir.
        """
        if basedir is None:
            if self._basedir:
                basedir = self._basedir
            else:
                basedir = os.getcwd()
        if self.path is None:
            assert self._href is not None  # resources without a path are always created with an href
            return self._href
        f = self.fragment.encode('utf-8') if isinstance(self.fragment, str) else self.fragment
        frag = '#' + as_unicode(quote(f)) if self.fragment else ''
        if self.path == basedir:
            return '' + frag
        try:
            rpath = relpath(self.path, basedir)
        except OSError:  # On windows path and basedir could be on different drives
            rpath = self.path
        if isinstance(rpath, str):
            rpath = rpath.encode('utf-8')
        return as_unicode(quote(rpath.replace(os.sep.encode('utf-8'), b'/'))) + frag

    def set_basedir(self, path: str) -> None:
        self._basedir = path

    def basedir(self) -> str:
        return self._basedir

    def __repr__(self) -> str:
        return f'Resource({self.path!r}, {self.href()!r})'


class ResourceCollection:
    def __init__(self) -> None:
        self._resources: list[Resource] = []

    def __iter__(self) -> Iterator[Resource]:
        yield from self._resources

    def __len__(self) -> int:
        return len(self._resources)

    def __getitem__(self, index: int) -> Resource:
        return self._resources[index]

    def __bool__(self) -> bool:
        return len(self._resources) > 0

    def __str__(self) -> str:
        resources = map(repr, self)
        return '[{}]'.format(', '.join(resources))

    def __repr__(self) -> str:
        return str(self)

    def append(self, resource: Resource) -> None:
        if not isinstance(resource, Resource):
            raise TypeError('Can only append objects of type Resource')
        self._resources.append(resource)

    def remove(self, resource: Resource) -> None:
        self._resources.remove(resource)

    def replace(self, start: int, end: int, items: Iterable[Resource]) -> None:
        "Same as list[start:end] = items"
        self._resources[start:end] = items

    @staticmethod
    def from_directory_contents(top: str, topdown: bool = True) -> ResourceCollection:
        collection = ResourceCollection()
        for dirpath, _dirnames, filenames in os.walk(top, topdown=topdown):
            for fname in filenames:
                path = os.path.abspath(os.path.join(dirpath, fname))
                res = Resource(path)
                res.set_basedir(top)
                collection.append(res)
        return collection

    def set_basedir(self, path: str) -> None:
        for res in self:
            res.set_basedir(path)


def MetaInformation(title: str | Metadata | OPF | None, authors: Collection[str] | None = (_('Unknown'),)) -> Metadata:
    """Convenient encapsulation of book metadata, needed for compatibility
    @param title: title or ``_('Unknown')`` or a MetaInformation object
    @param authors: List of strings or []
    """
    from calibre.ebooks.metadata.book.base import Metadata

    mi = None
    if hasattr(title, 'title') and hasattr(title, 'authors'):
        mi = cast('Metadata | OPF', title)  # a str has no authors attribute
        title = mi.title
        authors = mi.authors
    return Metadata(title, authors, other=mi)


def null_remover(apply_null: bool, null_fields: Collection[str] = ()) -> Callable[[str], bool]:
    """
    Return a function that tells metadata writers if a field that is null in
    the metadata being written is removed from the file, instead of keeping
    the value in the file. With apply_null all null fields are removed,
    otherwise only those in null_fields, which uses the names of the fields
    in Metadata, such as comments, tags or languages.
    """
    if apply_null:
        return lambda field: True
    return frozenset(null_fields).__contains__


def check_digit_for_isbn10(isbn: str) -> str:
    check = sum((i + 1) * int(isbn[i]) for i in range(9)) % 11
    return 'X' if check == 10 else str(check)


def check_digit_for_isbn13(isbn: str) -> str:
    check = 10 - sum((1 if i % 2 == 0 else 3) * int(isbn[i]) for i in range(12)) % 10
    if check == 10:
        check = 0
    return str(check)


def check_isbn10(isbn: str) -> bool:
    with suppress(Exception):
        return check_digit_for_isbn10(isbn) == isbn[9]
    return False


def check_isbn13(isbn: str) -> bool:
    with suppress(Exception):
        return check_digit_for_isbn13(isbn) == isbn[12]
    return False


def check_isbn(isbn: str | None, simple_sanitize: bool = False) -> str | None:
    if not isbn:
        return None
    if simple_sanitize:
        isbn = isbn.upper().replace('-', '').strip().replace(' ', '')
    else:
        isbn = re.sub(r'[^0-9X]', '', isbn.upper())
    il = len(isbn)
    if il not in (10, 13):
        return None
    all_same = re.match(r'(\d)\1{9,12}$', isbn)
    if all_same is not None:
        return None
    if il == 10:
        return isbn if check_isbn10(isbn) else None
    if il == 13:
        return isbn if check_isbn13(isbn) else None
    return None


@overload
def normalize_isbn(isbn: str) -> str: ...
@overload
def normalize_isbn(isbn: None) -> None: ...
def normalize_isbn(isbn: str | None) -> str | None:
    if not isbn:
        return isbn
    ans = check_isbn(isbn)
    if ans is None:
        return isbn
    if len(ans) == 10:
        ans = '978' + ans[:9]
        ans += check_digit_for_isbn13(ans)
    return ans


def check_issn(issn: str | None) -> str | None:
    if not issn:
        return None
    issn = re.sub(r'[^0-9X]', '', issn.upper())
    if len(issn) != 8:
        return None
    try:
        digits = tuple(map(int, issn[:7]))
        products = [(8 - i) * d for i, d in enumerate(digits)]
        check = (11 - sum(products) % 11) % 11
        if (check == 10 and issn[7] == 'X') or check == int(issn[7]):
            return issn
    except Exception:
        pass
    return None


@overload
def format_isbn(isbn: str) -> str: ...
@overload
def format_isbn(isbn: None) -> None: ...
def format_isbn(isbn: str | None) -> str | None:
    cisbn = check_isbn(isbn)
    if not cisbn:
        return isbn
    i = cisbn
    if len(i) == 10:
        return '-'.join((i[:2], i[2:6], i[6:9], i[9]))
    return '-'.join((i[:3], i[3:5], i[5:9], i[9:12], i[12]))


def strip_doi_punctuation(doi: str) -> str:
    "Remove punctuation from the end of a DOI that belongs to the surrounding text"
    # DOIs can contain brackets, so only closing brackets without a matching
    # opening bracket are removed
    brackets = {')': '(', ']': '[', '}': '{', '>': '<'}
    unmatched = {closing: doi.count(closing) - doi.count(opening) for closing, opening in brackets.items()}
    end = len(doi)
    while end:
        char = doi[end - 1]
        if unmatched.get(char, 0) > 0:
            unmatched[char] -= 1
        elif char not in '.,;:"\'':
            break
        end -= 1
    return doi[:end]


def check_doi(doi: str | None) -> str | None:
    "Check if something that looks like a DOI is present anywhere in the string"
    if not doi:
        return None
    # The registrant code has four or more digits (for example 10.48550 is
    # used by arXiv) and can have subdivisions, such as 10.1000.10. The
    # lookbehinds prevent matching in the middle of a number or version string.
    for match in re.finditer(r'(?<!\d)(?<!\d\.)10\.\d{4,9}(?:\.\d+)*/\S+', doi):
        ans = strip_doi_punctuation(match.group())
        if not ans.endswith('/'):
            return ans
    return None


def rating_to_stars(value: float | None, allow_half_stars: bool = False, star: str = '★', half: str = '⯨') -> str:
    r = max(0, min(int(value or 0), 10))
    ans = star * (r // 2)
    if allow_half_stars and r % 2:
        ans += half
    return ans
