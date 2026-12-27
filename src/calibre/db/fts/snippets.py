#!/usr/bin/env python
# License: GPL v3

# Extract several snippets from a book's text, where SQLite's snippet()
# function can only return one. SQLite's highlight() function provides the
# book's full text with every match marked, and the snippets are cut around
# those matches. Only the text around the chosen snippets is tokenized, as
# tokenizing a whole book is slow.

from typing import NamedTuple

ELLIPSIS = '…'
# Matches are marked with these noncharacters, and the markers the caller asked
# for substituted afterwards, as those can be empty or occur in the book's text
MATCH_START = '\ufdd0'
MATCH_END = '\ufdd1'


class Span(NamedTuple):
    start: int
    end: int


def parse_highlighted_text(text: str) -> tuple[str, list[Span]]:
    "Return the text without match markers and the spans of the marked matches in it"
    parts: list[str] = []
    matches: list[Span] = []
    pos = length = 0
    while (s := text.find(MATCH_START, pos)) > -1:
        if (e := text.find(MATCH_END, s + len(MATCH_START))) < 0:
            break
        before, match = text[pos:s], text[s + len(MATCH_START) : e]
        parts.append(before)
        parts.append(match)
        length += len(before)
        matches.append(Span(length, length + len(match)))
        length += len(match)
        pos = e + len(MATCH_END)
    parts.append(text[pos:])
    return ''.join(parts), matches


def tokens_in(text: str, start: int, end: int, start_is_boundary: bool, end_is_boundary: bool) -> list[Span]:
    """
    Return the spans of the tokens within text[start:end], as the FTS tokenizer
    finds them. Unless an edge of the region is known to be a token boundary,
    the token at it is dropped, as it may be part of a longer word.
    """
    from calibre_extensions.sqlite_extension import FTS5_TOKENIZE_DOCUMENT, tokenize

    region = text[start:end]
    raw = region.encode('utf-8')
    ans: list[Span] = []
    # The tokenizer gives offsets into the UTF-8 encoding of the text
    bpos = cpos = 0

    def to_char_offset(boffset: int) -> int:
        nonlocal bpos, cpos
        cpos += len(raw[bpos:boffset].decode('utf-8'))
        bpos = boffset
        return start + cpos

    for token in tokenize(region, False, FTS5_TOKENIZE_DOCUMENT):
        s = to_char_offset(int(token['start']))
        ans.append(Span(s, to_char_offset(int(token['end']))))
    if ans and not start_is_boundary and ans[0].start == start:
        del ans[0]
    if ans and not end_is_boundary and ans[-1].end == end:
        del ans[-1]
    return ans


def snippet_around(text: str, matches: list[Span], match: Span, taken: list[Span], snippet_size: int) -> tuple[str, Span]:
    """
    Return a snippet of up to snippet_size tokens centered on match, with all
    matches in it marked, and its span. The snippet does not overlap the
    spans in taken, which are those of the other snippets.
    """
    lo = max((t.end for t in taken if t.end <= match.start), default=0)
    hi = min((t.start for t in taken if t.start >= match.end), default=len(text))
    reach = snippet_size * 8
    while True:
        rstart, rend = max(lo, match.start - reach), min(hi, match.end + reach)
        tokens = tokens_in(text, rstart, rend, rstart == lo, rend == hi)
        first = next((i for i, t in enumerate(tokens) if t.end > match.start), len(tokens))
        last = max(first, next((i for i in range(len(tokens) - 1, -1, -1) if tokens[i].start < match.end), first))
        spare = max(0, snippet_size - (last - first + 1))
        # Each side needs all the spare tokens when the other side has too few
        if (first >= spare or rstart == lo) and (len(tokens) - last - 1 >= spare or rend == hi):
            break
        reach *= 2
    if not tokens:
        return '', Span(match.start, match.start)
    begin = max(0, first - spare // 2)
    stop = min(len(tokens), begin + snippet_size)
    begin = max(0, stop - snippet_size)
    span = Span(tokens[begin].start, tokens[stop - 1].end)
    parts = [ELLIPSIS] if text[: span.start].strip() else []
    pos = span.start
    for m in matches:
        s, e = max(m.start, span.start), min(m.end, span.end)
        if s < e:
            parts.extend((text[pos:s], MATCH_START, text[s:e], MATCH_END))
            pos = e
    parts.append(text[pos : span.end])
    if text[span.end :].strip():
        parts.append(ELLIPSIS)
    return ''.join(parts), span


def snippets_from_highlighted_text(highlighted_text: str, best_snippet: str, snippet_size: int, max_snippets: int) -> list[str]:
    """
    Return up to max_snippets snippets from highlighted_text: best_snippet,
    as SQLite's snippet() function chose it, followed by snippets around the
    earliest matches it does not contain, in the order they occur in the text.
    Matches are marked with MATCH_START and MATCH_END, both in the arguments
    and in the returned snippets.
    """
    ans = [best_snippet]
    if max_snippets < 2:
        return ans
    text, matches = parse_highlighted_text(highlighted_text)
    core = best_snippet.removeprefix(ELLIPSIS).removesuffix(ELLIPSIS).replace(MATCH_START, '').replace(MATCH_END, '')
    taken: list[Span] = []
    if core and (pos := text.find(core)) > -1:
        taken.append(Span(pos, pos + len(core)))
    for match in matches:
        if len(ans) >= max_snippets:
            break
        if any(t.start < match.end and match.start < t.end for t in taken):
            continue
        snippet, span = snippet_around(text, matches, match, taken, snippet_size)
        taken.append(span)
        # The same passage can occur more than once in a book
        if snippet and snippet not in ans:
            ans.append(snippet)
    return ans
