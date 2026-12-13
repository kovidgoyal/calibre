#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING, cast

from kgcss import FontFaceRule, Property, RuleType, StyleRule, expand_shorthand, iter_urls, parse_font, parse_font_family, serialize_font, serialize_font_family

from calibre.ebooks.oeb.polish.container import OEB_DOCS, OEB_STYLES
from calibre.ebooks.oeb.polish.css import delete_rule

if TYPE_CHECKING:
    from kgcss import DeclarationBlock, Stylesheet
    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.container import Container


def font_family_data_from_declaration(style: DeclarationBlock, families: dict[str, bool]) -> None:
    font_families: list[str] = []
    f = style.get_property('font')
    if f is not None:
        font_families = parse_font(f.value).get('font-family', [])
    f = style.get_property('font-family')
    if f is not None:
        font_families = parse_font_family(f.value)

    for f in font_families:
        families[f] = families.get(f, False)


def font_family_data_from_sheet(container: Container, sheet: Stylesheet, base: str, families: dict[str, bool]) -> None:
    for rule in sheet.iter_rules(RuleType.STYLE, RuleType.FONT_FACE):
        if isinstance(rule, StyleRule):
            font_family_data_from_declaration(rule.style, families)
        elif isinstance(rule, FontFaceRule):
            ff = rule.style.get_property('font-family')
            if ff is not None:
                # local() fonts and missing files are not embedded
                embedded = any(container.has_name(container.href_to_name(href, base)) for href in iter_urls(rule))
                for f in parse_font_family(ff.value):
                    families[f] = families.get(f, False) or embedded


def font_family_data(container: Container) -> dict[str, bool]:
    families: dict[str, bool] = {}
    for name, mt in container.mime_map.items():
        if mt in OEB_STYLES:
            font_family_data_from_sheet(container, container.parsed_stylesheet(name), name, families)
        elif mt in OEB_DOCS:
            root = cast('_Element', container.parsed(name))  # HTML files are parsed into lxml trees
            for style in root.xpath('//*[local-name() = "style"]'):
                if style.text and style.get('type', 'text/css').lower() == 'text/css':
                    font_family_data_from_sheet(container, container.parse_stylesheet(style.text), name, families)
            for style in root.xpath('//*/@style'):
                if style:
                    font_family_data_from_declaration(container.parse_style(style), families)
    return families


def change_font_in_declaration(style: DeclarationBlock, old_name: str, new_name: str | None = None) -> bool:
    changed = False
    ff = style.get_property('font-family')
    if ff is not None:
        fams = parse_font_family(ff.value)
        nfams = list(filter(None, [new_name if x == old_name else x for x in fams]))
        if fams != nfams:
            if nfams:
                ff.value = serialize_font_family(nfams)
            else:
                style.remove(ff.name)
            changed = True
    ff = style.get_property('font')
    if ff is not None:
        props = parse_font(ff.value)
        fams = props.get('font-family') or []
        nfams = list(filter(None, [new_name if x == old_name else x for x in fams]))
        if fams != nfams:
            props['font-family'] = nfams
            if nfams:
                ff.value = serialize_font(props)
            elif (longhands := expand_shorthand('font', ff.value)) is None:
                style.remove(ff.name)
            else:
                # Keep the other properties set by the shorthand
                del longhands['font-family']
                style.replace_declaration(ff, [Property(k, v, ff.priority) for k, v in longhands.items()])
            changed = True
    return changed


def remove_embedded_font(container: Container, rule: FontFaceRule, sheet_name: str, font_files: set[str]) -> None:
    src = next(iter_urls(rule), None)
    delete_rule(rule)
    if src:
        name = container.href_to_name(src, sheet_name)
        if container.has_name(name):
            font_files.add(name)


def change_font_in_sheet(container: Container, sheet: Stylesheet, old_name: str, new_name: str | None, sheet_name: str, font_files: set[str]) -> bool:
    changed = False
    removals: list[FontFaceRule] = []
    for rule in sheet.iter_rules(RuleType.STYLE, RuleType.FONT_FACE):
        if isinstance(rule, StyleRule):
            changed |= change_font_in_declaration(rule.style, old_name, new_name)
        elif isinstance(rule, FontFaceRule):
            ff = rule.style.get_property('font-family')
            if ff is not None:
                families = set(parse_font_family(ff.value))
                if old_name in families:
                    changed = True
                    removals.append(rule)
    for rule in reversed(removals):
        remove_embedded_font(container, rule, sheet_name, font_files)
    return changed


def change_font(container: Container, old_name: str, new_name: str | None = None) -> bool:
    """
    Change a font family from old_name to new_name. Changes all occurrences of
    the font family in stylesheets, style tags and style attributes.
    If the old_name refers to an embedded font, it is removed. You can set
    new_name to None to remove the font family instead of changing it.
    """
    changed = False
    font_files: set[str] = set()
    for name, mt in tuple(container.mime_map.items()):
        if mt in OEB_STYLES:
            sheet = container.parsed_stylesheet(name)
            if change_font_in_sheet(container, sheet, old_name, new_name, name, font_files):
                container.dirty(name)
                changed = True
        elif mt in OEB_DOCS:
            root = cast('_Element', container.parsed(name))  # HTML files are parsed into lxml trees
            for style in root.xpath('//*[local-name() = "style"]'):
                if style.text and style.get('type', 'text/css').lower() == 'text/css':
                    sheet = container.parse_stylesheet(style.text)
                    if change_font_in_sheet(container, sheet, old_name, new_name, name, font_files):
                        style.text = container.stylesheet_text(sheet)
                        container.dirty(name)
                        changed = True
            for elem in root.xpath('//*[@style]'):
                style = elem.get('style', '')
                if style:
                    block = container.parse_style(style)
                    if change_font_in_declaration(block, old_name, new_name):
                        if len(block):
                            elem.set('style', block.to_css(single_line=True))
                        else:
                            del elem.attrib['style']
                        container.dirty(name)
                        changed = True
    if font_files:
        # Do not remove font files that are still used by other @font-face rules
        for name, mt in container.mime_map.items():
            if mt in OEB_STYLES or mt in OEB_DOCS:
                for href in container.iterlinks(name, get_line_numbers=False):
                    font_files.discard(container.href_to_name(href, name) or '')
        for name in font_files:
            container.remove_item(name)
    return changed
