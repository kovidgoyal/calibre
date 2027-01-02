# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>


store_version = 5  # Needed for dynamic plugin loading

import json
import string
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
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
PUNCTUATION_TO_SPACE = dict.fromkeys(map(ord, string.punctuation.replace("'", '')), ' ')


if TYPE_CHECKING:
    from collections.abc import Iterator

    from calibre.utils.browser import Browser


def as_text(x: str | list[str] | None) -> str:
    if isinstance(x, (list, tuple)):
        return ', '.join(str(i) for i in x)
    return str(x or '')


def query_words(query: bytes | str) -> list[str]:
    if isinstance(query, bytes):
        query = query.decode('utf-8')
    # Punctuation has special meaning in the archive.org query syntax, as do
    # the upper case words AND, OR, NOT and TO.
    words = (w.strip("'") for w in query.translate(PUNCTUATION_TO_SPACE).lower().split())
    return [w for w in words if w]


def search_url(words: list[str], max_results: int) -> str:
    any_word = ' OR '.join(words)
    q = (
        # All words must match somewhere and at least one in the title or author,
        # otherwise popular but unrelated items, such as magazines, dominate the results
        f'({" ".join(words)}) AND (title:({any_word}) OR creator:({any_word}))'
        # Books that anyone may download, not the ones that can only be borrowed
        ' AND mediatype:texts AND format:(EPUB OR "Text PDF") AND -access-restricted-item:true'
    )
    params = [
        ('q', q),
        ('fl[]', 'identifier'),
        ('fl[]', 'title'),
        ('fl[]', 'creator'),
        ('sort[]', 'downloads desc'),
        ('rows', str(max_results)),
        ('output', 'json'),
    ]
    return SEARCH_URL + '?' + urlencode(params)


def get_downloads(br: Browser, identifier: str, words: list[str], timeout: int) -> dict[str, str]:
    with closing(br.open_novisit(FILES_URL.format(quote(identifier)), timeout=timeout)) as f:
        files = json.loads(f.read()).get('result') or []
    names: dict[str, list[str]] = {}
    for entry in files:
        ext = FORMATS.get(entry.get('format'))
        name = entry.get('name')
        if ext and name and entry.get('private') != 'true':
            names.setdefault(ext, []).append(name)

    def num_matching_words(name: str) -> int:
        name = name.lower()
        return sum(w in name for w in words)

    # Some items are collections of many books, so use the file whose name best matches the query
    return {ext: f'https://archive.org/download/{quote(identifier)}/{quote(max(x, key=num_matching_words))}' for ext, x in names.items()}


def search(query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
    words = query_words(query)
    if not words:
        return
    br = browser()
    with closing(br.open(search_url(words, max_results), timeout=timeout)) as f:
        data = json.loads(f.read())
    if 'response' not in data:
        raise ValueError(f'archive.org search failed with error: {data.get("error")}')
    docs = [doc for doc in data['response']['docs'] if doc.get('identifier')]

    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ArchiveOrgStore')
    try:
        futures = [executor.submit(get_downloads, br.clone_browser(), doc['identifier'], words, timeout) for doc in docs]
        for doc, future in zip(docs, futures):
            identifier = doc['identifier']
            try:
                downloads = future.result()
            except Exception:
                # Dont let a failure for one item prevent the others from being shown
                print(f'Failed to get the list of files for the archive.org item: {identifier}', file=sys.stderr)
                traceback.print_exc()
                continue
            if not downloads:
                continue
            s = SearchResult()
            s.title = as_text(doc.get('title')).strip()
            s.author = as_text(doc.get('creator')).strip()
            s.detail_item = 'https://archive.org/details/' + quote(identifier)
            s.cover_url = 'https://archive.org/services/img/' + quote(identifier)
            s.downloads = downloads
            s.formats = ', '.join(downloads)
            s.price = '$0.00'
            s.drm = SearchResult.DRM_UNLOCKED
            yield s
    finally:
        # The search can be aborted by the user at any point
        executor.shutdown(wait=False, cancel_futures=True)


class ArchiveOrgStore(BasicStoreConfig, OpenSearchOPDSStore):
    web_url = 'https://archive.org/details/texts'

    def search(self, query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
        yield from search(query, max_results, timeout)


if __name__ == '__main__':
    for s in search(' '.join(sys.argv[1:])):
        print(s)
