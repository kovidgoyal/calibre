#!/usr/bin/env python
# License: GPLv3 Copyright: 2012, Kovid Goyal <kovid@kovidgoyal.net>

import os
import re
import tempfile
from contextlib import suppress
from functools import partial
from typing import IO, TYPE_CHECKING
from urllib.parse import quote

from calibre.constants import filesystem_encoding, isbsd, islinux
from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.utils.filenames import ascii_filename, case_ignoring_open_file, get_long_path_name
from calibre.utils.imghdr import what
from calibre.utils.localization import _, __, get_lang
from polyglot.builtins import as_unicode

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log


def sanitize_file_name(x: str) -> str:
    ans = re.sub(r'\s+', ' ', ascii_filename(x))
    for ch in '?&=;#/\\':
        ans = ans.replace(ch, '_')
        q = quote(ch, safe='')
        ans = re.sub(f'\\{q}', '_', ans, flags=re.IGNORECASE)
    # The result is used as a URL, so it must not contain anything that looks like an escape
    ans = re.sub(r'%(?=[0-9a-fA-F]{2})', '_', ans)
    ans = ans.strip().rstrip('.')
    ans, ext = ans.rpartition('.')[::2]
    return (ans.strip() + '.' + ext.strip()).rstrip('.')


class HTMLInput(InputFormatPlugin):
    name = 'HTML Input'
    author = 'Kovid Goyal'
    description = _('Convert HTML and OPF files to an OEB')
    file_types = {'opf', 'html', 'htm', 'xhtml', 'xhtm', 'shtm', 'shtml'}
    commit_name = 'html_input'
    root_dir_for_absolute_links = ''

    options = {
        OptionRecommendation(
            name='breadth_first',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_('Traverse links in HTML files breadth first. Normally, they are traversed depth first.'),
        ),
        OptionRecommendation(
            name='max_levels',
            recommended_value=5,
            level=OptionRecommendation.LOW,
            help=_(
                'Maximum levels of recursion when following links in '
                'HTML files. Must be non-negative. 0 implies that no '
                'links in the root HTML file are followed. Default is '
                '%default.'
            ),
        ),
        OptionRecommendation(
            name='dont_package',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Normally this input plugin re-arranges all the input '
                'files into a standard folder hierarchy. Only use this option '
                'if you know what you are doing as it can result in various '
                'nasty side effects in the rest of the conversion pipeline.'
                ' This option is only supported when the input is an OPF file, not an HTML file.'
            ),
        ),
        OptionRecommendation(
            name='allow_local_files_outside_root',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Normally, resources linked to by the HTML file or its children will only be allowed'
                ' if they are in a sub-folder of the original HTML file. This option allows including'
                ' local files from any location on your computer. This can be a security risk if you'
                ' are converting untrusted HTML and expecting to distribute the result of the conversion.'
            ),
        ),
    }

    def set_root_dir_of_input(self, basedir: str) -> None:
        # realpath so /var and /private/var compare equal on macOS
        self.root_dir_of_input = os.path.normcase(get_long_path_name(os.path.abspath(os.path.realpath(os.path.abspath(basedir)))).rstrip(os.sep) + os.sep)

    def is_inside_root_dir_of_input(self, path: str) -> bool:
        q = os.path.normcase(get_long_path_name(os.path.abspath(os.path.realpath(path))))
        return q.startswith(self.root_dir_of_input)

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> OEBBook:
        opts = options
        self._is_case_sensitive = None
        basedir = os.getcwd()
        self.opts = opts

        fname = None
        if hasattr(stream, 'name'):
            sname = stream.name
            if isinstance(sname, bytes):
                sname = sname.decode(filesystem_encoding)
            basedir = os.path.dirname(sname)
            fname = os.path.basename(sname)
        self.set_root_dir_of_input(basedir)

        if file_ext != 'opf':
            if opts.dont_package:
                raise ValueError('The --dont-package option is not supported for an HTML input file')
            from calibre.ebooks.metadata.html import get_metadata_

            mi = get_metadata_(stream.read(), encoding=opts.input_encoding)
            if fname:
                from calibre.ebooks.metadata.meta import metadata_from_filename

                fmi = metadata_from_filename(fname)
                fmi.smart_update(mi)
                mi = fmi
            oeb = self.create_oebbook(stream.name, basedir, opts, log, mi)
            return oeb

        from calibre.ebooks.conversion.plumber import create_oebbook

        return create_oebbook(log, stream.name, opts, encoding=opts.input_encoding)

    def is_case_sensitive(self, path: str) -> bool:
        cached = getattr(self, '_is_case_sensitive', None)
        if cached is not None:
            return cached
        if not path or not os.path.exists(path):
            return islinux or isbsd
        self._is_case_sensitive = not (os.path.exists(path.lower()) and os.path.exists(path.upper()))
        return self._is_case_sensitive

    def create_oebbook(self, htmlpath: str, basedir: str, opts: Values, log: Log, mi: Metadata) -> OEBBook:
        import uuid

        from kgcss import Stylesheet, replace_urls
        from lxml import etree

        from calibre import guess_type
        from calibre.ebooks.conversion.plumber import create_oebbook
        from calibre.ebooks.html.input import get_filelist
        from calibre.ebooks.metadata import string_to_authors
        from calibre.ebooks.oeb.base import BINARY_MIME, OEB_STYLES, DirContainer, is_str_list, rewrite_links, urldefrag, urlnormalize, urlquote, xpath
        from calibre.ebooks.oeb.transforms.metadata import meta_info_to_oeb_metadata
        from calibre.utils.localization import canonicalize_lang

        self.opts = opts
        self.OEB_STYLES = OEB_STYLES
        # reader is unused when populate is False
        oeb = create_oebbook(log, None, opts, self, encoding=opts.input_encoding, populate=False)  # ty: ignore[invalid-argument-type]
        self.oeb = oeb

        metadata = oeb.metadata
        meta_info_to_oeb_metadata(mi, metadata, log)
        if not metadata.language:
            l = canonicalize_lang(getattr(opts, 'language', None))
            is_fallback = not l
            if not l:
                oeb.logger.warn('Language not specified')
                l = get_lang().replace('_', '-')
            metadata.add('language', l).is_fallback = is_fallback
        if not metadata.creator:
            a = getattr(opts, 'authors', None)
            if a:
                a = string_to_authors(a)
            if not a:
                oeb.logger.warn('Creator not specified')
                a = [self.oeb.translate(__('Unknown'))]
            for aut in a:
                metadata.add('creator', aut)
        if not metadata.title:
            oeb.logger.warn('Title not specified')
            metadata.add('title', self.oeb.translate(__('Unknown')))
        bookid = str(uuid.uuid4())
        metadata.add('identifier', bookid, id='uuid_id', scheme='uuid')
        for ident in metadata.identifier:
            if 'id' in ident.attrib:
                self.oeb.uid = metadata.identifier[0]
                break

        filelist = get_filelist(htmlpath, basedir, opts, log)
        filelist = [f for f in filelist if not f.is_binary]
        if not opts.allow_local_files_outside_root:
            # Links in the HTML files are followed to find more HTML files,
            # ensure they are inside the document root.
            allowed = []
            for f in filelist:
                if self.is_inside_root_dir_of_input(f.path):
                    allowed.append(f)
                else:
                    log.warn(f'Not adding {f.path} as it is outside the document root: {self.root_dir_of_input}')
            filelist = allowed
        htmlfile_map = {}
        for f in filelist:
            path = f.path
            oeb.container = DirContainer(os.path.dirname(path), log, ignore_opf=True)
            bname = os.path.basename(path)
            id, href = oeb.manifest.generate(id='html', href=sanitize_file_name(bname))
            htmlfile_map[path] = href
            item = oeb.manifest.add(id, href, 'text/html')
            # DirContainer.read() unquotes the path it is given
            item.html_input_href = urlquote(bname)
            oeb.spine.add(item, True)

        self.added_resources = {}
        self.log = log
        self.log('Normalizing filename cases')
        for path, href in htmlfile_map.items():
            # Normalize the same way as link_to_local_path() so that links to
            # the HTML files are recognized. Otherwise, for example, on Windows
            # with an 8.3 short name in the path, realpath() expands it and
            # the link target is added as a duplicate resource.
            path = os.path.abspath(os.path.realpath(path))
            if not self.is_case_sensitive(path):
                path = path.lower()
            self.added_resources[path] = href
        self.urlnormalize, self.DirContainer = urlnormalize, DirContainer
        self.urldefrag = urldefrag
        self.guess_type, self.BINARY_MIME = guess_type, BINARY_MIME
        self.stylesheets_to_process = []

        self.log('Rewriting HTML links')
        for f in filelist:
            path = f.path
            dpath = os.path.dirname(path)
            oeb.container = DirContainer(dpath, log, ignore_opf=True)
            href = htmlfile_map[path]
            try:
                item = oeb.manifest.hrefs[href]
            except KeyError:
                item = oeb.manifest.hrefs[urlnormalize(href)]
            root = item.data
            assert isinstance(root, etree._Element)
            rewrite_links(root, partial(self.resource_adder, base=dpath))
            # resource_adder() does not URL quote the fragments of links to files
            item.has_decoded_link_fragments = True

        while self.stylesheets_to_process:
            sheet = self.stylesheets_to_process.pop()
            data = sheet.data
            assert isinstance(data, Stylesheet)  # only stylesheets are added to stylesheets_to_process
            # Links that resource_adder() ignores, returning None, are left as they are
            replace_urls(data, partial(self.resource_adder, base=sheet.html_input_dirpath))
        for item in oeb.manifest:
            if item.media_type in self.OEB_STYLES:
                item.resolve_css_imports = True
                item.override_css_fetch = None
                item.reparse_css()

        toc = self.oeb.toc
        self.oeb.auto_generated_toc = True
        titles = []
        headers = []
        for item in self.oeb.spine:
            if not item.linear:
                continue
            html = item.data
            assert isinstance(html, etree._Element)
            title_parts = xpath(html, '/h:html/h:head/h:title/text()')
            assert is_str_list(title_parts)
            title = ''.join(title_parts)
            title = re.sub(r'\s+', ' ', title.strip())
            if title:
                titles.append(title)
            headers.append('(unlabeled)')
            for tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'strong'):
                expr = '/h:html/h:body//h:%s[position()=1]/text()'
                header_parts = xpath(html, expr % tag)
                assert is_str_list(header_parts)
                header = ''.join(header_parts)
                header = re.sub(r'\s+', ' ', header.strip())
                if header:
                    headers[-1] = header
                    break
        use = titles
        if len(titles) > len(set(titles)):
            use = headers
        for title, item in zip(use, self.oeb.spine):
            if not item.linear:
                continue
            toc.add(title, item.href)

        oeb.container = DirContainer(os.getcwd(), oeb.log, ignore_opf=True)
        return oeb

    def link_to_local_path(self, link_: str | bytes, base: str | None = None) -> tuple[str | None, str | None]:
        from calibre.ebooks.html.input import Link

        if not isinstance(link_, str):
            try:
                link_ = link_.decode('utf-8', 'error')
            except Exception:
                self.log.warn(f'Failed to decode link {link_!r}. Ignoring')
                return None, None
        if self.root_dir_for_absolute_links and link_.startswith('/'):
            link_ = link_.lstrip('/')
            base = self.root_dir_for_absolute_links
        try:
            l = Link(link_, base or os.getcwd())
        except Exception:
            self.log.exception(f'Failed to process link: {link_!r}')
            return None, None
        if l.path is None:
            # Not a local resource
            return None, None
        link = l.path.replace('/', os.sep).strip()
        frag = l.fragment
        if not link:
            return None, None
        link = os.path.abspath(os.path.realpath(link))
        if not self.is_inside_root_dir_of_input(link):
            if not self.opts.allow_local_files_outside_root:
                if os.path.exists(link):
                    self.log.warn(f'Not adding {link} as it is outside the document root: {self.root_dir_of_input}')
                return None, None
        return link, frag

    def resource_adder(self, link_: str, base: str | None = None) -> str | None:
        from urllib.parse import quote

        link, frag = self.link_to_local_path(link_, base=base)
        if link is None:
            return link_
        try:
            if base and not os.path.isabs(link):
                link = os.path.join(base, link)
            link = os.path.abspath(link)
        except Exception:
            return link_
        if not os.access(link, os.R_OK):
            corrected = False
            if getattr(self.opts, 'correct_case_mismatches', False):
                with suppress(OSError), case_ignoring_open_file(link) as f:
                    link = f.name
                    corrected = True
            if not corrected:
                return link_
        if os.path.isdir(link):
            self.log.warn(link_, 'is a link to a directory. Ignoring.')
            return link_
        if not self.is_case_sensitive(tempfile.gettempdir()):
            link = link.lower()
        if link not in self.added_resources:
            guessed = self.guess_type(os.path.basename(link))[0]
            media_type = guessed or self.BINARY_MIME
            is_stylesheet = media_type in self.OEB_STYLES
            bhref = os.path.basename(link)
            id, href = self.oeb.manifest.generate(id='added', href=sanitize_file_name(bhref))
            if media_type == 'text/plain':
                self.log.warn(f'Ignoring link to text file {link_!r}')
                return None
            if media_type == self.BINARY_MIME:
                # Check for the common case, images
                try:
                    img = what(link)
                except OSError:
                    pass
                else:
                    if img:
                        media_type = self.guess_type('dummy.' + img)[0] or self.BINARY_MIME

            self.oeb.log.debug('Added', link, 'with href:', href)
            self.oeb.container = self.DirContainer(os.path.dirname(link), self.oeb.log, ignore_opf=True)
            # Load into memory
            item = self.oeb.manifest.add(id, href, media_type)
            # bhref refers to an already existing file. The read() method of
            # DirContainer will call unquote on it before trying to read the
            # file, therefore we quote it here.
            if isinstance(bhref, str):
                bhref = bhref.encode('utf-8')
            item.html_input_href = as_unicode(quote(bhref))
            if is_stylesheet:
                item.html_input_dirpath = os.path.dirname(link)
                item.resolve_css_imports = False
                item.override_css_fetch = lambda url: (None, '')
                self.stylesheets_to_process.append(item)
            item.data  # ruff: ignore[useless-expression]
            self.added_resources[link] = href

        nlink = self.added_resources[link]
        if frag:
            nlink = f'{nlink}#{frag}'
        return nlink
