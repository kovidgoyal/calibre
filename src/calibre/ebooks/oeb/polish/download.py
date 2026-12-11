#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import mimetypes
import os
import posixpath
import re
import shutil
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from io import BytesIO
from tempfile import NamedTemporaryFile
from typing import IO, TYPE_CHECKING, Literal, TypeGuard
from urllib.parse import urljoin, urlparse

from lxml import etree

from calibre import as_unicode, browser
from calibre import sanitize_file_name as sanitize_file_name_base
from calibre.constants import iswindows
from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES, SVG_MIME, barename, iterlinks
from calibre.ebooks.oeb.polish.utils import guess_type
from calibre.ptempfile import TemporaryDirectory
from calibre.web import get_download_filename_from_response
from polyglot.binary import from_base64_bytes
from polyglot.urllib import unquote

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from urllib.parse import ParseResult

    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.web import DownloadResponse

    # Called with (url, bytes_downloaded, total_size)
    type ProgressReport = Callable[[str, int, int], object]
    # Either (True, (url, suggested_filename, downloaded_file_path, mime_type)) or (False, (url, error_message))
    type DownloadResult = tuple[Literal[True], tuple[str, str, str, str]] | tuple[Literal[False], tuple[str, str]]


def is_external(url: str | None) -> TypeGuard[str]:
    try:
        purl = urlparse(url)
    except Exception:
        return False
    return purl.scheme in ('http', 'https', 'file', 'ftp', 'data')


def iterhtmllinks(container: Container, name: str) -> Iterator[tuple[_Element, str | None, str]]:
    if container.mime_map.get(name) == SVG_MIME:
        if (root := container.parsed_svg(name)) is None:
            return
    else:
        parsed = container.parsed(name)
        assert isinstance(parsed, etree._Element)  # only called for HTML files, parsed into lxml trees
        root = parsed
    for el, attr, link, pos in iterlinks(root):
        eltag = el.tag
        assert isinstance(eltag, str)  # iterlinks() only yields elements from iter('*')
        tag = barename(eltag).lower()
        if tag != 'a' and is_external(link):
            yield el, attr, link


def get_external_resources(container: Container) -> dict[str, list[str]]:
    ans: defaultdict[str, list[str]] = defaultdict(list)
    for name, media_type in container.mime_map.items():
        if container.has_name(name) and container.exists(name):
            if media_type in OEB_DOCS or media_type == SVG_MIME:
                for el, attr, link in iterhtmllinks(container, name):
                    ans[link].append(name)
            elif media_type in OEB_STYLES:
                for link in container.iterlinks(name, get_line_numbers=False):
                    if is_external(link):
                        ans[link].append(name)
    return dict(ans)


def get_filename(original_url_parsed: ParseResult, response: DownloadResponse) -> str:
    ans = get_download_filename_from_response(response) or posixpath.basename(original_url_parsed.path) or 'unknown'
    headers = response.info()
    try:
        ct = headers.get_params()[0][0].lower()  # ty: ignore[not-subscriptable] a None result raises TypeError, handled below
    except Exception:
        ct = ''
    if ct and ct != 'application/octet-stream':
        mt = guess_type(ans)
        if mt != ct:
            exts = mimetypes.guess_all_extensions(ct)
            if exts:
                ans += exts[0]
    return ans


def get_content_length(response: DownloadResponse) -> int:
    cl = response.info().get('Content-Length')
    try:
        return int(cl)  # ty: ignore[invalid-argument-type] a missing header raises TypeError, handled below
    except Exception:
        return -1


class ProgressTracker:
    def __init__(self, fobj: IO[bytes], url: str, sz: int, progress_report: ProgressReport) -> None:
        self.fobj = fobj
        self.progress_report = progress_report
        self.url, self.sz = url, sz
        self.close, self.flush, self.name = fobj.close, fobj.flush, fobj.name

    def write(self, x: bytes) -> int:
        ret = self.fobj.write(x)
        try:
            self.progress_report(self.url, self.fobj.tell(), self.sz)
        except Exception:
            pass
        return ret


def sanitize_file_name(x: str) -> str:
    from calibre.ebooks.oeb.polish.check.parsing import make_filename_safe

    x = sanitize_file_name_base(x)
    while '..' in x:
        x = x.replace('..', '.')
    return make_filename_safe(x)


def download_one(tdir: str, timeout: float, progress_report: ProgressReport, data_uri_map: dict[bytes, str], url: str) -> DownloadResult:
    try:
        purl = urlparse(url)
        data_url_key = None
        with NamedTemporaryFile(dir=tdir, delete=False) as df:
            if purl.scheme == 'file':
                path = unquote(purl.path)
                if iswindows and path.startswith('/'):
                    path = path[1:]
                src = open(path, 'rb')  # ruff: ignore[open-file-without-context-manager]
                filename = os.path.basename(path)
                sz = (src.seek(0, os.SEEK_END), src.tell(), src.seek(0))[1]
            elif purl.scheme == 'data':
                prefix, payload = purl.path.split(',', 1)
                parts = prefix.split(';')
                if parts and parts[-1].lower() == 'base64':
                    payload = re.sub(r'\s+', '', payload)
                    payload = from_base64_bytes(payload)
                else:
                    payload = payload.encode('utf-8')
                ext = 'unknown'
                for x in parts:
                    if '=' not in x and '/' in x:
                        exts = mimetypes.guess_all_extensions(x)
                        if exts:
                            ext = exts[0]
                            break
                filename = 'data-uri.' + ext
                seen_before = data_uri_map.get(payload)
                if seen_before is not None:
                    return True, (url, filename, seen_before, guess_type(seen_before))
                data_url_key = payload
                src = BytesIO(payload)
                sz = len(payload)
            else:
                src = browser().open(url, timeout=timeout)
                filename = get_filename(purl, src)
                sz = get_content_length(src)
            progress_report(url, 0, sz)
            dest = ProgressTracker(df, url, sz, progress_report)
            with closing(src):
                shutil.copyfileobj(src, dest)
            if data_url_key is not None:
                data_uri_map[data_url_key] = dest.name
            filename = sanitize_file_name(filename)
            mt = guess_type(filename)
            if mt in OEB_DOCS:
                raise ValueError(f'The external resource {url} looks like a HTML document ({filename})')
            if not mt or mt == 'application/octet-stream' or '.' not in filename:
                raise ValueError(f'The external resource {url} is not of a known type')
            return True, (url, filename, dest.name, mt)
    except Exception as err:
        return False, (url, as_unicode(err))


def download_external_resources(
    container: Container, urls: Iterable[str], timeout: float = 60, progress_report: ProgressReport = lambda url, done, total: None
) -> tuple[dict[str, str], dict[str, str]]:
    failures: dict[str, str] = {}
    replacements: dict[str, str] = {}
    data_uri_map: dict[bytes, str] = {}
    # Use concurrent.futures rather than multiprocessing.dummy as the latter
    # creates multiprocessing semaphores which need the multiprocessing
    # resource tracker process to be launched.
    with TemporaryDirectory('editor-download') as tdir, ThreadPoolExecutor(max_workers=10) as pool:
        for res in pool.map(partial(download_one, tdir, timeout, progress_report, data_uri_map), urls):
            if res[0]:
                url, suggested_filename, downloaded_file, mt = res[1]
                with open(downloaded_file, 'rb') as src:
                    name = container.add_file(suggested_filename, src, mt, modify_name_if_needed=True)
                if mt in OEB_STYLES and urlparse(url).scheme in ('http', 'https', 'ftp', 'file'):
                    # Relative URLs in the stylesheet were relative to its
                    # original location, make them absolute so that they
                    # are detected as external resources and downloaded
                    container.replace_links(name, absolutizer(url))
                replacements[url] = name
            else:
                url, err = res[1]
                failures[url] = err
    return replacements, failures


def downloaded_stylesheets(container: Container, replacements: Mapping[str, str]) -> set[str]:
    "The names of the stylesheets in replacements, as returned by :func:`download_external_resources`"
    return {name for name in replacements.values() if container.mime_map.get(name) in OEB_STYLES}


def download_stylesheet_resources(
    container: Container,
    stylesheet_names: Iterable[str],
    timeout: float = 60,
    progress_report: ProgressReport = lambda url, done, total: None,
    max_rounds: int = 5,
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Download the external resources, such as images and fonts, referred to by
    the specified stylesheets, which must have been previously downloaded by
    :func:`download_external_resources`, and replace the links to them in the
    stylesheets. Any stylesheets downloaded in turn, via @import, are
    processed the same way, up to max_rounds times. Returns the replacements
    and failures, in the same format as :func:`download_external_resources`.
    """
    replacements: dict[str, str] = {}
    failures: dict[str, str] = {}
    names = set(stylesheet_names)
    for i in range(max_rounds):
        if not names:
            break
        urls: dict[str, list[str]] = {}
        for url, referrers in get_external_resources(container).items():
            if url not in replacements and url not in failures:
                referrers = [x for x in referrers if x in names]
                if referrers:
                    urls[url] = referrers
        if not urls:
            break
        round_replacements, round_failures = download_external_resources(container, urls, timeout=timeout, progress_report=progress_report)
        replacements.update(round_replacements)
        failures.update(round_failures)
        replace_resources(container, urls, round_replacements)
        names = downloaded_stylesheets(container, round_replacements)
    return replacements, failures


class absolutizer:
    file_type: str  # set by Container.replace_links()

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.replaced = False

    def __call__(self, url: str) -> str:
        if not url or url.startswith('#') or urlparse(url).scheme:
            return url
        ans = urljoin(self.base_url, url)
        self.replaced |= ans != url
        return ans


class replacer:
    file_type: str  # set by Container.replace_links()

    def __init__(self, url_map: Mapping[str, str]) -> None:
        self.url_map = url_map
        self.replaced = False

    def __call__(self, url: str) -> str:
        r = self.url_map.get(url)
        self.replaced |= r != url
        return url if r is None else r


def replace_resources(container: Container, urls: Mapping[str, Iterable[str]], replacements: Mapping[str, str]) -> bool:
    url_maps: defaultdict[str, dict[str, str]] = defaultdict(dict)
    changed = False
    for url, names in urls.items():
        replacement = replacements.get(url)
        if replacement is not None:
            for name in names:
                url_maps[name][url] = container.name_to_href(replacement, name)
    for name, url_map in url_maps.items():
        r = replacer(url_map)
        container.replace_links(name, r)
        changed |= r.replaced
    return changed
