#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Trieflow LLC

store_version = 1  # Needed for dynamic plugin loading

from typing import TYPE_CHECKING
from urllib.parse import quote

from calibre.gui2.store.basic_config import BasicStoreConfig
from calibre.gui2.store.opensearch_store import OpenSearchOPDSStore, open_search
from calibre.gui2.store.search_result import SearchResult

if TYPE_CHECKING:
    from collections.abc import Iterator

BASE_URL = 'https://firesidefolio.com'
SEARCH_URL = BASE_URL + '/opds/catalog/opensearch.xml'


def detail_url(entry_id: str) -> str:
    # Entry ids look like urn:fireside:<item id>. Standard Ebooks titles
    # (se-author~title) have a book page; everything else has an item page.
    # open_search() may also have already set an absolute URL (for example
    # from an acquisition/buy link), which is used as is.
    if entry_id.startswith(('https://', 'http://')):
        return entry_id
    prefix = 'urn:fireside:'
    item = entry_id[len(prefix) :] if entry_id.startswith(prefix) else ''
    if not item:
        return BASE_URL
    if item.startswith('se-'):
        return BASE_URL + '/#/book/' + '/'.join(quote(part, safe='') for part in item[3:].split('~'))
    return BASE_URL + '/#/item/' + quote(item, safe='')


def search(query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
    for s in open_search(SEARCH_URL, query, max_results=max_results, timeout=timeout):
        s.detail_item = detail_url(s.detail_item)
        if s.downloads:
            s.price = '$0.00'
            s.drm = SearchResult.DRM_UNLOCKED
        yield s


class FiresideFolioStore(BasicStoreConfig, OpenSearchOPDSStore):
    open_search_url = SEARCH_URL
    web_url = BASE_URL

    def search(self, query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
        yield from search(query, max_results, timeout)


if __name__ == '__main__':
    import sys

    for s in search(' '.join(sys.argv[1:])):
        print(s)
