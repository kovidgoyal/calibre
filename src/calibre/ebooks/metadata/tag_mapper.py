#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

from collections import deque
from typing import TYPE_CHECKING, Protocol
from unicodedata import normalize

from calibre.utils.icu import capitalize as icu_capitalize
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import upper as icu_upper
from polyglot.builtins import as_unicode

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence

type Rule = Mapping[str, str]
type Matcher = Callable[[str], bool]


class RegexPattern(Protocol):
    "The subset of the interface of compiled patterns from the regex module used here"

    def match(self, string: str, /) -> object: ...
    def sub(self, repl: str, string: str, /) -> str: ...


def compile_pat(pat: str) -> RegexPattern:
    import regex

    REGEX_FLAGS = regex.VERSION1 | regex.WORD | regex.FULLCASE | regex.IGNORECASE | regex.UNICODE
    return regex.compile(pat, flags=REGEX_FLAGS)


def nfc(x: str | bytes | None) -> str:
    return normalize('NFC', as_unicode(x or '', errors='replace'))


def matcher(rule: Rule, separator: str = ',') -> Matcher:
    mt = rule['match_type']
    if mt == 'one_of':
        if separator:
            tags = {icu_lower(nfc(x.strip())) for x in rule['query'].split(separator)}
            return tags.__contains__
        return icu_lower(nfc(rule['query'].strip())).__eq__

    if mt == 'not_one_of':
        if separator:
            tags = {icu_lower(nfc(x.strip())) for x in rule['query'].split(separator)}
            return lambda x: x not in tags
        return icu_lower(nfc(rule['query'].strip())).__ne__

    if mt == 'matches':
        pat = compile_pat(nfc(rule['query']))
        return lambda x: pat.match(x) is not None

    if mt == 'not_matches':
        pat = compile_pat(nfc(rule['query']))
        return lambda x: pat.match(x) is None

    if mt == 'has':
        s = icu_lower(nfc(rule['query']))
        return lambda x: s in x

    return lambda x: False


def apply_rules(tag: str, rules: Iterable[tuple[Rule, Matcher]], separator: str = ',') -> list[str]:
    ans: list[str] = []
    # Each pending tag is stored with the number of rule applications that
    # produced it, so that the limit guarding against recursive rules applies
    # to each chain of replacements separately. The total number of tags
    # processed is also limited to guard against rules that multiply tags.
    tags: deque[tuple[str, int]] = deque()
    tags.append((tag, 0))
    max_depth, maxiter = 20, 1000
    while tags and maxiter > 0:
        tag, depth = tags.popleft()
        if depth >= max_depth:
            ans.append(tag)
            continue
        # Match the normalized query without changing the spelling of a tag we keep.
        normalized = nfc(tag)
        ltag = icu_lower(normalized)
        maxiter -= 1
        for rule, matches in rules:
            # Regexes already ignore case. Match the same text used for substitution.
            if matches(normalized if rule['match_type'] in ('matches', 'not_matches') else ltag):
                ac = rule['action']
                if ac == 'remove':
                    break
                if ac == 'keep':
                    ans.append(tag)
                    break
                if ac == 'replace':
                    if rule['match_type'] == 'matches':
                        replaced = compile_pat(nfc(rule['query'])).sub(rule['replace'], normalized)
                        if replaced != normalized:
                            tag = replaced
                    else:
                        tag = rule['replace']
                    if separator and separator in tag:
                        replacement_tags: list[str] = []
                        self_added = False
                        for rtag in (x.strip() for x in tag.split(separator)):
                            if icu_lower(nfc(rtag)) == ltag:
                                if not self_added:
                                    ans.append(rtag)
                                    self_added = True
                            else:
                                replacement_tags.append(rtag)
                        tags.extendleft((x, depth + 1) for x in reversed(replacement_tags))
                    else:
                        if icu_lower(nfc(tag)) == ltag:
                            # Case change or self replacement
                            ans.append(tag)
                            break
                        tags.appendleft((tag, depth + 1))
                    break
                if ac == 'capitalize':
                    ans.append(icu_capitalize(tag))
                    break
                if ac == 'titlecase':
                    from calibre.utils.titlecase import titlecase

                    ans.append(titlecase(tag))
                    break
                if ac == 'lower':
                    ans.append(icu_lower(tag))
                    break
                if ac == 'upper':
                    ans.append(icu_upper(tag))
                    break
                if ac == 'split':
                    stags = list(filter(None, (x.strip() for x in normalized.split(nfc(rule['replace'])))))
                    if stags:
                        if stags[0] == normalized:
                            ans.append(tag)
                        else:
                            tags.extendleft((x, depth + 1) for x in reversed(stags))
                    break
        else:  # no rule matched, default keep
            ans.append(tag)

    ans.extend(t for t, d in tags)
    return ans


def uniq(vals: Sequence[str] | None, kmap: Callable[[str], Hashable] = icu_lower) -> list[str]:
    """Remove all duplicates from vals, while preserving order. kmap must be a
    callable that returns a hashable value for every item in vals"""
    vals = vals or ()
    lvals = (kmap(x) for x in vals)
    seen: set[Hashable] = set()
    seen_add = seen.add
    return [x for x, k in zip(vals, lvals) if k not in seen and not seen_add(k)]  # ty: ignore[redundant-condition]


def map_tags(tags: Iterable[str] | None, rules: Collection[Rule] = (), separator: str = ',') -> list[str]:
    if not tags:
        return []
    if not rules:
        return list(tags)
    compiled_rules = [(r, matcher(r, separator)) for r in rules]
    ans: list[str] = []
    for t in tags:
        ans.extend(apply_rules(t, compiled_rules, separator))
    return uniq(list(filter(None, ans)), lambda x: icu_lower(nfc(x)))


def find_tests() -> unittest.TestSuite:
    import unittest

    class TestTagMapper(unittest.TestCase):
        def test_tag_mapper_normalization(self) -> None:
            decomposed = 'Cafe\u0301'
            for kind in ('one_of', 'has', 'matches'):
                with self.subTest(kind=kind):
                    rule = {'action': 'replace', 'match_type': kind, 'query': 'Café', 'replace': 'Coffee'}
                    self.assertEqual(map_tags([decomposed], [rule]), ['Coffee'])
            for kind in ('not_one_of', 'not_matches'):
                with self.subTest(kind=kind):
                    rule = {'action': 'remove', 'match_type': kind, 'query': 'Café'}
                    self.assertEqual(map_tags([decomposed, 'Tea'], [rule]), [decomposed])
            # Matching and substitution must use the same spelling of the pattern.
            rule = {'action': 'replace', 'match_type': 'matches', 'query': '^' + decomposed + ' (.+)', 'replace': r'Bar \1'}
            self.assertEqual(map_tags(['Café Noir'], [rule], separator=''), ['Bar Noir'])
            # Lowercasing a dotted capital I can turn it into two code points.
            city = 'I\u0307stanbul'
            self.assertEqual(map_tags([city], [{'action': 'remove', 'match_type': 'not_matches', 'query': '^İstanbul$'}]), [city])
            rule = {'action': 'replace', 'match_type': 'matches', 'query': '^İstanbul$', 'replace': 'City'}
            self.assertEqual(map_tags([city], [rule]), ['City'])
            # Equivalent spellings are duplicates, the first one is kept
            self.assertEqual(map_tags([decomposed, 'café'], [{'action': 'remove', 'match_type': 'one_of', 'query': 'Tea'}]), [decomposed])
            # Splitting finds the separator in either spelling
            for tag, sep in (('ae\u0301b', 'é'), ('aéb', 'e\u0301')):
                rule = {'action': 'split', 'match_type': 'has', 'query': sep, 'replace': sep}
                self.assertEqual(map_tags([tag], [rule]), ['a', 'b'])
            # A regex replacement that changes nothing keeps the spelling of the tag
            rule = {'action': 'replace', 'match_type': 'matches', 'query': '(.+)', 'replace': r'\1'}
            self.assertEqual(map_tags([decomposed], [rule], separator=''), [decomposed])

        def test_tag_mapper(self) -> None:

            def rule(action: str, query: str, replace: str | None = None, match_type: str = 'one_of') -> dict[str, str]:
                ans = {'action': action, 'query': query, 'match_type': match_type}
                if replace is not None:
                    ans['replace'] = replace
                return ans

            def run(rules: dict[str, str] | list[dict[str, str]], tags: str | list[str], expected: str | list[str], sep: str = ',') -> None:
                if isinstance(rules, dict):
                    rules = [rules]
                if isinstance(tags, str):
                    tags = [x.strip() for x in tags.split(sep)] if sep else [tags]
                if isinstance(expected, str):
                    expected = [x.strip() for x in expected.split(sep)] if sep else [expected]
                ans = map_tags(tags, rules, sep)
                self.assertEqual(ans, expected)

            run(rule('capitalize', 't1,t2'), 't1,x1', 'T1,x1')
            run(rule('capitalize', 'თბილისი'), 'ᲗᲑᲘᲚᲘᲡᲘ,x1', 'თბილისი,x1')
            run(rule('titlecase', 'some tag'), 'some tag,x1', 'Some Tag,x1')
            run(rule('upper', 'ta,t2'), 'ta,x1', 'TA,x1')
            run(rule('lower', 'ta,x1'), 'TA,X1', 'ta,x1')
            run(rule('replace', 't1', 't2'), 't1,x1', 't2,x1')
            run(rule('replace', '(.)1', r'\g<1>2', 'matches'), 't1,x1', 't2,x2')
            run(rule('replace', '(.)1', r'\g<1>2,3', 'matches'), 't1,x1', 't2,3,x2')
            run(rule('replace', 't1', 't2, t3'), 't1,x1', 't2,t3,x1')
            run([rule('replace', 't1', 't2,t3'), rule('remove', 't2')], 't1,x1', 't3,x1')
            run(rule('replace', 't1', 't1'), 't1,x1', 't1,x1')
            run([rule('replace', 't1', 't2'), rule('replace', 't2', 't1')], 't1,t2', 't1,t2')
            run(rule('replace', 'a', 'A'), 'a,b', 'A,b')
            run(rule('replace', 'a,b', 'A,B'), 'a,b', 'A,B')
            run(rule('replace', 'L', 'T', 'has'), 'L', 'T')
            run(rule('replace', '^Blue$', 'Other', 'not_matches'), 'Blue,Yellow', 'Blue,Other')
            run(rule('replace', 'Blue', 'Other', 'not_matches'), 'Light Blue', 'Other')
            run(rule('split', '/', '/', 'has'), 'a/b/c,d', 'a,b,c,d')
            run(rule('split', '/', '/', 'has'), '/,d', 'd')
            run(rule('split', '/', '/', 'has'), '/a/', 'a')
            run(rule('split', 'a,b', '/'), 'a,b', 'a,b')
            run(rule('split', 'a b', ' ', 'has'), 'a b', 'a,b')
            stags = list('abcdefghijklmnopqrs')
            split_remove = [rule('split', '/', '/', 'has'), rule('remove', 'obsolete')]
            for t in (stags[:-1] + ['obsolete'], stags + ['obsolete'], ['obsolete'] + stags):
                run(split_remove, '/'.join(t), ','.join(x for x in t if x != 'obsolete'))
            run(rule('replace', '(.+)', r'\g<1>x', 'matches'), 'a', 'a' + 'x' * 20)
            run(rule('upper', 'a, b, c'), 'a, b, c', 'A, B, C', sep='')
            run(rule('remove', 'a;b', match_type='not_one_of'), 'a;b;c', 'a;b', sep=';')
            run(rule('replace', 'a', 'b; c'), 'a;d', 'b;c;d', sep=';')

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestTagMapper)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
