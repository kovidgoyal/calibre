#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

# Setup code {{{
import codecs
import sys
import threading
from functools import lru_cache
from typing import TYPE_CHECKING, Literal, Protocol, overload

from calibre.utils.config_base import prefs, tweaks
from calibre_extensions import icu as _icu

if TYPE_CHECKING:
    from collections import OrderedDict
    from collections.abc import Callable, Iterable

    class ChangeCaseFunc(Protocol):
        @overload
        def __call__(self, x: str) -> str: ...

        @overload
        def __call__(self, x: bytes) -> str | bytes: ...

    class SortKeyFunc[R](Protocol):
        # generic so that using this as a key function does not constrain the item type
        def __call__[T](self, a: T, /) -> R: ...


type StrOrBytes = str | bytes | None
type CollatorKey = tuple[int | None, bool | None, bool | None, bool | None]

_locale: str | None = None

_none = ''
_none2 = b''
_cmap: dict[_icu.Collator, frozenset[str]] = {}

icu_unicode_version = _icu.unicode_version
_nmodes = {m: getattr(_icu, m) for m in ('NFC', 'NFD', 'NFKC', 'NFKD')}


# Ensure that the python internal filesystem and default encodings are not ASCII
def is_ascii(name: str) -> bool:
    try:
        return codecs.lookup(name).name == b'ascii'
    except TypeError, LookupError:
        return True


try:
    if is_ascii(sys.getdefaultencoding()):
        _icu.set_default_encoding(b'utf-8')
except Exception:
    import traceback

    traceback.print_exc()

try:
    if is_ascii(sys.getfilesystemencoding()):
        _icu.set_filesystem_encoding(b'utf-8')
except Exception:
    import traceback

    traceback.print_exc()
del is_ascii


class ThreadLocalCollatorCache(threading.local):
    def __init__(self) -> None:
        self.cache: dict[CollatorKey, _icu.Collator] = {}


thread_local_collator_cache = ThreadLocalCollatorCache()


def collator(
    strength: int | None = None, numeric: bool | None = None, ignore_alternate_chars: bool | None = None, upper_first: bool | None = None
) -> _icu.Collator:
    global _locale
    if _locale is None:
        if tweaks['locale_for_sorting']:
            _locale = tweaks['locale_for_sorting']
        else:
            from calibre.utils.localization import bcp47_locale_name

            _locale = bcp47_locale_name()
    key = strength, numeric, ignore_alternate_chars, upper_first
    if (ans := thread_local_collator_cache.cache.get(key)) is not None:
        return ans
    if all(x is None for x in key):
        try:
            ans = _icu.Collator(_locale)
        except Exception as e:
            print(f'Failed to load collator for locale: {_locale!r} with error {e!r}, using English', file=sys.stderr)
            _locale = 'en'
            ans = _icu.Collator(_locale)
    else:
        ans = collator().clone()
        if strength is not None:
            ans.strength = strength
        if numeric is not None:
            ans.numeric = numeric
        if upper_first is not None:
            ans.upper_first = upper_first
        if ignore_alternate_chars is not None:
            ans.set_attribute(_icu.UCOL_ALTERNATE_HANDLING, _icu.UCOL_SHIFTED if ignore_alternate_chars else _icu.UCOL_NON_IGNORABLE)

    thread_local_collator_cache.cache[key] = ans
    return ans


def change_locale(locale: str | None = None) -> None:
    global _locale
    _locale = locale
    _ascii_no_punc_tables.clear()
    ascii_primary_no_punc_matcher.cache_clear()
    _title_case_non_ascii_letter.cache_clear()
    try:
        thread_local_collator_cache.cache.clear()
    except AttributeError:
        pass


def primary_collator() -> _icu.Collator:
    "Ignores case differences and accented chars"
    return collator(strength=_icu.UCOL_PRIMARY)


def primary_collator_without_punctuation() -> _icu.Collator:
    "Ignores space and punctuation and case differences and accented chars"
    return collator(strength=_icu.UCOL_PRIMARY, ignore_alternate_chars=True)


def sort_collator() -> _icu.Collator:
    "Ignores case differences and recognizes numbers in strings (if the tweak is set)"
    return collator(strength=_icu.UCOL_SECONDARY, numeric=prefs['numeric_collation'])


def non_numeric_sort_collator() -> _icu.Collator:
    "Ignores case differences only"
    return collator(strength=_icu.UCOL_SECONDARY, numeric=False)


def numeric_collator() -> _icu.Collator:
    "Uses natural sorting for numbers inside strings so something2 will sort before something10"
    return collator(strength=_icu.UCOL_SECONDARY, numeric=True)


def case_sensitive_collator() -> _icu.Collator:
    "Always sorts upper case letter before lower case"
    return collator(numeric=prefs['numeric_collation'], upper_first=True)


@overload
def make_sort_key_func(collator_function: Callable[[], _icu.Collator], func_name: Literal['sort_key'] = 'sort_key') -> SortKeyFunc[bytes]: ...


@overload
def make_sort_key_func(collator_function: Callable[[], _icu.Collator], func_name: Literal['collation_order']) -> SortKeyFunc[tuple[int, int]]: ...


def make_sort_key_func(collator_function: Callable[[], _icu.Collator], func_name: str = 'sort_key') -> SortKeyFunc[bytes | tuple[int, int]]:
    func = None

    def sort_key(a: object) -> bytes | tuple[int, int]:
        nonlocal func
        if func is None:
            func = getattr(collator_function(), func_name)

        try:
            return func(a)
        except TypeError:
            if isinstance(a, bytes):
                try:
                    a = a.decode(sys.getdefaultencoding())
                except ValueError:
                    return a
                return func(a)
        return b''

    return sort_key


@overload
def make_two_arg_func(collator_function: Callable[[], _icu.Collator], func_name: Literal['strcmp'] = 'strcmp') -> Callable[[StrOrBytes, StrOrBytes], int]: ...


@overload
def make_two_arg_func(collator_function: Callable[[], _icu.Collator], func_name: Literal['find']) -> Callable[[StrOrBytes, StrOrBytes], tuple[int, int]]: ...


@overload
def make_two_arg_func(
    collator_function: Callable[[], _icu.Collator], func_name: Literal['contains', 'startswith']
) -> Callable[[StrOrBytes, StrOrBytes], bool]: ...


def make_two_arg_func(
    collator_function: Callable[[], _icu.Collator], func_name: str = 'strcmp'
) -> Callable[[StrOrBytes, StrOrBytes], int | bool | tuple[int, int]]:
    func = None

    def two_args(a: StrOrBytes, b: StrOrBytes) -> int | bool | tuple[int, int]:
        nonlocal func
        if func is None:
            func = getattr(collator_function(), func_name)

        try:
            return func(a, b)
        except TypeError:
            # Decode with replacement so every function returns its usual type
            if isinstance(a, bytes):
                a = a.decode(sys.getdefaultencoding(), 'replace')
            elif a is None:
                a = ''
            if isinstance(b, bytes):
                b = b.decode(sys.getdefaultencoding(), 'replace')
            elif b is None:
                b = ''
            return func(a, b)

    return two_args


def make_change_case_func(which: int, name: str) -> ChangeCaseFunc:

    @overload
    def change_case(x: str) -> str: ...

    @overload
    def change_case(x: bytes) -> str | bytes: ...

    def change_case(x: str | bytes) -> str | bytes:
        try:
            try:
                return _icu.change_case(x, which, _locale)  # ty: ignore[invalid-argument-type]
            except NotImplementedError:
                pass
            collator()  # sets _locale
            return _icu.change_case(x, which, _locale)  # ty: ignore[invalid-argument-type]
        except TypeError:
            if isinstance(x, bytes):
                try:
                    x = x.decode(sys.getdefaultencoding())
                except ValueError:
                    return x
                return _icu.change_case(x, which, _locale)
            raise

    change_case.__name__ = name
    return change_case


# }}}

# ################ The string functions ########################################
sort_key = make_sort_key_func(sort_collator)
numeric_sort_key = make_sort_key_func(numeric_collator)
primary_sort_key = make_sort_key_func(primary_collator)
case_sensitive_sort_key = make_sort_key_func(case_sensitive_collator)
collation_order = make_sort_key_func(sort_collator, 'collation_order')
collation_order_for_partitioning = make_sort_key_func(non_numeric_sort_collator, 'collation_order')

strcmp = make_two_arg_func(sort_collator)
case_sensitive_strcmp = make_two_arg_func(case_sensitive_collator)
primary_strcmp = make_two_arg_func(primary_collator)
upper = make_change_case_func(_icu.UPPER_CASE, 'upper')
lower = make_change_case_func(_icu.LOWER_CASE, 'lower')
title_case = make_change_case_func(_icu.TITLE_CASE, 'title_case')


@lru_cache(maxsize=1024)
def _title_case_non_ascii_letter(x: str) -> str:
    # Some letters, such as the Georgian ones used only in all caps text, have
    # no title case form other than their lower case form
    ans = lower(x)
    return ans if title_case(ans) == ans else title_case(x)


def title_case_first_letter(x: str) -> str:
    """
    The form of the single character x to use at the start of a capitalized word.
    This is not always the same as its upper case form.
    """
    # title_case() is much slower than upper() and they agree for ASCII
    return upper(x) if x.isascii() else _title_case_non_ascii_letter(x)


def capitalize(x: str) -> str:
    try:
        return title_case_first_letter(x[0]) + lower(x[1:])
    except IndexError, TypeError, AttributeError:
        return x


swapcase = swap_case = _icu.swap_case

find = make_two_arg_func(collator, 'find')
primary_find = make_two_arg_func(primary_collator, 'find')
primary_no_punc_find = make_two_arg_func(primary_collator_without_punctuation, 'find')
contains = make_two_arg_func(collator, 'contains')
primary_contains = make_two_arg_func(primary_collator, 'contains')
primary_no_punc_contains = make_two_arg_func(primary_collator_without_punctuation, 'contains')
_ascii_no_punc_tables: dict[str | None, dict[int, None] | None] = {}


def _build_ascii_no_punc_table() -> dict[int, None] | None:
    # Use the collator itself to find out which ASCII characters it ignores
    # and verify that for ASCII text it otherwise behaves as a simple case
    # insensitive comparison, which is not true for all locales, for example,
    # those with contractions such as ch or special casing such as Turkish i.
    try:
        if any(len(c) > 1 and c.isascii() for c in contractions()):
            return None
        func = primary_collator_without_punctuation().contains
        # NULL must be included, the collator treats it as ignorable
        chars = tuple(map(chr, range(128)))
        ignored = frozenset(c for c in chars if func('ab', f'a{c}b') and func('xy', f'x{c}y'))
        significant = tuple(c for c in chars if c not in ignored)
        for a in significant:
            if not func(a, a):
                return None
            for b in significant:
                if func(a, b) != (a.lower() == b.lower()):
                    return None
    except Exception:
        return None
    return {ord(c): None for c in ignored}


@lru_cache(maxsize=64)
def ascii_primary_no_punc_matcher(query: str) -> Callable[[str], bool] | None:
    """
    Return a function f(text) that gives the same result as
    primary_no_punc_contains(query, text) but is much faster. It must be
    called only with text for which text.isascii() is True. Returns None if no
    such function exists for this query and the current locale.
    """
    if not query.isascii():
        return None
    collator()  # sets _locale
    try:
        table = _ascii_no_punc_tables[_locale]
    except KeyError:
        table = _ascii_no_punc_tables[_locale] = _build_ascii_no_punc_table()
    if table is None:
        return None
    q = query.lower().translate(table)
    if not q:
        return None

    def matcher(text: str) -> bool:
        return q in text.lower().translate(table)

    return matcher


startswith = make_two_arg_func(collator, 'startswith')
primary_startswith = make_two_arg_func(primary_collator, 'startswith')
safe_chr = _icu.chr
ord_string = _icu.ord_string
word_prefix_find = _icu.word_prefix_find


def character_name(string: object) -> str | None:
    try:
        return _icu.character_name(str(string)) or None
    except TypeError, ValueError, KeyError:
        pass


def character_name_from_code(code: int) -> str:
    try:
        return _icu.character_name_from_code(code) or ''
    except TypeError, ValueError, KeyError:
        return ''


def normalize(text: object, mode: str = 'NFC') -> str:
    # This is very slightly slower than using unicodedata.normalize, so stick with
    # that unless you have very good reasons not too. Also, it's speed
    # decreases on wide python builds, where conversion to/from ICU's string
    # representation is slower.
    return _icu.normalize(_nmodes[mode], str(text))


def contractions(col: _icu.Collator | None = None) -> frozenset[str]:
    global _cmap
    col = col or collator()
    ans = _cmap.get(col)
    if ans is None:
        ans = col.contractions()
        ans = frozenset(filter(None, ans))
        _cmap[col] = ans
    return ans


def partition_by_first_letter[T](items: Iterable[T], reverse: bool = False, key: Callable[[T], str] = lambda x: x) -> OrderedDict[str, list[T]]:
    # Build a list of 'equal' first letters by noticing changes
    # in ICU's 'ordinal' for the first letter.
    from collections import OrderedDict

    items = sorted(items, key=lambda x: sort_key(key(x)), reverse=reverse)
    ans = OrderedDict()
    last_c, last_ordnum = ' ', 0
    for item in items:
        c = upper(key(item) or ' ')
        ordnum, ordlen = collation_order(c)
        if last_ordnum != ordnum:
            last_c = c[0:1]
            last_ordnum = ordnum
        try:
            ans[last_c].append(item)
        except KeyError:
            ans[last_c] = [item]
    return ans


# Return the number of unicode codepoints in a string
string_length = len

# Return the number of UTF-16 codepoints in a string
utf16_length = _icu.utf16_length


def remove_accents_icu(txt: str) -> str:
    t = getattr(remove_accents_icu, 'transliterator', None)
    if t is None:
        t = _icu.Transliterator(
            'remove_accents',
            '''\
:: NFD (NFC);
:: [:Nonspacing Mark:] Remove;
:: NFC (NFD);
''',
        )
        setattr(remove_accents_icu, 'transliterator', t)
    return t.transliterate(txt)


_remove_accents_pat = None


def remove_accents_regex(txt: str) -> str:
    global _remove_accents_pat
    import unicodedata

    if _remove_accents_pat is None:
        import regex

        _remove_accents_pat = regex.compile(r'\p{Mn}', flags=regex.UNICODE)
    return unicodedata.normalize('NFKC', _remove_accents_pat.sub('', unicodedata.normalize('NFKD', txt)))


remove_accents = remove_accents_regex  # more robust and faster


@overload
def visual_to_logical(text: str, want_map: Literal[False] = False) -> str: ...


@overload
def visual_to_logical(text: str, want_map: Literal[True]) -> tuple[str, tuple[int, ...]]: ...


def visual_to_logical(text: str, want_map: bool = False) -> str | tuple[str, tuple[int, ...]]:
    """
    Convert text that is in visual order, that is, in the order the glyphs are
    painted from left to right, into logical (storage) order, running the
    inverse of the Unicode bidirectional algorithm and mirroring characters
    such as brackets. Text in left-to-right scripts is returned unchanged.

    If want_map is True returns (text, index_map) where index_map[i] is the
    index in the input of the character at index i of the output, or -1 if
    there is no such character.
    """
    return _icu.bidi_reorder(text, True, want_map)


@overload
def logical_to_visual(text: str, want_map: Literal[False] = False) -> str: ...


@overload
def logical_to_visual(text: str, want_map: Literal[True]) -> tuple[str, tuple[int, ...]]: ...


def logical_to_visual(text: str, want_map: bool = False) -> str | tuple[str, tuple[int, ...]]:
    """
    Convert text from logical (storage) order into visual order, that is, the
    order in which the glyphs are painted from left to right. This is what a
    renderer does when displaying text. See visual_to_logical() for want_map.
    """
    return _icu.bidi_reorder(text, False, want_map)


################################################################################
if __name__ == '__main__':
    from calibre.utils.icu_test import run

    run(verbosity=4)
