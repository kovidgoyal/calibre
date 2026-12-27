#!/usr/bin/env python
# License: GPLv3 Copyright: 2021, Kovid Goyal <kovid at kovidgoyal.net>

import builtins
import os
import sys
import tempfile
from typing import TYPE_CHECKING

from apsw import Connection

from calibre.constants import plugins
from calibre.db.annotations import unicode_normalize
from calibre.db.tests.base import BaseTest

if TYPE_CHECKING:
    import unittest

    from apsw import Cursor


def print(*args: object, **kwargs: object) -> None:
    kwargs['file'] = sys.__stdout__
    builtins.print(*args, **kwargs)


class TestConn(Connection):
    def __init__(self, remove_diacritics: bool = True, language: str = 'en', stem_words: bool = False) -> None:
        from calibre_extensions.sqlite_extension import set_ui_language

        set_ui_language(language)
        super().__init__(':memory:')
        plugins.load_apsw_extension(self, 'sqlite_extension')
        options = []
        options.append('remove_diacritics'), options.append('2' if remove_diacritics else '0')
        options = ' '.join(options)
        tok = 'porter ' if stem_words else ''
        self.execute(f'''
CREATE VIRTUAL TABLE fts_table USING fts5(t, tokenize = '{tok}unicode61 {options}');
CREATE VIRTUAL TABLE fts_row USING fts5vocab(fts_table, row);
''')

    def execute(self, *a: str | tuple[str, ...]) -> Cursor:
        return self.cursor().execute(*a)

    def insert_text(self, text: str) -> None:
        self.execute('INSERT INTO fts_table(t) VALUES (?)', (unicode_normalize(text),))

    def term_row_counts(self) -> dict[str, int]:
        return dict(self.execute('SELECT term,doc FROM fts_row'))

    def search(self, query: str, highlight_start: str = '>', highlight_end: str = '<', snippet_size: int = 4) -> list[tuple[str]]:
        snippet_size = max(1, min(snippet_size, 64))
        stmt = f"SELECT snippet(fts_table, 0, '{highlight_start}', '{highlight_end}', '…', {snippet_size}) FROM fts_table WHERE fts_table MATCH ? ORDER BY RANK"
        return list(self.execute(stmt, (unicode_normalize(query),)))


def tokenize(text: str, flags: int | None = None, remove_diacritics: bool = True) -> list[dict[str, str | int]]:
    from calibre_extensions.sqlite_extension import FTS5_TOKENIZE_DOCUMENT, tokenize

    if flags is None:
        flags = FTS5_TOKENIZE_DOCUMENT
    return tokenize(unicode_normalize(text), remove_diacritics, flags)


class FTSTest(BaseTest):
    ae = BaseTest.assertEqual

    def setUp(self) -> None:
        from calibre_extensions.sqlite_extension import set_ui_language

        set_ui_language('en')

    def tearDown(self) -> None:
        from calibre_extensions.sqlite_extension import set_ui_language

        set_ui_language('en')

    def test_fts_tokenize(self) -> None:  # {{{
        from calibre_extensions.sqlite_extension import FTS5_TOKENIZE_DOCUMENT, FTS5_TOKENIZE_QUERY, set_ui_language

        def t(x: str, s: int, e: int, f: int = 0) -> dict[str, str | int]:
            return {'text': x, 'start': s, 'end': e, 'flags': f}

        def tt(text: str, *expected_tokens: str, for_query: bool = False) -> None:
            flags = FTS5_TOKENIZE_QUERY if for_query else FTS5_TOKENIZE_DOCUMENT
            q = tuple(x['text'] for x in tokenize(text, flags=flags))
            self.ae(q, expected_tokens)

        self.ae(tokenize('Some wörds'), [t('some', 0, 4), t('wörds', 5, 11), t('words', 5, 11, 1)])
        self.ae(tokenize("don't 'bug'"), [t("don't", 0, 5), t('bug', 7, 10)])
        self.ae(tokenize('a,b. c'), [t('a', 0, 1), t('b', 2, 3), t('c', 5, 6)])
        self.ae(tokenize('a*b+c'), [t('a', 0, 1), t('b', 2, 3), t('c', 4, 5)])
        self.ae(tokenize('a(b[{^c'), [t('a', 0, 1), t('b', 2, 3), t('c', 6, 7)])
        self.ae(tokenize('a😀smile'), [t('a', 0, 1), t('😀', 1, 5), t('smile', 5, 10)])

        # Auxiliary functions get the same token positions without the text
        from calibre_extensions.sqlite_extension import FTS5_TOKENIZE_AUX

        for text in ('Some wörds. 😀 你叫什么名字 ภาษาไทย', '', ' .,'):
            self.ae(
                tokenize(text, flags=FTS5_TOKENIZE_AUX),
                [t('', x['start'], x['end']) for x in tokenize(text) if not x['flags']],
            )

        tt("你don't叫mess", '你', "don't", '叫', 'mess')
        tt("你don't叫mess", '你', "don't", '叫', 'mess', for_query=True)
        tt('你叫什么名字', '你', '叫', '什么', '名字')
        tt('你叫abc', '你', '叫', 'abc')
        tt('a你b叫什么名字', 'a', '你', 'b', '叫', '什么', '名字')

        for lang in 'de fr es sv it en'.split():
            set_ui_language(lang)
            tt("don't 'its' wörds", "don't", 'its', 'wörds', 'words')
            tt("l'hospital", "l'hospital")
            tt("x'bug'", "x'bug")
        set_ui_language('en')

    # }}}

    def test_fts_basic(self) -> None:  # {{{
        conn = TestConn()
        conn.insert_text('two words, and a period. With another.')
        conn.insert_text('and another re-init')
        self.ae(conn.search('another'), [('and >another< re-init',), ('…With >another<.',)])
        self.ae(conn.search('period'), [('…a >period<. With another.',)])
        self.ae(
            conn.term_row_counts(),
            {'a': 1, 're': 1, 'init': 1, 'and': 2, 'another': 2, 'period': 1, 'two': 1, 'with': 1, 'words': 1},
        )
        conn = TestConn()
        conn.insert_text('coộl')
        self.ae(conn.term_row_counts(), {'cool': 1, 'coộl': 1})
        self.ae(conn.search('cool'), [('>coộl<',)])
        self.ae(conn.search('coộl'), [('>coộl<',)])
        conn = TestConn(remove_diacritics=False)
        conn.insert_text('coộl')
        self.ae(conn.term_row_counts(), {'coộl': 1})

        # test that snippet highlighting is not off by one for words with diacritics
        conn = TestConn()
        conn.insert_text('coộl world')
        self.ae(conn.search('world'), [('coộl >world<',)])
        self.ae(conn.search('cool'), [('>coộl< world',)])

        conn = TestConn()
        conn.insert_text("你don't叫mess")
        self.ae(conn.term_row_counts(), {"don't": 1, 'mess': 1, '你': 1, '叫': 1})
        self.ae(conn.search('mess'), [("你don't叫>mess<",)])
        self.ae(conn.search('''"don't"'''), [("你>don't<叫mess",)])
        self.ae(conn.search('你'), [(">你<don't叫mess",)])
        import apsw

        if apsw.sqlitelibversion() not in ('3.44.0', '3.44.1', '3.44.2'):
            # see https://www.sqlite.org/forum/forumpost/d16aeb397d
            self.ae(conn.search('叫'), [("你don't>叫<mess",)])

    # }}}

    def test_fts_snippets(self) -> None:  # {{{
        import json

        def s(text: str, query: str, snippet_size: int = 4, max_snippets: int = 3) -> list[str]:
            conn = TestConn()
            conn.insert_text(text)
            ((ans, best),) = conn.execute(
                f"SELECT calibre_snippets(fts_table, 0, '>', '<', '…', {snippet_size}, {max_snippets}),"
                f" snippet(fts_table, 0, '>', '<', '…', {snippet_size}) FROM fts_table WHERE fts_table MATCH ?",
                (unicode_normalize(query),),
            )
            ans = json.loads(ans)
            # The first snippet is always the one snippet() returns
            self.ae(ans[0], best)
            return ans

        filler = ' '.join(f'w{i}' for i in range(20))
        text = f'alpha one two. {filler} beta alpha three four. {filler} alpha five six. {filler} last alpha'
        # The other matches follow in the order they occur
        self.ae(s(text, 'alpha'), ['>alpha< one two. w0…', '…beta >alpha< three four…', '…w19 >alpha< five six…'])
        self.ae(s(text, 'alpha', max_snippets=1), ['>alpha< one two. w0…'])
        # The snippet SQLite chooses comes first, even when it is not the first match
        self.ae(s(f'alpha one. {filler} alpha beta gamma.', 'alpha beta'), ['…w19 >alpha< >beta< gamma.', '>alpha< one. w0 w1…'])
        # Snippets do not overlap, and a match that is in an earlier snippet is not repeated
        self.ae(s('alpha beta alpha beta alpha', 'alpha'), ['>alpha< beta >alpha< beta…', '…>alpha<'])
        # A snippet at the end of the text has all its spare tokens before the match, even when the words are long
        long_words = ' '.join(f'longer{i:02}word' for i in range(20))
        self.ae(
            s(f'alpha {long_words} alpha', 'alpha', snippet_size=6),
            [
                '>alpha< longer00word longer01word longer02word longer03word longer04word…',
                '…longer15word longer16word longer17word longer18word longer19word >alpha<',
            ],
        )
        # Many identical passages, and a phrase repeated in the query
        self.ae(s(' '.join(['alpha'] * 50), 'alpha', snippet_size=1), ['>alpha<…', '…>alpha<…', '…>alpha<'])
        self.ae(s(text, 'alpha OR alpha OR alpha'), s(text, 'alpha'))
        # Characters that must be escaped in JSON survive
        self.ae(s('"quoted" \\ back\tslash\nnew alpha', 'alpha', snippet_size=8), ['"quoted" \\ back\tslash\nnew >alpha<'])
        # Snippets are cut at the same word boundaries as the index uses
        self.ae(s('Ünïcode wörds 😀 alpha 你叫什么名字 alpha end', 'alpha', snippet_size=3), ['…😀 >alpha< 你…', '…名字 >alpha< end'])
        # The same passage is not returned twice, only the last match, at the end of the text, gives a different one
        self.ae(s('你叫什么名字' * 10, '名字', snippet_size=3), ['…什么>名字<你…', '…叫什么>名字<'])

    # }}}

    def test_fts_stemming(self) -> None:  # {{{
        from calibre_extensions.sqlite_extension import stem

        self.ae(stem('run'), 'run')
        self.ae(stem('connection'), 'connect')
        self.ae(stem('maintenaient'), 'maintenai')
        self.ae(stem('maintenaient', 'fr'), 'mainten')
        self.ae(stem('continué', 'fr'), 'continu')
        self.ae(stem('maître', 'FRA'), 'maîtr')

        conn = TestConn(stem_words=True)
        conn.insert_text('a simplistic connection')
        self.ae(conn.term_row_counts(), {'a': 1, 'connect': 1, 'simplist': 1})
        self.ae(
            conn.search('connection'),
            [
                ('a simplistic >connection<',),
            ],
        )
        self.ae(
            conn.search('connect'),
            [
                ('a simplistic >connection<',),
            ],
        )
        self.ae(
            conn.search('simplistic connect'),
            [
                ('a >simplistic< >connection<',),
            ],
        )
        self.ae(
            conn.search('simplist'),
            [
                ('a >simplistic< connection',),
            ],
        )

    # }}}

    def test_fts_query_syntax(self) -> None:  # {{{
        conn = TestConn()
        conn.insert_text('one two three')
        for q in ('"one two three"', 'one + two + three', '"one two" + three'):
            self.ae(conn.search(q), [('>one two three<',)])
        self.ae(conn.search('two'), [('one >two< three',)])
        for q in ('"one two thr" *', 'one + two + thr*'):
            self.ae(conn.search(q), [('>one two three<',)])
        self.ae(conn.search('^one'), [('>one< two three',)])
        self.ae(conn.search('^"one"'), [('>one< two three',)])
        self.ae(conn.search('^two'), [])
        conn = TestConn()
        conn.insert_text('one two three four five six seven')
        self.ae(conn.search('NEAR(one four)'), [('>one< two three >four<…',)])
        self.ae(conn.search('NEAR("one two" "three four")'), [('>one two< >three four<…',)])
        self.ae(conn.search('NEAR(one six, 2)'), [])

        conn.insert_text('moose cat')
        self.ae(conn.search('moose OR one'), [('>moose< cat',), ('>one< two three four…',)])
        self.ae(conn.search('(moose OR one) NOT cat'), [('>one< two three four…',)])
        self.ae(conn.search('moose AND one'), [])

    # }}}

    def test_fts_indexing(self) -> None:
        pdf_data = '''\
%PDF-1.1
%¥±ë

1 0 obj
  << /Type /Catalog
     /Pages 2 0 R
  >>
endobj

2 0 obj
  << /Type /Pages
     /Kids [3 0 R]
     /Count 1
     /MediaBox [0 0 300 144]
  >>
endobj

3 0 obj
  <<  /Type /Page
      /Parent 2 0 R
      /Resources
       << /Font
           << /F1
               << /Type /Font
                  /Subtype /Type1
                  /BaseFont /Times-Roman
               >>
           >>
       >>
      /Contents 4 0 R
  >>
endobj

4 0 obj
  << /Length 55 >>
stream
  BT
    /F1 18 Tf
    0 0 Td
    (Hello World) Tj
  ET
endstream
endobj

xref
0 5
0000000000 65535 f
0000000018 00000 n
0000000077 00000 n
0000000178 00000 n
0000000457 00000 n
trailer
  <<  /Root 1 0 R
      /Size 5
  >>
startxref
565
%%EOF'''
        with tempfile.TemporaryDirectory() as tdir:
            pdf = os.path.join(tdir, 'test.pdf')
            with open(pdf, 'w') as f:
                f.write(pdf_data)
            from calibre.db.fts.text import extract_text

            self.assertEqual(extract_text(pdf).strip(), 'Hello World')
            from zipfile import ZipFile

            zip = os.path.join(tdir, 'test.zip')
            with ZipFile(zip, 'w') as zf:
                zf.writestr('text.pdf', pdf_data)
            self.assertEqual(extract_text(zip).strip(), 'Hello World')


def find_tests() -> unittest.TestSuite:

    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(FTSTest)


def run_tests() -> None:
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
