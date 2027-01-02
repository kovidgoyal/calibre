# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>


store_version = 5  # Needed for dynamic plugin loading

import json
from contextlib import closing
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from calibre import browser
from calibre.gui2.store.basic_config import BasicStoreConfig
from calibre.gui2.store.opensearch_store import OpenSearchOPDSStore
from calibre.gui2.store.search_result import SearchResult

# https://archive.org/advancedsearch.php and https://archive.org/developers/md-read.html
SEARCH_URL = 'https://archive.org/advancedsearch.php'
FILES_URL = 'https://archive.org/metadata/{}/files'
# The name archive.org gives a file's format -> the format as calibre knows it
FORMATS = {
    'EPUB': 'EPUB',
    'Text PDF': 'PDF',
    'Image Container PDF': 'PDF',
    'Kindle': 'MOBI',
    'DjVu': 'DJVU',
}


if TYPE_CHECKING:
    from collections.abc import Iterator


def as_text(x: str | list[str] | None) -> str:
    if isinstance(x, (list, tuple)):
        return ', '.join(str(i) for i in x)
    return str(x or '')


def search(query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
    if isinstance(query, bytes):
        query = query.decode('utf-8')
    # Books that anyone may download (not the ones that can only be borrowed), most downloaded first
    q = f'({query}) AND mediatype:texts AND format:(EPUB OR "Text PDF") AND -access-restricted-item:true'
    params = [
        ('q', q),
        ('fl[]', 'identifier'),
        ('fl[]', 'title'),
        ('fl[]', 'creator'),
        ('sort[]', 'downloads desc'),
        ('rows', str(max_results)),
        ('output', 'json'),
    ]
    url = SEARCH_URL + '?' + urlencode(params)

    br = browser()
    with closing(br.open(url, timeout=timeout)) as f:
        docs = json.loads(f.read())['response']['docs']

    for doc in docs:
        identifier = doc.get('identifier')
        if not identifier:
            continue
        s = SearchResult()
        s.title = as_text(doc.get('title')).strip()
        s.author = as_text(doc.get('creator')).strip()
        s.detail_item = 'https://archive.org/details/' + quote(identifier)
        s.cover_url = 'https://archive.org/services/img/' + quote(identifier)

        # Get the formats and direct download links.
        with closing(br.open_novisit(FILES_URL.format(quote(identifier)), timeout=timeout)) as f:
            files = json.loads(f.read()).get('result') or []
        for entry in files:
            ext = FORMATS.get(entry.get('format'))
            name = entry.get('name')
            if ext and name and ext not in s.downloads and entry.get('private') != 'true':
                s.downloads[ext] = f'https://archive.org/download/{quote(identifier)}/{quote(name)}'
        s.formats = ', '.join(s.downloads.keys())
        if not s.formats:
            continue

        s.price = '$0.00'
        s.drm = SearchResult.DRM_UNLOCKED
        yield s


class ArchiveOrgStore(BasicStoreConfig, OpenSearchOPDSStore):
    web_url = 'https://archive.org/details/texts'

    def search(self, query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
        yield from search(query, max_results, timeout)


if __name__ == '__main__':
    import sys

    for s in search(' '.join(sys.argv[1:])):
        print(s)
