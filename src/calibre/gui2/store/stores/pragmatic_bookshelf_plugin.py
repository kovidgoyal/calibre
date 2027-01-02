# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>


store_version = 2  # Needed for dynamic plugin loading

import json
import re
import unicodedata
from contextlib import closing
from typing import TYPE_CHECKING

from calibre import browser
from calibre.gui2.store.basic_config import BasicStoreConfig
from calibre.gui2.store.opensearch_store import OpenSearchOPDSStore
from calibre.gui2.store.search_result import SearchResult

if TYPE_CHECKING:
    from collections.abc import Iterator


def normalize(text: str) -> str:
    # Ignore case, accents and the style of apostrophes when matching
    text = unicodedata.normalize('NFKD', text.replace('\u2019', "'"))
    return ''.join(c for c in text if not unicodedata.combining(c)).lower()


class PragmaticBookshelfStore(BasicStoreConfig, OpenSearchOPDSStore):
    web_url = 'https://pragprog.com/'

    # The OpenSearch description at /catalog/search-description is gone (the
    # address now redirects to the HTML list of titles). The site's own search
    # page downloads this index of all titles and searches it in the browser,
    # so do the same here.
    search_index_url = 'https://pragprog.com/search/index.json'

    def search(self, query: bytes | str, max_results: int = 10, timeout: int = 60) -> Iterator[SearchResult]:
        if isinstance(query, bytes):
            query = query.decode('utf-8')
        # Keep punctuation inside a word (c++, node.js), drop it around one and
        # ignore words that are only punctuation
        words = [w.strip('"\'`,;:!?()[]') for w in normalize(query).split() if any(c.isalnum() for c in w)]
        if not words:
            return
        # Match at the start of a word only, so that rust does not find trust
        pats = [re.compile(r'(?<![a-z0-9])' + re.escape(w)) for w in words]

        br = browser()
        with closing(br.open(self.search_index_url, timeout=timeout)) as f:
            index = json.loads(f.read())

        matches = []
        for pos, data in enumerate(index.get('results') or ()):
            href = data.get('href') or ''
            if data.get('record_type') != 'book' or not href.startswith('/titles/'):
                continue
            # Audiobooks have codes starting with a- and often the same title and
            # author as the ebook, which would then be discarded as a duplicate
            if href.startswith('/titles/a-'):
                continue
            title = normalize(data.get('title') or '')
            rest = normalize(
                ' '.join((
                    data.get('subtitle') or '',
                    data.get('author') or '',
                    ' '.join(data.get('keywords') or ()),
                ))
            )
            in_title = sum(bool(pat.search(title)) for pat in pats)
            if not all(pat.search(title) or pat.search(rest) for pat in pats):
                continue
            # Books with the most query words in their title first, then in the order of the index
            matches.append((-in_title, pos, data))

        for _, _, data in sorted(matches, key=lambda x: x[:2])[:max_results]:
            s = SearchResult()
            s.title = (data.get('title') or '').strip()
            s.author = (data.get('author') or '').strip()
            s.detail_item = 'https://pragprog.com' + data['href']
            if data.get('image'):
                s.cover_url = 'https://pragprog.com' + data['image']
            s.drm = SearchResult.DRM_UNLOCKED
            s.formats = 'EPUB, PDF, MOBI'
            yield s
