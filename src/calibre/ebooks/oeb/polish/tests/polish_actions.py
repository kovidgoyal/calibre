#!/usr/bin/env python
# License: GPLv3

import os
from itertools import count
from typing import TYPE_CHECKING
from unittest.mock import patch

from calibre.ebooks.oeb.polish.container import get_container
from calibre.ebooks.oeb.polish.main import Opts, check_and_fix, option_parser, polish_one
from calibre.ebooks.oeb.polish.tests.base import BaseTest
from calibre.ebooks.oeb.polish.tests.structure import cmi, create_epub
from calibre.utils.resources import get_image_path

if TYPE_CHECKING:
    import unittest
    from collections.abc import Sequence

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.ebooks.oeb.polish.tests.structure import ManifestItem

counter = count()


def html(body: str) -> str:
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'


class PolishActionsTest(BaseTest):
    def create_epub_file(self, manifest: Sequence[ManifestItem], meta_cover: str | None = None, ver: int = 3, spine: Sequence[str] = ()) -> str:
        ep = os.path.join(self.tdir, f'{next(counter)}book.epub')
        with open(ep, 'wb') as f:
            f.write(create_epub(manifest, spine=spine, meta_cover=meta_cover, ver=ver).getvalue())
        return ep

    def open_container(self, path: str) -> Container:
        return get_container(path, tdir=os.path.join(self.tdir, f'container{next(counter)}'), tweak_mode=True)

    def create_epub(self, manifest: Sequence[ManifestItem], meta_cover: str | None = None, ver: int = 3, spine: Sequence[str] = ()) -> Container:
        return self.open_container(self.create_epub_file(manifest, meta_cover, ver, spine))

    def raw(self, c: Container, name: str) -> str:
        c.commit_item(name, keep_parsed=False)
        data = c.raw_data(name)
        assert isinstance(data, str)  # decode=True is the default
        return data

    def test_cleanup_cli_option(self) -> None:
        opts, _ = option_parser().parse_args(['--cleanup', 'x.epub'])
        self.assertTrue(opts.cleanup)

    def test_cleanup(self) -> None:
        with open(get_image_path('blank.png'), 'rb') as f:
            png = f.read()
        path = self.create_epub_file(
            [
                cmi('a.html', html('<p id="1x">one<p>two<div><img src="used.png" alt="u"/></body>') + '<a href="#1x">l</a><a href="B.html">c</a>'),
                cmi('b.html', html('<p>b</p>')),
                cmi('s.css', 'p{color:red;margin:0}'),
                cmi('used.png', png),
                cmi('unused.png', b'corrupted image'),
                cmi('cover.png', png),
            ],
            meta_cover='cover.png',
            ver=2,
        )
        outpath = os.path.join(self.tdir, 'cleaned.epub')
        c = self.open_container(path)
        report: list[str] = []
        # Do not use the rules skipped in the editor by the user running the tests
        with patch('calibre.ebooks.oeb.polish.main.check_book_skipped_rules', return_value=frozenset()):
            changed = polish_one(c, Opts(cleanup=True), report.append)
        c.commit(outpath)
        self.assertTrue(changed)
        c = self.open_container(outpath)
        # HTML was fixed and the .html files renamed to .xhtml by the check book fixes
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith('html')), ['a.xhtml', 'b.xhtml'])
        a = self.raw(c, 'a.xhtml')
        self.assertIn('</p>', a)
        self.assertIn('</div>', a)
        self.assertIn('href="b.xhtml"', a)
        self.assertIn('id="id1x"', a)
        # Unused images were removed, but not the cover
        self.assertIn('used.png', c.mime_map)
        self.assertIn('cover.png', c.mime_map)
        self.assertNotIn('unused.png', c.mime_map)
        # Files were beautified
        self.assertIn('\n', a.partition('<body')[2])
        self.assertIn('\n', self.raw(c, 's.css').strip())
        self.assertNotIn('<manifest><item', self.raw(c, c.opf_name))
        self.assertTrue(any(x.startswith('Fixed') for x in report), report)

    def test_imported_font_face(self) -> None:
        from calibre.ebooks.oeb.polish.stats import StatsCollector

        page = html('<p>Hello</p>').replace('</head>', '<link rel="stylesheet" href="styles/main.css"/></head>')
        c = self.create_epub([
            cmi('index.xhtml', page),
            cmi('styles/main.css', '@import "../fonts/faces.css"; p { font-family: Book }'),
            cmi('fonts/faces.css', '@font-face { font-family: Book; src: url(Regular.otf) }'),
            cmi('fonts/Regular.otf', b'used'),
            cmi('styles/Regular.otf', b'unused'),
        ])
        stats = StatsCollector(c, do_embed=True)
        self.assertEqual(stats.font_stats, {'fonts/Regular.otf': set('Hello')})
        self.assertEqual(stats.font_rule_map['index.xhtml'][0]['src'], 'fonts/Regular.otf')

    def test_embed_keeps_used_characters(self) -> None:
        # Files that use an already embedded font without linking to its
        # @font-face rule must not lose the characters used elsewhere
        from calibre.ebooks.oeb.polish.embed import embed_all_fonts
        from calibre.ebooks.oeb.polish.stats import StatsCollector

        linked = html('<p style="font-family: Book">abc</p>').replace('</head>', '<link rel="stylesheet" href="s.css"/></head>')
        c = self.create_epub([
            cmi('a.xhtml', linked),
            cmi('b.xhtml', html('<p style="font-family: Book">de</p>')),
            cmi('c.xhtml', html('<p style="font-family: Book">fg</p>')),
            cmi('s.css', '@font-face { font-family: Book; src: url(X.otf) }'),
            cmi('X.otf', b'xxx'),
        ])
        stats = StatsCollector(c, do_embed=True)
        self.assertTrue(embed_all_fonts(c, stats, lambda msg: None))
        self.assertEqual(stats.font_stats, {'X.otf': set('abcdefg')})

    def test_subset_after_smarten_punctuation(self) -> None:
        # Characters added by smartening punctuation must be in the subset font
        c = self.create_epub([
            cmi(
                'a.html',
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
                '<style>@font-face { font-family: X; src: url(X.otf) }</style></head>'
                '<body><p style="font-family: X">"Hi..." -- she said</p></body></html>',
            ),
            cmi('X.otf', b'xxx'),
        ])
        font_stats: dict[str, set[str]] = {}
        with (
            patch('calibre.ebooks.oeb.polish.main.iter_subsettable_fonts', return_value=iter(['X.otf'])),
            patch('calibre.ebooks.oeb.polish.main.subset_all_fonts', side_effect=lambda ebook, stats, report: font_stats.update(stats)),
        ):
            polish_one(c, Opts(smarten_punctuation=True, subset=True), lambda x: None)
        self.assertTrue({'“', '…', '—'}.issubset(font_stats['X.otf']))

    def test_remove_unused_images(self) -> None:
        from calibre.ebooks.oeb.polish.images import remove_unused_images

        c = self.create_epub(
            [
                cmi('a.xhtml', html('<link rel="stylesheet" href="s.css"/><img src="used.png" alt="u"/>')),
                cmi('nav.xhtml', html('<img src="nav.png" alt="n"/>'), 'nav'),
                cmi('s.css', '@import "i.css";'),
                cmi('i.css', 'p { background-image: url(imported.png) }'),
                cmi('used.png'),
                cmi('nav.png'),
                cmi('imported.png'),
                cmi('cover.png', properties='cover-image'),
                cmi('unused.png'),
            ],
            spine=['a.xhtml'],
        )
        self.assertTrue(remove_unused_images(c))
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith('.png')), ['cover.png', 'imported.png', 'nav.png', 'used.png'])
        self.assertFalse(remove_unused_images(c))

    def test_compress_images_totals(self) -> None:
        from io import BytesIO

        from PIL import Image

        from calibre import human_readable
        from calibre.ebooks.oeb.polish.images import compress_images

        buf = BytesIO()
        Image.new('P', (140, 200), 3).save(buf, 'GIF')
        gif = buf.getvalue()
        c = self.create_epub([cmi('a.xhtml', html('<img src="i.gif" alt="i"/>')), cmi('i.gif', gif)], spine=['a.xhtml'])
        msgs: list[str] = []
        self.assertTrue(compress_images(c, msgs.append, gif_to_format='png')[0])
        self.assertIn('i.png', c.mime_map)
        final_size = len(c.raw_data('i.png', decode=False))
        self.assertIn(f'Total image filesize reduced from {human_readable(len(gif))} to {human_readable(final_size)}', msgs[-1])
        self.assertIn('1 images changed', msgs[-1])

    def test_compress_images_webp_lossless(self) -> None:
        from io import BytesIO

        from PIL import Image

        from calibre.ebooks.oeb.polish.images import compress_images

        buf = BytesIO()
        Image.frombytes('RGB', (64, 64), os.urandom(64 * 64 * 3)).save(buf, 'PNG')
        c = self.create_epub([cmi('a.xhtml', html('<img src="i.png" alt="i"/>')), cmi('i.png', buf.getvalue())], spine=['a.xhtml'])
        self.assertTrue(compress_images(c, png_to_format='webp-lossless', webp_quality=50)[0])
        # The lossless WEBP must not be re-encoded lossily
        self.assertEqual(c.raw_data('i.webp', decode=False)[12:16], b'VP8L')

        # Images converted to a lossy format must not be lossily re-encoded
        for fmt, new_name in (('jpeg', 'i.jpg'), ('webp', 'i.webp')):
            c = self.create_epub([cmi('a.xhtml', html('<img src="i.png" alt="i"/>')), cmi('i.png', buf.getvalue())], spine=['a.xhtml'])
            msgs: list[str] = []
            self.assertTrue(compress_images(c, msgs.append, png_to_format=fmt, jpeg_quality=50, webp_quality=50)[0])
            self.assertIn(new_name, c.mime_map)
            self.assertFalse([m for m in msgs if m.startswith(f'{new_name} c')], msgs)

    def test_remove_unused_images_svg(self) -> None:
        from calibre.ebooks.oeb.polish.images import remove_unused_images

        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<style>rect { fill: url(styled.png) }</style>'
            '<image xlink:href="in_svg.png"/><image href="nested.svg"/><rect/></svg>'
        )
        nested = '<svg xmlns="http://www.w3.org/2000/svg"><image href="in_nested.png"/></svg>'
        c = self.create_epub([
            cmi('a.xhtml', html('<img src="i.svg" alt="i"/>')),
            cmi('i.svg', svg),
            cmi('nested.svg', nested),
            cmi('unused.svg', '<svg xmlns="http://www.w3.org/2000/svg"><image href="only_unused_svg.png"/></svg>'),
            cmi('in_svg.png'),
            cmi('styled.png'),
            cmi('in_nested.png'),
            cmi('only_unused_svg.png'),
        ])
        self.assertTrue(remove_unused_images(c))
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith(('.png', '.svg'))), ['i.svg', 'in_nested.png', 'in_svg.png', 'nested.svg', 'styled.png'])
        self.assertFalse(remove_unused_images(c))
        # Nothing is removed when a referenced SVG cannot be parsed, as it
        # might reference any image
        c = self.create_epub([cmi('a.xhtml', html('<img src="i.svg" alt="i"/>')), cmi('i.svg', b'\0'), cmi('unused.png')])
        report: list[str] = []
        self.assertFalse(remove_unused_images(c, report.append))
        self.assertIn('unused.png', c.mime_map)
        self.assertTrue(any('Failed to parse' in x for x in report), report)
        # An SVG page in the spine is kept, along with the images it references
        c = self.create_epub(
            [
                cmi('a.xhtml', html('<p>x</p>')),
                cmi('page.svg', '<svg xmlns="http://www.w3.org/2000/svg"><image href="in_page.png"/></svg>'),
                cmi('in_page.png'),
            ],
            spine=['a.xhtml', 'page.svg'],
        )
        self.assertFalse(remove_unused_images(c))
        self.assertEqual({'page.svg', 'in_page.png'} - set(c.mime_map), set())

    def test_find_existing_jacket(self) -> None:
        from calibre.ebooks.oeb.polish.jacket import find_existing_jacket, remove_jacket

        marker = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title><meta name="calibre-content" content="jacket"/></head><body/></html>'
        legacy = html('<h1 class="calibrerescale1">x</h1>')
        # A chapter whose name starts with jacket is not a jacket
        c = self.create_epub([cmi('a.xhtml', html('x')), cmi('jacket-making.xhtml', legacy)], spine=['a.xhtml', 'jacket-making.xhtml'])
        self.assertIsNone(find_existing_jacket(c))
        # Marked jackets are found whatever their name
        c = self.create_epub([cmi('a.xhtml', html('x')), cmi('metadata.xhtml', marker)], spine=['a.xhtml', 'metadata.xhtml'])
        self.assertEqual(find_existing_jacket(c), 'metadata.xhtml')
        # Legacy jackets are found by name and content
        c = self.create_epub([cmi('a.xhtml', html('x')), cmi('jacket1.xhtml', legacy)], spine=['a.xhtml', 'jacket1.xhtml'])
        self.assertEqual(find_existing_jacket(c), 'jacket1.xhtml')
        # Images in the jacket are removed only if nothing else uses them
        c = self.create_epub(
            [
                cmi('a.xhtml', html('<img src="shared.png" alt="s"/>')),
                cmi('metadata.xhtml', marker.replace('<body/>', '<body><img src="shared.png" alt="s"/><img src="only.png" alt="o"/></body>')),
                cmi('shared.png'),
                cmi('only.png'),
            ],
            spine=['metadata.xhtml', 'a.xhtml'],
        )
        self.assertTrue(remove_jacket(c))
        self.assertEqual({'metadata.xhtml', 'only.png', 'shared.png'} & set(c.mime_map), {'shared.png'})

    def test_check_and_fix(self) -> None:
        from calibre.ebooks.oeb.polish.check.main import run_checks

        c = self.create_epub([cmi('a.html', html('<p id="1x">a</p><a href="#1x">l</a>'))], ver=2)
        report: list[str] = []
        self.assertTrue(check_and_fix(c, report.append, frozenset()))
        self.assertEqual([str(e) for e in run_checks(c)], [])
        report = []
        self.assertFalse(check_and_fix(c, report.append, frozenset()))
        self.assertEqual(report, ['No errors found'])

    def test_check_and_fix_multiple_passes(self) -> None:
        from calibre.ebooks.oeb.polish.check.main import run_checks

        # The malformed SVG is a fatal error that prevents the invalid ids from
        # being found until it is fixed
        c = self.create_epub(
            [
                cmi('a.xhtml', html('<p id="1x">a</p><p id="2x">b</p><img src="i.svg" alt="i"/>')),
                cmi('i.svg', '<svg xmlns="http://www.w3.org/2000/svg"><rect></svg>'),
            ],
            ver=2,
        )
        report: list[str] = []
        self.assertTrue(check_and_fix(c, report.append, frozenset()))
        self.assertEqual([str(e) for e in run_checks(c)], [])
        self.assertIn('Found 3 errors', report)
        self.assertIn('Fixed 3 errors', report)

    def test_check_and_fix_reports_unfixable(self) -> None:
        # An EPUB 3 book without a navigation document cannot be fixed automatically
        c = self.create_epub([cmi('a.xhtml', html('<p>a</p>'))])
        report: list[str] = []
        check_and_fix(c, report.append, frozenset())
        self.assertTrue(any('could not be fixed' in x for x in report), report)
        self.assertTrue(any(x.startswith('  [Error] content.opf') for x in report), report)

    def test_check_and_fix_skipped_rules(self) -> None:
        c = self.create_epub([cmi('a.xhtml', html('<p id="1x">a</p>'))], ver=2)
        report: list[str] = []
        self.assertFalse(check_and_fix(c, report.append, frozenset({'InvalidId'})))
        self.assertEqual(report, ['No errors found'])
        self.assertIn('id="1x"', self.raw(c, 'a.xhtml'))

    def test_spell_replace_word(self) -> None:
        from calibre.ebooks.oeb.polish.spell import UndoCache, get_all_words, replace_word, undo_replace_word
        from calibre.spell.dictionary import parse_lang_code

        c = self.create_epub([cmi('a.html', html('<p>A river and another river.</p>')), cmi('b.html', html('<p>One river.</p>'))])
        locale = parse_lang_code('en')
        words = get_all_words(c, locale)
        undo_cache: UndoCache = {}
        self.assertEqual(replace_word(c, 'river bank', words['river', locale], locale, undo_cache), {'a.html', 'b.html'})
        self.assertIn('A river bank and another river bank.', self.raw(c, 'a.html'))
        self.assertIn('One river bank.', self.raw(c, 'b.html'))
        undo_replace_word(c, undo_cache)
        self.assertIn('A river and another river.', self.raw(c, 'a.html'))
        self.assertIn('One river.', self.raw(c, 'b.html'))

    def test_spell_check_skips_stylesheet_titles(self) -> None:
        from calibre.ebooks.oeb.polish.spell import get_all_words
        from calibre.spell.dictionary import parse_lang_code

        c = self.create_epub([
            cmi(
                'a.html',
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Headtitle</title>'
                '<style type="text/css" title="Styletitle">p {}</style><link rel="stylesheet" href="s.css" title="Linktitle"/></head>'
                '<body><p title="Tooltip">Text<img src="i.png" alt="Alttext"/></p>'
                '<svg xmlns="http://www.w3.org/2000/svg"><title>Svgtitle</title><desc>Svgdesc</desc><text>Svgtext</text></svg></body></html>',
            )
        ])
        locale = parse_lang_code('en')
        found = {w for w, l in get_all_words(c, locale)}
        self.assertEqual(found, {'Headtitle', 'Tooltip', 'Text', 'Alttext', 'Svgtitle', 'Svgdesc', 'Svgtext'})

    def test_report_words_include_no_spell_check_files(self) -> None:
        from calibre.ebooks.oeb.polish.report import words_data
        from calibre.ebooks.oeb.polish.spell import get_all_words
        from calibre.spell.dictionary import parse_lang_code

        c = self.create_epub([cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><!-- calibre-no-spell-check --><body><p>Zebra</p></body></html>')])
        locale = parse_lang_code('en')
        self.assertNotIn(('Zebra', locale), get_all_words(c, locale))
        count, words = words_data(c, locale)
        self.assertEqual(count, 1)
        self.assertEqual([w.word for w in words], ['Zebra'])

    def test_report_links_to_non_html(self) -> None:
        from calibre.ebooks.oeb.polish.report import links_data

        c = self.create_epub([
            cmi('a.html', html('<p id="h"><a href="i.png">i</a><a href="#h">h</a><a href="m.png">m</a><a href="i.png#x">x</a></p>')),
            cmi('i.png', b''),
        ])
        self.assertEqual([link.ok for link in links_data(c)], [True, True, False, False])

    def test_report_svg_link_destinations(self) -> None:
        from calibre.ebooks.oeb.polish.report import links_data

        c = self.create_epub([
            cmi(
                'a.xhtml',
                html('<a href="i.svg#caf%C3%A9">Found</a><a href="i.svg#no">No id</a><a href="i.svg">File</a><a href="e.svg#x">Empty</a>'),
            ),
            cmi('i.svg', '<svg xmlns="http://www.w3.org/2000/svg"><g id="café"><title>Drawing</title></g></svg>'),
            cmi('e.svg', b''),
        ])
        found, no_id, whole_file, empty = links_data(c)
        self.assertEqual([link.ok for link in (found, no_id, whole_file, empty)], [True, False, True, False])
        self.assertEqual((found.anchor.id, found.anchor.text), ('café', 'Drawing'))
        self.assertTrue(no_id.path_ok and empty.path_ok)

    def test_report_encoded_link_destinations(self) -> None:
        from calibre.ebooks.oeb.polish.report import links_data

        c = self.create_epub([
            cmi(
                'a.xhtml',
                html(
                    '<h1 id="café">Chapter</h1><p id="part-1">Decoded</p><p id="part%2D1">Literal</p>'
                    '<a href="#caf%C3%A9">Local</a><a href="#part%2D1">Exact</a>'
                ),
            ),
            cmi('b.xhtml', html('<a href="a.xhtml#caf%C3%A9">Other</a><a href="a.xhtml#caf%25C3%25A9">Missing</a>')),
        ])
        links = {link.text: link for link in links_data(c)}
        for label in ('Local', 'Other'):
            link = links[label]
            self.assertTrue(link.ok)
            self.assertEqual((link.anchor.id, link.anchor.text), ('café', 'Chapter'))
        self.assertEqual(links['Other'].location.text_on_line, 'a.xhtml#caf%C3%A9')
        self.assertEqual(links['Exact'].anchor.text, 'Literal')
        self.assertFalse(links['Missing'].ok)

    def test_report_named_link_destinations(self) -> None:
        from calibre.ebooks.oeb.polish.report import links_data

        source = html(
            '<a id="new" name="old">Chapter</a><a name="both">Earlier</a><p id="both">Preferred</p>'
            '<a href="#new">First</a><a href="#%6Fld">Second</a><a href="#both">Third</a><a href="#%61uthor">Last</a>'
        ).replace('</head>', '<meta name="author" content="Writer"/></head>')
        c = self.create_epub([cmi('a.xhtml', source)])
        new, old, both, missing = links_data(c)
        self.assertEqual((new.anchor.text, old.anchor.text, both.anchor.text), ('Chapter', 'Chapter', 'Preferred'))
        self.assertFalse(missing.ok)

    def test_report_stylesheet_imports(self) -> None:
        from calibre.ebooks.oeb.polish.report import ClassEntry, css_data
        from calibre.spell import parse_lang_code

        page = html('<p class="lead">Text</p>').replace('</head>', '<link rel="stylesheet" href="a.css"/><style>@import "c.css";</style></head>')
        c = self.create_epub([
            cmi('one.xhtml', page),
            cmi('two.xhtml', page),
            cmi('a.css', '@import "b.css"; p { margin: 0 }'),
            cmi('b.css', '@import "a.css"; .lead { color: red }'),
            cmi('c.css', '@import "b.css"; body { color: gray }'),
        ])
        data: dict[str, object] = {}
        entries = css_data(c, parse_lang_code('en'), data)
        self.assertEqual([(entry.rule.selector, entry.count) for entry in entries], [('.lead', 2), ('p', 2), ('body', 2)])
        for entry in entries:
            self.assertEqual({match.file_name for match in entry.matched_files}, {'one.xhtml', 'two.xhtml'})
        classes = data['classes']
        assert isinstance(classes, list)
        self.assertEqual([(entry.cls, entry.num_of_matches) for entry in classes if isinstance(entry, ClassEntry)], [('lead', 2)])

    def test_report_image_usage_count(self) -> None:
        from calibre.ebooks.oeb.polish.report import images_data

        c = self.create_epub([cmi('a.html', html('<p><img src="i.png" alt="a"/><img src="i.png" alt="b"/></p>')), cmi('i.png', b'')])
        self.assertEqual([len(i.usage) for i in images_data(c)], [2])

    def test_remove_embedded_tts(self) -> None:
        from calibre.ebooks.oeb.polish.tts import remove_embedded_tts

        smil = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
            '<par><text src="a.html#x"/><audio src="a.mp3"/><audio src="b.mp3"/></par></body></smil>'
        )
        c = self.create_epub([cmi('a.html', html('<p id="x">x</p><audio src="b.mp3"/>')), cmi('s.smil'), cmi('a.mp3'), cmi('b.mp3')])
        with c.open('s.smil', 'wb') as f:
            f.write(smil.encode())
        item = c.manifest_items[0]
        item.set('media-overlay', c.manifest_items[1].get('id', ''))
        remove_embedded_tts(c)
        # Audio still used by the <audio> element is kept
        self.assertEqual([c.has_name(x) for x in ('s.smil', 'a.mp3', 'b.mp3')], [False, False, True])

    def test_spell_replace_word_in_escaped_html(self) -> None:
        from calibre.ebooks.oeb.polish.container import OPF_NAMESPACES
        from calibre.ebooks.oeb.polish.spell import get_all_words, replace_word
        from calibre.spell.dictionary import parse_lang_code

        c = self.create_epub([cmi('a.html', html('<p>x</p>'))])
        metadata = c.opf_xpath('//opf:metadata')[0]
        desc = metadata.makeelement('{{{}}}description'.format(OPF_NAMESPACES['dc']))
        desc.text = '<p>About <a href="https://x.org/teh/" title="teh">teh</a> <strong>strong</strong> tea<img src="teh.png" alt="teh"/></p>'
        metadata.append(desc)
        c.dirty(c.opf_name)
        locale = parse_lang_code('en')
        words = get_all_words(c, locale)
        replace_word(c, 'the', words['teh', locale], locale)
        replace_word(c, 'weak', words['strong', locale], locale)
        self.assertEqual(desc.text, '<p>About <a href="https://x.org/teh/" title="the">the</a> <strong>weak</strong> tea<img src="teh.png" alt="the"/></p>')


def find_tests() -> unittest.TestSuite:
    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(PolishActionsTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
