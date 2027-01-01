#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import unittest
from io import BytesIO
from typing import TYPE_CHECKING
from unittest.mock import patch

from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ebooks.metadata.sources import worker
from calibre.ebooks.metadata.sources.base import Source
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.img import create_canvas, image_to_data

if TYPE_CHECKING:
    from collections.abc import Sequence
    from threading import Event

    from calibre.ebooks.metadata.sources.base import CoverQueue, Identifiers, IdentifyQueue
    from calibre.utils.logging import Log


class FakeSource(Source):
    capabilities = frozenset({'identify', 'cover'})
    touched_fields = frozenset({'title', 'authors', 'identifier:asin'})
    calls: list[tuple[str, str]]

    def identify(
        self,
        log: Log,
        result_queue: IdentifyQueue,
        abort: Event,
        title: str | None = None,
        authors: Sequence[str] | None = None,
        identifiers: Identifiers | None = None,
        timeout: float = 30,
    ) -> str | None:
        self.calls.append((self.name, 'identify'))
        mi = Metadata('Test book', ['Test author'])
        mi.set_identifier('asin', (identifiers or {}).get('asin', 'x'))
        mi.source_relevance = 0
        result_queue.put(mi)
        return None

    def download_cover(
        self,
        log: Log,
        result_queue: CoverQueue,
        abort: Event,
        title: str | None = None,
        authors: Sequence[str] | None = None,
        identifiers: Identifiers | None = None,
        timeout: float = 30,
        get_best_cover: bool = False,
    ) -> None:
        self.calls.append((self.name, 'cover'))
        result_queue.put((self, image_to_data(create_canvas(60, 80, '#ff0000'))))


class TestFetchEbookMetadata(unittest.TestCase):
    def test_allowed_plugin_applies_to_covers(self) -> None:
        from calibre.ebooks.metadata.sources.cli import main

        calls: list[tuple[str, str]] = []
        plugins = []
        for name in ('Provider A', 'Provider B'):
            cls = type(name.replace(' ', ''), (FakeSource,), {'name': name, 'calls': calls})
            plugins.append(cls(None))

        def fake_metadata_plugins(capabilities: Sequence[str]) -> list[Source]:
            return [p for p in plugins if set(capabilities) & p.capabilities]

        with TemporaryDirectory('fetch-metadata-test') as tdir:
            cover = os.path.join(tdir, 'cover.jpg')
            with (
                patch('calibre.ebooks.metadata.sources.identify.metadata_plugins', fake_metadata_plugins),
                patch('calibre.ebooks.metadata.sources.covers.metadata_plugins', fake_metadata_plugins),
                patch('calibre.ebooks.metadata.sources.cli.patch_plugins'),
                patch('calibre.ebooks.metadata.sources.cli.prints'),
            ):
                ret = main(['fetch-ebook-metadata', '--identifier', 'asin:B0082BAJA0', '--allowed-plugin', 'Provider A', '--cover', cover])
            self.assertEqual(ret, 0)
            self.assertTrue(os.path.getsize(cover) > 0)
        self.assertEqual(sorted(calls), [('Provider A', 'cover'), ('Provider A', 'identify')])


class TestSourceUtilities(unittest.TestCase):
    def test_no_language_in_result(self) -> None:
        "A result without a language must not get the language of the user interface"
        results = [Metadata('Title', ['Author']), Metadata('Titel', ['Autor'])]
        results[1].languages = ['deu']
        for r in results:
            r.has_cached_cover_url = False
        # Pin the interface language, as in the C locale it is not a language and so the bug is not seen
        with (
            patch('calibre.ebooks.metadata.opf2.get_lang', return_value='de'),
            patch.object(worker, 'identify', return_value=results),
            patch.object(worker, 'patch_plugins'),
        ):
            opfs = worker.single_identify('Title', ['Author'], {})[0]
        self.assertEqual([OPF(BytesIO(raw)).to_book_metadata().languages for raw in opfs], [[], ['deu']])

    def test_title_tokens(self) -> None:
        source = FakeSource(None)
        title = 'The Moon, Stars: Night! (2020)'
        self.assertEqual(list(source.get_title_tokens(title)), ['Moon', 'Stars', 'Night'])
        self.assertEqual(list(source.get_title_tokens(title, strip_joiners=False)), ['The', 'Moon', 'Stars', 'Night'])
        self.assertEqual(list(source.get_title_tokens('Blue-Green 1,000 「Moon」')), ['Blue-Green', '1000', 'Moon'])

    def test_author_tokens(self) -> None:
        source = FakeSource(None)
        for a, b in (('García Márquez, Gabriel', 'Gabriel García Márquez'), ('Austen, Jane', 'Jane Austen')):
            self.assertEqual(list(source.get_author_tokens([a])), list(source.get_author_tokens([b])))
        self.assertEqual(list(source.get_author_tokens(['Vargas Llosa, Mario'])), ['Mario', 'Vargas', 'Llosa'])

    def test_relevance_order_is_consistent(self) -> None:
        from itertools import permutations

        source = FakeSource(None)
        key = source.identify_results_keygen(title='The Moon')
        items = []
        for rank, length in enumerate((100, 110, 121, 0)):
            mi = Metadata('The Moon', ['Ann'])
            mi.comments = 'x' * length
            mi.source_relevance = rank
            items.append(mi)
        for p in permutations(items):
            self.assertEqual([len(mi.comments or '') for mi in sorted(p, key=key)], [121, 110, 100, 0])


def find_tests() -> unittest.TestSuite:
    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestFetchEbookMetadata)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestSourceUtilities))
    return ans
