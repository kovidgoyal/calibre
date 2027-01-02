#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
import pickle
import re
import shutil
import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree

from calibre import CurrentDir
from calibre.ebooks.oeb.polish.container import OCF_NS, clone_container
from calibre.ebooks.oeb.polish.container import get_container as _gc
from calibre.ebooks.oeb.polish.errors import InvalidBook
from calibre.ebooks.oeb.polish.replace import rationalize_folders, remove_links_to, rename_files, replace_ids
from calibre.ebooks.oeb.polish.split import do_split, merge, split, split_at_body_children
from calibre.ebooks.oeb.polish.tests.base import BaseTest, get_simple_book, get_split_book
from calibre.ebooks.oeb.polish.toc import TOC, verify_toc_destinations
from calibre.ptempfile import TemporaryDirectory, TemporaryFile
from calibre.utils.filenames import nlinks_file
from calibre.utils.logging import DevNull
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    from lxml.etree import _ElementTree

    from calibre.ebooks.oeb.polish.check.base import BaseError
    from calibre.ebooks.oeb.polish.container import Container
    from calibre.ebooks.oeb.polish.utils import FolderCaseMap


def get_container(path: str, tdir: str | None = None) -> Container:
    return _gc(path, tdir=tdir, tweak_mode=True)


def xhtml(body: str, head: str = '', body_attrs: str = '') -> bytes:
    # A full document, as fragments are re-arranged by the forgiving parser
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>{head}</head><body{body_attrs}>{body}</body></html>'.encode()


class ContainerTests(BaseTest):
    def test_clone(self) -> None:
        "Test cloning of containers"
        for fmt in ('epub', 'azw3'):
            base = os.path.join(self.tdir, fmt + '-')
            book = get_simple_book(fmt)
            tdir = base + 'first'
            os.mkdir(tdir)
            c1 = get_container(book, tdir=tdir)
            tdir = base + 'second'
            os.mkdir(tdir)
            c2 = clone_container(c1, tdir)

            for c in (c1, c2):
                for name, path in c.name_path_map.items():
                    self.assertEqual(2, nlinks_file(path), f'The file {name} is not linked')

            for name in c1.name_path_map:
                self.assertIn(name, c2.name_path_map)
                with c1.open(name) as one, c2.open(name) as two:
                    self.assertEqual(one.read(), two.read(), f'The file {name} differs')

            spine_names = tuple(x[0] for x in c1.spine_names)
            text = spine_names[0]
            root = c2.parsed(text)
            root.xpath('//*[local-name()="body"]')[0].set('id', 'changed id for test')
            c2.dirty(text)
            c2.commit_item(text)
            for c in (c1, c2):
                self.assertEqual(1, nlinks_file(c.name_path_map[text]))
            with c1.open(text) as c1f, c2.open(text) as c2f:
                self.assertNotEqual(c1f.read(), c2f.read())

            name = spine_names[1]
            with c1.open(name, mode='r+b') as f:
                f.seek(0, 2)
                f.write(b'    ')
            for c in (c1, c2):
                self.assertEqual(1, nlinks_file(c.name_path_map[name]))
            with c1.open(text) as c1f, c2.open(text) as c2f:
                self.assertNotEqual(c1f.read(), c2f.read())

            x = base + 'out.' + fmt
            for c in (c1, c2):
                c.commit(outpath=x)
            c = pickle.loads(pickle.dumps(c1))
            for attr in c1.data_for_clone():
                self.assertEqual(getattr(c1, attr), getattr(c, attr))

    def test_file_removal(self) -> None:
        "Test removal of files from the container"
        book = get_simple_book()
        c = get_container(book, tdir=self.tdir)
        files = ('toc.ncx', 'cover.png', 'titlepage.xhtml')
        self.assertIn('titlepage.xhtml', {x[0] for x in c.spine_names})
        self.assertTrue(c.opf_xpath('//opf:meta[@name="cover"]'))
        for x in files:
            c.remove_item(x)
        self.assertIn(c.opf_name, c.dirtied)
        self.assertNotIn('titlepage.xhtml', {x[0] for x in c.spine_names})
        self.assertFalse(c.opf_xpath('//opf:meta[@name="cover"]'))
        raw = c.serialize_item(c.opf_name).decode('utf-8')
        for x in files:
            self.assertNotIn(x, raw)
        # Media overlay references to a removed SMIL file are removed
        c.add_file('overlay.smil', b'<smil xmlns="http://www.w3.org/ns/SMIL"/>')
        overlay_id = {v: k for k, v in c.manifest_id_map.items()}['overlay.smil']
        c.opf_xpath('//opf:manifest/opf:item[@href="index_split_000.html"]')[0].set('media-overlay', overlay_id)
        c.remove_item('overlay.smil')
        self.assertEqual(c.opf_xpath('//opf:item/@media-overlay'), [])

    def run_external_tools(self, container: Container, vim: bool = False, epubcheck: bool = True) -> None:
        with TemporaryFile(suffix='.epub', dir=self.tdir) as f:
            container.commit(outpath=f)
            if vim:
                subprocess.Popen(['vim', '-f', f]).wait()
            if epubcheck:
                subprocess.Popen(['epubcheck', f]).wait()

    def test_file_rename(self) -> None:
        "Test renaming of files"
        book = get_simple_book()
        count = [0]

        def new_container() -> Container:
            count[0] += 1
            tdir = os.path.join(self.tdir, str(count[0]))
            os.mkdir(tdir)
            return get_container(book, tdir=tdir)

        # Test simple opf rename
        c = new_container()
        orig_name = c.opf_name
        name = 'renamed opf.opf'
        rename_files(c, {c.opf_name: name})
        self.assertEqual(c.opf_name, name)
        for x in ('name_path_map', 'mime_map'):
            self.assertNotIn(orig_name, getattr(c, x))
            self.assertIn(name, getattr(c, x))
        self.assertNotIn(name, c.dirtied)
        root = c.parsed('META-INF/container.xml')
        vals = set(root.xpath(r'child::ocf:rootfiles/ocf:rootfile/@full-path', namespaces={'ocf': OCF_NS}))
        self.assertSetEqual(vals, {name})
        self.check_links(c)

        # Test a rename that moves the OPF into different directory
        c = new_container()
        orig_name = c.opf_name
        name = 'renamed/again/metadata.opf'
        rename_files(c, {c.opf_name: name})
        self.check_links(c)

        # Test that renaming commits dirtied items
        c = new_container()
        name = next(c.spine_names)[0]
        root = c.parsed(name)
        root.xpath('//*[local-name()="body"]')[0].set('id', 'rename-dirty-test')
        rename_files(c, {name: 'other/' + name})
        with c.open('other/' + name) as f:
            raw = f.read()
        self.assertIn(b'id="rename-dirty-test"', raw)
        self.check_links(c)

        # Test renaming of stylesheets
        c = new_container()
        rename_files(c, {'stylesheet.css': 'styles/s 1.css', 'page_styles.css': 'styles/p 1.css'})
        self.check_links(c)

        # Test renaming of images
        c = new_container()
        rename_files(
            c,
            {
                'cover.png': 'images/cover img.png',
                'light_wood.png': 'images/light wood.png',
                'marked.png': 'images/marked img.png',
            },
        )
        self.check_links(c)

        # Test renaming of ToC
        c = new_container()
        rename_files(c, {'toc.ncx': 'toc/toc file.ncx'})
        self.check_links(c)

        # Test renaming of font files
        c = new_container()
        fname = 'LiberationMono-Regular.ttf'
        if fname not in c.name_path_map:
            fname = fname.lower()  # On OS X the font file name is lowercased for some reason (maybe on windows too)
        rename_files(c, {fname: 'fonts/LiberationMono Regular.ttf'})
        self.check_links(c)

        # Test renaming of text files
        c = new_container()
        rename_files(
            c,
            {'index_split_000.html': 'text/page one fällen.html', 'index_split_001.html': 'text/page two fällen.html'},
        )
        self.check_links(c)

        # Test rename with only case change
        c = new_container()
        rename_files(c, {'index_split_000.html': 'Index_split_000.html'})
        self.check_links(c)

        # Test renaming of images in srcset
        c = new_container()
        text = 'index_split_000.html'

        def img_in(name: str) -> etree._Element:
            root = c.parsed(name)
            assert isinstance(root, etree._Element)
            return root.xpath('//*[local-name()="img"]')[-1]

        root = c.parsed(text)
        assert isinstance(root, etree._Element)
        body = root.xpath('//*[local-name()="body"]')[0]
        img = body.makeelement(body.tag.replace('body', 'img'), src='cover.png', srcset='cover.png 1x,marked.png  2x , light_wood.png')
        body.append(img)
        c.dirty(text)
        rename_files(c, {text: 'text/renamed.html', 'marked.png': 'images/large img.png', 'light_wood.png': 'wood.png'})
        self.check_links(c)
        img = img_in('text/renamed.html')
        self.assertEqual(img.get('src'), '../cover.png')
        self.assertEqual(img.get('srcset'), '../cover.png 1x, ../images/large%20img.png 2x, ../wood.png')
        # Removing links to a file removes only its srcset candidate
        remove_links_to(c, lambda name, href, frag: name == 'wood.png')
        img = img_in('text/renamed.html')
        self.assertEqual(img.get('srcset'), '../cover.png 1x, ../images/large%20img.png 2x')

        # Test renaming of files referenced by media overlays
        c = new_container()
        text = 'index_split_000.html'
        c.add_file(
            'overlay.smil',
            (
                '<smil xmlns="http://www.w3.org/ns/SMIL" xmlns:epub="http://www.idpf.org/2007/ops" version="3.0"><body>'
                f'<seq epub:textref="{text}"><par><text src="{text}#p1"/>'
                '<audio src="sound.mp3" clipBegin="0:00:01.000" clipEnd="0:00:02.500"/></par></seq></body></smil>'
            ).encode(),
            media_type='application/smil+xml',
        )
        c.add_file('sound.mp3', b'not really audio', media_type='audio/mpeg')
        rename_files(c, {text: 'text/renamed.html', 'sound.mp3': 'audio/renamed.mp3'})
        self.check_links(c)
        raw = c.serialize_item('overlay.smil').decode()
        for x in ('epub:textref="text/renamed.html"', 'src="text/renamed.html#p1"', 'src="audio/renamed.mp3" clipBegin="0:00:01.000" clipEnd="0:00:02.500"'):
            self.assertIn(x, raw)

        # self.run_external_tools(c, vim=True)

    def test_file_add(self) -> None:
        "Test adding of files"
        book = get_simple_book()
        c = get_container(book)
        name = 'folder/added file.html'
        c.add_file(name, b'xxx')
        self.assertEqual('xxx', c.raw_data(name))
        self.assertIn(name, set(c.manifest_id_map.values()))
        self.assertIn(name, {x[0] for x in c.spine_names})

        name = 'added.css'
        c.add_file(name, b'xxx')
        self.assertEqual('xxx', c.raw_data(name))
        self.assertIn(name, set(c.manifest_id_map.values()))
        self.assertNotIn(name, {x[0] for x in c.spine_names})
        self.assertEqual(c.make_name_unique(name), 'added-1.css')
        c.add_file('added-1.css', b'xxx')
        self.assertEqual(c.make_name_unique(name.upper()), 'added-2.css'.upper())
        # A file written to disk but not yet in the book is not overwritten
        with c.open('demo.css', 'wb') as f:
            f.write(b'p {}')
        item = c.generate_item('demo.css')
        self.assertEqual(item.get('href'), 'demo-1.css')
        self.assertEqual(c.raw_data('demo.css', decode=False), b'p {}')
        c.remove_item('demo-1.css')
        os.remove(c.name_to_abspath('demo.css'))
        # Added properties are saved on commit, use a copy of the book as
        # commit() writes to it
        book_copy = os.path.join(self.tdir, 'add_properties.epub')
        shutil.copyfile(book, book_copy)
        c = get_container(book_copy)
        c.commit()
        self.assertTrue(c.add_properties('index_split_000.html', 'svg'))
        c.commit()
        self.assertIn(b'properties="svg"', c.raw_data(c.opf_name, decode=False))
        # Removing an item only from the spine is saved on commit
        c.remove_from_spine([(name, name == 'index_split_001.html') for name, linear in c.spine_names], remove_if_no_longer_in_spine=False)
        c.commit()
        c = get_container(book_copy)
        self.assertNotIn('index_split_001.html', {name for name, linear in c.spine_names})
        self.assertTrue(c.has_name('index_split_001.html'))

        self.check_links(c)

        # Test that the inline ToC does not collide with an existing file
        # differing only in case
        from calibre.ebooks.oeb.polish.toc import create_inline_toc

        c.add_file('TOC.xhtml', b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>x</p></body></html>')
        self.assertEqual(create_inline_toc(c), 'toc1.xhtml')

    def test_actual_case(self) -> None:
        "Test getting the actual case for files from names on case insensitive filesystems"
        from calibre.ebooks.oeb.polish.utils import actual_case_for_name, corrected_case_for_name

        book = get_simple_book()
        c = get_container(book)
        name = 'f1/f2/added file.html'
        c.add_file(name, b'xxx')
        self.assertTrue(c.exists(name))
        variations = (name, name.upper(), name.replace('f1', 'F1'), name.replace('f2', 'F2'))
        self.assertEqual(name, actual_case_for_name(c, name, {}))
        if c.exists(name.upper()):
            folder_case_map: FolderCaseMap = {}
            for n in variations:
                self.assertEqual(name, actual_case_for_name(c, n))
                self.assertEqual(name, actual_case_for_name(c, n, folder_case_map))
        else:
            folder_case_map = {}
            for n in variations:
                self.assertEqual(name, corrected_case_for_name(c, n))
                self.assertEqual(name, corrected_case_for_name(c, n, folder_case_map))
            self.assertIsNone(corrected_case_for_name(c, name + '/xx'))
            self.assertIsNone(corrected_case_for_name(c, name + '/xx', folder_case_map))
            self.assertIsNone(corrected_case_for_name(c, name.upper() + '/xx', folder_case_map))
            self.assertIsNone(corrected_case_for_name(c, 'f1/F2/missing.html', folder_case_map))

    def test_check_manifest_case_mismatch(self) -> None:
        "Test that fixing a case mismatch in the manifest does not remove the file"
        from calibre.ebooks.oeb.polish.check.links import CaseMismatch
        from calibre.ebooks.oeb.polish.check.main import fix_errors
        from calibre.ebooks.oeb.polish.check.main import run_checks as run_all_checks

        def run_checks(c: Container) -> list[BaseError]:
            # The stylesheet of the simple book has a font-family without a generic family
            return run_all_checks(c, frozenset({'css:font-family-no-missing-generic-family-keyword'}))

        c = get_container(get_simple_book())
        # Audio referenced only from the media overlay of a spine item
        c.add_file('audio.mp3', b'xxx')
        c.add_file('overlay.smil', b'<smil xmlns="http://www.w3.org/ns/SMIL"><body><par><audio src="audio.mp3"/></par></body></smil>')
        overlay_id = {v: k for k, v in c.manifest_id_map.items()}['overlay.smil']
        # Cover image referenced only from <meta name="cover">
        for img in c.parsed('titlepage.xhtml').xpath('//*[@*[local-name()="href" or local-name()="src"]="cover.png"]'):
            img.getparent().remove(img)
        c.dirty('titlepage.xhtml')
        renames = {'index_split_001.html': 'INDEX_split_001.html', 'cover.png': 'Cover.png'}
        for item in c.opf_xpath('//opf:manifest/opf:item[@href]'):
            if (href := item.get('href')) in renames:
                item.set('href', renames[href])
                if href == 'index_split_001.html':
                    item.set('media-overlay', overlay_id)
        c.dirty(c.opf_name)
        self.assertNotIn('cover.png', {x for n in c.mime_map if n.endswith(('html', 'xhtml')) for x, *_ in c.iterlinks(n)})
        # A link with the wrong case still counts as a reference to the file
        for img in c.parsed('index_split_000.html').xpath('//*[local-name()="img"][@src="marked.png"]'):
            img.set('src', 'Marked.png')
        c.dirty('index_split_000.html')
        errors = run_checks(c)
        self.assertEqual({type(e) for e in errors}, {CaseMismatch}, '\n'.join(f'{type(e).__name__}: {e.msg}' for e in errors))
        self.assertEqual(len(errors), len(renames) + 1)
        self.assertTrue(fix_errors(c, errors))
        for name in (*renames, 'audio.mp3'):
            self.assertTrue(c.has_name(name), f'{name} was removed from the book')
        self.assertEqual(set(renames) - set(c.manifest_id_map.values()), set())
        self.assertEqual(run_checks(c), [])

    def test_split_file(self) -> None:
        "Test splitting of files"
        book = get_split_book()
        c = get_container(book)
        name = 'index.html'
        nname = split(c, name, '//*[@id="page2"]')
        root = c.parsed(nname)
        troot = c.parsed(name)
        self.assertEqual(1, len(root.xpath('//*[@id="container"]')), 'Split point was not adjusted')
        self.assertEqual(0, len(troot.xpath('//*[@id="container"]')), 'Split point was not adjusted')
        self.check_links(c)

        # percent encoded fragments
        c = get_container(get_simple_book())
        c.add_file('a.html', '<p><a href="#caf%C3%A9">next</a></p><h1 id="café">x</h1>'.encode())
        c.add_file('b.html', b'<p><a href="a.html#caf%C3%A9">x</a></p>')
        nname = split(c, 'a.html', '//*[local-name()="h1"]')
        self.assertEqual(c.parsed('a.html').xpath('//*/@href'), [c.name_to_href(nname, 'a.html') + '#caf%C3%A9'])
        self.assertEqual(c.parsed('b.html').xpath('//*/@href'), [c.name_to_href(nname, 'b.html') + '#caf%C3%A9'])

    def test_split_parent_links(self) -> None:
        "Links to a container spanning the split keep pointing to its beginning"
        c = get_container(get_simple_book())
        c.add_file(
            'ch.html',
            xhtml('<div id="part"><h1>Heading</h1><p>Start</p><h2 id="second">Next</h2><a href="#part">Back</a></div>', body_attrs=' id="book"'),
        )
        c.add_file('nav/other.html', xhtml('<p><a href="../ch.html#book">Book</a><a href="../ch.html#part">Part</a><a href="../ch.html#second">Next</a></p>'))
        bottom = split(c, 'ch.html', '//*[@id="second"]')
        for name in ('ch.html', bottom):
            root = c.parsed(name)
            assert isinstance(root, etree._Element)
            self.assertEqual(len(root.xpath('//*[@id="part"]/*')), 2, f'The container does not span the split in {name}')
        links = c.parsed('nav/other.html')
        assert isinstance(links, etree._Element)
        self.assertEqual(links.xpath('//*/@href'), ['../ch.html#book', '../ch.html#part', c.name_to_href(bottom, 'nav/other.html') + '#second'])
        part = c.parsed(bottom)
        assert isinstance(part, etree._Element)
        self.assertEqual(part.xpath('//*/@href'), ['ch.html#part'])
        self.check_links(c)

    def test_split_anchor_priority(self) -> None:
        "Which file a link points to when a fragment matches more than one thing"
        c = get_container(get_simple_book())
        c.add_file(
            'ch.html',
            xhtml(
                # "old" is a legacy named anchor in the first file and an id in
                # the second, the id wins. "%41" is a literal named anchor, it
                # must not be decoded to "A", the id of the container.
                '<div id="A"><p><a name="old">Start</a><a href="#author">Below</a><a href="#%41">Literal</a></p>'
                '<p id="author">By</p><a name="%41">Marker</a><p id="old">Details</p></div>',
                # The name of a <meta> is not a link destination
                head='<meta name="author" content="Writer"/>',
            ),
        )
        c.add_file('nav.html', xhtml('<a href="ch.html#author">By</a><a href="ch.html#%41">Marker</a><a href="ch.html#old">Details</a>'))
        bottom = split(c, 'ch.html', '//*[@id="author"]')
        nav, first = c.parsed('nav.html'), c.parsed('ch.html')
        assert isinstance(nav, etree._Element) and isinstance(first, etree._Element)
        self.assertEqual(nav.xpath('//*/@href'), [bottom + '#' + name for name in ('author', '%41', 'old')])
        self.assertEqual(first.xpath('//*/@href'), [bottom + '#author', bottom + '#%41'])

    def test_split_empty_shell_links(self) -> None:
        "Links to a container go to the second file if nothing of it is left in the first"
        c = get_container(get_simple_book())
        heading = '<h1 class="split">Heading</h1><p>Text</p>'
        for i, (before_heading, stays) in enumerate((
            ('<span id="page"/>', False),
            ('<a name="page"></a>', False),
            ('<!-- comment -->', False),
            ('<p> </p><hr/>', False),
            ('<div id="inner"><span/>', False),
            ('<p>Text</p>', True),
            ('<p>\xa0</p>', True),
            ('<p><img src="x.png" alt=""/></p>', True),
        )):
            name, nav = f'ch{i}.html', f'nav{i}.html'
            end = '</div>' if before_heading.startswith('<div') else ''
            c.add_file(name, xhtml(f'<p>Intro</p><div id="part">{before_heading}{heading}{end}</div><a href="#part">Back</a>'))
            c.add_file(nav, xhtml(f'<a href="{name}#part">Part</a>'))
            bottom = split(c, name, '//*[@class="split"]')
            links = c.parsed(nav)
            assert isinstance(links, etree._Element)
            self.assertEqual(links.xpath('//*/@href'), [(name if stays else bottom) + '#part'], before_heading)
            part = c.parsed(bottom)
            assert isinstance(part, etree._Element)
            self.assertEqual(part.xpath('//*/@href'), [name + '#part' if stays else '#part'], before_heading)

        # <body> belongs to the first file even when nothing is left in it
        c.add_file('body.html', xhtml('<h1 class="split">Heading</h1>', body_attrs=' id="book"'))
        c.add_file('toc.html', xhtml('<a href="body.html#book">Book</a>'))
        split(c, 'body.html', '//*[@class="split"]')
        links = c.parsed('toc.html')
        assert isinstance(links, etree._Element)
        self.assertEqual(links.xpath('//*/@href'), ['body.html#book'])

    def test_split_at_body_children(self) -> None:
        "Test that splitting at many points at once matches sequential splitting"
        log = DevNull()

        def tree_from(body: str) -> _ElementTree:
            return etree.fromstring(
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body class="b">{body}</body></html>'
            ).getroottree()

        def serialize(trees: list[_ElementTree]) -> list[bytes]:
            return [etree.tostring(t) for t in trees]

        def sequential(body: str, points: tuple[tuple[str, bool], ...]) -> list[bytes]:
            trees = [tree_from(body)]
            for pid, before in points:
                for i in range(len(trees) - 1, -1, -1):
                    elems = trees[i].getroot().xpath(f'//*[@id="{pid}"]')
                    if elems:
                        trees[i : i + 1] = do_split(elems[0], log, before=before)
                        break
            return serialize(trees)

        def at_once(body: str, points: tuple[tuple[str, bool], ...]) -> list[bytes] | None:
            tree = tree_from(body)
            before_split = etree.tostring(tree)
            root = tree.getroot()
            split_points = [(root.xpath(f'//*[@id="{pid}"]')[0], before) for pid, before in points]
            trees = split_at_body_children(tree, split_points, log)
            self.assertEqual(before_split, etree.tostring(tree), 'Original tree was modified')
            return None if trees is None else serialize(trees)

        # Elements used as after split points have no tail text
        flat = 'btext<h1 id="t">Title</h1>\n<p id="a">a<b>b</b></p> <!-- c -->tc<p id="q">q</p>tq<h2 id="h">H</h2>\n<p id="z">z</p>\n'
        for body, points in (
            (flat, (('h', True),)),
            (flat, (('a', True), ('h', True))),
            (flat, (('q', True), ('h', True))),
            (flat, (('t', True), ('z', True))),
            (flat, (('t', True), ('a', False), ('h', True))),
            (flat, (('a', False), ('h', False))),
            (flat, (('h', False), ('z', False))),
            (flat, (('t', False), ('a', True), ('h', False), ('z', True))),
            (flat, ()),
            # Split point adjusted to a child of body
            ('<p>x</p><div id="d"><h2 id="h">H</h2><p>y</p></div>\n<p id="p">p</p>', (('h', True), ('p', True))),
            ('<div id="d"><h2 id="h">H</h2><p>y</p></div><p id="p">p</p>', (('d', True), ('h', True))),
            # Redundant namespace declarations must be preserved
            (
                '<p id="a">a</p><p xmlns="http://www.w3.org/1999/xhtml" id="b">b<i xmlns:epub="http://www.idpf.org/2007/ops">i</i></p><p id="c">c</p>',
                (('b', True), ('c', True)),
            ),
            # Comment at a split boundary, no body text
            ('<p id="a">a</p><!-- c --><p id="b">b</p>', (('a', False), ('b', True))),
        ):
            expected = sequential(body, points)
            self.assertEqual(expected, at_once(body, points), f'Mismatch for: {body} split at: {points}')

        for body, points in (
            # Not a child of body, even after adjustment
            ('<div><p id="x">x</p><h2 id="h">H</h2><p>y</p></div>', (('h', True),)),
            ('<div><h2 id="h">H</h2><p>y</p></div>', (('h', False),)),
            # All content wrapped in a single <div>
            ('<div><h2 id="a">A</h2><p>a</p><h2 id="b">B</h2><p>b</p></div>', (('a', True), ('b', True))),
            # Split after with significant tail text
            ('<p id="a">a</p>tail<p id="b">b</p>', (('a', False),)),
            # Not in document order after adjustment
            ('<p id="a">a</p><div id="d"><h2 id="h">H</h2></div>', (('d', False), ('h', True))),
        ):
            self.assertIsNone(at_once(body, points), f'Fast path wrongly used for: {body} split at: {points}')
            self.assertGreater(len(sequential(body, points)), 1)

    def test_split_keeps_text(self) -> None:
        "Every bit of text must be in exactly one of the trees after a split"
        body = (
            't1<p>t2</p>t3<div>t4<blockquote>t5<h2>t6</h2>t7<p>t8<b>t9</b>t10</p>t11</blockquote>t12<p>t13</p>t14</div>t15'
            '<hr/>t16<!-- c -->t17<center><h2>t18</h2>t19</center>t20<p>t21</p>'
            # Non-breaking spaces are text, not ignorable whitespace
            '<div><p>t22</p></div>\xa0<p>t23</p>\xa0<p>t24</p>'
        )
        tree = etree.fromstring(f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{body}</body></html>').getroottree()
        pat = re.compile(r't\d+|\xa0')
        text = pat.findall(body)
        for elem in tree.getroot()[1].iterdescendants(etree.Element):
            for before in (True, False):
                trees = do_split(elem, DevNull(), before=before)
                found = [pat.findall(etree.tostring(t, method='text', encoding='unicode')) for t in trees]
                self.assertEqual(text, found[0] + found[1], f'Split {"before" if before else "after"} {tree.getpath(elem)} gave: {found}')

    def test_split_large_pre(self) -> None:
        "Splitting a large <pre> tag must keep all of its text"
        from calibre.ebooks.oeb.transforms.split import FlowSplitter

        paras = [f'{i} ' + 'x' * 100 for i in range(500)]
        for sep in ('\n\n', '\n'):
            root = etree.fromstring('<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><pre id="p"/><p>end</p></body></html>')
            root[1][0].text = sep.join(paras)
            fs = FlowSplitter.__new__(FlowSplitter)
            fs.log, fs.max_flow_size, fs.split_trees = DevNull(), 30 * 1024, []
            fs.split_to_size(root.getroottree())
            self.assertGreater(len(fs.split_trees), 1)
            pres = [pre for t in fs.split_trees for pre in t.getroot().iterdescendants('{*}pre')]
            self.assertEqual(paras, sep.join(pre.text for pre in pres).split(sep))
            self.assertEqual(['p'] + [None] * (len(pres) - 1), [pre.get('id') for pre in pres])
            self.assertEqual(['end'], [p.text for t in fs.split_trees for p in t.getroot().iterdescendants('{*}p')])

    def split_body_to_size(self, body: str, max_flow_size: int) -> list[str]:
        from calibre.ebooks.oeb.transforms.split import SPLIT_POINT_ATTR, FlowSplitter

        root = etree.fromstring(f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{body}</body></html>')
        fs = FlowSplitter.__new__(FlowSplitter)
        fs.log, fs.max_flow_size, fs.split_trees = DevNull(), max_flow_size, []
        fs.split_to_size(root.getroottree())
        parts = []
        for t in fs.split_trees:
            etree.strip_attributes(t, SPLIT_POINT_ATTR)
            parts.append(etree.tostring(t, encoding='unicode'))
        return parts

    def test_split_large_tables_keeps_rows_whole(self) -> None:
        "Tables must not be split inside a row or a rowspan, if it can be avoided"
        cells = ('a<br/>b', '<p>a</p><p>b</p>', '<ul><li>a</li><li>b</li></ul>', '<table><tr><td><p>a</p></td></tr></table>')
        rows = [f'<tr><td>{i}</td><td>{cells[i % 50] if i % 50 < len(cells) else "text"}</td></tr>' for i in range(600)]
        parts = self.split_body_to_size(f'<table>{"".join(rows)}</table>', 12 * 1024)
        self.assertGreater(len(parts), 1)
        found = []
        for part in parts:
            for row in etree.fromstring(part).xpath(
                '//*[local-name()="body"]/*[local-name()="table"]//*[local-name()="tr"][not(ancestor::*[local-name()="tr"])]'
            ):
                self.assertEqual(2, len(row), etree.tostring(row, encoding='unicode'))
                found.append(int(row[0].text))
        self.assertEqual(list(range(600)), found)

        rows = [('<tr><td rowspan="3">g</td>' if i % 3 == 0 else '<tr>') + f'<td><p>row {i}</p></td></tr>' for i in range(600)]
        parts = self.split_body_to_size(f'<table>{"".join(rows)}</table>', 12 * 1024)
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertEqual('g', etree.fromstring(part).xpath('//*[local-name()="td"]')[0].text)

        # Splitting inside a cell or a rowspan is still done when there is nowhere else
        paras = ''.join(f'<p>para {i} of a table used for layout</p>' for i in range(600))
        self.assertGreater(len(self.split_body_to_size(f'<table><tr><td>{paras}</td></tr></table>', 12 * 1024)), 1)
        rows = ''.join(f'<tr><td>row {i} of a table with one long span</td></tr>' for i in range(600))
        self.assertGreater(len(self.split_body_to_size(f'<table><tr><td rowspan="0">g</td></tr>{rows}</table>', 12 * 1024)), 1)

    def test_split_large_pre_no_empty_parts(self) -> None:
        "A <pre> tag starting with a blank line must not produce an empty part"
        text = '\n' + 'z' * 2048 + '\nshort line' * 1000
        parts = self.split_body_to_size(f'<pre>{text}</pre>', 10 * 1024)
        pres = [str(pre.xpath('string()')) for part in parts for pre in etree.fromstring(part).iter('{*}pre')]
        self.assertTrue(all(pres))
        self.assertEqual(text, '\n'.join(pres))

    def test_split_large_pre_with_markup(self) -> None:
        "A large <pre> tag containing markup, such as a code listing, must be split keeping the markup"
        lines = [f'line {i} of a listing' for i in range(1000)]
        for body, markup in (
            ('<code class="c">{}</code>', '\n'.join(lines)),
            ('<code class="c"><!-- c -->{}</code>', '\n'.join(f'<span>{x}</span>' for x in lines)),
            ('<code class="c"><span>{}</span></code>', '\n'.join(lines)),  # an element spanning all lines
        ):
            parts = self.split_body_to_size(f'<pre id="p">{body.format(markup)}</pre>', 20 * 1024)
            self.assertGreater(len(parts), 1)
            self.assertLessEqual(max(map(len, parts)), 20 * 1024)
            pres = [pre for part in parts for pre in etree.fromstring(part).iter('{*}pre')]
            self.assertEqual(lines, '\n'.join(pre.xpath('string()') for pre in pres).split('\n'))
            self.assertEqual(['c'] * len(pres), [pre[0].get('class') for pre in pres])
            self.assertEqual(['p'] + [None] * (len(pres) - 1), [pre.get('id') for pre in pres])

    def test_split_unsplittable_table_fails_quickly(self) -> None:
        "Rows that cannot possibly be split at must not all be tried"
        from calibre.ebooks.oeb.transforms.split import FlowSplitter, SplitError

        rows = '<tr><td>a</td></tr>' * 100
        huge = 'y' * (30 * 1024)
        for body in (f'<table>{rows}</table><blockquote>{huge}</blockquote>', f'<blockquote>{huge}</blockquote><table>{rows}</table>'):
            root = etree.fromstring(f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{body}</body></html>')
            fs = FlowSplitter.__new__(FlowSplitter)
            fs.log, fs.max_flow_size, fs.split_trees, fs.item = DevNull(), 20 * 1024, [], SimpleNamespace(href='x.html')
            with patch.object(fs, 'do_split', wraps=fs.do_split) as do_split:
                self.assertRaises(SplitError, fs.split_to_size, root.getroottree())
            self.assertLess(do_split.call_count, 15)

    def test_split_large_tables_repeats_headers(self) -> None:
        "Every part of a split table must have its column definitions and header"
        rows = ''.join(f'<tr><td>row {i} of the table</td></tr>' for i in range(1000))
        parts = self.split_body_to_size(
            f'<table><caption>c</caption><colgroup><col/></colgroup><thead><tr id="h"><th>head</th></tr></thead><tbody>{rows}</tbody></table>', 12 * 1024
        )
        self.assertGreater(len(parts), 2)
        for i, part in enumerate(parts):
            table = etree.fromstring(part).xpath('//*[local-name()="table"]')[0]
            tags = [x.tag.rpartition('}')[2] for x in table]
            self.assertEqual((['caption'] if i == 0 else []) + ['colgroup', 'thead', 'tbody'], tags)
        self.assertEqual(1, ''.join(parts).count('id="h"'))
        self.assertNotIn('csptable', ''.join(parts))

    def test_split_large_tables_and_lists(self) -> None:
        "Large tables and definition lists must be split between their rows and items"
        from calibre.ebooks.oeb.transforms.split import SPLIT_POINT_ATTR, FlowSplitter

        for tag, item in (
            ('table', '<tr><td>a{0}</td><td>b{0}</td></tr>'),
            ('dl', '<dt>a{0}</dt><dd>b{0}</dd>'),
            ('dl', '<dd>a{0}</dd><dd>b{0}</dd>'),
        ):
            items = [item.format(i) for i in range(1000)]
            root = etree.fromstring(f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><{tag}>{"".join(items)}</{tag}></body></html>')
            fs = FlowSplitter.__new__(FlowSplitter)
            fs.log, fs.max_flow_size, fs.split_trees = DevNull(), 20 * 1024, []
            fs.split_to_size(root.getroottree())
            parts = []
            for t in fs.split_trees:
                etree.strip_attributes(t, SPLIT_POINT_ATTR)
                parts.append(etree.tostring(t, encoding='unicode'))
            self.assertLessEqual(max(map(len, parts)), fs.max_flow_size)
            self.assertEqual(items, re.findall(item.format(r'\d+'), ''.join(parts)))

    def test_split_on_page_breaks_duplicate_ids(self) -> None:
        "Page breaks on elements with duplicate ids must split as they always did"
        from calibre.ebooks.oeb.transforms.split import FlowSplitter, XPath

        root = etree.fromstring(
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>'
            '<p id="b">intro</p><h2 id="a">A</h2><p>a</p><h2 id="b">B</h2><p>b</p></body></html>'
        )
        fs = FlowSplitter.__new__(FlowSplitter)
        fs.log = DevNull()
        fs.page_break_ids = ['a', 'b']
        fs.page_breaks = [(XPath('//*[@id="a"]'), True), (XPath('//*[@id="b"]'), True)]
        fs.split_on_page_breaks(root.getroottree())
        self.assertEqual(['t\nintro', 't\nAaBb'], [''.join(t.getroot().itertext()) for t in fs.trees])

    def test_split_percent_encoded_href(self) -> None:
        "Percent encoded characters anywhere in the href, including the extension, must be preserved when splitting"
        from calibre.ebooks.oeb.transforms.split import FlowSplitter

        for href, expected in (
            ('a/index.html', 'a/index_split_{}.html'),
            ('a%20b.html', 'a%20b_split_{}.html'),
            ('index.html%40include_Chan%20Tai', 'index_split_{}.html%40include_Chan%20Tai'),
            ('a%20b.html%20d', 'a%20b_split_{}.html%20d'),
        ):
            with self.subTest(href=href):
                fs = FlowSplitter.__new__(FlowSplitter)
                fs.item = SimpleNamespace(href=href)
                self.assertEqual([expected.format('000'), expected.format('012')], [fs.split_href(0), fs.split_href(12)])

    def test_merge_chapter_self_links(self) -> None:
        for chapter in ('a/two.html', 'b/two.html'):
            with self.subTest(chapter=chapter):
                c = get_container(get_simple_book())
                master = 'a/one.html'
                c.add_file(master, '<p id="here">First</p><p id="café">First note</p>'.encode())
                c.add_file(
                    chapter,
                    (
                        '<p id="here">Second</p><p><a href="two.html#here">self</a> <a href="two.html">top</a>'
                        ' <a href="#here">local</a> <a href="../a/one.html#here">first</a></p>'
                        '<p id="café"><a href="#caf%C3%A9">note</a><a href="two.html#caf%C3%A9">also note</a></p>'
                    ).encode(),
                )
                merge(c, 'text', (master, chapter), master)
                root = c.parsed(master)
                assert isinstance(root, etree._Element)
                self.assertEqual(root.xpath('//*[@id="here_1"]/text()'), ['Second'])
                links = root.xpath('//*[local-name()="a"]/@href')
                self.assertEqual(links[:3], ['one.html#here_1', 'one.html#here_1', '#here_1'])
                self.assertEqual(c.href_to_name(links[3], master), master)
                self.assertTrue(links[3].endswith('#here'))
                self.assertEqual(links[4:], ['#caf%C3%A9_1', 'one.html#caf%C3%A9_1'])
                self.check_links(c)

    def test_merge_literal_fragments(self) -> None:
        c = get_container(get_simple_book())
        c.add_file('a.html', b'<body id="body"><p id="A">First</p><p id="a%20b">Old</p><a name="a%3Ab">Earlier</a></body>')
        c.add_file(
            'b/source.html',
            b'<body id="body"><p id="x%20">Start</p><p id="A">Second</p><p id="%41">Literal</p><p id="a%20b">New</p>'
            b'<a href="source.html#body">Top</a><a href="source.html">Start</a><a href="#%41">Literal</a>'
            b'<a href="#a%20b">New</a><p id="a:b"><a href="#a%3ab">Here</a></p></body>',
        )
        merge(c, 'text', ('a.html', 'b/source.html'), 'a.html')
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="a"]/@href'), ['a.html#x%2520', 'a.html#x%2520', '#%41', '#a%2520b_1', '#a%3ab'])
        self.check_links(c)

    def test_merge_escaped_collision(self) -> None:
        for other in ('first.html', 'last.html'):
            with self.subTest(other=other):
                c = get_container(get_simple_book())
                for name in ('first.html', 'last.html'):
                    literal = '<p id="a%3Ab_1">Other</p>' if name == other else ''
                    c.add_file(name, (('<p id="a:b">First</p>' if name == 'first.html' else '<p>Last</p>') + literal).encode())
                c.add_file('two.html', b'<p id="a:b">Second</p><a href="#a:b">Local</a><a href="two.html#a:b">Self</a>')
                merge(c, 'text', ('first.html', 'two.html', 'last.html'), 'first.html')
                root = c.parsed('first.html')
                assert isinstance(root, etree._Element)
                self.assertEqual(root.xpath('//*[@id="a:b_1"]/text()'), ['Second'])
                self.assertEqual(root.xpath('//*[local-name()="a"]/@href'), ['#a:b_1', 'first.html#a:b_1'])

    def test_merge_unencoded_fragments(self) -> None:
        ids = ('café', 'ch:1')
        c = get_container(get_simple_book())
        body = ''.join(f'<p id="{x}">x</p>' for x in ids)
        c.add_file('one.html', body.encode())
        c.add_file('two.html', body.encode())
        c.add_file('links.html', ''.join(f'<a href="two.html#{x}">x</a>' for x in ids).encode())
        merge(c, 'text', ('one.html', 'two.html'), 'one.html')
        root = c.parsed('links.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="a"]/@href'), [f'one.html#{x}_1' for x in ids])

    def test_encoded_fragments(self) -> None:
        c = get_container(get_simple_book())
        c.add_file('a.html', '<p id="café">x</p><a href="#caf%C3%A9">x</a>'.encode())
        c.add_file('b.html', b'<a href="a.html#caf%C3%A9">x</a>')
        toc = TOC()
        toc.add('x', 'a.html', 'caf%C3%A9')
        verify_toc_destinations(c, toc)
        self.assertTrue(next(toc.iterdescendants()).dest_exists)
        self.assertTrue(replace_ids(c, {'a.html': {'café': 'new'}}))
        for name, expected in (('a.html', '#new'), ('b.html', 'a.html#new')):
            root = c.parsed(name)
            assert isinstance(root, etree._Element)
            self.assertEqual(root.xpath('//*[local-name()="a"]/@href'), [expected])

    def test_named_anchor_destinations(self) -> None:
        from calibre.ebooks.oeb.polish.check.links import check_link_destinations

        c = get_container(get_simple_book())
        c.add_file('a.html', b'<p id="id" name="para">x</p><p><a name="anchor">x</a></p>')
        frags = {'id': True, 'anchor': True, 'para': False}
        c.add_file('b.html', ''.join(f'<a href="a.html#{x}">x</a>' for x in frags).encode())
        toc = TOC()
        for frag in frags:
            toc.add('x', 'a.html', frag)
        verify_toc_destinations(c, toc)
        self.assertEqual({x.frag: x.dest_exists for x in toc.iterdescendants()}, frags)
        self.assertEqual(len([e for e in check_link_destinations(c) if e.name == 'b.html']), 1)

    def test_merge_file(self) -> None:
        "Test merging of files"
        book = get_simple_book()
        c = get_container(book)
        merge(c, 'text', ('index_split_000.html', 'index_split_001.html'), 'index_split_000.html')
        self.check_links(c)

        book = get_simple_book()
        c = get_container(book)
        one, two = 'one/one.html', 'two/two.html'
        c.add_file(
            one,
            b'<head><link href="../stylesheet.css"><p><a name="one" href="../two/two.html">1</a><a name="two" href="../two/two.html#one">2</a>',
        )
        c.add_file(
            two,
            b'<head><link href="../page_styles.css"><p><a name="one" href="two.html#two">1</a>'
            b'<a name="two" href="../one/one.html#one">2</a><a href="#one">3</a>',
        )
        merge(c, 'text', (one, two), one)
        self.check_links(c)
        root = c.parsed(one)
        self.assertEqual(1, len(root.xpath('//*[@href="../page_styles.css"]')))

        book = get_simple_book()
        c = get_container(book)
        c.add_file(one, b'<p id="x" aria-labelledby="x">1</p>')
        c.add_file(two, b'<p id="x">2</p><p aria-labelledby="x y" aria-describedby="x">3</p><label for="x">4</label>')
        merge(c, 'text', (one, two), one)
        root = c.parsed(one)
        self.assertEqual(root.xpath('//*[@id]/@id'), ['x', 'x_1'])
        self.assertEqual(root.xpath('//*/@aria-labelledby'), ['x', 'x_1 y'])
        self.assertEqual(root.xpath('//*/@aria-describedby'), ['x_1'])
        self.assertEqual(root.xpath('//*/@for'), ['x_1'])

        book = get_simple_book()
        c = get_container(book)
        three = 'three.html'
        c.add_file(one, b'<p id="x">1</p>')
        c.add_file(two, b'<p id="x">2</p>')
        c.add_file(three, b'<p id="x">3</p>')
        merge(c, 'text', (one, two, three), one)
        self.assertEqual(c.parsed(one).xpath('//*[@id]/@id'), ['x', 'x_1', 'x_2'])

        book = get_simple_book()
        c = get_container(book)
        merge(c, 'styles', ('stylesheet.css', 'page_styles.css'), 'stylesheet.css')
        self.check_links(c)

    def test_dir_container(self) -> None:
        def create_book(source: str) -> None:
            with ZipFile(P('quick_start/eng.epub', allow_user_override=False)) as zf:
                zf.extractall(source)
            with CurrentDir(source):
                self.assertTrue(os.path.exists('images/cover.jpg'))
                with open('.gitignore', 'wb') as f:
                    f.write(b'nothing')
                os.mkdir('.git')
                with open('.git/xxx', 'wb') as f:
                    f.write(b'xxx')

        with TemporaryDirectory('-polish-dir-container') as source:
            create_book(source)
            c = get_container(source)
            c.remove_item('images/cover.jpg')
            with c.open('images/test-container.xyz', 'wb') as f:
                f.write(b'xyz')
            c.commit()

            with CurrentDir(source):
                self.assertTrue(os.path.exists('.gitignore'))
                self.assertTrue(os.path.exists('.git/xxx'))
                self.assertTrue(os.path.exists('images/test-container.xyz'))
                self.assertFalse(os.path.exists('images/cover.jpg'))

    def test_unparseable_package_files(self) -> None:
        with ZipFile(P('quick_start/eng.epub', allow_user_override=False)) as zf:
            files = {name: zf.read(name) for name in zf.namelist()}
        with TemporaryDirectory('-polish-unparseable') as tdir:
            for name in ('content.opf', 'META-INF/container.xml', 'META-INF/encryption.xml'):
                for i, bad in enumerate((b'not xml', b'')):
                    path = os.path.join(tdir, f'{os.path.basename(name)}-{i}.epub')
                    with ZipFile(path, 'w') as zf:
                        for fname, data in (files | {name: bad}).items():
                            zf.writestr(fname, data)
                    with self.assertRaises(InvalidBook, msg=f'{name}: {bad!r}'):
                        get_container(path)

    def test_folder_type_map_case(self) -> None:
        book = get_simple_book()
        c = get_container(book)
        c.add_file('Image/testcase.png', b'xxx')
        rationalize_folders(c, {'image': 'image'})
        self.assertTrue(c.has_name('Image/testcase.png'))
        self.assertTrue(c.exists('Image/testcase.png'))
        self.assertFalse(c.has_name('image/testcase.png'))
