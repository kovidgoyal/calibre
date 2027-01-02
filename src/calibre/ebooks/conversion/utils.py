#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import re
from math import ceil
from typing import TYPE_CHECKING

from calibre.ebooks.conversion.preprocess import Dehyphenator, DocAnalysis, SpellingDictionary, anchors_for_ids, id_attr_pat
from calibre.utils.logging import default_log
from calibre.utils.wordcount import get_wordcount_obj

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.utils.logging import Log


class HeuristicProcessor:
    def __init__(self, extra_opts: Values | OptionValues | None = None, log: Log | None = None, spelling_dictionary: SpellingDictionary | None = None) -> None:
        self.log = default_log if log is None else log
        self.spelling_dictionary = SpellingDictionary(self.log) if spelling_dictionary is None else spelling_dictionary
        self.html_preprocess_sections = 0
        self.found_indents = 0
        self.extra_opts = extra_opts
        self.deleted_nbsps = False
        self.totalwords = 0
        self.min_chapters = 1
        self.chapters_no_title = 0
        self.chapters_with_title = 0
        self.blanks_deleted = False
        self.blanks_between_paragraphs = False
        self.linereg = re.compile(r'(?<=<p).*?(?=</p>)', re.IGNORECASE | re.DOTALL)
        self.blankreg = re.compile(r'\s*(?P<openline><p(?!\sclass=\"(softbreak|whitespace)\")[^>]*>)\s*(?P<closeline></p>)', re.IGNORECASE)
        self.anyblank = re.compile(r'\s*(?P<openline><p[^>]*>)\s*(?P<closeline></p>)', re.IGNORECASE)
        self.multi_blank = re.compile(r'(\s*<p[^>]*>\s*</p>(\s*<div[^>]*>\s*</div>\s*)*){2,}(?!\s*<h\d)', re.IGNORECASE)
        self.any_multi_blank = re.compile(r'(\s*<p[^>]*>\s*</p>(\s*<div[^>]*>\s*</div>\s*)*){2,}', re.IGNORECASE)
        self.line_open = (
            r'<(?P<outer>p|div)[^>]*>(\s*<(?P<inner1>font|span|[ibu])[^>]*>)?'
            r'(\s*<(?P<inner2>font|span|[ibu])[^>]*>)?(\s*<(?P<inner3>font|span|[ibu])[^>]*>)?\s*'
        )
        self.line_close = r'\s*(</(?P=inner3)>\s*)?(</(?P=inner2)>\s*)?(</(?P=inner1)>\s*)?</(?P=outer)>'
        self.single_blank = re.compile(r'(\s*<(p|div)[^>]*>\s*</(p|div)>)', re.IGNORECASE)
        self.scene_break_open = '<p class="scenebreak" style="text-align:center; text-indent:0%; margin-top:1em; margin-bottom:1em; page-break-before:avoid">'
        self.common_in_text_endings = r'["\'—’”,\.!\?\…\)„\w]'
        self.common_in_text_beginnings = r'[\w\'"“‘‛]'

    def is_pdftohtml(self, src: str) -> bool:
        return "<!-- created by calibre's pdftohtml -->" in src[:1000]

    def is_abbyy(self, src: str) -> bool:
        return '<meta name="generator" content="ABBYY FineReader' in src[:1000]

    def chapter_head(self, match: re.Match[str]) -> str:
        from calibre.utils.html2text import html2text

        chap = match.group('chap')
        title = match.group('title')
        if not title:
            self.html_preprocess_sections = self.html_preprocess_sections + 1
            self.log.debug('marked ' + str(self.html_preprocess_sections) + ' chapters. - ' + str(chap))
            return '<h2>' + chap + '</h2>\n'
        else:
            delete_whitespace = re.compile(r'^\s*(?P<c>.*?)\s*$')
            delete_quotes = re.compile(''''"''')  # ruff: ignore[unraw-re-pattern]
            txt_chap = delete_quotes.sub('', delete_whitespace.sub(r'\g<c>', html2text(chap)))
            txt_title = delete_quotes.sub('', delete_whitespace.sub(r'\g<c>', html2text(title)))
            self.html_preprocess_sections = self.html_preprocess_sections + 1
            self.log.debug('marked ' + str(self.html_preprocess_sections) + ' chapters & titles. - ' + str(chap) + ', ' + str(title))
            return '<h2 title="' + txt_chap + ', ' + txt_title + '">' + chap + '</h2>\n<h3 class="sigilNotInTOC">' + title + '</h3>\n'

    def chapter_break(self, match: re.Match[str]) -> str:
        chap = match.group('section')
        styles = match.group('styles')
        self.html_preprocess_sections = self.html_preprocess_sections + 1
        self.log.debug('marked ' + str(self.html_preprocess_sections) + ' section markers based on punctuation. - ' + str(chap))
        return '<' + styles + ' style="page-break-before:always">' + chap

    def analyze_title_matches(self, match: re.Match[str]) -> str:
        # chap = match.group('chap')
        title = match.group('title')
        if not title:
            self.chapters_no_title = self.chapters_no_title + 1
        else:
            self.chapters_with_title = self.chapters_with_title + 1
        return ''  # only used for counting, the result of the substitution is discarded

    def insert_indent(self, match: re.Match[str]) -> str:
        pstyle = match.group('formatting')
        tag = match.group('tagtype')
        span = match.group('span')
        self.found_indents = self.found_indents + 1
        if pstyle:
            pstyle, num = re.subn(r'''(\sstyle\s*=\s*(["']))(.*?)\2''', r'\1\3; text-indent:3%\2', pstyle, count=1, flags=re.IGNORECASE | re.DOTALL)
            if not num:
                pstyle = pstyle + ' style="text-indent:3%"'
            if not span:
                return '<' + tag + pstyle + '>'
            else:
                return '<' + tag + pstyle + '>' + span
        elif not span:
            return '<' + tag + ' style="text-indent:3%">'
        else:
            return '<' + tag + ' style="text-indent:3%">' + span

    def no_markup(self, raw: str, percent: float) -> bool:
        """
        Detects total marked up line endings in the file. raw is the text to
        inspect.  Percent is the minimum percent of line endings which should
        be marked up to return true.
        """
        htm_end_ere = re.compile(r'</(p|div)>', re.DOTALL)
        line_end_ere = re.compile(r'(\n|\r|\r\n)', re.DOTALL)
        htm_end = htm_end_ere.findall(raw)
        line_end = line_end_ere.findall(raw)
        tot_htm_ends = len(htm_end)
        tot_ln_fds = len(line_end)
        # self.log.debug("There are " + str(tot_ln_fds) + " total Line feeds, and " +
        #         str(tot_htm_ends) + " marked up endings")

        percent = min(max(percent, 0), 1)

        min_lns = tot_ln_fds * percent
        # self.log.debug("There must be fewer than " + str(min_lns) + " unmarked lines to add markup")
        return min_lns > tot_htm_ends

    def dump(self, raw: str, where: str) -> None:
        import os

        dp = getattr(self.extra_opts, 'debug_pipeline', None)
        if dp and os.path.exists(dp):
            odir = os.path.join(dp, 'preprocess')
            if not os.path.exists(odir):
                os.makedirs(odir)
            if os.path.exists(odir):
                odir = os.path.join(odir, where)
                if not os.path.exists(odir):
                    os.makedirs(odir)
                name, i = None, 0
                while not name or os.path.exists(os.path.join(odir, name)):
                    i += 1
                    name = f'{i:04}.html'
                with open(os.path.join(odir, name), 'wb') as f:
                    f.write(raw.encode('utf-8'))

    def get_word_count(self, html: str) -> int:
        word_count_text = re.sub(r'(?s)<head[^>]*>.*?</head>', '', html)
        word_count_text = re.sub(r'<[^>]*>', '', word_count_text)
        wordcount = get_wordcount_obj(word_count_text)
        return wordcount.words

    def markup_italicis(self, html: str) -> str:
        # self.log.debug("\n\n\nitalicize debugging \n\n\n")
        ITALICIZE_WORDS = [
            'Etc.',
            'etc.',
            'viz.',
            'ie.',
            'i.e.',
            'Ie.',
            'I.e.',
            'eg.',
            'e.g.',
            'Eg.',
            'E.g.',
            'et al.',
            'et cetera',
            'n.b.',
            'N.b.',
            'nota bene',
            'Nota bene',
            'Ste.',
            'Mme.',
            'Mdme.',
            'Mlle.',
            'Mons.',
            'PS.',
            'PPS.',
        ]

        ITALICIZE_STYLE_PATS = [
            r'(?msu)(?<=[\s>"“\'‘])_\*/(?P<words>[^\*_]+)/\*_',
            r'(?msu)(?<=[\s>"“\'‘])~~(?P<words>[^~]+)~~',
            r'(?msu)(?<=[\s>"“\'‘])_/(?P<words>[^/_]+)/_',
            r'(?msu)(?<=[\s>"“\'‘])_\*(?P<words>[^\*_]+)\*_',
            r'(?msu)(?<=[\s>"“\'‘])\*/(?P<words>[^/\*]+)/\*',
            r'(?msu)(?<=[\s>"“\'‘])/:(?P<words>[^:/]+):/',
            r'(?msu)(?<=[\s>"“\'‘])\|:(?P<words>[^:\|]+):\|',
            r'(?msu)(?<=[\s>"“\'‘])\*(?P<words>[^\*]+)\*',
            r'(?msu)(?<=[\s>"“\'‘])~(?P<words>[^~]+)~',
            r'(?msu)(?<=[\s>"“\'‘])/(?P<words>[^/\*><]+)/',
            r'(?msu)(?<=[\s>"“\'‘])_(?P<words>[^_]+)_',
        ]

        for word in ITALICIZE_WORDS:
            html = re.sub(r'(?<=\s|>)' + re.escape(word) + r'(?=\s|<)', f'<i>{word}</i>', html)

        # Scene breaks and omissions such as * * * are not italicized text. Hide
        # their markers from the patterns by replacing them with noncharacters.
        # A fourth or later marker that is attached to a word is not part of the
        # run, as it starts italicized text.
        markers = '*~/_'
        hidden = '\ufdd0\ufdd1\ufdd2\ufdd3'
        hide = str.maketrans(markers, hidden)
        html = re.sub(
            r'(?<![^\s>"“\'‘])([*~/_])(?:[^\S\n]+\1){2}(?:[^\S\n]+\1(?!["“\'‘]*\w))*',
            lambda m: m.group().translate(hide),
            html,
        )

        search_text = re.sub(r'(?s)<head[^>]*>.*?</head>', '', html)
        search_text = re.sub(r'<[^>]*>', '', search_text)
        # Italicized text cannot continue past a scene break on a line of its own
        sections = re.split(rf'(?m)^[^\S\n]*[{hidden}](?:[^\S\n]+[{hidden}])+[^\S\n]*$', search_text)
        for pat in ITALICIZE_STYLE_PATS:
            for match in (m for section in sections for m in re.finditer(pat, section)):
                ital_string = str(match.group('words'))
                if not ital_string.strip():
                    continue
                # self.log.debug("italicising "+str(match.group(0))+"    with <i>"+ital_string+"</i>")
                try:
                    html = re.sub(re.escape(str(match.group(0))), f'<i>{ital_string}</i>', html)
                except OverflowError:
                    # match.group(0) was too large to be compiled into a regex
                    continue
                except re.error:
                    # the match was not a valid regular expression
                    continue

        return html.translate(str.maketrans(hidden, markers))

    def markup_chapters(self, html: str, wordcount: int, blanks_between_paragraphs: bool | None) -> str:
        """
        Searches for common chapter headings throughout the document
        attempts multiple patterns based on likelihood of a match
        with minimum false positives.  Exits after finding a successful pattern
        """
        # Typical chapters are between 2000 and 7000 words, use the larger number to decide the
        # minimum of chapters to search for.  A max limit is calculated to prevent things like OCR
        # or pdf page numbers from being treated as TOC markers
        max_chapters = 150
        typical_chapters = 7000.0
        if wordcount > 7000:
            if wordcount > 200000:
                typical_chapters = 15000.0
            self.min_chapters = ceil(wordcount / typical_chapters)
        self.log.debug('minimum chapters required are: ' + str(self.min_chapters))
        heading = re.compile(r'<h[1-3][^>]*>', re.IGNORECASE)
        self.html_preprocess_sections = len(heading.findall(html))
        self.log.debug('found ' + str(self.html_preprocess_sections) + ' pre-existing headings')

        # Build the Regular Expressions in pieces
        init_lookahead = r'(?=<(p|div))'
        chapter_line_open = self.line_open
        title_line_open = (
            r'<(?P<outer2>p|div)[^>]*>\s*(<(?P<inner4>font|span|[ibu])[^>]*>)?'
            r'\s*(<(?P<inner5>font|span|[ibu])[^>]*>)?\s*(<(?P<inner6>font|span|[ibu])[^>]*>)?\s*'
        )
        chapter_header_open = r'(?P<chap>'
        title_header_open = r'(?P<title>'
        chapter_header_close = r')\s*'
        title_header_close = r')'
        chapter_line_close = self.line_close
        title_line_close = r'(</(?P=inner6)>)?\s*(</(?P=inner5)>)?\s*(</(?P=inner4)>)?\s*</(?P=outer2)>'

        is_pdftohtml = self.is_pdftohtml(html)
        if is_pdftohtml:
            title_line_open = r'<(?P<outer2>p)[^>]*>\s*'
            title_line_close = r'\s*</(?P=outer2)>'

        if blanks_between_paragraphs:
            blank_lines = r'(\s*<p[^>]*>\s*</p>){0,2}\s*'
        else:
            blank_lines = ''
        opt_title_open = r'('
        opt_title_close = r')?'
        n_lookahead_open = r'(?!\s*'
        n_lookahead_close = r')\s*'

        default_title = r"(<[ibu][^>]*>)?\s{0,3}(?!Chapter)([\w\:\'’\"-]+\s{0,3}){1,5}?(</[ibu][^>]*>)?(?=<)"
        simple_title = r'(<[ibu][^>]*>)?\s{0,3}(?!(Chapter|\s+<)).{0,65}?(</[ibu][^>]*>)?(?=<)'

        analysis_result = []

        chapter_types = [
            [
                (
                    r"[^'\"]?(Introduction|Synopsis|Acknowledgements|Epilogue|CHAPTER|Kapitel|Volume\b|Prologue|Book\b|Part\b|Dedication|Preface)"
                    r"\s*([\d\w-]+\:?\'?\s*){0,5}"
                ),
                True,
                True,
                True,
                False,
                'Searching for common section headings',
                'common',
            ],
            # Highest frequency headings which include titles
            [
                r"[^'\"]?(CHAPTER|Kapitel)\s*([\dA-Z\-\'\"\?!#,]+\s*){0,7}\s*",
                True,
                True,
                True,
                False,
                'Searching for most common chapter headings',
                'chapter',
            ],
            [
                r'<b[^>]*>\s*(<span[^>]*>)?\s*(?!([*#•=]+\s*)+)(\s*(?=[\d.\w#\-*\s]+<)([\d.\w#-*]+\s*){1,5}\s*)(?!\.)(</span>)?\s*</b>',
                True,
                True,
                True,
                False,
                'Searching for emphasized lines',
                'emphasized',
            ],  # Emphasized lines
            [
                r"[^'\"]?(\d+(\.|:))\s*([\w\-\'\"#,]+\s*){0,7}\s*",
                True,
                True,
                True,
                False,
                'Searching for numeric chapter headings',
                'numeric',
            ],  # Numeric Chapters
            [
                r'([A-Z]\s+){3,}\s*([\d\w-]+\s*){0,3}\s*',
                True,
                True,
                True,
                False,
                'Searching for letter spaced headings',
                'letter_spaced',
            ],  # Spaced Lettering
            [
                r"[^'\"]?(\d+\.?\s+([\d\w-]+\:?\'?-?\s?){0,5})\s*",
                True,
                True,
                True,
                False,
                'Searching for numeric chapters with titles',
                'numeric_title',
            ],  # Numeric Titles
            [
                r"[^'\"]?(\d+)\s*([\dA-Z\-\'\"\?!#,]+\s*){0,7}\s*",
                True,
                True,
                True,
                False,
                'Searching for simple numeric headings',
                'plain_number',
            ],  # Numeric Chapters, no dot or colon
            [
                r"\s*[^'\"]?([A-Z#]+(\s|-){0,3}){1,5}\s*",
                False,
                True,
                False,
                False,
                'Searching for chapters with Uppercase Characters',
                'uppercase',
            ],  # Uppercase Chapters
        ]

        def recurse_patterns(html: str, analyze: bool) -> str:
            # Start with most typical chapter headings, get more aggressive until one works
            for [
                chapter_type,
                n_lookahead_req,
                strict_title,
                ignorecase,
                title_req,
                log_message,
                type_name,
            ] in chapter_types:
                assert isinstance(chapter_type, str) and isinstance(log_message, str)
                n_lookahead = ''
                hits = 0
                self.chapters_no_title = 0
                self.chapters_with_title = 0

                if n_lookahead_req:
                    lp_n_lookahead_open = n_lookahead_open
                    lp_n_lookahead_close = n_lookahead_close
                else:
                    lp_n_lookahead_open = ''
                    lp_n_lookahead_close = ''

                if strict_title:
                    lp_title = default_title
                else:
                    lp_title = simple_title

                if ignorecase:
                    arg_ignorecase = r'(?i)'
                else:
                    arg_ignorecase = ''

                if title_req:
                    lp_opt_title_open = ''
                    lp_opt_title_close = ''
                else:
                    lp_opt_title_open = opt_title_open
                    lp_opt_title_close = opt_title_close

                if self.html_preprocess_sections >= self.min_chapters:
                    break
                full_chapter_line = chapter_line_open + chapter_header_open + chapter_type + chapter_header_close + chapter_line_close
                if n_lookahead_req:
                    n_lookahead = re.sub(r'(ou|in|cha)', 'lookahead_', full_chapter_line)
                if not analyze:
                    self.log.debug('Marked ' + str(self.html_preprocess_sections) + ' headings, ' + log_message)

                chapter_marker = (
                    arg_ignorecase
                    + init_lookahead
                    + full_chapter_line
                    + blank_lines
                    + lp_n_lookahead_open
                    + n_lookahead
                    + lp_n_lookahead_close
                    + lp_opt_title_open
                    + title_line_open
                    + title_header_open
                    + lp_title
                    + title_header_close
                    + title_line_close
                    + lp_opt_title_close
                )
                chapdetect = re.compile(rf'{chapter_marker}')

                if analyze:
                    hits = len(chapdetect.findall(html))
                    if hits:
                        chapdetect.sub(self.analyze_title_matches, html)
                        if float(self.chapters_with_title) / float(hits) > 0.5:
                            title_req = True
                            strict_title = False
                        self.log.debug(
                            str(type_name)
                            + ' had '
                            + str(hits)
                            + ' hits - '
                            + str(self.chapters_no_title)
                            + ' chapters with no title, '
                            + str(self.chapters_with_title)
                            + ' chapters with titles, '
                            + str(float(self.chapters_with_title) / float(hits))
                            + ' percent. '
                        )
                        if type_name == 'common':
                            analysis_result.append([
                                chapter_type,
                                n_lookahead_req,
                                strict_title,
                                ignorecase,
                                title_req,
                                log_message,
                                type_name,
                            ])
                        elif self.min_chapters <= hits < max_chapters or self.min_chapters < 3 > hits:
                            analysis_result.append([
                                chapter_type,
                                n_lookahead_req,
                                strict_title,
                                ignorecase,
                                title_req,
                                log_message,
                                type_name,
                            ])
                            break
                else:
                    html = chapdetect.sub(self.chapter_head, html)
            return html

        recurse_patterns(html, True)
        chapter_types = analysis_result
        html = recurse_patterns(html, False)

        words_per_chptr = wordcount
        if words_per_chptr > 0 and self.html_preprocess_sections > 0:
            words_per_chptr = wordcount // self.html_preprocess_sections
        self.log.debug(
            'Total wordcount is: '
            + str(wordcount)
            + ', Average words per section is: '
            + str(words_per_chptr)
            + ', Marked up '
            + str(self.html_preprocess_sections)
            + ' chapters'
        )
        return html

    def punctuation_unwrap(self, length: int, content: str, format: str) -> str:
        """
        Unwraps lines based on line length and punctuation
        supports a range of html markup and text files

        the lookahead regex below is meant look for any non-full stop characters - punctuation
        characters which can be used as a full stop should *not* be added below - e.g. ?!“”. etc
        the reason for this is to prevent false positive wrapping.  False positives are more
        difficult to detect than false negatives during a manual review of the doc

        This function intentionally leaves hyphenated content alone as that is handled by the
        dehyphenate routine in a separate step
        """

        def style_unwrap(match: re.Match[str], sep: str = ' ') -> str:
            style_close = match.group('style_close') or ''
            style_open = match.group('style_open') or ''
            # Preserve the ids of removed tags, as they may be link targets,
            # for example, the page anchors used by the Table of Contents in
            # PDF conversion. style_open is kept, so ignore its id.
            removed = match.group()
            if style_open:
                start, end = match.span('style_open')
                start, end = start - match.start(), end - match.start()
                removed = removed[:start] + removed[end:]
            return style_close + sep + anchors_for_ids(removed) + style_open

        # define the pieces of the regex
        greek = r'\u0390\u03ac-\u03ce\u1f00-\u1ffc'
        # Letters and vowel marks, but no digits, full stops or tatweel (used to draw lines)
        hebrew = r'\u05b0-\u05bc\u05c1\u05c2\u05c7\u05d0-\u05ea'
        arabic = r'\u060c\u061b\u0620-\u063f\u0641-\u065f\u066e-\u06d3\u06d5'
        hangul = r'\uac00-\ud7a3\u1100-\u11ff\ua960-\ua97c\ud7b0-\ud7fb'
        # Korean is written with spaces, so its lines are joined with a space, unlike Chinese and Japanese.
        letters = r'a-zა-ჰäëïöüàèìòùáćéíĺóŕńśúýźâêîôûçąężłıãõñæøþðßěľščťžňďřůёђєіїјљњћўџѣа-я' + greek + hebrew + arabic + hangul
        # (?<!\&\w{4});) is a semicolon not part of an entity
        lookahead = '(?<=.{' + str(length) + r'}([' + letters + r',:)\\IAß]|(?<!\&\w{4});))'
        # Chinese and Japanese ideographs, kana (including decomposed voicing marks), commas,
        # colon, semicolon and closing parenthesis. These languages
        # are written without spaces, so their lines are joined without one.
        cjk = r'\u3005-\u3007\u3041-\u3096\u3099\u309a\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f'
        cjk += r'\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f'
        cjk += r'\u3001\uff09\uff0c\uff1a\uff1b'
        cjk_lookahead = '(?<=.{' + str(length) + '}[' + cjk + '])'

        def visible_line(text: str) -> str:
            # The text of the last line or paragraph in text
            if format == 'html':
                text = re.sub(r'<[^>]*>', '', re.split(r'<(?:p|div|br)\b[^>]*>', text)[-1])
            return text.strip()

        # Text that is not hard wrapped has lines of very different lengths, so only join lines
        # that are nearly as long as the longest ones, to avoid joining headings, lists, etc.
        has_cjk = re.compile(f'[{cjk}{hangul}]')
        widths = sorted(len(line) for line in map(visible_line, content.split('\n')) if has_cjk.search(line))
        min_cjk_width = int(0.8 * widths[round(0.9 * (len(widths) - 1))]) if widths else 0
        is_hangul = re.compile(f'[{hangul}]')

        def is_short_line(match: re.Match[str]) -> bool:
            line_start = match.string.rfind('\n', 0, match.start()) + 1
            return len(visible_line(match.string[line_start : match.start()])) < min_cjk_width

        def join_lines(match: re.Match[str], sep: str) -> str:
            return sep if format == 'txt' else style_unwrap(match, sep)

        def letter_replace(match: re.Match[str]) -> str:
            if is_hangul.match(match.string, match.start() - 1) and is_short_line(match):
                return match.group()
            return join_lines(match, ' ')

        def cjk_replace(match: re.Match[str]) -> str:
            return match.group() if is_short_line(match) else join_lines(match, '')

        em_en_lookahead = '(?<=.{' + str(length) + '}[\u2013\u2014])'
        soft_hyphen = '\xad'
        line_ending = r'\s*(?P<style_close></(span|[iub])>)?(\s*</(p|div)>)?'
        blanklines = r'\s*(?P<up2threeblanks><(p|span|div)[^>]*>\s*(<(p|span|div)[^>]*>\s*</(span|p|div)>\s*)</(span|p|div)>\s*){0,3}'
        line_opening = r'<(p|div)[^>]*>\s*(?P<style_open><(span|[iub])[^>]*>)?\s*'
        txt_line_wrap = '((\u0020|\u0009)*' + r'\n){1,4}'

        if format == 'txt':
            unwrap_regex = lookahead + txt_line_wrap
            # Also remove the indent of the next line, there is no space for it to collapse into.
            # A line indented with ideographic spaces starts a new paragraph.
            cjk_unwrap_regex = cjk_lookahead + txt_line_wrap.replace('\u0009', '\u0009|\u3000') + r'[ \t]*(?![ \t\n\u3000])'
            em_en_unwrap_regex = em_en_lookahead + txt_line_wrap
            shy_unwrap_regex = soft_hyphen + txt_line_wrap
        else:
            unwrap_regex = lookahead + line_ending + blanklines + line_opening
            indented = r'(?!\s*(<(span|[iub])[^>]*>\s*)?\u3000)'
            cjk_unwrap_regex = cjk_lookahead + line_ending + blanklines + line_opening.replace('[^>]*>', '[^>]*>' + indented, 1)
            em_en_unwrap_regex = em_en_lookahead + line_ending + blanklines + line_opening
            shy_unwrap_regex = soft_hyphen + line_ending + blanklines + line_opening

        unwrap = re.compile(f'{unwrap_regex}', re.UNICODE)
        cjk_unwrap = re.compile(f'{cjk_unwrap_regex}', re.UNICODE)
        em_en_unwrap = re.compile(f'{em_en_unwrap_regex}', re.UNICODE)
        shy_unwrap = re.compile(f'{shy_unwrap_regex}', re.UNICODE)

        if format == 'txt':
            content = unwrap.sub(letter_replace, content)
            content = cjk_unwrap.sub(cjk_replace, content)
            content = em_en_unwrap.sub('', content)
            content = shy_unwrap.sub('', content)
        else:
            content = unwrap.sub(letter_replace, content)
            content = cjk_unwrap.sub(cjk_replace, content)
            content = em_en_unwrap.sub(style_unwrap, content)
            content = shy_unwrap.sub(style_unwrap, content)

        return content

    def txt_process(self, match: re.Match[str]) -> str:
        from calibre.ebooks.txt.processor import convert_basic, separate_paragraphs_single_line

        content = match.group('text')
        content = separate_paragraphs_single_line(content)
        content = convert_basic(content, epub_split_size_kb=0)
        return content

    def markup_pre(self, html: str) -> str:
        pre = re.compile(r'<pre>', re.IGNORECASE)
        if len(pre.findall(html)) >= 1:
            self.log.debug('Running Text Processing')
            outerhtml = re.compile(r'.*?(?<=<pre>)(?P<text>.*?)</pre>', re.IGNORECASE | re.DOTALL)
            html = outerhtml.sub(self.txt_process, html)
            from calibre.ebooks.conversion.preprocess import convert_entities

            html = re.sub(r'&(\S+?);', convert_entities, html)
        else:
            # Add markup naively
            # TODO - find out if there are cases where there are more than one <pre> tag or
            # other types of unmarked html and handle them in some better fashion
            add_markup = re.compile(r'(?<!>)(\n)')
            html = add_markup.sub(r'</p>\n<p>', html)
        return html

    def arrange_htm_line_endings(self, html: str, keep_leading_nbsp: bool = False) -> str:
        html = re.sub(r'\s*</(?P<tag>p|div)>', r'</\g<tag>' + '>\n', html)
        # Optionally keep non-breaking spaces at the start of paragraphs so that
        # fix_nbsp_indents() can convert them to indents
        # Ideographic spaces are kept as they are used to indent Chinese and Japanese paragraphs
        trailing_space = r'[^\S\u00a0\u3000]*' if keep_leading_nbsp else r'[^\S\u3000]*'
        html = re.sub(r'\s*<(?P<tag>p|div)(?P<style>[^>]*)>' + trailing_space, r'\n<\g<tag>\g<style>' + '>', html)
        return html

    def strip_leading_paragraph_space(self, html: str) -> str:
        # Remove any spaces at the start of paragraphs that were kept by
        # arrange_htm_line_endings() but not converted to indents
        return re.sub(r'<(?P<tag>p|div)(?P<style>[^>]*)>[^\S\u3000]+', r'<\g<tag>\g<style>' + '>', html)

    def fix_nbsp_indents(self, html: str) -> str:
        txtindent = re.compile(r'<(?P<tagtype>p|div)(?P<formatting>(?:\s[^>]*)?)>\s*(?P<span>(<span[^>]*>\s*)+)?\s*(\u00a0){2,}', re.IGNORECASE)
        html = txtindent.sub(self.insert_indent, html)
        if self.found_indents > 1:
            self.log.debug('replaced ' + str(self.found_indents) + ' nbsp indents with inline styles')
        return html

    def cleanup_markup(self, html: str) -> str:
        # remove remaining non-breaking spaces
        html = re.sub(r'\u00a0', ' ', html)
        # Get rid of various common microsoft specific tags which can cause issues later
        # Get rid of empty <o:p> tags to simplify other processing
        html = re.sub(r'\s*<o:p>\s*</o:p>', ' ', html)
        # Delete microsoft 'smart' tags
        html = re.sub(r'(?i)</?st1:\w+>', '', html)
        # Re-open self closing paragraph tags
        html = re.sub(r'<p[^>/]*/>', '<p> </p>', html)
        # Get rid of empty span, bold, font, em, & italics tags
        fmt_tags = 'font|[ibu]|em|strong'
        open_fmt_pat, close_fmt_pat = rf'<(?:{fmt_tags})(?:\s[^>]*)?>', f'</(?:{fmt_tags})>'
        for i in range(2):
            html = re.sub(r'\s*<span[^>]*>\s*(<span[^>]*>\s*</span>){0,2}\s*</span>\s*', ' ', html)
            html = re.sub(rf'\s*{open_fmt_pat}\s*({open_fmt_pat}\s*{close_fmt_pat}\s*){{0,2}}\s*{close_fmt_pat}', ' ', html)
        # delete surrounding divs from empty paragraphs
        html = re.sub(r'<div[^>]*>\s*<p[^>]*>\s*</p>\s*</div>', '<p> </p>', html)
        # Empty heading tags
        html = re.sub(r'(?i)<h\d+>\s*</h\d+>', '', html)
        self.deleted_nbsps = True
        return html

    def analyze_line_endings(self, html: str) -> str:
        """
        determines the type of html line ending used most commonly in a document
        use before calling docanalysis functions
        """
        paras_reg = re.compile(r'<p[^>]*>', re.IGNORECASE)
        spans_reg = re.compile(r'<span[^>]*>', re.IGNORECASE)
        paras = len(paras_reg.findall(html))
        spans = len(spans_reg.findall(html))
        if spans > 1:
            if float(paras) / float(spans) < 0.75:
                return 'spanned_html'
            else:
                return 'html'
        else:
            return 'html'

    def analyze_blanks(self, html: str) -> bool | None:
        blanklines = self.blankreg.findall(html)
        lines = self.linereg.findall(html)
        if len(lines) > 1:
            self.log.debug('There are ' + str(len(blanklines)) + ' blank lines. ' + str(float(len(blanklines)) / float(len(lines))) + ' percent blank')
            return float(len(blanklines)) / float(len(lines)) > 0.4

    def cleanup_required(self) -> bool:
        for option in ['unwrap_lines', 'markup_chapter_headings', 'format_scene_breaks', 'delete_blank_paragraphs']:
            if getattr(self.extra_opts, option, False):
                return True
        return False

    def merge_blanks(self, html: str, blanks_count: int | None = None) -> str:
        base_em = 0.5  # Baseline is 1.5em per blank line, 1st line is .5 em css and 1em for the nbsp
        em_per_line = 1.5  # Add another 1.5 em for each additional blank

        def merge_matches(match: re.Match[str]) -> str:
            to_merge = match.group(0)
            lines = float(len(self.single_blank.findall(to_merge))) - 1.0
            em = base_em + (em_per_line * lines)
            if to_merge.find('whitespace'):
                newline = self.any_multi_blank.sub(
                    '\n<p class="whitespace' + str(int(em * 10)) + '" style="text-align:center; margin-top:' + str(em) + 'em"> </p>',
                    match.group(0),
                )
            else:
                newline = self.any_multi_blank.sub(
                    '\n<p class="softbreak' + str(int(em * 10)) + '" style="text-align:center; margin-top:' + str(em) + 'em"> </p>',
                    match.group(0),
                )
            return newline

        html = self.any_multi_blank.sub(merge_matches, html)
        return html

    def detect_whitespace(self, html: str) -> str:
        blanks_around_headings = re.compile(
            r'(?P<initparas>(<(p|div)[^>]*>\s*</(p|div)>\s*){1,}\s*)?'
            r'(?P<content><h(?P<hnum>\d+)[^>]*>.*?</h(?P=hnum)>)(?P<endparas>\s*(<(p|div)[^>]*>\s*</(p|div)>\s*){1,})?',
            re.IGNORECASE | re.DOTALL,
        )
        blanks_around_scene_breaks = re.compile(
            r'(?P<initparas>(<(p|div)[^>]*>\s*</(p|div)>\s*){1,}\s*)?'
            r'(?P<content><p class="scenebreak"[^>]*>.*?</p>)(?P<endparas>\s*(<(p|div)[^>]*>\s*</(p|div)>\s*){1,})?',
            re.IGNORECASE | re.DOTALL,
        )
        blanks_n_nopunct = re.compile(
            r'(?P<initparas>(<p[^>]*>\s*</p>\s*){1,}\s*)?<p[^>]*>\s*(<(span|[ibu]|em|strong|font)[^>]*>\s*)*'
            r'.{1,100}?[^\W](</(span|[ibu]|em|strong|font)>\s*)*</p>(?P<endparas>\s*(<p[^>]*>\s*</p>\s*){1,})?',
            re.IGNORECASE | re.DOTALL,
        )

        def merge_header_whitespace(match: re.Match[str]) -> str:
            initblanks = match.group('initparas')
            endblanks = match.group('endparas')
            content = match.group('content')
            top_margin = ''
            bottom_margin = ''
            if initblanks is not None:
                top_margin = 'margin-top:' + str(len(self.single_blank.findall(initblanks))) + 'em;'
            if endblanks is not None:
                bottom_margin = 'margin-bottom:' + str(len(self.single_blank.findall(endblanks))) + 'em;'

            if initblanks is None and endblanks is None:
                return content
            elif content.find('scenebreak') != -1:
                return content
            else:

                def restyle_heading(m: re.Match[str]) -> str:
                    # Keep the id as it may be a link target, for example, the
                    # page anchors used by the Table of Contents in PDF conversion
                    idm = id_attr_pat.search(m.group())
                    id_attr = f' id={idm.group(1)}{idm.group(2)}{idm.group(1)}' if idm else ''
                    return f'\n\n<h{m.group("hnum")}{id_attr} style="{top_margin}{bottom_margin}">'

                content = re.sub(r'(?i)<h(?P<hnum>\d+)[^>]*>', restyle_heading, content)
            return content

        html = blanks_around_headings.sub(merge_header_whitespace, html)
        html = blanks_around_scene_breaks.sub(merge_header_whitespace, html)

        def markup_whitespaces(match: re.Match[str]) -> str:
            blanks = match.group(0)
            blanks = self.blankreg.sub(r'\n<p class="whitespace" style="text-align:center; margin-top:0em; margin-bottom:0em"> </p>', blanks)
            return blanks

        html = blanks_n_nopunct.sub(markup_whitespaces, html)
        if self.html_preprocess_sections > self.min_chapters:
            html = re.sub(r'(?si)^.*?(?=<h\d)', markup_whitespaces, html)

        return html

    def detect_soft_breaks(self, html: str) -> str:
        line = '(?P<initline>' + self.line_open + r'(?P<init_content>.*?)' + self.line_close + ')'
        line_two = (
            '(?P<line_two>'
            + re.sub(r'(ou|in|cha)', 'linetwo_', self.line_open)
            + r'(?P<line_two_content>.*?)'
            + re.sub(r'(ou|in|cha)', 'linetwo_', self.line_close)
            + ')'
        )
        div_break_candidate_pattern = line + r'\s*<div[^>]*>\s*</div>\s*' + line_two
        div_break_candidate = re.compile(rf'{div_break_candidate_pattern}', re.IGNORECASE | re.UNICODE)

        def convert_div_softbreaks(match: re.Match[str]) -> str:
            init_is_paragraph = self.check_paragraph(match.group('init_content'))
            line_two_is_paragraph = self.check_paragraph(match.group('line_two_content'))
            if init_is_paragraph and line_two_is_paragraph:
                return (
                    match.group('initline')
                    + '\n<p class="softbreak" style="margin-top:.5em; page-break-before:avoid; text-align:center"> </p>\n'
                    + match.group('line_two')
                )
            else:
                return match.group(0)

        html = div_break_candidate.sub(convert_div_softbreaks, html)

        if not self.blanks_deleted and self.blanks_between_paragraphs:
            html = self.multi_blank.sub(r'\n<p class="softbreak" style="margin-top:1em; page-break-before:avoid; text-align:center"> </p>', html)
        else:
            html = self.blankreg.sub(
                r'\n<p class="softbreak" style="margin-top:.5em; page-break-before:avoid; text-align:center"> </p>',
                html,
            )
        return html

    def detect_scene_breaks(self, html: str) -> str:
        scene_break_regex = (
            self.line_open
            + '(?!('
            + self.common_in_text_beginnings
            + '|.*?'
            + self.common_in_text_endings
            + r'<))(?P<break>((?P<break_char>((?!\s)\W))\s*(?P=break_char)?){1,10})\s*'
            + self.line_close
        )
        scene_breaks = re.compile(rf'{scene_break_regex}', re.IGNORECASE | re.UNICODE)
        html = scene_breaks.sub(self.scene_break_open + r'\g<break></p>', html)
        return html

    def markup_user_break(self, replacement_break: str) -> str:
        """
        Takes string a user supplies and wraps it in markup that will be centered with
        appropriate margins.  <hr> and <img> tags are allowed.  If the user specifies
        a style with width attributes in the <hr> tag then the appropriate margins are
        applied to wrapping divs.  This is because many ebook devices don't support margin:auto
        All other html is converted to text.
        """
        hr_open = '<div id="scenebreak" style="margin-left: 45%; margin-right: 45%; margin-top:1.5em; margin-bottom:1.5em; page-break-before:avoid">'
        if re.findall(r'(<|>)', replacement_break):
            if re.match(r'^<hr', replacement_break):
                if replacement_break.find('width') != -1:
                    try:
                        width = int(re.sub(r'.*?width(:|=)(?P<wnum>\d+).*', r'\g<wnum>', replacement_break))
                    except Exception:
                        scene_break = hr_open + '<hr style="height: 3px; background:#505050" /></div>'
                        self.log.warn('Invalid replacement scene break expression, using default')
                    else:
                        replacement_break = re.sub(r'(?i)(width=\d+\%?|width:\s*\d+(\%|px|pt|em)?;?)', '', replacement_break)
                        divpercent = (100 - width) // 2
                        hr_open = re.sub(r'45', str(divpercent), hr_open)
                        scene_break = hr_open + replacement_break + '</div>'
                else:
                    scene_break = hr_open + '<hr style="height: 3px; background:#505050" /></div>'
            elif re.match(r'^<img', replacement_break):
                scene_break = self.scene_break_open + replacement_break + '</p>'
            else:
                from calibre.utils.html2text import html2text

                replacement_break = html2text(replacement_break)
                replacement_break = re.sub(r'\s', '&nbsp;', replacement_break)
                scene_break = self.scene_break_open + replacement_break + '</p>'
        else:
            replacement_break = re.sub(r'\s', '&nbsp;', replacement_break)
            scene_break = self.scene_break_open + replacement_break + '</p>'

        return scene_break

    def check_paragraph(self, content: str) -> bool:
        content = re.sub(r'\s*</?span[^>]*>\s*', '', content)
        if re.match(r'.*["\'.!?:]$', content):
            # print('detected this as a paragraph')
            return True
        else:
            return False

    def abbyy_processor(self, html: str) -> str:
        abbyy_line = re.compile(
            r'((?P<linestart><p\sstyle="(?P<styles>[^"]*?);?">)(?P<content>.*?)(?P<lineend></p>)|(?P<image><img[^>]*>))',
            re.IGNORECASE,
        )
        empty_paragraph = '\n<p> </p>\n'
        self.in_blockquote = False
        self.previous_was_paragraph = False
        html = re.sub(r'</?a[^>]*>', '', html)

        def convert_styles(match: re.Match[str]) -> str:
            # print('raw styles are: '+match.group('styles'))
            content = match.group('content')
            # print('raw content is: '+match.group('content'))
            image = match.group('image')

            is_paragraph = False
            text_align = ''
            text_indent = ''
            paragraph_before = ''
            paragraph_after = ''
            blockquote_open = '\n<blockquote>\n'
            blockquote_close = '</blockquote>\n'
            indented_text = 'text-indent:3%;'
            blockquote_open_loop = ''
            blockquote_close_loop = ''
            debugabby = False

            if image:
                debugabby = True
                if self.in_blockquote:
                    self.in_blockquote = False
                    blockquote_close_loop = blockquote_close
                self.previous_was_paragraph = False
                return blockquote_close_loop + '\n' + image + '\n'
            else:
                styles = match.group('styles').split(';')
                is_paragraph = self.check_paragraph(content)
                # print('styles for this line are: '+str(styles))
                split_styles = []
                for style in styles:
                    # print('style is: '+str(style))
                    newstyle = style.split(':')
                    # print('newstyle is: '+str(newstyle))
                    split_styles.append(newstyle)
                styles = split_styles
                for style, setting in styles:
                    if style == 'text-align' and setting != 'left':
                        text_align = style + ':' + setting + ';'
                    if style == 'text-indent':
                        setting = int(re.sub(r'\s*pt\s*', '', setting))
                        if 9 < setting < 14:
                            text_indent = indented_text
                        else:
                            text_indent = style + ':' + str(setting) + 'pt;'
                    if style == 'padding' and isinstance(setting, str):
                        setting = setting.replace('pt', '').split(' ')
                        if int(setting[1]) < 16 and int(setting[3]) < 16:
                            if self.in_blockquote:
                                debugabby = True
                                if is_paragraph:
                                    self.in_blockquote = False
                                    blockquote_close_loop = blockquote_close
                            if int(setting[3]) > 8 and text_indent == '':
                                text_indent = indented_text
                            if int(setting[0]) > 5:
                                paragraph_before = empty_paragraph
                            if int(setting[2]) > 5:
                                paragraph_after = empty_paragraph
                        elif not self.in_blockquote and self.previous_was_paragraph:
                            debugabby = True
                            self.in_blockquote = True
                            blockquote_open_loop = blockquote_open
                        if debugabby:
                            self.log.debug('\n\n******\n')
                            self.log.debug('padding top is: ' + str(setting[0]))
                            self.log.debug('padding right is:' + str(setting[1]))
                            self.log.debug('padding bottom is: ' + str(setting[2]))
                            self.log.debug('padding left is: ' + str(setting[3]))

                # print('text-align is: '+str(text_align))
                # print('\n***\nline is:\n     '+str(match.group(0))+'\n')
                if debugabby:
                    # print('this line is a paragraph = '+str(is_paragraph)+', previous line was '+str(self.previous_was_paragraph))
                    self.log.debug('styles for this line were:', styles)
                    self.log.debug('newline is:')
                    self.log.debug(
                        blockquote_open_loop
                        + blockquote_close_loop
                        + paragraph_before
                        + '<p style="'
                        + text_indent
                        + text_align
                        + '">'
                        + content
                        + '</p>'
                        + paragraph_after
                        + '\n\n\n\n\n'
                    )
                # print('is_paragraph is '+str(is_paragraph)+', previous_was_paragraph is '+str(self.previous_was_paragraph))
                self.previous_was_paragraph = is_paragraph
                # print('previous_was_paragraph is now set to '+str(self.previous_was_paragraph)+'\n\n\n')
                return (
                    blockquote_open_loop
                    + blockquote_close_loop
                    + paragraph_before
                    + '<p style="'
                    + text_indent
                    + text_align
                    + '">'
                    + content
                    + '</p>'
                    + paragraph_after
                )

        html = abbyy_line.sub(convert_styles, html)
        return html

    def __call__(self, html: str) -> str:
        self.log.debug('*********  Heuristic processing HTML  *********')
        # Count the words in the document to estimate how many chapters to look for and whether
        # other types of processing are attempted
        try:
            self.totalwords = self.get_word_count(html)
        except Exception:
            self.log.warn("Can't get wordcount")

        if self.totalwords < 50:
            self.log.warn('flow is too short, not running heuristics')
            return html

        is_abbyy = self.is_abbyy(html)
        if is_abbyy:
            html = self.abbyy_processor(html)

        # Arrange line feeds and </p> tags so the line_length and no_markup functions work correctly
        fix_indents = bool(getattr(self.extra_opts, 'fix_indents', False))
        html = self.arrange_htm_line_endings(html, keep_leading_nbsp=fix_indents)
        # self.dump(html, 'after_arrange_line_endings')
        if self.cleanup_required():
            # ##### Check Markup ######
            #
            # some lit files don't have any <p> tags or equivalent (generally just plain text between
            # <pre> tags), check and  mark up line endings if required before proceeding
            # fix indents must run after this step
            if self.no_markup(html, 0.1):
                self.log.debug('not enough paragraph markers, adding now')
                # markup using text processing
                html = self.markup_pre(html)

        # Replace series of non-breaking spaces with text-indent
        if fix_indents:
            html = self.fix_nbsp_indents(html)
            html = self.strip_leading_paragraph_space(html)

        if self.cleanup_required():
            # fix indents must run before this step, as it removes non-breaking spaces
            html = self.cleanup_markup(html)

        is_pdftohtml = self.is_pdftohtml(html)
        if is_pdftohtml:
            self.line_open = r'<(?P<outer>p)[^>]*>(\s*<[ibu][^>]*>)?\s*'
            self.line_close = r'\s*(</[ibu][^>]*>\s*)?</(?P=outer)>'

        # ADE doesn't render <br />, change to empty paragraphs
        # html = re.sub(r'<br[^>]*>', '<p>\u00a0</p>', html)

        # Determine whether the document uses interleaved blank lines
        self.blanks_between_paragraphs = self.analyze_blanks(html)

        # detect chapters/sections to match xpath or splitting logic

        if getattr(self.extra_opts, 'markup_chapter_headings', False):
            html = self.markup_chapters(html, self.totalwords, self.blanks_between_paragraphs)
        # self.dump(html, 'after_chapter_markup')

        if getattr(self.extra_opts, 'italicize_common_cases', False):
            html = self.markup_italicis(html)

        # If more than 40% of the lines are empty paragraphs and the user has enabled delete
        # blank paragraphs then delete blank lines to clean up spacing
        if self.blanks_between_paragraphs and getattr(self.extra_opts, 'delete_blank_paragraphs', False):
            self.log.debug('deleting blank lines')
            self.blanks_deleted = True
            html = self.multi_blank.sub(
                r'\n<p class="softbreak" style="margin-top:.5em; page-break-before:avoid; text-align:center"> </p>',
                html,
            )
            html = self.blankreg.sub('', html)

        # Determine line ending type
        # Some OCR sourced files have line breaks in the html using a combination of span & p tags
        # span are used for hard line breaks, p for new paragraphs.  Determine which is used so
        # that lines can be un-wrapped across page boundaries
        format = self.analyze_line_endings(html)

        # Check Line histogram to determine if the document uses hard line breaks, If 50% or
        # more of the lines break in the same region of the document then unwrapping is required
        docanalysis = DocAnalysis(format, html)
        hardbreaks = docanalysis.line_histogram(0.50)
        self.log.debug('Hard line breaks check returned ' + str(hardbreaks))

        # Calculate Length
        unwrap_factor = getattr(self.extra_opts, 'html_unwrap_factor', 0.4)
        length = docanalysis.line_length(unwrap_factor)
        self.log.debug('Median line length is ' + str(length) + ', calculated with ' + format + ' format')

        # ##### Unwrap lines ######
        if getattr(self.extra_opts, 'unwrap_lines', False):
            # only go through unwrapping code if the histogram shows unwrapping is required or if the user decreased the default unwrap_factor
            if hardbreaks or unwrap_factor < 0.4:
                self.log.debug('Unwrapping required, unwrapping Lines')
                # Dehyphenate with line length limiters
                _extra_opts = self.extra_opts
                assert _extra_opts is not None
                dehyphenator = Dehyphenator(_extra_opts.verbose, self.log, self.spelling_dictionary)
                html = dehyphenator(html, 'html', length)
                html = self.punctuation_unwrap(length, html, 'html')

        if getattr(self.extra_opts, 'dehyphenate', False):
            # dehyphenate in cleanup mode to fix anything previous conversions/editing missed
            self.log.debug('Fixing hyphenated content')
            _extra_opts2 = self.extra_opts
            assert _extra_opts2 is not None
            dehyphenator = Dehyphenator(_extra_opts2.verbose, self.log, self.spelling_dictionary)
            html = dehyphenator(html, 'html_cleanup', length)
            html = dehyphenator(html, 'individual_words', length)

        # If still no sections after unwrapping mark split points on lines with no punctuation
        if self.html_preprocess_sections < self.min_chapters and getattr(self.extra_opts, 'markup_chapter_headings', False):
            self.log.debug('Looking for more split points based on punctuation, currently have ' + str(self.html_preprocess_sections))
            chapdetect3 = re.compile(
                r'<(?P<styles>(p|div)[^>]*)>\s*(?P<section>(<span[^>]*>)?\s*(?!([\W]+\s*)+)'
                r'(<[ibu][^>]*>){0,2}\s*(<span[^>]*>)?\s*(<[ibu][^>]*>){0,2}\s*(<span[^>]*>)?\s*'
                r'.?(?=[a-z#\-*\s]+<)([a-z#-*]+\s*){1,5}\s*\s*(</span>)?(</[ibu]>){0,2}\s*'
                r'(</span>)?\s*(</[ibu]>){0,2}\s*(</span>)?\s*</(p|div)>)',
                re.IGNORECASE,
            )
            html = chapdetect3.sub(self.chapter_break, html)

        if getattr(self.extra_opts, 'renumber_headings', False):
            # search for places where a first or second level heading is immediately followed by another
            # top level heading.  demote the second heading to h3 to prevent splitting between chapter
            # headings and titles, images, etc
            doubleheading = re.compile(
                r'(?P<firsthead><h(1|2)[^>]*>.+?</h(1|2)>\s*(<(?!h\d)[^>]*>\s*)*)<h(1|2)(?P<secondhead>[^>]*>.+?)</h(1|2)>',
                re.IGNORECASE,
            )
            html = doubleheading.sub(r'\g<firsthead>\n<h3\g<secondhead></h3>', html)

        # If scene break formatting is enabled, find all blank paragraphs that definitely aren't scenebreaks,
        # style it with the 'whitespace' class.  All remaining blank lines are styled as softbreaks.
        # Multiple sequential blank paragraphs are merged with appropriate margins
        # If non-blank scene breaks exist they are center aligned and styled with appropriate margins.
        if getattr(self.extra_opts, 'format_scene_breaks', False):
            self.log.debug('Formatting scene breaks')
            html = re.sub(r'(?i)<div[^>]*>\s*<br(\s?/)?>\s*</div>', '<p></p>', html)
            html = self.detect_scene_breaks(html)
            html = self.detect_whitespace(html)
            html = self.detect_soft_breaks(html)
            blanks_count = len(self.any_multi_blank.findall(html))
            if blanks_count >= 1:
                html = self.merge_blanks(html, blanks_count)
            detected_scene_break = re.compile(r'<p class="scenebreak"[^>]*>.*?</p>')
            scene_break_count = len(detected_scene_break.findall(html))
            # If the user has enabled scene break replacement, then either softbreaks
            # or 'hard' scene breaks are replaced, depending on which is in use
            # Otherwise separator lines are centered, use a bit larger margin in this case
            replacement_break = getattr(self.extra_opts, 'replace_scene_breaks', None)
            if replacement_break:
                replacement_break = self.markup_user_break(replacement_break)
                if scene_break_count >= 1:
                    html = detected_scene_break.sub(replacement_break, html)
                    html = re.sub(r'<p\s+class="softbreak"[^>]*>\s*</p>', replacement_break, html)
                else:
                    html = re.sub(r'<p\s+class="softbreak"[^>]*>\s*</p>', replacement_break, html)

        if self.deleted_nbsps:
            # put back non-breaking spaces in empty paragraphs so they render correctly
            html = self.anyblank.sub(r'\n\g<openline>' + '\u00a0' + r'\g<closeline>', html)
        return html
