#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid at kovidgoyal.net>

import json
import re
from textwrap import dedent
from typing import TYPE_CHECKING

from calibre.utils.localization import _
from polyglot.binary import as_hex_unicode, from_hex_bytes

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterator

    from calibre.library.field_metadata import FieldMetadata

    #: A condition is (column, action, value)
    type Condition = tuple[str, str, str]

color_row_key = '*row'


def template_string(val: str) -> str:
    """
    Return an expression for the string val in the template language, whose
    string constants have no escapes, so they cannot contain the quote they are
    in or end with a backslash.
    """
    if not val.endswith('\\'):
        for q in '"\'':
            if q not in val:
                return q + val + q
    parts = ("'\"'" if x == '"' else "character('backslash')" if x == '\\' else f'"{x}"' for x in re.split(r'(["\\])', val) if x)
    return f'strcat({", ".join(parts)})'


class Rule:  # {{{
    SIGNATURE = '# BasicColorRule():'

    INVALID_CONDITION = _('INVALID CONDITION')

    def __init__(self, fm: FieldMetadata, color: str | None = None) -> None:
        self.color = color
        self.fm = fm
        self.conditions: list[Condition] = []

    def add_condition(self, col: str, action: str, val: str) -> None:
        if col not in self.fm:
            raise ValueError(f'{col!r} is not a valid column name')
        v = self.validate_condition(col, action, val)
        if v:
            raise ValueError(v)
        if self.apply_condition((col, action, val)) is None:
            action = self.INVALID_CONDITION
        self.conditions.append((col, action, val))

    def validate_condition(self, col: str, action: str, val: str) -> str | None:
        m = self.fm[col]
        dt = m['datatype']
        if dt in ('int', 'float', 'rating') and action in ('lt', 'eq', 'gt'):
            try:
                int(val) if dt == 'int' else float(val)
            except Exception:
                return f'{val!r} is not a valid numerical value'

        if dt in ('comments', 'series', 'text', 'enumeration') and 'pattern' in action:
            try:
                re.compile(val)
            except Exception:
                return f'{val!r} is not a valid regular expression'

    @property
    def signature(self) -> str:
        args = (self.color, self.conditions)
        sig = json.dumps(args, ensure_ascii=False)
        return self.SIGNATURE + as_hex_unicode(sig)

    @property
    def template(self) -> str | None:
        if not self.color or not self.conditions:
            return None
        conditions = [x for x in map(self.apply_condition, self.conditions) if x is not None]
        conditions = (',\n' + ' ' * 9).join(conditions)
        if len(self.conditions) > 1:
            return dedent('''\
                    program:
                    {sig}
                    test(and(
                             {conditions}
                        ), {color}, '');
                    ''').format(sig=self.signature, conditions=conditions, color=template_string(self.color))
        else:
            return dedent('''\
                    program:
                    {sig}
                    test({conditions}, {color}, '');
                    ''').format(sig=self.signature, conditions=conditions, color=template_string(self.color))

    def apply_condition(self, condition: Condition) -> str | None:
        col, action, val = condition
        m = self.fm[col]
        dt = m['datatype']

        if col == 'ondevice':
            return self.ondevice_condition(col, action, val)

        if col == 'identifiers':
            return self.identifiers_condition(col, action, val)

        if dt == 'bool':
            return self.bool_condition(col, action, val)

        if dt in ('int', 'float'):
            return self.number_condition(col, action, val)

        if dt == 'rating':
            return self.rating_condition(col, action, val)

        if dt == 'datetime':
            return self.date_condition(col, action, val)

        if dt in ('comments', 'series', 'text', 'enumeration', 'composite'):
            ism = m.get('is_multiple', False)
            if ism:
                return self.multiple_condition(col, action, val, ism['ui_to_list'])
            return self.text_condition(col, action, val)

    def identifiers_condition(self, col: str, action: str, val: str) -> str:
        if action == 'has id':
            return f"identifier_in_list(field('identifiers'), {template_string(val)}, '1', '')"
        return f"identifier_in_list(field('identifiers'), {template_string(val)}, '', '1')"

    def ondevice_condition(self, col: str, action: str, val: str) -> str | None:
        if action == 'is set':
            return 'ondevice()'
        if action == 'is not set':
            return '!ondevice()'

    def bool_condition(self, col: str, action: str, val: str) -> str:
        test = {
            'is true': '0, 0, 1',
            'is not true': '1, 1, 0',
            'is false': '0, 1, 0',
            'is not false': '1, 0, 1',
            'is undefined': '1, 0, 0',
            'is defined': '0, 1, 1',
        }[action]
        return f"check_yes_no('{col}', {test})"

    def number_condition(self, col: str, action: str, val: str) -> str:
        if action == 'is set':
            return f'${col}'
        if action == 'is not set':
            return f'!${col}'
        lt, eq, gt = {'eq': ('', '1', ''), 'lt': ('1', '', ''), 'gt': ('', '', '1')}[action]
        if col == 'size':
            return f"cmp(booksize(), {val}, '{lt}', '{eq}', '{gt}')"
        else:
            return f"cmp(raw_field('{col}', 0), {val}, '{lt}', '{eq}', '{gt}')"

    def rating_condition(self, col: str, action: str, val: str) -> str:
        if action == 'is set':
            return f'${col}'
        if action == 'is not set':
            return f'!${col}'
        lt, eq, gt = {'eq': ('', '1', ''), 'lt': ('1', '', ''), 'gt': ('', '', '1')}[action]
        return f"cmp(field('{col}'), {val}, '{lt}', '{eq}', '{gt}')"

    def date_condition(self, col: str, action: str, val: str) -> str:
        if action == 'count_days':
            return (
                f"test(field('{col}'), cmp({val}, "
                "days_between(format_date(today(), 'yyyy-MM-dd'),"
                f"format_date(raw_field('{col}'), 'yyyy-MM-dd')), '', '1', '1'), '')"
            )
        if action == 'older count days':
            return (
                f"test(field('{col}'), cmp({val}, "
                "days_between(format_date(today(), 'yyyy-MM-dd'),"
                f"format_date(raw_field('{col}'), 'yyyy-MM-dd')), '1', '', ''), '')"
            )
        if action == 'older future days':
            return (
                f"test(field('{col}'), cmp({val}, "
                f"days_between(format_date(raw_field('{col}'), 'yyyy-MM-dd'), "
                "format_date(today(), 'yyyy-MM-dd')), '', '1', '1'), '')"
            )
        if action == 'newer future days':
            return (
                f"test(field('{col}'), cmp({val}, "
                f"days_between(format_date(raw_field('{col}'), 'yyyy-MM-dd'), "
                "format_date(today(), 'yyyy-MM-dd')), '1', '', ''), '')"
            )
        if action == 'is set':
            return f'${col}'
        if action == 'is not set':
            return f'!${col}'
        if action == 'is today':
            return f"substr(format_date(raw_field('{col}'), 'iso'), 0, 10) == substr(today(), 0, 10)"
        lt, eq, gt = {'eq': ('', '1', ''), 'lt': ('1', '', ''), 'gt': ('', '', '1')}[action]
        return f"strcmp(format_date(raw_field('{col}'), 'yyyy-MM-dd'), '{val}', '{lt}', '{eq}', '{gt}')"

    def multiple_condition(self, col: str, action: str, val: str, sep: str | None) -> str | None:
        if not sep or sep == '|':
            sep = ','
        if action == 'is set':
            return f'${col}'
        if action == 'is not set':
            return f'!${col}'
        if action == 'has':
            return f"str_in_list(field('{col}'), '{sep}', {template_string(val)}, '1', '')"
        if action == 'does not have':
            return f"str_in_list(field('{col}'), '{sep}', {template_string(val)}, '', '1')"
        if action == 'has pattern':
            return f"in_list(field('{col}'), '{sep}', {template_string(val)}, '1', '')"
        if action == 'does not have pattern':
            return f"in_list(field('{col}'), '{sep}', {template_string(val)}, '', '1')"

    def text_condition(self, col: str, action: str, val: str) -> str | None:
        if action == 'is set':
            return f'${col}'
        if action == 'is not set':
            return f'!${col}'
        if action == 'is':
            return f"strcmp(field('{col}'), {template_string(val)}, '', '1', '')"
        if action == 'is not':
            return f"strcmp(field('{col}'), {template_string(val)}, '1', '', '1')"
        if action == 'matches pattern':
            return f"contains(field('{col}'), {template_string(val)}, '1', '')"
        if action == 'does not match pattern':
            return f"contains(field('{col}'), {template_string(val)}, '', '1')"
        if action == 'contains':
            return f"contains(field('{col}'), {template_string(re.escape(val))}, '1', '')"
        if action == 'does not contain':
            return f"contains(field('{col}'), {template_string(re.escape(val))}, '', '1')"


# }}}


def rule_from_template(fm: FieldMetadata, template: str) -> Rule | str:
    ok_lines = []
    for line in template.splitlines():
        if line.startswith(Rule.SIGNATURE):
            raw = line[len(Rule.SIGNATURE) :].strip()
            try:
                color, conditions = json.loads(from_hex_bytes(raw))
            except Exception:
                continue
            r = Rule(fm)
            r.color = color
            for c in conditions:
                try:
                    r.add_condition(*c)
                except Exception:
                    continue
            if r.color and r.conditions:
                return r
        else:
            ok_lines.append(line)
    return '\n'.join(ok_lines)


def conditionable_columns(fm: FieldMetadata) -> Iterator[str]:
    for key in fm:
        m = fm[key]
        dt = m['datatype']
        if m.get('name', False) and dt in (
            'bool',
            'int',
            'float',
            'rating',
            'series',
            'comments',
            'text',
            'enumeration',
            'datetime',
            'composite',
        ):
            if key == 'sort':
                yield 'title_sort'
            else:
                yield key


def displayable_columns(fm: FieldMetadata) -> Iterator[str]:
    yield color_row_key
    for key in fm.displayable_field_keys():
        if key not in (
            'sort',
            'author_sort',
            'comments',
            'identifiers',
        ):
            yield key


def migrate_old_rule(fm: FieldMetadata, template: str) -> list[str | None]:
    if template.startswith('program:\n#tag wizard'):
        rules = []
        for line in template.splitlines():
            if line.startswith('#') and ':|:' in line:
                value, color = line[1:].split(':|:')
                r = Rule(fm, color=color)
                r.add_condition('tags', 'has', value)
                rules.append(r.template)
        return rules
    return [template]


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.metadata.book.formatter import SafeFormat
    from calibre.library.field_metadata import FieldMetadata

    class Test(unittest.TestCase):
        def test_rule_values_with_quotes(self) -> None:
            fm = FieldMetadata()

            def apply(color: str, col: str, action: str, val: str, **fields: object) -> str:
                r = Rule(fm, color)
                r.add_condition(col, action, val)
                mi = Metadata(str(fields.pop('title', 'x')), ['A'])
                for k, v in fields.items():
                    setattr(mi, k, v)
                template = r.template
                assert template is not None
                return SafeFormat().safe_format(template, mi, 'ERROR', mi)

            for val in ('The "Best" Book', "It's \"Best\"", 'C:\\', 'A\\"B', '"\'\\'):
                for action in ('is', 'contains'):
                    self.assertEqual(apply('red', 'title', action, val, title=val), 'red', (action, val))
                self.assertEqual(apply('red', 'title', 'is not', val, title=val), '', val)
                self.assertEqual(apply('red', 'tags', 'has', val, tags=[val, 'x']), 'red', val)
            self.assertEqual(apply('red', 'title', 'matches pattern', '^"B', title='"Best"'), 'red')
            self.assertEqual(apply('red', 'tags', 'has pattern', '^"B', tags=['"Best"']), 'red')
            self.assertEqual(apply("it's.png", 'title', 'is set', '', title='T'), "it's.png")
            self.assertEqual(apply('red', 'identifiers', 'has id', "x'y", identifiers={"x'y": '1'}), 'red')

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
