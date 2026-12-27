#!/usr/bin/env python
# License: GPL v3 Copyright: 2022, Kovid Goyal <kovid at kovidgoyal.net>

import json as stdlib_json
import re
from typing import TYPE_CHECKING, TypedDict

from calibre.db.view import sanitize_sort_field_name
from calibre.ebooks.metadata import authors_to_string
from calibre.srv.errors import HTTPBadRequest, HTTPPreconditionRequired, HTTPUnprocessableEntity
from calibre.srv.routes import endpoint, json
from calibre.srv.utils import get_library_data
from calibre.utils.search_query_parser import ParseException

if TYPE_CHECKING:
    from calibre.db.cache import Cache
    from calibre.db.fts.connect import FTSSearchResult
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData


class SnippetEntry(TypedDict):
    formats: list[str]
    text: str


def book_ids_from_user_restriction(ctx: Context, rd: RequestData, db: Cache) -> frozenset[int] | None:
    try:
        return ctx.get_allowed_book_ids_from_restriction(rd, db)
    except ParseException:
        return frozenset()


@endpoint('/fts/search', postprocess=json)
def fts_search(ctx: Context, rd: RequestData) -> dict[str, object]:
    """
    Perform the specified full text query.

    Optional: ?query=<search query>&library_id=<default library>&use_stemming=<y or n>&query_id=arbitrary&restriction=arbitrary&vl=<virtual library>
    &sort=<relevance or a sortable field>&sort_order=<asc or desc>

    Results are sorted by relevance, unless another sort field is specified.
    """

    db = get_library_data(ctx, rd, strict_library_id=True)[0]
    if not db.is_fts_enabled():
        raise HTTPPreconditionRequired('Full text searching is not enabled on this library')
    metadata_cache: dict[int, dict[str, object]] = {}
    l, t = db.fts_indexing_progress()[:2]
    ans: dict[str, object] = {'metadata': metadata_cache, 'indexing_status': {'left': l, 'total': t}}

    use_stemming = rd.query.get('use_stemming', 'y') == 'y'
    query = rd.query.get('query')
    if not query:
        raise HTTPBadRequest('No search query specified')
    qid = rd.query.get('query_id')
    if qid:
        ans['query_id'] = qid
    sort_field = rd.query.get('sort') or 'relevance'
    if sort_field != 'relevance':
        sort_field = sanitize_sort_field_name(db.field_metadata, sort_field)
        # Not sortable_field_keys() as that includes fields multisort() fails on
        if sort_field not in {sanitize_sort_field_name(db.field_metadata, k) for k in db.field_metadata.ui_sortable_field_keys()}:
            raise HTTPBadRequest(f'{sort_field} is not a valid sort field')
    sort_ascending = rd.query.get('sort_order', 'desc') == 'asc'
    book_ids = book_ids_from_user_restriction(ctx, rd, db)
    vl = rd.query.get('vl') or ''
    if vl:
        # Includes the user restriction
        vl_ids = ctx.get_effective_book_ids(db, rd, vl)
        book_ids = vl_ids if book_ids is None else book_ids & vl_ids
    if rd.query.get('restriction'):
        restricted_ids = db.search('', restriction=rd.query.get('restriction'), allow_templates=False)
        book_ids = restricted_ids if book_ids is None else book_ids & restricted_ids

    def add_metadata(result: FTSSearchResult) -> FTSSearchResult:
        result.pop('id', None)  # ty: ignore[invalid-argument-type]
        result.pop('text', None)  # ty: ignore[invalid-argument-type]
        bid = result['book_id']
        if bid not in metadata_cache:
            with db.safe_read_lock:
                metadata_cache[bid] = {
                    'title': db._field_for('title', bid),
                    'authors': authors_to_string(db._field_for('authors', bid)),
                }
        return result

    from calibre.db import FTSQueryError

    try:
        results = tuple(
            db.fts_search(
                query,
                use_stemming=use_stemming,
                return_text=False,
                process_each_result=add_metadata,
                restrict_to_book_ids=book_ids,
            )
        )
    except FTSQueryError as e:
        raise HTTPUnprocessableEntity(str(e))
    if sort_field != 'relevance' and results:
        sorted_ids = db.multisort([(sort_field, sort_ascending)], ids_to_sort=dict.fromkeys(r['book_id'] for r in results))
        position = {book_id: i for i, book_id in enumerate(sorted_ids)}
        # Both sorts are stable, so books with equal values and the formats of
        # each book stay in order of relevance
        results = tuple(sorted(results, key=lambda r: position[r['book_id']]))
    ans['results'] = results
    return ans


@endpoint('/fts/disable', needs_db_write=True, methods=('POST',))
def fts_disable(ctx: Context, rd: RequestData) -> str:
    db = get_library_data(ctx, rd)[0]
    if db.is_fts_enabled():
        db.enable_fts(enabled=False)
    return ''


@endpoint('/fts/reindex', needs_db_write=True, methods=('POST',))
def fts_reindex(ctx: Context, rd: RequestData) -> str:
    db = get_library_data(ctx, rd)[0]
    if not db.is_fts_enabled():
        raise HTTPPreconditionRequired('Full text searching is not enabled on this library')
    data = rd.request_body_file.read()
    try:
        book_ids = stdlib_json.loads(data)
    except Exception:
        raise HTTPBadRequest('Invalid book ids')
    if book_ids == 'all':
        db.reindex_fts()
    else:
        for book_id, fmts in book_ids.items():
            db.reindex_fts_book(int(book_id), *fmts)
    return ''


@endpoint('/fts/indexing', needs_db_write=True, methods=('POST',))
def fts_indexing(ctx: Context, rd: RequestData) -> str:
    data = rd.request_body_file.read()
    try:
        enable = stdlib_json.loads(data)
    except Exception:
        raise HTTPBadRequest('Invalid boolean')
    if not isinstance(enable, bool):
        raise HTTPBadRequest('Invalid boolean')
    db = get_library_data(ctx, rd)[0]
    db.enable_fts(enable)
    return ''


@endpoint('/fts/snippets/{book_ids}', postprocess=json)
def fts_snippets(ctx: Context, rd: RequestData, book_ids: str) -> dict[str, object]:
    """
    Perform the specified full text query and return the results with snippets restricted to the specified book ids.

    Optional: ?query=<search query>&library_id=<default library>&use_stemming=<y or n>
    &query_id=arbitrary&snippet_size=32&highlight_start=\x1c&highlight_end=\x1e&snippets_per_format=1

    snippets_per_format is the maximum number of snippets to return for each format of a book, from 1 to 10.
    Snippets that are the same in different formats are returned once.
    """
    db = get_library_data(ctx, rd, strict_library_id=True)[0]
    if not db.is_fts_enabled():
        raise HTTPPreconditionRequired('Full text searching is not enabled on this library')

    use_stemming = rd.query.get('use_stemming', 'y') == 'y'
    query = rd.query.get('query')
    if not query:
        raise HTTPBadRequest('No search query specified')
    try:
        bids = frozenset(map(int, book_ids.split(',')))
    except Exception:
        raise HTTPBadRequest('Invalid list of book ids')
    allowed_book_ids = book_ids_from_user_restriction(ctx, rd, db)
    if allowed_book_ids is not None:
        bids &= allowed_book_ids
    try:
        ssz = int(rd.query.get('snippet_size', 32))
    except Exception:
        raise HTTPBadRequest('Invalid snippet size')
    try:
        max_snippets = max(1, min(int(rd.query.get('snippets_per_format', 1)), 10))
    except Exception:
        raise HTTPBadRequest('Invalid number of snippets per format')
    snippets: dict[int, dict[str, SnippetEntry]] = {bid: {} for bid in bids}
    ans: dict[str, object] = {}
    qid = rd.query.get('query_id')
    if qid:
        ans['query_id'] = qid
    from calibre.db import FTSQueryError

    sanitize_pat = re.compile(r'\s+')
    try:
        for x in db.fts_search(
            query,
            use_stemming=use_stemming,
            return_text=True,
            highlight_start=rd.query.get('highlight_start', '\x1c'),
            highlight_end=rd.query.get('highlight_end', '\x1e'),
            restrict_to_book_ids=bids,
            snippet_size=ssz,
            max_snippets=max_snippets,
        ):
            r = snippets[x['book_id']]
            for text in x.get('snippets', (x['text'],)):
                q = sanitize_pat.sub('', text)
                formats = r.setdefault(
                    q,
                    {
                        'formats': [],
                        'text': text,
                    },
                )['formats']
                # A passage can occur more than once in a format
                if x['format'] not in formats:
                    formats.append(x['format'])
    except FTSQueryError as e:
        raise HTTPUnprocessableEntity(str(e))
    ans['snippets'] = {bid: tuple(v.values()) for bid, v in snippets.items()}
    return ans
