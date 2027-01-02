#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

"""
Input plugin for HTML or OPF ebooks.
"""

import errno as gerrno
import os
import re
import sys
from typing import TYPE_CHECKING, Protocol
from urllib.parse import ParseResult, urlparse, urlunparse

from calibre import replace_entities, unicode_path
from calibre.constants import iswindows
from calibre.ebooks.chardet import detect_xml_encoding
from calibre.ebooks.oeb.base import urlunquote
from calibre.utils.filenames import case_ignoring_open_file

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterator, Sequence
    from optparse import Values

    from calibre.utils.logging import Log

    class _LinkLike(Protocol):
        @property
        def path(self) -> str | None: ...

    class _LinkedFile(Protocol):
        @property
        def links(self) -> Sequence[_LinkLike]: ...


class Link:
    """
    Represents a link in a HTML file.
    """

    @classmethod
    def url_to_local_path(cls, url: ParseResult, base: str) -> str:
        path = url.path
        isabs = False
        if iswindows and path.startswith('/'):
            path = path[1:]
            isabs = True
        path = urlunparse(('', '', path, url.params, url.query, ''))
        path = urlunquote(path)
        if isabs or os.path.isabs(path):
            return path
        return os.path.abspath(os.path.join(base, path))

    def __init__(self, url: str, base: str) -> None:
        """
        :param url:  The url this link points to. Must be an unquoted unicode string.
        :param base: The base folder that relative URLs are with respect to.
                     Must be a unicode string.
        """
        assert isinstance(url, str) and isinstance(base, str)
        self.url = url
        self.parsed_url = urlparse(self.url)
        self.is_local = self.parsed_url.scheme in ('', 'file')
        self.is_internal = self.is_local and not bool(self.parsed_url.path)
        self.path: str | None = None
        self.fragment = urlunquote(self.parsed_url.fragment)
        if self.is_local and not self.is_internal:
            self.path = self.url_to_local_path(self.parsed_url, base)

    def __hash__(self) -> int:
        if self.path is None:
            return hash(self.url)
        return hash(self.path)

    def __eq__(self, other: object) -> bool:
        return self.path == getattr(other, 'path', other)

    def __str__(self) -> str:
        return f'Link: {self.url} --> {self.path}'


class IgnoreFile(Exception):
    def __init__(self, msg: str, errno: int | None) -> None:
        Exception.__init__(self, msg)
        self.doesnt_exist = errno == gerrno.ENOENT
        self.errno = errno


class HTMLFile:
    """
    Contains basic information about an HTML file. This
    includes a list of links to other files as well as
    the encoding of each file. Also tries to detect if the file is not a HTML
    file in which case :member:`is_binary` is set to True.

    The encoding of the file is available as :member:`encoding`.
    """

    HTML_PAT = re.compile(r'<\s*html', re.IGNORECASE)
    HTML_PAT_BIN = re.compile(rb'<\s*html', re.IGNORECASE)
    TITLE_PAT = re.compile(r'<title>([^<>]+)</title>', re.IGNORECASE)
    LINK_PAT = re.compile(
        r'<\s*a\s+.*?href\s*=\s*(?:(?:"(?P<url1>[^"]+)")|(?:\'(?P<url2>[^\']+)\')|(?P<url3>[^\s>]+))',
        re.DOTALL | re.IGNORECASE,
    )

    def __init__(
        self,
        path_to_html_file: str,
        level: int,
        encoding: str | None,
        verbose: int,
        referrer: HTMLFile | None = None,
        correct_case_mismatches: bool = False,
    ) -> None:
        """
        :param level: The level of this file. Should be 0 for the root file.
        :param encoding: Use `encoding` to decode HTML.
        :param referrer: The :class:`HTMLFile` that first refers to this file.
        """
        self.path = unicode_path(path_to_html_file, abs=True)
        self.level = level
        self.referrer = referrer
        self.links: list[Link] = []

        try:
            with (case_ignoring_open_file if correct_case_mismatches else open)(self.path, 'rb') as f:
                self.path = f.name
                self.base = os.path.dirname(self.path)
                self.title = os.path.splitext(os.path.basename(self.path))[0]
                src = header = f.read(4096)
                header_encoding = detect_xml_encoding(src)[1]
                if header_encoding:
                    try:
                        header = header.decode(header_encoding, errors='replace')
                    except ValueError:
                        pass
                self.is_binary = False
                if level > 0:
                    if isinstance(header, bytes):
                        self.is_binary = not bool(self.HTML_PAT_BIN.search(header))
                    else:
                        self.is_binary = not bool(self.HTML_PAT.search(header))
                if not self.is_binary:
                    src += f.read()
        except OSError as err:
            msg = f'Could not read from file: {self.path} with error: {err}'
            if level == 0:
                raise OSError(msg)
            raise IgnoreFile(msg, err.errno)

        if not src:
            if level == 0:
                raise ValueError(f'The file {self.path} is empty')
            self.is_binary = True

        if not self.is_binary:
            if not encoding:
                encoding = detect_xml_encoding(src[:4096], verbose=verbose)[1]
                self.encoding = encoding
            else:
                self.encoding = encoding

            src = src.decode(encoding, 'replace')
            match = self.TITLE_PAT.search(src)
            self.title = match.group(1) if match is not None else self.title
            self.find_links(src)

    def __eq__(self, other: object) -> bool:
        return self.path == getattr(other, 'path', other)

    def __hash__(self) -> int:
        return hash(self.path)

    def __str__(self) -> str:
        return f"HTMLFile:{self.level}:{'b' if self.is_binary else 'a'}:{self.path!r}"

    def __repr__(self) -> str:
        return str(self)

    def find_links(self, src: str) -> None:
        for match in self.LINK_PAT.finditer(src):
            url = None
            for i in ('url1', 'url2', 'url3'):
                url = match.group(i)
                if url:
                    break
            url = replace_entities(url)
            try:
                link = self.resolve(url)
            except ValueError:
                # Unparsable URL, ignore
                continue
            if link not in self.links:
                self.links.append(link)

    def resolve(self, url: str) -> Link:
        return Link(url, self.base)


def depth_first[T: _LinkedFile](root: T, flat: Sequence[T]) -> Iterator[T]:
    yield root
    visited: set[T] = set()
    visited.add(root)
    from collections import deque

    stack: deque[_LinkLike] = deque()

    def add_links_from(item: T) -> None:
        for link in reversed(item.links):
            if link.path is not None and link not in visited:
                stack.appendleft(link)

    add_links_from(root)
    while stack:
        link = stack.popleft()
        try:
            index = flat.index(link)
        except ValueError:  # Can happen if max_levels is used
            continue
        hf = flat[index]
        if hf not in visited:
            yield hf
            visited.add(hf)
            add_links_from(hf)


def find_tests() -> unittest.TestSuite:
    import unittest

    class HF:
        def __init__(self, path: str) -> None:
            self.path = path
            self.links: list[HF] = []

        def a(self, hf: HF) -> HF:
            self.links.append(hf)
            return hf

        def __eq__(self, other: object) -> bool:
            return self.path == getattr(other, 'path', other)

        def __hash__(self) -> int:
            return hash(self.path)

        def __repr__(self) -> str:
            return self.path

    class TestHTMLInput(unittest.TestCase):
        def test_depth_first(self) -> None:
            root = HF('root')
            a = root.a(HF('a'))
            a1 = a.a(HF('a1'))
            x = a1.a(HF('x'))
            a2 = a.a(HF('a2'))
            b = root.a(HF('b'))
            b1 = b.a(HF('b1'))
            flat = root, a, b, a1, a2, b1, x
            self.assertEqual(tuple(depth_first(flat[0], flat)), (root, a, a1, x, a2, b, b1))

        @unittest.skipIf(iswindows, 'Creating symlinks needs special privileges on Windows')
        def test_self_links_via_non_canonical_path(self) -> None:
            # Links from a file to itself must not be turned into links to a
            # duplicate of the file when the path to the input file is not
            # canonical, for example, it has a symlink or a Windows 8.3 short name
            from calibre.ebooks.conversion.cli import main
            from calibre.ebooks.oeb.polish.container import get_container
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import DevNull

            with TemporaryDirectory('html-input-test') as tdir:
                os.mkdir(os.path.join(tdir, 'real'))
                os.symlink('real', os.path.join(tdir, 'link'))
                src = os.path.join(tdir, 'link', 'index.html')
                with open(src, 'w') as f:
                    f.write('<html><body><p id="one">One</p><a href="index.html#one">self link</a></body></html>')
                dest = os.path.join(tdir, 'out.epub')
                main(['ebook-convert', src, dest, '--no-default-epub-cover'])
                c = get_container(dest, log=DevNull(), tweak_mode=True)
                links = [x for x in c.iterlinks('index.html', get_line_numbers=False) if x and 'one' in x]
                self.assertEqual(links, ['index.html#one'])

        def test_percent_in_file_names(self) -> None:
            # A literal %XX in a file name must neither be decoded when reading
            # the file nor end up in the name used inside the book
            from urllib.parse import quote

            from calibre.ebooks.conversion.cli import main
            from calibre.ebooks.oeb.polish.container import get_container
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import DevNull

            with TemporaryDirectory('html-input-test') as tdir:
                chapters = ('a b.html', 'a%20b.html', 'c%25d.html', 'e%2520f.html')
                for i, name in enumerate(chapters):
                    with open(os.path.join(tdir, name), 'w') as f:
                        f.write(f'<html><body><p>chapter {i}</p></body></html>')
                src = os.path.join(tdir, 'in%20dex.html')
                with open(src, 'w') as f:
                    f.write('<html><body>' + ''.join(f'<a href="{quote(x)}">link</a>' for x in chapters) + '</body></html>')
                dest = os.path.join(tdir, 'out.epub')
                main(['ebook-convert', src, dest, '--no-default-epub-cover'])
                c = get_container(dest, log=DevNull(), tweak_mode=True)
                spine = [name for name, linear in c.spine_names]
                self.assertEqual(len(spine), 1 + len(chapters))
                links = [x for x in c.iterlinks(spine[0], get_line_numbers=False) if x and x.endswith('.html')]
                self.assertEqual(len(links), len(chapters))
                for i, href in enumerate(links):
                    name = c.href_to_name(href, spine[0])
                    assert name is not None
                    self.assertIn(f'chapter {i}', str(c.raw_data(name)))

        def test_language_of_imported_html(self) -> None:
            import io
            from contextlib import redirect_stdout
            from unittest.mock import patch

            from calibre.ebooks.html.to_zip import HTML2ZIP
            from calibre.ebooks.metadata.zip import get_metadata
            from calibre.ptempfile import TemporaryDirectory

            def imported_languages(head: str) -> list[str]:
                src = os.path.join(tdir, 'a.html')
                with open(src, 'w') as f:
                    f.write(f'<html><head><title>x</title>{head}</head><body><p>y</p></body></html>')
                with redirect_stdout(io.StringIO()):
                    path = HTML2ZIP(None).run(src)
                with open(path, 'rb') as f:
                    return get_metadata(f).languages

            # Pin the interface language, as in the C locale it is not a language and so the bug is not seen
            with TemporaryDirectory() as tdir, patch('calibre.ebooks.conversion.plugins.html_input.get_lang', return_value='de'):
                self.assertEqual(imported_languages(''), [])
                self.assertEqual(imported_languages('<meta name="dc.language" content="fr">'), ['fra'])
                self.assertEqual(imported_languages('<meta name="dc.language" content="de">'), ['deu'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestHTMLInput)


def traverse(
    path_to_html_file: str, max_levels: int = sys.maxsize, verbose: int = 0, encoding: str | None = None, correct_case_mismatches: bool = False
) -> tuple[list[HTMLFile], list[HTMLFile]]:
    """
    Recursively traverse all links in the HTML file.

    :param max_levels: Maximum levels of recursion. Must be non-negative. 0
                       implies that no links in the root HTML file are followed.
    :param encoding:   Specify character encoding of HTML files. If `None` it is
                       auto-detected.
    :return:           A pair of lists (breadth_first, depth_first). Each list contains
                       :class:`HTMLFile` objects.
    """
    assert max_levels >= 0
    level = 0
    flat = [HTMLFile(path_to_html_file, level, encoding, verbose, correct_case_mismatches=correct_case_mismatches)]
    seen = {flat[0].path}
    next_level = list(flat)
    while level < max_levels and len(next_level) > 0:
        level += 1
        nl: list[HTMLFile] = []
        for hf in next_level:
            rejects: list[Link] = []
            for link in hf.links:
                if link.path is None or link.path in seen:
                    continue
                try:
                    nf = HTMLFile(
                        link.path,
                        level,
                        encoding,
                        verbose,
                        referrer=hf,
                        correct_case_mismatches=correct_case_mismatches,
                    )
                    if nf.path in seen:
                        continue
                    seen.add(nf.path)
                    if nf.is_binary:
                        raise IgnoreFile(f'{nf.path} is a binary file', -1)
                    nl.append(nf)
                    flat.append(nf)
                except IgnoreFile as err:
                    rejects.append(link)
                    if not err.doesnt_exist or verbose > 1:
                        print(repr(err))
            for link in rejects:
                hf.links.remove(link)

        next_level = list(nl)
    return flat, list(depth_first(flat[0], flat))


def get_filelist(htmlfile: str, dir: str, opts: Values, log: Log) -> list[HTMLFile]:
    """
    Build list of files referenced by html file or try to detect and use an
    OPF file instead.
    """
    log.info('Building file list...')
    filelist = traverse(
        htmlfile,
        max_levels=int(opts.max_levels),
        verbose=opts.verbose,
        correct_case_mismatches=getattr(opts, 'correct_case_mismatches', False),
        encoding=opts.input_encoding,
    )[0 if opts.breadth_first else 1]
    if opts.verbose:
        log.debug('\tFound files...')
        for f in filelist:
            log.debug('\t\t', f)
    return filelist
