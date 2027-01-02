#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import re
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from kgcss import (
    DeclarationBlock,
    FontFaceRule,
    GroupingRule,
    Property,
    RuleContainer,
    RuleType,
    Select,
    SelectorError,
    StyleRule,
    Stylesheet,
    is_color,
    parse_value,
    serialize_string,
)
from kgcss.cssom.values import Separator
from kgcss.selectors import AttributeSelector
from lxml import etree

from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES, SVG_MIME, XHTML
from calibre.ebooks.oeb.normalize_css import normalize_filter_css, normalize_shorthand
from calibre.ebooks.oeb.polish.pretty import pretty_script_or_style, pretty_xml_tree, serialize
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import numeric_sort_key
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Collection, Hashable, Iterable, Iterator, Mapping

    from kgcss import Rule, RuleList, Selector
    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.utils.logging import Log

type SheetTransform = Callable[[Stylesheet], bool]
type StyleTransform = Callable[[DeclarationBlock], bool]


class SelectorStatus:
    any_used: bool = False
    any_unused: bool = False


def delete_rule(rule: Rule) -> None:
    "Remove a rule from the sheet or rule that contains it"
    parent = rule.parent_rule
    if isinstance(parent, RuleContainer):
        parent.delete_rule(rule)
    elif (sheet := rule.parent_style_sheet) is not None:
        sheet.delete_rule(rule)


def rule_lists(sheet: Stylesheet) -> Iterator[RuleList]:
    "The list of top level rules of sheet and the lists of rules of the grouping rules in it, such as @media, at any depth"
    yield sheet.rules
    for rule in sheet.iter_rules():
        if isinstance(rule, GroupingRule):
            yield rule.rules


#: Whether selectors match something, selectors that were never checked are
#: not in it
type UsedSelectors = dict[Selector, bool]


def mark_used_selectors(rules: Iterable[StyleRule], log: Log, select: Select[_Element], used: UsedSelectors) -> SelectorStatus:
    ans = SelectorStatus()
    for rule in rules:
        for selector in rule.selectors:
            if used.get(selector, False):
                ans.any_used = True
                continue
            try:
                if select.has_matches(selector):
                    used[selector] = True
                    ans.any_used = True
                else:
                    ans.any_unused = True
                    used[selector] = False
            except SelectorError:
                # Cannot parse/execute this selector, be safe and assume it
                # matches something
                used[selector] = True
                ans.any_used = True
    return ans


def get_imported_sheets(
    name: str, container: Container, sheets: Mapping[str, Stylesheet], recursion_level: int = 10, sheet: Stylesheet | None = None
) -> set[str]:
    ans: set[str] = set()
    if sheet is None:  # a stylesheet with no rules is falsy
        sheet = sheets[name]
    for rule in sheet.rules.of_type(RuleType.IMPORT):
        if rule.href:
            iname = container.href_to_name(rule.href, name)
            if iname is not None and iname in sheets:
                ans.add(iname)
    if recursion_level > 0:
        for imported_sheet in tuple(ans):
            ans |= get_imported_sheets(imported_sheet, container, sheets, recursion_level=recursion_level - 1)
    ans.discard(name)
    return ans


def all_declarations(style: DeclarationBlock) -> list[Property]:
    """All the declarations in style, in source order. Unlike iterating over style,
    includes overridden ones, which are used as fallbacks by renderers that do
    not support the overriding value."""
    return [x for x in style.items if isinstance(x, Property)]


def merge_declarations(first: DeclarationBlock, second: DeclarationBlock) -> None:
    replaced: set[str] = set()
    for winner in second:
        existing = first.get_property(winner.name)
        # An earlier !important declaration wins over a later normal one
        if existing is None or not existing.priority or winner.priority:
            replaced.add(winner.name)
    for name in replaced:
        first.remove(name)
    # Appended so that they are placed after any shorthand properties in first
    # that they would otherwise be overridden by
    for prop in all_declarations(second):
        if prop.name in replaced:
            first.items.append(prop.copy())


#: Rules that do not contain style declarations, and so cannot change the cascade
NON_CASCADING_RULE_TYPES = frozenset((RuleType.FONT_FACE, RuleType.PAGE, RuleType.CHARSET, RuleType.NAMESPACE, RuleType.IMPORT, RuleType.COMMENT))
VENDOR_PREFIX_PAT = re.compile(r'^-[a-z]+-')
#: Properties that can set the same values as properties whose names start
#: differently, mapped to all the families they belong to. Other properties
#: belong to the family named by the first part of their name.
PROPERTY_FAMILIES: dict[str, tuple[str, ...]] = {
    'font': ('font', 'line'),  # sets line-height
    **dict.fromkeys(('top', 'right', 'bottom', 'left'), ('inset',)),
    **dict.fromkeys(('gap', 'row-gap', 'column-gap', 'grid-gap', 'grid-row-gap', 'grid-column-gap'), ('gap',)),
    'grid': ('grid', 'gap'),
    'columns': ('column',),
    **dict.fromkeys(('place-content', 'place-items', 'place-self'), ('align', 'justify')),
    'white-space': ('white', 'text'),  # sets text-wrap
    # Legacy names
    **dict.fromkeys(('page-break-before', 'page-break-after', 'page-break-inside'), ('break',)),
    'word-wrap': ('overflow',),  # overflow-wrap
    # Physical and logical sizes
    **{f'{p}{d}': ('size',) for p in ('', 'min-', 'max-') for d in ('width', 'height', 'inline-size', 'block-size')},
}


def families_of_property(name: str) -> tuple[str, ...]:
    name = name.lower()
    if name.startswith('--'):
        return (name,)
    name = VENDOR_PREFIX_PAT.sub('', name)
    return PROPERTY_FAMILIES.get(name) or (name.partition('-')[0],)


def property_families(style: DeclarationBlock) -> set[str]:
    """The families of the properties in style, used to check if two
    declarations could conflict. Shorthand and longhand properties, such as
    font and font-weight, and vendor prefixed properties are in the same family."""
    return {family for prop in style for family in families_of_property(prop.name)}


def can_move_across(rules: Iterable[Rule], families: set[str]) -> bool:
    """Whether declarations with the specified property families can be moved
    across rules, without changing the result of the cascade"""
    for rule in rules:
        if isinstance(rule, StyleRule) and not rule.rules:
            others = property_families(rule.style)
            # The all shorthand conflicts with every other property
            if families & others or (families and others and 'all' in families | others):
                return False
        elif rule.type not in NON_CASCADING_RULE_TYPES:
            return False
    return True


def merge_rules(sheet: Stylesheet, key_for_rule: Callable[[StyleRule], Hashable], merge: Callable[[StyleRule, StyleRule], None]) -> tuple[int, int]:
    """Merge rules having the same key into the first such rule, in the same
    list of rules. Rules are merged only when the cascade order is preserved,
    that is, when no rule in between could conflict with the moved declarations.
    Returns the number of rules removed and the number of rules they were merged into."""
    num_removed = 0
    targets_merged_into: set[int] = set()
    for rules in rule_lists(sheet):
        items = list(rules)
        removed: set[int] = set()
        targets: dict[Hashable, int] = {}
        for idx, rule in enumerate(items):
            # Merging does not move nested rules
            if not isinstance(rule, StyleRule) or rule.rules:
                continue
            key = key_for_rule(rule)
            t = targets.get(key)
            if t is not None and can_move_across((items[i] for i in range(t + 1, idx) if i not in removed), property_families(rule.style)):
                target = items[t]
                assert isinstance(target, StyleRule)
                merge(target, rule)
                rules.remove(rule)
                removed.add(idx)
                num_removed += 1
                targets_merged_into.add(id(target))
            else:
                targets[key] = idx
    return num_removed, len(targets_merged_into)


def merge_identical_selectors(sheet: Stylesheet) -> int:
    "Merge rules that have identical selectors, in the same list of rules, when that does not change the cascade"
    return merge_rules(sheet, lambda rule: rule.selector_text, lambda first, second: merge_declarations(first.style, second.style))[0]


def merge_identical_properties(sheet: Stylesheet) -> int:
    "Merge rules having identical properties, in the same list of rules, when that does not change the cascade"

    def declaration_key(rule: StyleRule) -> tuple[tuple[str, str, str], ...]:
        # A shorthand can override an earlier longhand, so declaration order matters.
        return tuple((prop.name, prop.value_to_css(), prop.priority) for prop in all_declarations(rule.style))

    def merge(first: StyleRule, second: StyleRule) -> None:
        selectors = first.selectors
        seen = {s.text for s in selectors}
        for s in second.selectors:
            if s.text not in seen:
                seen.add(s.text)
                selectors.append(s)

    num_removed, num_targets = merge_rules(sheet, declaration_key, merge)
    return num_removed + num_targets


def remove_unused_selectors_and_rules(rules: Iterable[StyleRule], removal_stats: dict[str, int], used: UsedSelectors) -> SelectorStatus:
    ans = SelectorStatus()
    for r in rules:
        removals: list[int] = []
        for i, sel in enumerate(r.selectors):
            if used.get(sel, True):
                ans.any_used = True
            else:
                removals.append(i)
        if removals:
            ans.any_unused = True
            if len(removals) == len(r.selectors):
                delete_rule(r)
                removal_stats['rules'] += 1
            else:
                removal_stats['selectors'] += len(removals)
                for i in reversed(removals):
                    del r.selectors[i]
    return ans


def remove_unused_css(
    container: Container,
    report: Callable[[str], object] | None = None,
    remove_unused_classes: bool = False,
    merge_rules: bool = False,
    merge_rules_with_identical_properties: bool = False,
    remove_unreferenced_sheets: bool = False,
) -> bool:
    """
    Remove all unused CSS rules from the book. An unused CSS rule is one that does not match any actual content.

    :param report: An optional callable that takes a single argument. It is called with information about the operations being performed.
    :param remove_unused_classes: If True, class attributes in the HTML that do not match any CSS rules are also removed.
    :param merge_rules: If True, rules with identical selectors are merged.
    :param merge_rules_with_identical_properties: If True, rules with identical properties are merged.
    :param remove_unreferenced_sheets: If True, stylesheets that are not referenced by any content are removed
    """
    report = report or (lambda x: x)

    def safe_parse(name: str) -> Stylesheet | None:
        try:
            return container.parsed_stylesheet(name)
        except TypeError:
            return None

    maybe_sheets = {name: safe_parse(name) for name, mt in container.mime_map.items() if mt in OEB_STYLES}
    sheets = {k: v for k, v in maybe_sheets.items() if v is not None}
    num_merged = num_rules_merged = 0
    if merge_rules:
        for name, sheet in sheets.items():
            num = merge_identical_selectors(sheet)
            if num:
                container.dirty(name)
                num_merged += num
    if merge_rules_with_identical_properties:
        for name, sheet in sheets.items():
            num = merge_identical_properties(sheet)
            if num:
                container.dirty(name)
                num_rules_merged += num
    import_map = {name: get_imported_sheets(name, container, sheets) for name in sheets}
    unreferenced_sheets = set(sheets)
    style_rules = {name: tuple(sheet.iter_rules(RuleType.STYLE)) for name, sheet in sheets.items()}

    removal_stats = {'rules': 0, 'selectors': 0}
    used: UsedSelectors = {}
    num_of_removed_classes = 0
    # The class names from embedded stylesheets and the names of the
    # stylesheets used by each HTML file, to remove unused classes once
    # unused rules have been removed from all stylesheets
    class_usage: list[tuple[str, _Element, set[str], set[str]]] = []

    for name, mt in container.mime_map.items():
        # SVG images can use stylesheets via their <style> elements
        is_svg = mt == SVG_MIME
        if is_svg:
            if (svg_root := container.parsed_svg(name)) is None:
                continue
            root = svg_root
        elif mt in OEB_DOCS:
            root = container.parsed(name)
        else:
            continue
        assert isinstance(root, etree._Element)
        # quirks_mode matches ids and classes case-insensitively, as the
        # selector engine used before kgcss did
        select = Select(root, ignore_inappropriate_pseudo_classes=True, quirks_mode=True)
        used_classes: set[str] = set()
        used_sheets: set[str] = set()
        for style in root.xpath('//*[local-name()="style"]'):
            if style.get('type', 'text/css') == 'text/css' and style.text:
                sheet = container.parse_stylesheet(style.text)
                changed = False
                if merge_rules:
                    num = merge_identical_selectors(sheet)
                    if num:
                        num_merged += num
                        changed = True
                if merge_rules_with_identical_properties:
                    num = merge_identical_properties(sheet)
                    if num:
                        num_rules_merged += num
                        changed = True
                imports = get_imported_sheets(name, container, sheets, sheet=sheet)
                for imported_sheet in imports:
                    unreferenced_sheets.discard(imported_sheet)
                    mark_used_selectors(style_rules[imported_sheet], container.log, select, used)
                    used_sheets.add(imported_sheet)
                rules = tuple(sheet.iter_rules(RuleType.STYLE))
                if mark_used_selectors(rules, container.log, select, used).any_unused:
                    remove_unused_selectors_and_rules(rules, removal_stats, used)
                    changed = True
                if remove_unused_classes:
                    used_classes |= {icu_lower(x) for x in classes_in_sheet(sheet)}
                if changed:
                    style.text = container.stylesheet_text(sheet)
                    pretty_script_or_style(container, style)
                    container.dirty(name)

        for link in root.xpath('//*[local-name()="link" and @href]'):
            sname = container.href_to_name(link.get('href'), name)
            if sname not in sheets:
                continue
            mark_used_selectors(style_rules[sname], container.log, select, used)
            used_sheets.add(sname)
            unreferenced_sheets.discard(sname)

            for iname in import_map[sname]:
                unreferenced_sheets.discard(iname)
                mark_used_selectors(style_rules[iname], container.log, select, used)
                used_sheets.add(iname)

        if remove_unused_classes and not is_svg:
            class_usage.append((name, root, used_classes, used_sheets))

    for name, sheet in sheets.items():
        if name in unreferenced_sheets:
            continue
        q = remove_unused_selectors_and_rules(style_rules[name], removal_stats, used)
        if q.any_unused:
            container.dirty(name)

    if class_usage:
        class_map = {name: {icu_lower(x) for x in classes_in_sheet(sheet)} for name, sheet in sheets.items()}
        for name, root, used_classes, used_sheets in class_usage:
            for sname in used_sheets:
                used_classes |= class_map[sname]
            if ALL_CLASSES in used_classes:
                continue
            for elem in root.xpath('//*[@class]'):
                original_classes: list[str] = elem.get('class', '').split()
                classes: list[str] = []
                for x in original_classes:
                    if icu_lower(x) in used_classes:
                        classes.append(x)
                if len(classes) != len(original_classes):
                    if classes:
                        elem.set('class', ' '.join(classes))
                    else:
                        del elem.attrib['class']
                    num_of_removed_classes += len(original_classes) - len(classes)
                    container.dirty(name)
    num_sheets_removed = 0
    if remove_unreferenced_sheets and unreferenced_sheets:
        num_sheets_removed += len(unreferenced_sheets)
        for uname in unreferenced_sheets:
            container.remove_item(uname)

    num_changes = num_merged + num_of_removed_classes + num_rules_merged + removal_stats['rules'] + removal_stats['selectors'] + num_sheets_removed
    if num_changes > 0:
        if removal_stats['rules']:
            report(ngettext('Removed one unused CSS style rule', 'Removed {} unused CSS style rules', removal_stats['rules']).format(removal_stats['rules']))
        if removal_stats['selectors']:
            report(
                ngettext('Removed one unused CSS selector', 'Removed {} unused CSS selectors', removal_stats['selectors']).format(removal_stats['selectors'])
            )
        if num_of_removed_classes > 0:
            report(
                ngettext(
                    'Removed one unused class from the HTML',
                    'Removed {} unused classes from the HTML',
                    num_of_removed_classes,
                ).format(num_of_removed_classes)
            )
        if num_merged > 0:
            report(
                ngettext(
                    'Merged one CSS style rule with identical selectors',
                    'Merged {} CSS style rules with identical selectors',
                    num_merged,
                ).format(num_merged)
            )
        if num_rules_merged > 0:
            report(
                ngettext(
                    'Merged one CSS style rule with identical properties',
                    'Merged {} CSS style rules with identical properties',
                    num_rules_merged,
                ).format(num_rules_merged)
            )
        if num_sheets_removed:
            report(ngettext('Removed one unreferenced stylesheet', 'Removed {} unreferenced stylesheets', num_sheets_removed).format(num_sheets_removed))
    if not removal_stats['rules']:
        report(_('No unused CSS style rules found'))
    if not removal_stats['selectors']:
        report(_('No unused CSS selectors found'))
    if remove_unused_classes and num_of_removed_classes == 0:
        report(_('No unused class attributes found'))
    if merge_rules and num_merged == 0:
        report(_('No style rules that could be merged found'))
    if remove_unreferenced_sheets and num_sheets_removed == 0:
        report(_('No unused stylesheets found'))
    return num_changes > 0


def remove_color_from_background(value: str) -> str | None:
    """
    Return the value of the background shorthand with the color removed or None
    if it does not specify a color. The color can only be in the final layer.
    """
    items = parse_value(value).items
    start = 0
    for i, c in enumerate(items):
        if isinstance(c, Separator) and c.css_text == ',':
            start = i + 1
    color_indices = {i for i in range(start, len(items)) if is_color(items[i])}
    if not color_indices:
        return None
    parts: list[str] = []
    for i, c in enumerate(items):
        if i in color_indices:
            continue
        if isinstance(c, Separator) and c.css_text == ',' and parts:
            parts[-1] += ','
        else:
            parts.append(c.css_text)
    return ' '.join(parts)


def filter_declaration(style: DeclarationBlock, properties: set[str] | frozenset[str] = frozenset()) -> bool:
    changed = False
    for prop in properties:
        if style.remove(prop) != '':
            changed = True
    if 'background-color' in properties and 'background' not in properties:
        for prop in tuple(style):
            if prop.name.lower() == 'background':
                nval = remove_color_from_background(prop.value_to_css())
                if nval is not None:
                    changed = True
                    if nval:
                        style.set(prop.name, nval, prop.priority)
                    else:
                        style.remove(prop.name)
    for prop in tuple(style):
        normalized = normalize_shorthand(prop.name, prop.value_to_css())
        if normalized is None:
            continue
        removed = properties.intersection(normalized)
        if not removed:
            continue
        changed = True
        decls = tuple(style)
        pos = next(i for i, x in enumerate(decls) if x is prop)
        replacements: list[Property] = []
        for name, value in normalized.items():
            if name in removed:
                continue
            others = [(i, x) for i, x in enumerate(decls) if x is not prop and x.name.lower() == name]
            # A declaration wins over the shorthand if it is more important or
            # equally important and comes later
            if any(bool(x.priority) > bool(prop.priority) or (bool(x.priority) == bool(prop.priority) and i > pos) for i, x in others):
                continue
            for i, x in others:
                style.remove_declaration(x)
            replacements.append(Property(name, value, prop.priority))
        style.replace_declaration(prop, replacements)
    return changed


def filter_sheet(sheet: Stylesheet, properties: set[str] | frozenset[str] = frozenset()) -> bool:
    changed = False
    for rule in tuple(sheet.iter_rules(RuleType.STYLE)):
        if filter_declaration(rule.style, properties):
            changed = True
            if len(rule.style) == 0 and not rule.rules:
                delete_rule(rule)
    return changed


def transform_inline_styles(container: Container, name: str, transform_sheet: SheetTransform | None, transform_style: StyleTransform | None) -> bool:
    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    changed = False
    for style in root.xpath('//*[local-name()="style"]') if transform_sheet is not None else ():
        if style.text and (style.get('type') or 'text/css').lower() == 'text/css':
            sheet = container.parse_stylesheet(style.text)
            assert transform_sheet is not None  # the loop only runs if transform_sheet is not None
            if transform_sheet(sheet):
                changed = True
                style.text = container.stylesheet_text(sheet)
                pretty_script_or_style(container, style)
    for elem in root.xpath('//*[@style]') if transform_style is not None else ():
        text = elem.get('style', None)
        if text:
            style = container.parse_style(text)
            assert transform_style is not None  # the loop only runs if transform_style is not None
            if transform_style(style):
                changed = True
                if len(style) == 0:
                    del elem.attrib['style']
                else:
                    elem.set('style', style.to_css(single_line=True))
    return changed


def transform_css(
    container: Container, transform_sheet: SheetTransform | None = None, transform_style: StyleTransform | None = None, names: Collection[str] = ()
) -> bool:
    if not names:
        types = OEB_STYLES | OEB_DOCS
        all_names: list[str] = []
        for name, mt in container.mime_map.items():
            if mt in types:
                all_names.append(name)
        names = all_names

    doc_changed = False

    for name in names:
        mt = container.mime_map[name]
        if mt in OEB_STYLES:
            sheet = container.parsed_stylesheet(name)
            if transform_sheet is not None and transform_sheet(sheet):
                container.dirty(name)
                doc_changed = True
        elif mt in OEB_DOCS:
            if transform_inline_styles(container, name, transform_sheet, transform_style):
                container.dirty(name)
                doc_changed = True

    return doc_changed


def filter_css(container: Container, properties: Iterable[str], names: Collection[str] = ()) -> bool:
    """
    Remove the specified CSS properties from all CSS rules in the book.

    :param properties: Set of properties to remove. For example: :code:`{'font-family', 'color'}`.
    :param names: The files from which to remove the properties. Defaults to all HTML and CSS files in the book.
    """
    nproperties = normalize_filter_css(properties)
    return transform_css(
        container,
        transform_sheet=partial(filter_sheet, properties=nproperties),
        transform_style=partial(filter_declaration, properties=nproperties),
        names=names,
    )


# Not a valid class name, as class names cannot contain whitespace. Present in
# the result of classes_in_sheet() when a selector depends on the class
# attribute as a whole, as in [class^=x], so that all classes must be kept.
ALL_CLASSES = ' '


def classes_in_sheet(sheet: Stylesheet) -> set[str]:
    "The class names used in the selectors of the style rules of sheet, at any depth, including [class~=name]"
    classes: set[str] = set()
    for rule in sheet.iter_rules(RuleType.STYLE):
        for selector in rule.selectors:
            try:
                classes |= selector.class_names()
                for n in selector.walk():
                    if isinstance(n, AttributeSelector) and n.name.lower() == 'class':
                        if n.operator == '~=':
                            classes.add(n.value or '')
                        else:
                            classes.add(ALL_CLASSES)
            except SelectorError:
                continue  # an invalid selector, which browsers ignore, has no classes
    return classes


def rename_ids_in_sheet(sheet: Stylesheet, id_map: Mapping[str, str]) -> bool:
    "Rename the ids, in #id and [id=...] selectors, of the style rules of sheet, at any depth"
    changed = False
    for rule in sheet.iter_rules(RuleType.STYLE):
        if rule.selectors.rename_ids(id_map):
            changed = True
    return changed


def rename_ids_in_css(container: Container, id_map: dict[str, str], names: Collection[str] = ()) -> bool:
    """
    Rename id selectors in all CSS rules in the book, both in stylesheets and
    in <style> tags.

    :param id_map: A mapping of {old_id: new_id}.
    :param names: The files in which to rename. Defaults to all HTML and CSS files in the book.
    """
    return transform_css(container, transform_sheet=partial(rename_ids_in_sheet, id_map=id_map), names=names)


RULE_PRIORITIES = {t: i for i, t in enumerate((RuleType.COMMENT, RuleType.CHARSET, RuleType.IMPORT, RuleType.NAMESPACE))}


def sort_sheet(container: Container, sheet_or_text: str | Stylesheet) -> Stylesheet:
    """Sort the rules in a stylesheet. Note that in the general case this can
    change the effective styles, but for most common sheets, it should be safe.
    """
    sheet = container.parse_stylesheet(sheet_or_text) if isinstance(sheet_or_text, str) else sheet_or_text

    def text_sort_key(x: object) -> bytes:
        return numeric_sort_key(str(x or ''))

    def selector_sort_key(x: Selector) -> tuple[tuple[int, int, int], bytes]:
        try:
            specificity = x.specificity
        except SelectorError:
            specificity = (0, 0, 0)
        return specificity, text_sort_key(x.text)

    def rule_sort_key(rule: Rule) -> tuple[int, bytes, object]:
        primary = RULE_PRIORITIES.get(rule.type, len(RULE_PRIORITIES))
        tertiary = None
        if isinstance(rule, StyleRule):
            primary += 1
            secondary = b''
            # In place, as assigning the text of an invalid selector raises
            rule.selectors.sort(key=selector_sort_key)
            tertiary = selector_sort_key(rule.selectors[0])
        else:
            secondary = text_sort_key(rule.type.value)
            if isinstance(rule, FontFaceRule):
                tertiary = text_sort_key(rule.style.get_value('font-family'))
        return primary, secondary, tertiary

    sheet.rules.sort(key=rule_sort_key)
    return sheet


def add_stylesheet_links(container: Container, name: str, text: str | bytes) -> bytes | None:
    root = container.parse_xhtml(text, name)
    heads = root.xpath('//*[local-name() = "head"]')
    if not heads:
        return
    head = heads[0]
    # skip manifest entries whose href does not resolve to a name in the book
    sheets = tuple(x for x in container.manifest_items_of_type(lambda mt: mt in OEB_STYLES) if x is not None)
    if not sheets:
        return
    for sname in sheets:
        link = head.makeelement(XHTML('link'), type='text/css', rel='stylesheet', href=container.name_to_href(sname, name))
        head.append(link)
    pretty_xml_tree(head)
    return serialize(root, 'text/html')


def rename_class_in_attribute_selectors(rule: StyleRule, old_name: str, new_name: str) -> bool:
    "Rename a class in attribute selectors of the form [class~=old_name] in the selectors of rule"
    texts = []
    changed = False
    for sel in rule.selectors:
        text = sel.text
        matches = [
            n
            for n in sel.walk()
            if isinstance(n, AttributeSelector) and n.namespace is None and n.name.lower() == 'class' and n.operator == '~=' and n.value == old_name
        ]
        for n in sorted(matches, key=lambda n: n.span[0], reverse=True):
            start, end = n.span
            text = text[:start] + '[class~=' + serialize_string(new_name) + (f' {n.case}' if n.case else '') + ']' + text[end:]
            changed = True
        texts.append(text)
    if changed:
        rule.selector_text = ', '.join(texts)
    return changed


def rename_class_in_sheet(sheet: Stylesheet, old_name: str, new_name: str) -> bool:
    "Rename a class in the selectors of the style rules of sheet, at any depth"
    changed = False
    for rule in sheet.iter_rules(RuleType.STYLE):
        if rule.selectors.rename_classes({old_name: new_name}):
            changed = True
        if rename_class_in_attribute_selectors(rule, old_name, new_name):
            changed = True
    return changed


def rename_class_in_doc(container: Container, root: _Element, old_name: str, new_name: str) -> bool:
    changed = False
    for elem in root.xpath('//*[@class]'):
        old = elem.get('class')
        if old:
            classes = old.split()
            if old_name in classes:
                changed = True
                elem.set('class', ' '.join(new_name if x == old_name else x for x in classes))
    for style in root.xpath('//*[local-name()="style"]'):
        if style.get('type', 'text/css') == 'text/css' and style.text:
            sheet = container.parse_stylesheet(style.text)
            if rename_class_in_sheet(sheet, old_name, new_name):
                changed = True
                style.text = container.stylesheet_text(sheet)
    return changed


def rename_class(container: Container, old_name: str, new_name: str) -> bool:
    changed = False
    if not old_name or old_name == new_name:
        return changed
    for sheet_name in container.manifest_items_of_type(lambda mt: mt in OEB_STYLES):
        if sheet_name is None:  # manifest entry whose href does not resolve to a name in the book
            continue
        sheet = container.parsed_stylesheet(sheet_name)
        if rename_class_in_sheet(sheet, old_name, new_name):
            container.dirty(sheet_name)
            changed = True
    for doc_name in container.manifest_items_of_type(lambda mt: mt in OEB_DOCS):
        if doc_name is None:  # manifest entry whose href does not resolve to a name in the book
            continue
        doc = container.parsed(doc_name)
        assert isinstance(doc, etree._Element)
        if rename_class_in_doc(container, doc, old_name, new_name):
            container.dirty(doc_name)
            changed = True
    return changed
