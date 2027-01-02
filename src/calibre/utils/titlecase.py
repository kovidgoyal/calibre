#!/usr/bin/env python

"""
Original Perl version by: John Gruber https://daringfireball.net/ 10 May 2008
Python version by Stuart Colville http://muffinresearch.co.uk
Modifications to make it work with non-ascii chars by Kovid Goyal
License: http://www.opensource.org/licenses/mit-license.php
"""

import re

from calibre.utils.icu import capitalize
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import title_case as icu_title
from calibre.utils.icu import upper as icu_upper

__all__ = ['titlecase']
__version__ = '0.5'

SMALL = 'a|an|and|as|at|but|by|en|for|if|in|of|on|or|the|to|v\\.?|via|vs\\.?'
PUNCT = r'''!¡"“”„«»‹›#$%&'‘’‚()*+,\-‒–—―.…/:;?¿@[\\\]_`{|}~「」『』【】〈〉《》〔〕〖〗〘〙〚〛〝〞〟（）［］｛｝｟｠｢｣'''

SMALL_WORDS = re.compile(rf'^({SMALL})$', re.IGNORECASE)
INLINE_PERIOD = re.compile(r'[a-z][.][a-z]', re.IGNORECASE)
UC_ELSEWHERE = re.compile(rf'[{PUNCT}]*?[a-zA-Z]+[A-Z]+?')
CAPFIRST = re.compile(str(rf'^[{PUNCT}]*?(\w)'), flags=re.UNICODE)
SMALL_FIRST = re.compile(rf'^([{PUNCT}]*)({SMALL})\b', re.IGNORECASE | re.UNICODE)
SMALL_LAST = re.compile(rf'\b({SMALL})[{PUNCT}]?$', re.IGNORECASE | re.UNICODE)
SMALL_AFTER_NUM = re.compile(r'(\d+\s+)(a|an|the)\b', re.IGNORECASE | re.UNICODE)
SUBPHRASE = re.compile(rf'([:.;?!][ ])({SMALL})')
# Two or more letters after the apostrophe, so as to not match plurals such as o's
APOS_SECOND = re.compile(r"^[dol]{1}['‘’]{1}[a-z]{2,}$", re.IGNORECASE)
UC_INITIALS = re.compile(r'^(?:[A-Z]{1}\.{1}|[A-Z]{1}\.{1}[A-Z]{1})+$')

_lang = None


def lang() -> str:
    global _lang
    if _lang is None:
        from calibre.utils.localization import get_lang

        _lang = get_lang().lower()
    return _lang


def capitalize_word_start(m: re.Match[str]) -> str:
    "Capitalize the letter matched by CAPFIRST, leaving any punctuation before it as is"
    letter = m.group(1)
    rest = m.string[m.end() :]
    # In a word that is otherwise lower case, an all caps only letter, as in
    # Georgian, is wrong and gets lower cased. In an all caps word it is kept.
    if letter.isascii() or rest == icu_lower(rest):
        letter = capitalize(letter)
    else:
        letter = icu_title(letter)
    return m.group(0)[:-1] + letter


def titlecase(text: str) -> str:
    '''
    Titlecases input text

    This filter changes all words to Title Caps, and attempts to be clever
    about *un*capitalizing SMALL words like a/an/the in the input.

    The list of "SMALL words" which are not capped comes from
    the New York Times Manual of Style, plus 'vs' and 'v'.

    '''

    all_caps = icu_upper(text) == text

    pat = re.compile(r'(\s+)')
    line = []
    for word in pat.split(text):
        if not word:
            continue
        if pat.match(word) is not None:
            line.append(word)
            continue
        if all_caps:
            if UC_INITIALS.match(word):
                line.append(word)
                continue
            else:
                word = icu_lower(word)

        if APOS_SECOND.match(word):
            word = word.replace(word[0], icu_upper(word[0]), 1)
            word = word[:2] + icu_upper(word[2]) + word[3:]
            line.append(word)
            continue
        if INLINE_PERIOD.search(word) or UC_ELSEWHERE.match(word):
            line.append(word)
            continue
        if SMALL_WORDS.match(word):
            line.append(icu_lower(word))
            continue

        hyphenated = []
        for item in word.split('-'):
            hyphenated.append(CAPFIRST.sub(capitalize_word_start, item))
        line.append('-'.join(hyphenated))

    result = ''.join(line)

    result = SMALL_FIRST.sub(lambda m: f'{m.group(1)}{capitalize(m.group(2))}', result)

    result = SMALL_AFTER_NUM.sub(lambda m: f'{m.group(1)}{capitalize(m.group(2))}', result)

    result = SMALL_LAST.sub(lambda m: capitalize(m.group(0)), result)

    result = SUBPHRASE.sub(lambda m: f'{m.group(1)}{capitalize(m.group(2))}', result)

    return result
