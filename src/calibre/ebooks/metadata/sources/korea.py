#!/usr/bin/env python
# vim:fileencoding=UTF-8:ts=4:sw=4:sta:et:sts=4:ai
# License: GPLv3 Copyright: 2026, lawcroach-afk
# annotations: the source plugins are downloaded and run by older calibre
# versions using older Python, so annotations must not be evaluated at runtime
from __future__ import absolute_import, annotations, division, print_function, unicode_literals

import json
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

try:
    from calibre.utils.localization import _
except ImportError:
    pass

from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.sources.base import Option, Source

if TYPE_CHECKING:
    from collections.abc import Sequence
    from threading import Event

    from calibre.ebooks.metadata.sources.base import CoverQueue, Identifiers, IdentifyQueue
    from calibre.utils.logging import Log


# --------------------------------------------------------------------------
# Pure parsing helpers (no calibre state, unit-testable offline).
#
# Two Korean public APIs are used, each with the user's own key:
#   * 도서관 정보나루 (data4library.kr), run by the National Library of
#     Korea: ISBN detail lookup (srchDtlList) and title/author search
#     (srchBooks), JSON responses including cover image URLs.
#   * 국회도서관 자료검색 (National Assembly Library, via the public data
#     portal data.go.kr, service 9720000/searchservice/basic): title
#     search, XML responses.  Its ISBN field is only used to cross-check
#     title-search results; querying it by ISBN directly was observed to
#     return unrelated records, so this source never does that.
# --------------------------------------------------------------------------


def normalize_isbn(raw):
    """Extract the one unambiguous ISBN-13 from a raw string.

    Korean books often carry a 5-digit addition symbol (부가기호), e.g.
    ``979-11-306-4650-3(05100)``; the parenthesised part is not part of
    the ISBN and must not be merged into the digits.  If several distinct
    valid ISBNs appear, or none can be confirmed, return None so the
    caller falls back to title search instead of guessing.
    """
    if not raw:
        return None
    text = re.sub(r'\([^)]*\)', ' ', str(raw))  # drop 부가기호 etc.
    found = []
    pat = re.compile(
        r'(?<!\d)(\d(?:[-\s]?\d){12})(?:[-\s]?\d{5})?(?!\d)'
        r'|(?<!\d)(\d(?:[-\s]?\d){8}[-\s]?[\dXx])(?![\dXx])')
    for m in pat.finditer(text):
        token = re.sub(r'[-\s]', '', m.group(0)).upper()
        # A bare trailing addition symbol may have been captured with a
        # 13-digit ISBN; keep only the ISBN itself.
        if len(token) == 18:
            token = token[:13]
        isbn13 = None
        if len(token) == 13 and token.isdigit() and _isbn13_ok(token):
            isbn13 = token
        elif len(token) == 10 and _isbn10_ok(token):
            isbn13 = _isbn10_to_13(token)
        if isbn13 and isbn13 not in found:
            found.append(isbn13)
    return found[0] if len(found) == 1 else None


def _isbn13_ok(s):
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(s[:12]))
    return (10 - total % 10) % 10 == int(s[12])


def _isbn10_ok(s):
    if not re.fullmatch(r'\d{9}[\dX]', s):
        return False
    total = sum((10 - i) * (10 if c == 'X' else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def _isbn10_to_13(s):
    core = '978' + s[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - total % 10) % 10)


def _clean(v):
    return re.sub(r'\s+', ' ', str(v or '')).strip(' ;')


def _year(v):
    m = re.search(r'(1[5-9]\d\d|20\d\d)', str(v or ''))
    return int(m.group(1)) if m else None


def _authors(v):
    s = _clean(v)
    s = re.sub(r'^(지은이|저자|글)\s*[:：]?\s*', '', s)
    parts = re.split(r'\s*;\s*|\s*,\s*(?=[^,]+$)', s)
    return [p.strip() for p in parts if p.strip()]


class Candidate:
    """One bibliographic record from either API, normalised."""

    __slots__ = ('source', 'title', 'authors', 'publisher', 'year', 'isbn13',
                 'form', 'cover_url', 'comments', 'control_no')

    def __init__(self, source, title='', authors=None, publisher='',
                 year=None, isbn13=None, form='', cover_url='',
                 comments='', control_no=''):
        self.source = source
        self.title = title
        self.authors = authors or []
        self.publisher = publisher
        self.year = year
        self.isbn13 = isbn13
        self.form = form
        self.cover_url = cover_url
        self.comments = comments
        self.control_no = control_no

    def key(self):
        # Print and e-book editions stay separate candidates even when
        # they share a cover image.
        return (self.isbn13 or '', self.form, self.title, self.control_no)


def _d4l_candidate(doc):
    return Candidate(
        source='data4library',
        title=_clean(doc.get('bookname')),
        authors=_authors(doc.get('authors')),
        publisher=_clean(doc.get('publisher')),
        year=_year(doc.get('publication_year')),
        isbn13=normalize_isbn(doc.get('isbn13')),
        form=_clean(doc.get('vol')),
        cover_url=_clean(doc.get('bookImageURL')),
        comments=_clean(doc.get('description')),
    )


def parse_data4library_detail(payload):
    """srchDtlList response: response.detail[].book"""
    out = []
    try:
        for item in payload['response']['detail']:
            out.append(_d4l_candidate(item.get('book', item)))
    except (KeyError, TypeError, AttributeError):
        return []
    return [c for c in out if c.title]


def parse_data4library_search(payload):
    """srchBooks response: response.docs[].doc"""
    out = []
    try:
        for item in payload['response']['docs']:
            out.append(_d4l_candidate(item.get('doc', item)))
    except (KeyError, TypeError, AttributeError):
        return []
    return [c for c in out if c.title]


_NANET_TAGS = {
    'title': ('title', '자료명', '서명', 'bookname'),
    'authors': ('author', '저자', '저자명', 'authors'),
    'publisher': ('publisher', '발행처', '발행자', '출판사'),
    'year': ('pubyear', '발행연도', '발행년도', 'publication_year', 'year'),
    'isbn': ('isbn', 'isbn13'),
    'form': ('form', '자료형태', '자료 형태', '매체', '매체구분', '형태', 'type'),
    'cover': ('cover', '표지', 'image', 'bookImageURL'),
    'control_no': ('controlno', '제어번호'),
}


def _nanet_candidate(vals):
    if not vals.get('title'):
        return None
    return Candidate(
        source='nanet',
        title=_clean(vals.get('title')),
        authors=_authors(vals.get('authors')),
        publisher=_clean(vals.get('publisher')),
        year=_year(vals.get('year')),
        isbn13=normalize_isbn(vals.get('isbn')),
        form=_clean(vals.get('form')),
        cover_url=_clean(vals.get('cover')),
        control_no=_clean(vals.get('control_no')),
    )


def parse_nanet_xml(text):
    """국회도서관 자료검색(basic) XML.

    Real responses nest fields as ``recode/item/name+value`` pairs
    (verified against the live API in Dec 2026: lookups returning
    4/10/10 records while a flat-tag parser read 0).  Flat
    ``item/record`` shapes are accepted as a fallback.
    """
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    def tag(el):
        return el.tag.rsplit('}', 1)[-1].lower()

    def field_for(name):
        name = _clean(name).lower()
        for field_name, aliases in _NANET_TAGS.items():
            if name in aliases:
                return field_name
        return None

    out = []
    for rec in root.iter():
        if tag(rec) not in ('recode', 'record'):
            continue
        vals = {}
        for item in rec.iter():
            if tag(item) != 'item':
                continue
            name = value = None
            for child in item:
                if tag(child) == 'name':
                    name = child.text
                elif tag(child) == 'value':
                    value = child.text
            field_name = field_for(name) if name else None
            if field_name and value:
                vals[field_name] = value
        cand = _nanet_candidate(vals)
        if cand:
            out.append(cand)
    if out:
        return out
    for rec in root.iter():
        if tag(rec) not in ('item', 'doc', 'result'):
            continue
        vals = {}
        for child in rec:
            field_name = field_for(tag(child))
            if field_name and child.text:
                vals[field_name] = child.text
        cand = _nanet_candidate(vals)
        if cand:
            out.append(cand)
    return out


def dedupe_candidates(cands):
    seen, out = set(), []
    for c in cands:
        if c.key() not in seen:
            seen.add(c.key())
            out.append(c)
    return out


def candidate_to_metadata(cand, relevance=0):
    mi = Metadata(cand.title, cand.authors or [_('Unknown')])
    if cand.publisher:
        mi.publisher = cand.publisher
    if cand.year:
        mi.pubdate = datetime(cand.year, 1, 1, tzinfo=timezone.utc)
    if cand.isbn13:
        mi.set_identifier('isbn', cand.isbn13)
    if cand.comments:
        mi.comments = cand.comments
    mi.language = 'kor'
    mi.source_relevance = relevance
    return mi


class Korea(Source):
    name = 'Korea'
    version = (1, 0, 0)
    minimum_calibre_version = (6, 0, 0)
    author = 'lawcroach-afk'
    description = _('Downloads metadata and covers for Korean books from '
                    '도서관 정보나루 (data4library.kr) and the National '
                    'Assembly Library. Requires your own free API keys; '
                    'see the plugin configuration.')

    capabilities = frozenset({'identify', 'cover'})
    touched_fields = frozenset({
        'title', 'authors', 'publisher', 'pubdate', 'comments',
        'identifier:isbn', 'languages',
    })
    supports_gzip_transfer_encoding = True
    cached_cover_url_is_reliable = False

    options = (
        Option('data4library_key', 'string', '',
               _('도서관 정보나루 API key'),
               _('Free key from data4library.kr: sign up, then '
                 '마이페이지 > 인증키 신청. Used for ISBN detail lookup, '
                 'title/author search and covers.')),
        Option('nanet_key', 'string', '',
               _('국회도서관 (data.go.kr) API key'),
               _('Optional. Free service key from data.go.kr for '
                 '국회 국회도서관_자료검색 서비스. Used to cross-check '
                 'title search results.')),
        Option('max_results', 'number', 10,
               _('Maximum results'),
               _('Maximum number of candidates to return per query.')),
    )

    config_help_message = _(
        'This source needs your own free API keys (keys are stored only '
        'in your calibre configuration and are never logged).\n'
        '1. 도서관 정보나루: sign up at https://www.data4library.kr, '
        'then 마이페이지 > 인증키 신청.\n'
        '2. 국회도서관 (optional): sign up at https://www.data.go.kr, '
        'apply for 국회 국회도서관_자료검색 서비스, and copy the '
        'service key from 마이페이지.')

    DATA4LIBRARY = 'https://data4library.kr/api'
    NANET = 'https://apis.data.go.kr/9720000/searchservice/basic'

    # -- configuration ---------------------------------------------------
    def _key(self, name):
        return (self.prefs.get(name) or '').strip()

    def is_configured(self):
        return bool(self._key('data4library_key') or self._key('nanet_key'))

    # -- HTTP (keys travel in the query string; URLs are never logged) ---
    def _fetch(self, base, params, timeout):
        url = base + '?' + urlencode(params)
        return self.browser.open_novisit(url, timeout=timeout).read()

    def _d4l_detail(self, isbn13, timeout):
        raw = self._fetch(self.DATA4LIBRARY + '/srchDtlList', {
            'authKey': self._key('data4library_key'), 'isbn13': isbn13,
            'loaninfoYN': 'N', 'format': 'json'}, timeout)
        return parse_data4library_detail(json.loads(raw.decode('utf-8')))

    def _d4l_search(self, title, authors, timeout):
        params = {'authKey': self._key('data4library_key'), 'title': title,
                  'pageNo': 1, 'pageSize': int(self.prefs.get('max_results') or 10),
                  'format': 'json'}
        if authors:
            params['author'] = authors[0]
        raw = self._fetch(self.DATA4LIBRARY + '/srchBooks', params, timeout)
        return parse_data4library_search(json.loads(raw.decode('utf-8')))

    def _nanet_search(self, title, timeout):
        raw = self._fetch(self.NANET, {
            'serviceKey': self._key('nanet_key'), 'pageno': 1,
            'displaylines': int(self.prefs.get('max_results') or 10),
            'search': '자료명,' + title}, timeout)
        return parse_nanet_xml(raw.decode('utf-8', 'replace'))

    # -- identify ---------------------------------------------------------
    def identify(self, log: Log, result_queue: IdentifyQueue, abort: Event,
                 title: str | None = None,
                 authors: Sequence[str] | None = None,
                 identifiers: Identifiers | None = None,
                 timeout: float = 30) -> str | None:
        identifiers = identifiers or {}
        if not self.is_configured():
            log.info('Korea source: no API key configured, skipping. '
                     'Configure it under Preferences > Metadata download.')
            return None
        isbn13 = normalize_isbn(identifiers.get('isbn'))
        cands = []
        errors = []
        if isbn13 and self._key('data4library_key'):
            # ISBN path: only an exact ISBN match is trusted.
            try:
                exact = [c for c in self._d4l_detail(isbn13, timeout)
                         if c.isbn13 == isbn13]
                cands.extend(exact)
                if not exact:
                    log.info('Korea source: no exact ISBN match for', isbn13)
            except Exception as e:
                log.exception('Korea source: ISBN lookup failed')
                errors.append(str(e))
        if not cands and title and not abort.is_set():
            # Title path: candidates for the user to choose from.
            # 정보나루 first (it has covers), 국회도서관 cross-check second.
            if self._key('data4library_key'):
                try:
                    cands.extend(self._d4l_search(title, authors, timeout))
                except Exception as e:
                    log.exception('Korea source: data4library search failed')
                    errors.append(str(e))
            if self._key('nanet_key') and not abort.is_set():
                try:
                    cands.extend(self._nanet_search(title, timeout))
                except Exception as e:
                    log.exception('Korea source: nanet search failed')
                    errors.append(str(e))
            if isbn13:
                # Cross-check: exact-ISBN records first, others kept as
                # candidates (editions differ; the user decides).
                cands.sort(key=lambda c: 0 if c.isbn13 == isbn13 else 1)
        if not cands and not title and not isbn13:
            log.error('Korea source: insufficient metadata to construct query')
            return None
        limit = int(self.prefs.get('max_results') or 10)
        for relevance, cand in enumerate(dedupe_candidates(cands)[:limit]):
            if abort.is_set():
                break
            if cand.isbn13 and cand.cover_url:
                self.cache_identifier_to_cover_url(cand.isbn13, cand.cover_url)
            mi = candidate_to_metadata(cand, relevance)
            self.clean_downloaded_metadata(mi)
            result_queue.put(mi)
        if errors and not cands:
            return '; '.join(errors)
        return None

    # -- covers -----------------------------------------------------------
    def get_cached_cover_url(self, identifiers: Identifiers) -> str | None:
        isbn13 = normalize_isbn((identifiers or {}).get('isbn'))
        if isbn13:
            return self.cached_identifier_to_cover_url(isbn13)
        return None

    def download_cover(self, log: Log, result_queue: CoverQueue, abort: Event,
                       title: str | None = None,
                       authors: Sequence[str] | None = None,
                       identifiers: Identifiers | None = None,
                       timeout: float = 30,
                       get_best_cover: bool = False) -> None:
        identifiers = identifiers or {}
        cached_url = self.get_cached_cover_url(identifiers)
        if cached_url is None:
            if not self.is_configured():
                log.info('Korea source: no API key configured, skipping cover')
                return
            from queue import Empty, Queue
            rq: IdentifyQueue = Queue()
            self.identify(log, rq, abort, title=title, authors=authors,
                          identifiers=identifiers, timeout=timeout)
            if abort.is_set():
                return
            results = []
            while True:
                try:
                    results.append(rq.get_nowait())
                except Empty:
                    break
            results.sort(key=self.identify_results_keygen(
                title=title, authors=authors, identifiers=identifiers))
            for mi in results:
                cached_url = self.get_cached_cover_url(mi.identifiers)
                if cached_url is not None:
                    break
        if cached_url is None:
            log.info('Korea source: no cover found')
            return
        log('Downloading cover from:', cached_url)
        try:
            cdata = self.browser.open_novisit(cached_url, timeout=timeout).read()
            if cdata:
                result_queue.put((self, cdata))
        except Exception:
            log.exception('Korea source: failed to download cover')


if __name__ == '__main__':  # tests {{{
    # To run these tests use:
    # calibre-debug src/calibre/ebooks/metadata/sources/korea.py
    # (requires API keys configured for the Korea source)
    from calibre.ebooks.metadata.sources.test import (
        authors_test, test_identify_plugin, title_test)

    tests = [
        ({'title': '서사의 위기', 'authors': ['한병철']},
         [title_test('서사의 위기', exact=False), authors_test(['한병철'])]),
    ]
    test_identify_plugin(Korea.name, tests)
# }}}
