#!/usr/bin/env python
# License: GPL v3 Copyright: 2020, Kovid Goyal <kovid at kovidgoyal.net>

import codecs
import json
import os
import re
from functools import lru_cache, partial
from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from qt.core import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateTime,
    QDialog,
    QDialogButtonBox,
    QFont,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QIcon,
    QKeySequence,
    QLabel,
    QLocale,
    QMenu,
    QPalette,
    QPlainTextEdit,
    QSize,
    QSplitter,
    QStandardItem,
    QStandardItemModel,
    Qt,
    QTextBrowser,
    QTimer,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre import prepare_string_for_xml
from calibre.constants import builtin_colors_dark, builtin_colors_light, builtin_decorations
from calibre.db.annotations import ChapterGroup as ChapterGroupBase
from calibre.db.backend import FTSQueryError
from calibre.ebooks.metadata import authors_to_sort_string, authors_to_string, fmt_sidx, rating_to_stars
from calibre.gui2 import UNDEFINED_QDATETIME, Application, choose_save_file, config, error_dialog, gprefs, is_dark_theme, qapplication_or_fail, safe_open_url
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.library.bookshelf_view import all_groupings, iter_all_groups
from calibre.gui2.viewer.widgets import ResultsDelegate, SearchBox
from calibre.gui2.widgets import BusyCursor
from calibre.gui2.widgets2 import Dialog, RightClickButton
from calibre.startup import connect_lambda
from calibre.utils.date import qt_from_dt
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _, ngettext, pgettext

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from datetime import datetime
    from typing import Required, TypedDict

    from qt.core import QKeyEvent, QPoint, QUrl

    from calibre.db.backend import JSONDict
    from calibre.db.cache import Cache
    from calibre.ebooks.epub.cfi.parse import CFISortKey

    class EffectiveQuery(TypedDict):
        fts_engine_query: str
        annotation_type: str
        annotation_style: Mapping[str, object] | None
        restrict_to_user: tuple[str, str] | None
        use_stemming: bool
        restrict_to_book_ids: frozenset[int] | None

    class TreeState(TypedDict, total=False):
        closed: Required[set[object]]
        current: object


def render_timestamp(ts: str) -> str:
    date = QDateTime.fromString(ts, Qt.DateFormat.ISODate).toLocalTime()
    loc = QLocale.system()
    return loc.toString(date, loc.dateTimeFormat(QLocale.FormatType.ShortFormat))


# rendering {{{
def get_annotation_style_classes(style: dict) -> tuple[str, str]:
    stype = style.get('type')
    skind = style.get('kind')

    color = None
    fname = None
    is_decoration = False

    if stype == 'builtin' and skind != 'decoration':
        color = style.get('which', 'yellow')
    elif stype == 'builtin' and skind == 'decoration':
        fname = style.get('which', 'wavy')
        if fname:
            is_decoration = True
    elif stype == 'custom' and skind == 'color':
        custom_dict = style.get('custom', {})
        color = custom_dict.get('light') or style.get('light') or 'default'
    elif stype == 'custom' and skind == 'decoration':
        fname = style.get('friendly_name')
        if fname:
            is_decoration = True
    else:
        color = 'default'

    if is_decoration:
        safe = re.sub(r'[^a-zA-Z0-9-]', '', fname or '').lower()
        return 'span', f'decor-{safe}'
    else:
        safe_color = sanitize_color(color) if color else 'default'
        return 'blockquote', f'bq-{safe_color}'


def render_highlight_as_html(hl: dict, lines: list[str], link_prefix: str | None = None) -> None:
    tag, css_class = get_annotation_style_classes(hl.get('style', {}))
    lines.append(f'<{tag} class="calibre-annotation {css_class}">')
    lines.append(prepare_string_for_xml(hl.get('highlighted_text', '')))
    date = render_timestamp(hl['timestamp'])
    if link_prefix:
        cfi = hl['start_cfi']
        spine_index = (1 + hl['spine_index']) * 2
        link = (link_prefix + quote(f'epubcfi(/{spine_index}{cfi})')).replace(')', '%29')
        date_link = f'<a href="{link}">{prepare_string_for_xml(date)}</a>'
    else:
        date_link = f'<strong>{prepare_string_for_xml(date)}</strong>'
    lines.append(date_link)
    json_note = hl.get('notes')
    if json_note and json_note.strip():
        lines.append(f'<br><em>Note: </em>{prepare_string_for_xml(json_note)}')
    lines.append(f'</{tag}>')
    lines.append('<hr>')


def render_bookmark_as_html(b: dict, lines: list[str], link_prefix: str | None = None) -> None:
    lines.append('<div class="calibre-annotation calibre-bookmark">')
    lines.append(f'<strong>{prepare_string_for_xml(b.get("title", ""))}</strong><br>')
    date = render_timestamp(b['timestamp'])
    if link_prefix and b.get('pos_type') == 'epubcfi':
        link = (link_prefix + quote(b['pos'])).replace(')', '%29')
        date = f'<a href="{link}">{prepare_string_for_xml(date)}</a>'
    else:
        date = f'<span>{prepare_string_for_xml(date)}</span>'
    lines.append(date)
    lines.append('</div>')
    lines.append('<hr>')


def sanitize_color(color: str) -> str:
    return re.sub(r'[^a-zA-Z0-9-]', '', color)


def color_contrasting(hex_color: str) -> str:
    hex_color = hex_color.lstrip('#')
    rgb = tuple(int(hex_color[i : i + 2], 16) for i in (0, 2, 4))
    contrasting_rgb = tuple(255 - c for c in rgb)
    return '#{:02x}{:02x}{:02x}'.format(*contrasting_rgb)


class ChapterGroup(ChapterGroupBase):
    def render_timestamp(self, ts: str) -> str:
        return render_timestamp(ts)

    html_id: str

    def _collect_outline_and_colors(
        self, outline_headings: list[dict[str, str | int]], heading_id_counts: dict[str, int], used_colors: set[str], used_decorations: dict[str, dict]
    ) -> None:
        if self.title:
            level = min(self.level, 6)
            base = slugify(self.title)
            hdr_id = get_unique_id(f'outline-{base}', heading_id_counts)
            self.html_id = hdr_id
            outline_headings.append({'level': level, 'text': self.title, 'id': hdr_id})

        for hl in self.annotations:
            style = hl.get('style', {})
            stype = style.get('type')
            skind = style.get('kind')

            if stype == 'builtin' and skind != 'decoration':
                color = style.get('which', 'yellow')
                used_colors.add(color)
            elif stype == 'custom' and skind == 'color':
                custom_dict = style.get('custom', {})
                color = custom_dict.get('light') or style.get('light') or 'default'
                used_colors.add(color)
            elif stype == 'custom' and skind == 'decoration':
                fname = style.get('friendly_name')
                if fname:
                    used_decorations[fname] = style
            elif stype == 'builtin' and skind == 'decoration':
                fname = style.get('which')
                if fname:
                    used_decorations[fname] = {
                        'text-decoration-color': '#000000',
                        'text-decoration-line': 'underline',
                        'text-decoration-style': fname,
                    }

        for sg in self.subgroups.values():
            sg._collect_outline_and_colors(outline_headings, heading_id_counts, used_colors, used_decorations)

    def _render_nodes(self, lines: list[str], link_prefix: str | None) -> None:
        if self.title:
            level = min(self.level, 6)
            hid = prepare_string_for_xml(getattr(self, 'html_id', ''), attribute=True)
            lines.append(f'<h{level} id="{hid}">{prepare_string_for_xml(self.title)}</h{level}>')
        for hl in self.annotations:
            atype = hl.get('type', 'highlight')
            hl_prefix = hl.get('_link_prefix', link_prefix)
            if atype == 'bookmark':
                render_bookmark_as_html(hl, lines, link_prefix=hl_prefix)
            else:
                render_highlight_as_html(hl, lines, link_prefix=hl_prefix)
        for sg in self.subgroups.values():
            sg._render_nodes(lines, link_prefix)

    def render_as_html(self, link_prefix: str | None = None) -> str:
        outline_headings: list[dict[str, str | int]] = []
        heading_id_counts: dict[str, int] = {}
        used_colors: set[str] = set()
        used_decorations: dict[str, dict] = {}

        # Traverse the tree to populate outline, colors, and decorations
        self._collect_outline_and_colors(outline_headings, heading_id_counts, used_colors, used_decorations)

        # Render the HTML content
        content_lines: list[str] = []
        self._render_nodes(content_lines, link_prefix)
        content_html = '\n'.join(content_lines)

        # Build CSS
        style_lines = ['<style>', '/* Calibre Annotation Styles */']
        dark_vars = (
            '  --ca-bg: #1a202c; --ca-text: #e2e8f0; --ca-sidebar-bg: #171e2a;'
            '  --ca-sidebar-border: #2d3748; --ca-toggle-bg: #2d3748;'
            '  --ca-toggle-border: #4a5568; --ca-toggle-color: #a0aec0;'
            '  --ca-toggle-hover-bg: #374151; --ca-toggle-hover-color: #e2e8f0;'
            '  --ca-outline-link: #a0aec0; --ca-outline-link-hover: #63b3ed;'
            '  --ca-outline-link-active: #90cdf4; --ca-outline-nested-border: #2d3748;'
            '  --ca-search-input-bg: #2d3748; --ca-search-input-color: #e2e8f0;'
            '  --ca-search-input-border: #4a5568; --ca-search-btn-bg: #2d3748;'
            '  --ca-search-btn-color: #a0aec0; --ca-search-btn-border: #4a5568;'
            '  --ca-search-btn-hover-bg: #2c4a6e; --ca-search-btn-hover-color: #90cdf4;'
            '  --ca-search-count-color: #a0aec0;'
            '  --ca-filter-label-bg: #2d3748; --ca-filter-label-color: #e2e8f0;'
            '  --ca-filter-label-border: #4a5568; --ca-filter-active-bg: #4299e1;'
            '  --ca-filter-active-color: #ffffff; --ca-show-all-bg: #4a5568;'
            '  --ca-search-match-bg: #4a3000; --ca-search-match-color: #fde68a;'
            '  --ca-search-match-current-bg: #6b4400; --ca-search-match-current-outline: #f6ad55;'
        )
        style_lines.extend([
            # Light theme variables (default)
            ':root {',
            '  --ca-bg: #ffffff; --ca-text: #2d3748; --ca-sidebar-bg: #fafafa;',
            '  --ca-sidebar-border: #eee; --ca-toggle-bg: #ffffff;',
            '  --ca-toggle-border: #e2e8f0; --ca-toggle-color: #4a5568;',
            '  --ca-toggle-hover-bg: #f7fafc; --ca-toggle-hover-color: #1a202c;',
            '  --ca-outline-link: #4a5568; --ca-outline-link-hover: #3182ce;',
            '  --ca-outline-link-active: #2b6cb0; --ca-outline-nested-border: #edf2f7;',
            '  --ca-search-input-bg: #fff; --ca-search-input-color: #2d3748;',
            '  --ca-search-input-border: #cbd5e0; --ca-search-btn-bg: #f7fafc;',
            '  --ca-search-btn-color: #4a5568; --ca-search-btn-border: #cbd5e0;',
            '  --ca-search-btn-hover-bg: #ebf4ff; --ca-search-btn-hover-color: #2b6cb0;',
            '  --ca-search-count-color: #718096;',
            '  --ca-filter-label-bg: #f9f9f9; --ca-filter-label-color: #333;',
            '  --ca-filter-label-border: #ccc; --ca-filter-active-bg: #2b6cb0;',
            '  --ca-filter-active-color: #ffffff; --ca-show-all-bg: #ddd;',
            '  --ca-search-match-bg: #fde68a; --ca-search-match-color: #111;',
            '  --ca-search-match-current-bg: #f6ad55; --ca-search-match-current-outline: #ed8936;',
            '}',
            # Dark theme via explicit attribute (JS-driven)
            f'[data-theme="dark"] {{{dark_vars}}}',
            # Dark theme via system preference (fallback when no JS or before JS init)
            '@media (prefers-color-scheme: dark) {',
            f'  html:not([data-theme="light"]) {{{dark_vars}}}',
            '}',
            'body { background: var(--ca-bg); color: var(--ca-text); margin: 0; }',
            '.calibre-annotations-container { font-family: sans-serif; }',
            '.calibre-filter-controls { margin-bottom: 20px; display: flex; gap: 10px; flex-wrap: wrap; }',
            (
                '.calibre-filter-label {'
                ' padding: 5px 15px; border-radius: 20px; cursor: pointer;'
                ' border: 2px solid var(--ca-filter-label-border);'
                ' background: var(--ca-filter-label-bg); color: var(--ca-filter-label-color);'
                ' font-size: 14px; font-weight: bold; }'
            ),
            '.calibre-filter-label:hover { opacity: 0.8; }',
            '.calibre-show-all { background: var(--ca-show-all-bg) !important; }',
            'input.calibre-filter-cb:checked ~ .calibre-annotation { display: none !important; }',
            'input.calibre-filter-cb:checked ~ .calibre-annotation + hr { display: none !important; }',
        ])
        ids = []
        filter_inputs = []
        filter_labels = []
        filter_labels.append(
            f'<button type="reset" class="calibre-filter-label calibre-show-all"'
            f' title="{prepare_string_for_xml(_("Remove filter and show all annotations"), attribute=True)}"'
            f'>{prepare_string_for_xml(_("Show All"))}</button>'
        )

        if not used_colors and self.annotations:
            used_colors.add('default')

        link_colors = {
            'yellow': '#795548',
            'blue': '#0d47a1',
            'green': '#1b5e20',
            'red': '#b71c1c',
            'default': '#333333',
        }
        builtin_border = {
            'yellow': '#ffeb3b',
            'blue': '#2196f3',
            'green': '#4caf50',
            'red': '#f44336',
        }
        for color in sorted(used_colors):
            sanitized_color = sanitize_color(color)
            if not sanitized_color:
                continue
            border_color = builtin_border.get(color) or (color if sanitized_color != 'default' else '#cccccc')
            if color in builtin_colors_light:
                label = builtin_highlight_style_title('color', color)
            elif color == 'default':
                label = _('Default')
            else:
                label = color
            filter_inputs.append(f'<input type="checkbox" id="filter-color-{sanitized_color}" class="calibre-filter-cb" style="display:none;">')
            filter_labels.append(
                f'<label for="filter-color-{sanitized_color}"'
                f' class="calibre-filter-label"'
                f' title="{prepare_string_for_xml(_("Show only annotations with style: {name}").format(name=label), attribute=True)}"'
                f' style="border-color:{border_color};">'
                f'{prepare_string_for_xml(label)}</label>'
            )
            ids.append(f'filter-color-{sanitized_color}')
            style_lines.append(f'input#filter-color-{sanitized_color}:checked ~ .bq-{sanitized_color} {{ display: block !important; }}')
            style_lines.append(f'input#filter-color-{sanitized_color}:checked ~ .bq-{sanitized_color} + hr {{ display: block !important; }}')
            link_color = link_colors.get(sanitized_color)
            if link_color is None:
                try:
                    link_color = color_contrasting(sanitized_color)
                except Exception:
                    link_color = '#333333'
            style_lines.extend([
                f'.bq-{sanitized_color} {{',
                f'  border-left: 3px solid {border_color} !important;',
                '  padding: 0.5em 10px;',
                '  margin: 1em 0;',
                '}',
                f'.bq-{sanitized_color} a {{ color: {link_color}; font-weight: bold; }}',
                f'.bq-{sanitized_color} em {{ font-style: italic; font-weight: bold; color: {link_color}; }}',
            ])

        for fname, dec_style in used_decorations.items():
            safe_fname = re.sub(r'[^a-zA-Z0-9-]', '', fname).lower()
            dec_color = dec_style.get('text-decoration-color', '#000')
            dec_line = dec_style.get('text-decoration-line', 'underline')
            dec_style_type = dec_style.get('text-decoration-style', 'solid')
            label = builtin_highlight_style_title('decoration', fname) if fname in builtin_decorations else fname
            filter_inputs.append(f'<input type="checkbox" id="filter-decor-{safe_fname}" class="calibre-filter-cb" style="display:none;">')
            filter_labels.append(
                f'<label for="filter-decor-{safe_fname}"'
                f' class="calibre-filter-label"'
                f' title="{prepare_string_for_xml(_("Show only annotations with style: {name}").format(name=label), attribute=True)}"'
                f' style="text-decoration: {dec_line} {dec_style_type} {dec_color};">'
                f'{prepare_string_for_xml(label)}</label>'
            )
            ids.append(f'filter-decor-{safe_fname}')
            # Filter logic overrides the generic hide rule
            style_lines.append(f'input#filter-decor-{safe_fname}:checked ~ .decor-{safe_fname} {{ display: block !important; }}')
            style_lines.append(f'input#filter-decor-{safe_fname}:checked ~ .decor-{safe_fname} + hr {{ display: block !important; }}')
            style_lines.extend([
                f'.decor-{safe_fname} {{',
                f'  text-decoration-color: {dec_color};',
                f'  text-decoration-line: {dec_line};',
                f'  text-decoration-style: {dec_style_type};',
                '  display: block;',
                '  margin: 1em 0;',
                '}',
            ])

        # Add CSS active state to indicate selected pills
        if ids:
            bevel_selectors = ', '.join(f'form.calibre-annotations-container:has(#{i}:checked) label[for="{i}"]' for i in ids)
            style_lines.append(
                f'{bevel_selectors} {{'
                f' background: var(--ca-filter-active-bg) !important;'
                f' color: var(--ca-filter-active-color) !important;'
                f' border-color: var(--ca-filter-active-bg) !important; }}'
            )

        # Styles for the generated outline sidebar and main content
        style_lines.extend([
            '.calibre-wrapper { display: flex; min-height: 100vh; }',
            (
                '.calibre-outline {'
                ' width: 280px; position: fixed; left: 0; top: 0; bottom: 0;'
                ' overflow-y: auto; background: var(--ca-sidebar-bg);'
                ' border-right: 1px solid var(--ca-sidebar-border);'
                ' padding: 2em 1.5em 1.5em 1.5em; box-sizing: border-box; z-index: 100;'
                ' font-family: sans-serif;'
                ' transition: transform 0.3s cubic-bezier(0.4, 0, 0.2, 1);'
                ' box-shadow: 2px 0 8px rgba(0, 0, 0, 0.03); }'
            ),
            (
                '.calibre-main {'
                ' margin-left: 280px; padding: 2em 3em 2em 5em; box-sizing: border-box;'
                ' width: 100%; transition: margin-left 0.3s cubic-bezier(0.4, 0, 0.2, 1); }'
            ),
            (
                '.calibre-toggle {'
                ' position: fixed; left: 295px; top: 20px; z-index: 200;'
                ' width: 40px; height: 40px; display: flex; align-items: center;'
                ' justify-content: center; cursor: pointer; border-radius: 50%;'
                ' border: 1px solid var(--ca-toggle-border); background: var(--ca-toggle-bg);'
                ' box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1),'
                ' 0 2px 4px -1px rgba(0,0,0,0.06);'
                ' transition: left 0.3s cubic-bezier(0.4, 0, 0.2, 1),'
                ' background-color 0.2s, color 0.2s, transform 0.2s;'
                ' font-size: 1.25em; color: var(--ca-toggle-color); }'
            ),
            '.calibre-toggle:hover { background: var(--ca-toggle-hover-bg); color: var(--ca-toggle-hover-color); transform: scale(1.05); }',
            '#theme-toggle { top: 70px; }',
            '.calibre-wrapper.sidebar-collapsed .calibre-outline { transform: translateX(-100%); }',
            '.calibre-wrapper.sidebar-collapsed .calibre-main { margin-left: 0; padding-left: 5em; }',
            '.calibre-wrapper.sidebar-collapsed .calibre-toggle { left: 20px; }',
            '.calibre-outline-list { list-style: none; padding-left: 0; margin: 0; }',
            '.calibre-outline-list ul { list-style: none; padding-left: 1.2em; margin: 0.25em 0; border-left: 1px solid var(--ca-outline-nested-border); }',
            '.calibre-outline-item { margin: 0.4em 0; }',
            (
                '.calibre-outline a {'
                ' color: var(--ca-outline-link); text-decoration: none; font-size: 0.9em;'
                ' transition: color 0.15s ease; display: inline-block; padding: 2px 0; }'
            ),
            '.calibre-outline a:hover { color: var(--ca-outline-link-hover); }',
            '.calibre-outline a.active { font-weight: 600; color: var(--ca-outline-link-active); }',
            '.calibre-search-box { margin-bottom: 1em; display: flex; flex-direction: column; gap: 4px; }',
            (
                '#calibre-search-input {'
                ' width: 100%; padding: 5px 8px;'
                ' border: 1px solid var(--ca-search-input-border);'
                ' border-radius: 4px; font-size: 0.85em; font-family: sans-serif;'
                ' box-sizing: border-box; outline: none;'
                ' background: var(--ca-search-input-bg); color: var(--ca-search-input-color); }'
            ),
            '#calibre-search-input:focus { border-color: #3182ce; box-shadow: 0 0 0 2px rgba(49,130,206,0.2); }',
            '.calibre-search-nav { display: flex; align-items: center; gap: 4px; }',
            (
                '.calibre-search-nav button {'
                ' padding: 2px 7px; border: 1px solid var(--ca-search-btn-border);'
                ' background: var(--ca-search-btn-bg);'
                ' border-radius: 3px; cursor: pointer; font-size: 0.85em;'
                ' color: var(--ca-search-btn-color); }'
            ),
            '.calibre-search-nav button:hover { background: var(--ca-search-btn-hover-bg); color: var(--ca-search-btn-hover-color); }',
            '#calibre-search-count { font-size: 0.8em; color: var(--ca-search-count-color); margin-left: 2px; }',
            'mark.calibre-search-match { background: var(--ca-search-match-bg); color: var(--ca-search-match-color); padding: 0; border-radius: 2px; }',
            'mark.calibre-search-match.current { background: var(--ca-search-match-current-bg); outline: 2px solid var(--ca-search-match-current-outline); }',
            '@media (max-width: 900px) {',
            '  .calibre-outline { transform: translateX(-100%); box-shadow: 4px 0 15px rgba(0, 0, 0, 0.1); }',
            '  .calibre-main { margin-left: 0; padding: 1.5em; padding-top: 5em; }',
            '  .calibre-toggle { left: 20px !important; top: 20px; }',
            '  .calibre-wrapper.sidebar-open .calibre-outline { transform: translateX(0); }',
            (
                '  .calibre-sidebar-overlay {'
                ' display: none; position: fixed; top: 0; left: 0; right: 0; bottom: 0;'
                ' background: rgba(0, 0, 0, 0.4); z-index: 90; opacity: 0;'
                ' transition: opacity 0.3s ease; }'
            ),
            '  .calibre-wrapper.sidebar-open .calibre-sidebar-overlay { display: block; opacity: 1; }',
            '}',
        ])
        style_lines.append('</style>')

        outline_html = generate_outline_html(outline_headings)
        filter_controls = '<div class="calibre-filter-controls">\n' + '\n'.join(filter_labels) + '\n</div>'

        html_output = (
            '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta name="color-scheme" content="light dark">\n'
            '<title>Calibre Annotations</title>\n'
        )
        html_output += '\n'.join(style_lines) + '\n'
        html_output += '</head>\n<body>\n'
        html_output += '<div class="calibre-wrapper">\n'
        html_output += outline_html + '\n'
        html_output += '<main class="calibre-main">\n'
        html_output += '<form class="calibre-annotations-container">\n'
        if filter_inputs:
            html_output += '\n'.join(filter_inputs) + '\n'
        html_output += filter_controls + '\n\n'
        html_output += content_html
        html_output += '\n</form>\n'
        html_output += '</main>\n</div>\n'

        # Inline JS: sidebar toggle, smooth scroll, active-heading tracking
        html_output += '''<script>
(function(){
    var wrapper = document.querySelector('.calibre-wrapper');
    var nav = document.querySelector('.calibre-outline');
    if(!wrapper || !nav) return;

    var overlay = document.createElement('div');
    overlay.className = 'calibre-sidebar-overlay';
    wrapper.appendChild(overlay);

    var btn = document.createElement('button');
    btn.id = 'outline-toggle';
    btn.className = 'calibre-toggle';
    btn.setAttribute('aria-label', 'Toggle sidebar outline');
    btn.innerHTML = '\u2630';
    wrapper.insertBefore(btn, wrapper.firstChild);

    // Dark/light theme toggle button
    var html = document.documentElement;
    var themeBtn = document.createElement('button');
    themeBtn.id = 'theme-toggle';
    themeBtn.className = 'calibre-toggle';
    themeBtn.setAttribute('aria-label', 'Toggle light/dark theme');
    function updateThemeBtnLabel() {
        themeBtn.innerHTML = html.getAttribute('data-theme') === 'dark' ? '\u2600' : '\u263d';
        themeBtn.title = html.getAttribute('data-theme') === 'dark' ? 'Switch to light theme' : 'Switch to dark theme';
    }
    (function initTheme() {
        var stored = null;
        try { stored = localStorage.getItem('calibre-annotations-theme'); } catch(e) {}
        if (stored === 'dark' || stored === 'light') {
            html.setAttribute('data-theme', stored);
        } else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
            html.setAttribute('data-theme', 'dark');
        } else {
            html.setAttribute('data-theme', 'light');
        }
        updateThemeBtnLabel();
    })();
    themeBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        var next = html.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
        html.setAttribute('data-theme', next);
        try { localStorage.setItem('calibre-annotations-theme', next); } catch(e) {}
        updateThemeBtnLabel();
    });
    wrapper.insertBefore(themeBtn, wrapper.firstChild);

    btn.addEventListener('click', function(e){
        e.stopPropagation();
        if (window.innerWidth <= 900) {
            wrapper.classList.toggle('sidebar-open');
        } else {
            wrapper.classList.toggle('sidebar-collapsed');
        }
    });

    overlay.addEventListener('click', function(){
        wrapper.classList.remove('sidebar-open');
    });

    nav.addEventListener('click', function(e){
        var a = e.target.closest('a');
        if(!a) return;
        if (window.innerWidth <= 900) {
            wrapper.classList.remove('sidebar-open');
        }
        var href = a.getAttribute('href');
        if(href && href.charAt(0) === '#'){
            var id = href.slice(1);
            var el = document.getElementById(id);
            if(el){
                e.preventDefault();
                el.scrollIntoView({behavior:'smooth', block:'start'});
                history.replaceState(null, '', '#'+id);
            }
        }
    });

    var headings = Array.prototype.slice.call(document.querySelectorAll(
        '.calibre-main h1, .calibre-main h2, .calibre-main h3,'
        + ' .calibre-main h4, .calibre-main h5, .calibre-main h6'));
    var links = Array.prototype.slice.call(nav.querySelectorAll('a'));
    function onScroll(){
        var fromTop = window.scrollY + 10;
        var current = null;
        for(var i=0;i<headings.length;i++){
            if(headings[i].offsetTop <= fromTop) current = headings[i];
        }
        links.forEach(function(l){ l.classList.remove('active'); });
        if(current){
            var activeLink = nav.querySelector('a[href="#'+current.id+'"]');
            if(activeLink) activeLink.classList.add('active');
        }
    }
    window.addEventListener('scroll', onScroll, {passive:true});
    onScroll();

    // Search functionality
    var SEARCH_DEBOUNCE_MS = 220;
    var SEARCH_HISTORY_KEY = 'calibre-annotations-search-history';
    var SEARCH_HISTORY_MAX = 50;
    var searchInput = document.getElementById('calibre-search-input');
    var searchPrev = document.getElementById('calibre-search-prev');
    var searchNext = document.getElementById('calibre-search-next');
    var searchCount = document.getElementById('calibre-search-count');
    var searchHistoryList = document.getElementById('calibre-search-history');
    var searchMatches = [];
    var searchCurrent = -1;

    function loadSearchHistory() {
        if (!searchHistoryList) return;
        var history = [];
        try { history = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || '[]'); } catch(e) {}
        searchHistoryList.innerHTML = '';
        history.forEach(function(term) {
            var opt = document.createElement('option');
            opt.value = term;
            searchHistoryList.appendChild(opt);
        });
    }

    function saveSearchTerm(term) {
        if (!term) return;
        var history = [];
        try { history = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || '[]'); } catch(e) {}
        var idx = history.indexOf(term);
        if (idx !== -1) history.splice(idx, 1);
        history.unshift(term);
        if (history.length > SEARCH_HISTORY_MAX) history.length = SEARCH_HISTORY_MAX;
        try { localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(history)); } catch(e) {}
        loadSearchHistory();
    }

    loadSearchHistory();

    function clearSearchHighlights() {
        var marks = Array.prototype.slice.call(
            document.querySelectorAll('mark.calibre-search-match'));
        marks.forEach(function(m) {
            var parent = m.parentNode;
            while (m.firstChild) parent.insertBefore(m.firstChild, m);
            parent.removeChild(m);
            parent.normalize();
        });
        searchMatches = [];
        searchCurrent = -1;
        if (searchCount) searchCount.textContent = '';
    }

    function updateSearchCount() {
        if (!searchCount) return;
        if (searchMatches.length === 0) {
            searchCount.textContent = searchInput && searchInput.value ? '0' : '';
        } else {
            searchCount.textContent = (searchCurrent + 1) + '\u202f/\u202f' + searchMatches.length;
        }
    }

    function scrollToSearchMatch(idx) {
        searchMatches.forEach(function(m) { m.classList.remove('current'); });
        if (idx >= 0 && idx < searchMatches.length) {
            searchMatches[idx].classList.add('current');
            searchMatches[idx].scrollIntoView({behavior: 'smooth', block: 'center'});
        }
        updateSearchCount();
    }

    function doSearch(term, save) {
        clearSearchHighlights();
        if (!term) return;
        if (save) saveSearchTerm(term);
        var termLower = term.toLowerCase();
        var container = document.querySelector('.calibre-main');
        if (!container) return;
        var walker = document.createTreeWalker(
            container, NodeFilter.SHOW_TEXT, {
                acceptNode: function(node) {
                    var p = node.parentNode;
                    while (p && p !== container) {
                        var tn = p.tagName;
                        if (tn === 'SCRIPT' || tn === 'STYLE') return NodeFilter.FILTER_REJECT;
                        p = p.parentNode;
                    }
                    return node.nodeValue.toLowerCase().indexOf(termLower) !== -1
                        ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
                }
            });
        var textNodes = [];
        var node;
        while ((node = walker.nextNode())) textNodes.push(node);
        textNodes.forEach(function(tn) {
            var text = tn.nodeValue;
            var textLower = text.toLowerCase();
            var frag = document.createDocumentFragment();
            var idx = 0, pos;
            while ((pos = textLower.indexOf(termLower, idx)) !== -1) {
                if (pos > idx) frag.appendChild(document.createTextNode(text.slice(idx, pos)));
                var mark = document.createElement('mark');
                mark.className = 'calibre-search-match';
                mark.textContent = text.slice(pos, pos + termLower.length);
                frag.appendChild(mark);
                searchMatches.push(mark);
                idx = pos + termLower.length;
            }
            if (idx < text.length) frag.appendChild(document.createTextNode(text.slice(idx)));
            tn.parentNode.replaceChild(frag, tn);
        });
        if (searchMatches.length > 0) {
            searchCurrent = 0;
            scrollToSearchMatch(0);
        } else {
            updateSearchCount();
        }
    }

    if (searchInput) {
        var searchTimer;
        searchInput.addEventListener('input', function() {
            clearTimeout(searchTimer);
            searchTimer = setTimeout(function() { doSearch(searchInput.value.trim(), false); }, SEARCH_DEBOUNCE_MS);
        });
        searchInput.addEventListener('keydown', function(e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                clearTimeout(searchTimer);
                var term = searchInput.value.trim();
                if (!term) return;
                if (!searchMatches.length) {
                    doSearch(term, true);
                    return;
                }
                saveSearchTerm(term);
                searchCurrent = e.shiftKey
                    ? (searchCurrent - 1 + searchMatches.length) % searchMatches.length
                    : (searchCurrent + 1) % searchMatches.length;
                scrollToSearchMatch(searchCurrent);
            } else if (e.key === 'Escape') {
                searchInput.value = '';
                clearSearchHighlights();
            }
        });
    }
    if (searchPrev) searchPrev.addEventListener('click', function() {
        if (!searchMatches.length) return;
        searchCurrent = (searchCurrent - 1 + searchMatches.length) % searchMatches.length;
        scrollToSearchMatch(searchCurrent);
    });
    if (searchNext) searchNext.addEventListener('click', function() {
        if (!searchMatches.length) return;
        searchCurrent = (searchCurrent + 1) % searchMatches.length;
        scrollToSearchMatch(searchCurrent);
    });
})();
</script>
</body>
</html>'''

        return html_output


url_prefixes = 'http', 'https'
url_delimiters = (
    '\x00-\x09\x0b-\x20\x7f-\xa0\xad\u0600-\u0605\u061c\u06dd\u070f\u08e2\u1680\u180e\u2000-\u200f\u2028-\u202f'
    '\u205f-\u2064\u2066-\u206f\u3000\ud800-\uf8ff\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U00013438'
    '\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f\U000f0000-\U000ffffd\U00100000-\U0010fffd'
)
url_pattern = r'\b(?:{})://[^{}]{{3,}}'.format('|'.join(url_prefixes), url_delimiters)


@lru_cache(maxsize=2)
def url_pat() -> re.Pattern[str]:
    return re.compile(url_pattern, flags=re.IGNORECASE)


closing_bracket_map = {'(': ')', '[': ']', '{': '}', '<': '>', '*': '*', '"': '"', "'": "'"}


def url(text: str, s: int, e: int) -> tuple[int, int]:
    while text[e - 1] in '.,?!' and e > 1:  # remove trailing punctuation
        e -= 1
    # truncate url at closing bracket/quote
    if s > 0 and e <= len(text) and text[s - 1] in closing_bracket_map:
        q = closing_bracket_map[text[s - 1]]
        idx = text.find(q, s)
        if idx > s:
            e = idx
    return s, e


def render_note_line(line: str) -> Iterator[str]:
    urls: list[tuple[int, int]] = []
    for m in url_pat().finditer(line):
        s, e = url(line, m.start(), m.end())
        urls.append((s, e))
    if not urls:
        yield prepare_string_for_xml(line)
        return
    pos = 0
    for s, e in urls:
        if s > pos:
            yield prepare_string_for_xml(line[pos:s])
        yield '<a href="{0}">{0}</a>'.format(prepare_string_for_xml(line[s:e], True))
    if urls[-1][1] < len(line):
        yield prepare_string_for_xml(line[urls[-1][1] :])


def render_notes(notes: str, tag: str = 'p') -> Iterator[str]:
    current_lines: list[str] = []
    for line in notes.splitlines():
        if line:
            current_lines.append(''.join(render_note_line(line)))
        elif current_lines:
            yield '<{0}>{1}</{0}>'.format(tag, '\n'.join(current_lines))
            current_lines = []
    if current_lines:
        yield '<{0}>{1}</{0}>'.format(tag, '\n'.join(current_lines))


def slugify(text: str, max_length: int = 60) -> str:
    """Convert header text into a URL-safe slug suitable for element IDs."""
    if not text:
        return 'untitled'
    s = text.strip().lower()
    # replace HTML tags if present
    s = re.sub(r'<[^>]+>', '', s)
    # replace non-alphanumeric characters with hyphens
    s = re.sub(r'[^a-z0-9]+', '-', s)
    s = s.strip('-')
    if not s:
        return 'untitled'
    if len(s) > max_length:
        s = s[:max_length].rstrip('-')
    return s


def get_unique_id(base: str, counts: dict) -> str:
    """Return base unchanged on first use; append -1, -2, ... for duplicates. Mutates counts."""
    if base not in counts:
        counts[base] = 1
        return base
    counts[base] += 1
    return f'{base}-{counts[base] - 1}'


def generate_outline_html(headings: list) -> str:
    """Generate a nested HTML outline nav from a flat list of heading dicts."""
    out = ['<nav class="calibre-outline" aria-label="Document outline">']
    out.append(
        '<div class="calibre-search-box">'
        '<datalist id="calibre-search-history"></datalist>'
        '<input type="search" id="calibre-search-input"'
        ' placeholder="Search annotations\u2026" autocomplete="on"'
        ' list="calibre-search-history">'
        '<div class="calibre-search-nav">'
        '<button id="calibre-search-prev" title="Previous match">\u2191</button>'
        '<span id="calibre-search-count"></span>'
        '<button id="calibre-search-next" title="Next match">\u2193</button>'
        '</div>'
        '</div>'
    )
    if headings:
        out.append('<ul class="calibre-outline-list">')
        stack_level = 1
        for h in headings:
            lvl = max(1, min(6, int(h.get('level', 1))))
            # open nested lists as needed
            while lvl > stack_level:
                out.append('<ul>')
                stack_level += 1
            # close lists as needed
            while lvl < stack_level:
                out.append('</ul>')
                stack_level -= 1
            text = h.get('text', '').strip() or 'Untitled'
            hid = h.get('id')
            out.append(f'<li class="calibre-outline-item lvl-{lvl}"><a href="#{hid}">{prepare_string_for_xml(text)}</a></li>')
        # close remaining open lists
        while stack_level > 1:
            out.append('</ul>')
            stack_level -= 1
        out.append('</ul>')
    out.append('</nav>')
    return '\n'.join(out)


def friendly_username(user_type: str, user: str) -> str:
    key = user_type, user
    if key == ('web', '*'):
        return _('Anonymous Content server user')
    if key == ('local', 'viewer'):
        return _('Local E-book viewer user')
    return user


def annotation_title(atype: str, singular: bool = False) -> str:
    if singular:
        return {'bookmark': _('Bookmark'), 'highlight': pgettext('type of annotation', 'Highlight')}.get(atype, atype.title())
    return {'bookmark': _('Bookmarks'), 'highlight': _('Highlights')}.get(atype, atype.title())


def builtin_highlight_style_title(kind: str, which: str) -> str:
    # Keep in sync with builtin_friendly_name() in src/pyj/read_book/highlights.pyj
    if kind == 'decoration':
        return {
            'wavy': _('Red wavy underline'),
            'strikeout': _('Red strikeout'),
        }.get(which, which.title())
    return {
        'yellow': _('Yellow highlight'),
        'green': _('Green highlight'),
        'blue': _('Blue highlight'),
        'red': _('Pink highlight'),
        'purple': _('Purple highlight'),
    }.get(which, which.title())


def highlight_style_title(style_name: str, style: dict) -> str:
    # Custom styles store their display name in friendly_name; built-in styles
    # are identified by their kind/which pair.
    if style.get('type') == 'custom':
        return style.get('friendly_name') or style_name
    return builtin_highlight_style_title(style.get('kind') or 'color', style.get('which') or style_name)


class AnnotsResultsDelegate(ResultsDelegate):
    add_ellipsis = False
    emphasize_text = False
    has_icons = True

    def result_data(self, result: object) -> tuple[bool | None, str | None, str | None, str | None, bool | None]:
        if not isinstance(result, dict):
            return None, None, None, None, None
        full_text = result['text'].replace('\x1f', ' ')
        parts = full_text.split('\x1d', 2)
        before = after = ''
        if len(parts) > 2:
            before, text = parts[:2]
            after = parts[2].replace('\x1d', '')
        elif len(parts) == 2:
            before, text = parts
        else:
            text = parts[0]
        return False, before, text, after, bool(result.get('annotation', {}).get('notes'))


# }}}


def sorted_items(items: Iterable[JSONDict]) -> list[JSONDict]:
    from calibre.ebooks.epub.cfi.parse import cfi_sort_key

    def_spine = 999999999
    defval = cfi_sort_key(f'/{def_spine}')

    def sort_key(x: JSONDict) -> CFISortKey:
        x = x['annotation']
        atype = x['type']
        if atype == 'highlight':
            cfi = x.get('start_cfi')
            if cfi:
                spine_idx = x.get('spine_index', def_spine)
                cfi = f'/{spine_idx}{cfi}'
                return cfi_sort_key(cfi)
        elif atype == 'bookmark':
            if x.get('pos_type') == 'epubcfi':
                return cfi_sort_key(x['pos'], only_path=False)
        return defval

    return sorted(items, key=sort_key)


def css_for_highlight_style(style: dict) -> str:
    is_dark = is_dark_theme()
    kind = style.get('kind')
    ans = ''
    if kind == 'color':
        key = 'dark' if is_dark else 'light'
        val = style.get(key)
        if val is None:
            which = style.get('which')
            val = (builtin_colors_dark if is_dark else builtin_colors_light).get(which)
        if val is None:
            val = style.get('background-color')
        if val is not None:
            ans = f'background-color: {val}'
    elif 'background-color' in style:
        ans = 'background-color: ' + style['background-color']
        if 'color' in style:
            ans += '; color: ' + style['color']
    elif kind == 'decoration':
        which = style.get('which')
        if which is not None:
            q = builtin_decorations.get(which)
            if q is not None:
                ans = '; '.join(f'{k}: {v}' for k, v in q.items())
        else:
            ans = '; '.join(f'{k}: {v}' for k, v in style.items())
    return ans


class Export(Dialog):  # {{{
    prefs = gprefs
    pref_name = 'annots_export_format'

    def __init__(self, annots: Sequence[JSONDict], parent: QWidget | None = None) -> None:
        self.annotations = annots
        super().__init__(name='export-annotations', title=_('Export {} annotations').format(len(annots)), parent=parent)

    def file_type_data(self) -> tuple[str, str]:
        return _('calibre annotation collection'), 'calibre_annotation_collection'

    def initial_filename(self) -> str:
        return _('annotations')

    def setup_ui(self) -> None:
        self.l = l = QFormLayout(self)
        self.export_format = ef = QComboBox(self)
        ef.addItem(_('Plain text'), 'txt')
        ef.addItem(_('Markdown'), 'md')
        ef.addItem(_('HTML'), 'html')
        ef.addItem(*self.file_type_data())
        idx = ef.findData(self.prefs[self.pref_name])
        if idx > -1:
            ef.setCurrentIndex(idx)
        ef.currentIndexChanged.connect(self.save_format_pref)
        l.addRow(_('Format to export in:'), ef)
        l.addRow(self.bb)
        self.bb.clear()
        self.bb.addButton(QDialogButtonBox.StandardButton.Cancel)
        b = self.bb.addButton(_('Copy to clipboard'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.copy_to_clipboard)
        b.setIcon(QIcon.ic('edit-copy.png'))
        b = self.bb.addButton(_('Save to file'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.save_to_file)
        b.setIcon(QIcon.ic('save.png'))

    def save_format_pref(self) -> None:
        self.prefs[self.pref_name] = self.export_format.currentData()

    def copy_to_clipboard(self) -> None:
        cb = qapplication_or_fail().clipboard()
        assert cb is not None
        cb.setText(self.exported_data())
        self.accept()

    def save_to_file(self) -> None:
        fmt = self.export_format.currentData()
        filters = [(self.export_format.currentText(), [fmt])]
        path = choose_save_file(
            self,
            'annots-export-save',
            _('File for exports'),
            filters=filters,
            initial_filename=self.initial_filename() + '.' + fmt,
        )
        if path:
            data = self.exported_data().encode('utf-8')
            with open(path, 'wb') as f:
                f.write(codecs.BOM_UTF8)
                f.write(data)
            self.accept()

    def exported_data(self) -> str:
        fmt = self.export_format.currentData()
        db = current_db()
        if fmt == 'calibre_annotation_collection':
            return json.dumps(
                {
                    'version': 1,
                    'type': 'calibre_annotation_collection',
                    'annotations': self.annotations,
                },
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )

        def link_prefix_func(book_id: int, book_format: str, a: JSONDict) -> str:
            library_id = getattr(db, 'server_library_id', None)
            if library_id:
                library_id = '_hex_-' + library_id.encode('utf-8').hex()
                return f'calibre://view-book/{library_id}/{book_id}/{book_format}?open_at='
            return ''

        def _generate_markdown() -> str:
            lines: list[str] = []
            bid_groups: dict[int, list[JSONDict]] = {}
            for a in self.annotations:
                bid_groups.setdefault(a['book_id'], []).append(a)
            for book_id, group in bid_groups.items():
                root = ChapterGroup(level=1)
                for a in group:
                    root.add_annot(a)
                link_prefix = link_prefix_func(book_id, a['format'], a) or None

                lines.append('# ' + db.field_for('title', book_id))  # ty: ignore[unsupported-operator]
                lines.append('')
                root.render_as_text(lines, True, link_prefix)
                lines.append('')
            return '\n'.join(lines).strip()

        if fmt == 'html':
            # Build one ChapterGroup with per-book subgroups so we can render
            # a single self-contained HTML page.  Each annotation carries its
            # own _link_prefix so that viewer links are correct per-book.
            bid_groups: dict[int, list[JSONDict]] = {}
            for a in self.annotations:
                bid_groups.setdefault(a['book_id'], []).append(a)
            root = ChapterGroup(level=0)
            for book_id, group in bid_groups.items():
                lp = link_prefix_func(book_id, group[-1]['format'], group[-1]) or None
                book_title = db.field_for('title', book_id)
                book_group = root.group_for_title(book_title)  # ty: ignore[invalid-argument-type]
                for a in group:
                    book_group.add_annot(dict(a, _link_prefix=lp))
            return root.render_as_html()

        lines: list[str] = []
        bid_groups = {}
        as_markdown = fmt == 'md'
        for a in self.annotations:
            bid_groups.setdefault(a['book_id'], []).append(a)
        for book_id, group in bid_groups.items():
            root = ChapterGroup(level=1)
            for a in group:
                root.add_annot(a)
            link_prefix = link_prefix_func(book_id, a['format'], a) or None

            lines.append('# ' + db.field_for('title', book_id))  # ty: ignore[unsupported-operator]
            lines.append('')
            root.render_as_text(lines, as_markdown, link_prefix)
            lines.append('')
        return '\n'.join(lines).strip()


# }}}


def current_db() -> Cache:
    from calibre.gui2.ui import get_gui

    ans = getattr(current_db, 'ans', None)
    if ans is not None:
        return ans.new_api
    return get_gui(fail_if_absent=True).current_db.new_api


def annotation_only_groupings() -> dict[str, str]:
    """
    Return annotation-specific field names that can be used for grouping but are
    not present in the book field metadata (and therefore not in iter_all_groups).

    The key 'annot_timestamp' is a virtual field name used to group by the
    annotation's own creation date, as distinct from the book's Date Added
    field ('timestamp') which comes from the database.
    """
    return {
        'user': _('User'),
        'annot_timestamp': _('Annotation date'),
    }


BROWSE_ANNOTS_GROUP_BY_PREF = 'browse_annots_group_by'


def get_annotation_value(annotation: JSONDict, bid: int, field: str, db: Cache) -> object:
    """
    Get the value for a field from an annotation result, checking
    annotation-level fields first and falling back to book metadata.
    """
    val = annotation.get(field)
    if val is None:
        val = annotation.get('annotation', {}).get(field)
    if val is None:
        val = db.field_for(field, bid)
    return val


def get_group_key(result: JSONDict, field: str, db: Cache) -> tuple[tuple[object, ...], str]:
    """
    Return (sort_key, display_label) for an annotation result grouped by field.

    field is a string naming a field in the annotation row (e.g. 'format',
    'annot_type', 'user', 'annot_timestamp') or a book metadata field
    accessible via db.field_for (e.g. 'title', 'authors', 'tags').

    sort_key is a tuple suitable for use as a dict key and for natural ordering.
    display_label is a localized human-readable string for the group header.
    """
    fm = db.field_metadata
    dt = fm.get(field, {}).get('datatype')
    bid = result['book_id']

    match field:
        case 'title':
            title = cast('str', db.field_for('title', bid))
            return (primary_sort_key(title), bid), title
        case 'authors':
            authors = db.field_for('authors', bid)
            sort_key = primary_sort_key(authors_to_sort_string(authors))
            text = authors_to_string(authors)
            return (sort_key, text), text or _('Unknown author')
        case 'user':
            user = friendly_username(result['user_type'], result['user'])
            return (primary_sort_key(user), user), user
        case 'annot_timestamp':
            ts = result.get('annotation', {}).get('timestamp', '')
            df = 'dd MMM yyyy'
            if 'd' in df:
                qdt = QDateTime.fromString(ts, Qt.DateFormat.ISODate)
                if qdt.isValid():
                    qdt = qdt.toLocalTime()
                    qdate = qdt.date()
                    jd = qdate.toJulianDay()
                else:
                    qdate = QDateTime.currentDateTime().date()
                    jd = qdate.toJulianDay()
                today = QDateTime.currentDateTime().toLocalTime().date()
                days_past = today.toJulianDay() - jd
                loc = QLocale.system()
                label = loc.toString(qdate, loc.dateFormat(QLocale.FormatType.ShortFormat))
                if not label:
                    label = _('Unknown date')
                return (days_past, label), label
            else:  # Assume it's a year
                year = QDateTime.fromString(ts, Qt.DateFormat.ISODate).date().year()
                current_year = QDateTime.currentDateTime().date().year()
                years_past = current_year - year
                label = str(year) if year > 0 else _('Unknown year')
                return (years_past, label), label
        case field if dt == 'datetime':
            ts = cast('datetime | None', db.field_for(field, bid))
            df = fm[field].get('display', {}).get('date_format') or 'dd MMM yyyy'
            qdt = qt_from_dt(ts) if ts else UNDEFINED_QDATETIME
            if 'd' in df:
                if qdt.isValid():
                    # Bucket the timestamps by discrete day, using the system's local timezone
                    qdt = qdt.toLocalTime()
                    qdate = qdt.date()
                    jd = qdate.toJulianDay()
                else:
                    qdate = QDateTime.currentDateTime().date()
                    jd = qdate.toJulianDay()
                # Store the number of days in the past so we get the natural sort order
                today = QDateTime.currentDateTime().toLocalTime().date()
                days_past = today.toJulianDay() - jd
                loc = QLocale.system()
                label = loc.toString(qdate, loc.dateFormat(QLocale.FormatType.ShortFormat)) or _('Unknown date')
                return (days_past, label), label
            else:  # Assume it's a year
                year = qdt.date().year()
                current_year = QDateTime.currentDateTime().date().year()
                years_past = current_year - year
                label = str(year) if year > 0 else _('Unknown year')
                return (years_past, label), label

    # Generic fallback
    val = get_annotation_value(result, bid, field, db)
    if dt == 'rating':
        # rating val is an int 0–10 (0 and None both mean unrated)
        ival = int(cast('int | None', val) or 0)
        if not ival:
            unrated = _('Unrated')
            return (0, unrated), unrated
        allow_half = fm.get(field, {}).get('display', {}).get('allow_half_stars', False)
        label = rating_to_stars(ival, allow_half)
        return (ival, label), label
    if not val:
        # Use a type-compatible sentinel so that missing-value groups sort
        # correctly alongside non-missing groups.  The non-missing path uses
        # primary_sort_key(val) for text fields (bytes) and val directly for
        # everything else, so the sentinel must match that type.
        if dt == 'text':
            missing_sk = primary_sort_key('')
        elif dt == 'int':
            missing_sk = -1
        elif dt == 'float':
            missing_sk = -1.0
        elif dt == 'bool':
            missing_sk = False
        else:
            # series, enumeration, comments, composite, or unknown – all
            # treated as string-like by the non-missing path below.
            missing_sk = ''
        return (missing_sk,), _('Unknown')
    label = str(val)
    sort_key = primary_sort_key(val) if dt == 'text' else val
    return (sort_key, label), label


def get_group_keys_list(result: JSONDict, field: str, db: Cache) -> list[tuple[tuple[object, ...], str]]:
    """
    Return a list of (sort_key, display_label) pairs for an annotation result
    grouped by field.

    For multi-valued fields (e.g. tags, languages) the list contains one entry
    per value so that the result appears under every applicable group.  For
    single-valued fields the list always contains exactly one entry.
    """
    if field in ('title', 'user', 'annot_timestamp'):
        key, label = get_group_key(result, field, db)
        return [(key, label)]

    bid = result['book_id']
    fm = db.field_metadata
    fm_entry = fm.get(field, {})
    is_multiple = bool(fm_entry.get('is_multiple'))

    if not is_multiple:
        key, label = get_group_key(result, field, db)
        return [(key, label)]

    # Multi-valued field: yield one entry per value
    vals = cast('Iterable[str] | None', db.field_for(field, bid))
    if not vals:
        ungrouped = all_groupings().get(field) or _('Unknown')
        if field == 'authors':
            ungrouped = _('Unknown author')
        return [((primary_sort_key(''),), ungrouped)]

    dt = fm_entry.get('datatype')
    entries: list[tuple[tuple[object, ...], str]] = []
    for v in vals:
        v_str = str(v)
        if field == 'authors':
            sk = primary_sort_key(authors_to_sort_string((v,)))
        elif dt == 'text':
            sk = primary_sort_key(v_str)
        else:
            sk = v
        entries.append(((sk, v_str), v_str))
    return entries


class ResultsList(QTreeWidget):
    current_result_changed = pyqtSignal(object)
    open_annotation = pyqtSignal(object, object, object)
    show_book = pyqtSignal(object, object)
    delete_requested = pyqtSignal()
    export_requested = pyqtSignal()
    edit_annotation = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None) -> None:
        QTreeWidget.__init__(self, parent)
        self.setHeaderHidden(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)
        self.delegate = AnnotsResultsDelegate(self)
        self.setItemDelegate(self.delegate)
        self.section_font = QFont(self.font())
        self.itemDoubleClicked.connect(self.item_activated)
        self.section_font.setItalic(True)
        self.currentItemChanged.connect(self.current_item_changed)
        self.number_of_results = 0
        self.item_map: list[QTreeWidgetItem] = []
        self.icon_size = 12
        self.setIconSize(QSize(self.icon_size, self.icon_size))

    def show_context_menu(self, pos: QPoint) -> None:
        item = self.itemAt(pos)
        if item is not None:
            result = item.data(0, Qt.ItemDataRole.UserRole)
        else:
            result = None
        items = self.selectedItems()
        m = QMenu(self)
        if item is not None and isinstance(result, dict):
            m.addAction(QIcon.ic('viewer.png'), _('Open in viewer'), partial(self.item_activated, item))
            m.addAction(QIcon.ic('lt.png'), _('Show in calibre'), partial(self.show_in_calibre, item))
            if result.get('annotation', {}).get('type') == 'highlight':
                m.addAction(QIcon.ic('modified.png'), _('Edit notes'), partial(self.edit_notes, item))
        if items:
            m.addSeparator()
            m.addAction(
                QIcon.ic('save.png'),
                ngettext('Export selected item', 'Export {} selected items', len(items)).format(len(items)),
                self.export_requested.emit,
            )
            m.addAction(
                QIcon.ic('trash.png'),
                ngettext('Delete selected item', 'Delete {} selected items', len(items)).format(len(items)),
                self.delete_requested.emit,
            )
        m.addSeparator()
        m.addAction(QIcon.ic('plus.png'), _('Expand all'), self.expandAll)
        m.addAction(QIcon.ic('minus.png'), _('Collapse all'), self.collapseAll)
        m.exec(self.mapToGlobal(pos))

    def edit_notes(self, item: QTreeWidgetItem) -> None:
        r = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(r, dict):
            self.edit_annotation.emit(r['id'], r['annotation'])

    def show_in_calibre(self, item: QTreeWidgetItem) -> None:
        r = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(r, dict):
            self.show_book.emit(r['book_id'], r['format'])

    def item_activated(self, item: QTreeWidgetItem) -> None:
        r = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(r, dict):
            self.open_annotation.emit(r['book_id'], r['format'], r['annotation'])

    def set_results(self, results: Iterable[JSONDict], emphasize_text: bool, group_order: Sequence[str] = ('title',)) -> None:
        self.clear()
        self.delegate.emphasize_text = emphasize_text
        self.number_of_results = 0
        self.item_map = []

        # Ensure deepest level is always the book title
        if not group_order:
            group_order = ('title',)
        if group_order[-1] != 'title':
            group_order = tuple(group_order) + ('title',)

        db = current_db()

        tree: dict[tuple[object, ...], dict] = {}

        def insert_result(result: JSONDict, fields: Sequence[str], node: dict[tuple[object, ...], dict]) -> None:
            if not fields:
                return
            field = fields[0]
            rest = fields[1:]
            # Multi-valued fields expand the result into multiple groups
            for key, label in get_group_keys_list(result, field, db):
                if key not in node:
                    node[key] = {'label': label, 'children': {}, 'results': []}
                if rest:
                    insert_result(result, rest, node[key]['children'])
                else:
                    node[key]['results'].append(result)

        for result in results:
            insert_result(result, group_order, tree)

        self.add_children(None, tree)
        if self.item_map:
            self.setCurrentItem(self.item_map[0])

    def current_item_changed(self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None) -> None:
        if current is not None:
            r = current.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(r, dict):
                self.current_result_changed.emit(r)
        else:
            self.current_result_changed.emit(None)

    def show_next(self, backwards: bool = False) -> None:
        item = self.currentItem()
        if item is None:
            return
        i = int(item.data(0, Qt.ItemDataRole.UserRole + 1))
        i += -1 if backwards else 1
        i %= self.number_of_results
        self.setCurrentItem(self.item_map[i])

    def add_children(self, parent_item: QTreeWidgetItem | None, children: dict[tuple[object, ...], dict]) -> None:
        """
        Create child items under a parent of the annotations tree.
        """
        from calibre.gui2.viewer.highlights import decoration_for_style

        is_dark = is_dark_theme()
        dpr = self.devicePixelRatioF()
        for key, entry in sorted(children.items(), key=lambda kv: kv[0]):
            item = QTreeWidgetItem([entry['label']], 1)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setFont(0, self.section_font)
            item.setData(0, Qt.ItemDataRole.UserRole, key)
            if parent_item is None:
                self.addTopLevelItem(item)
            else:
                parent_item.addChild(item)
            item.setExpanded(True)
            if entry['children']:
                self.add_children(item, entry['children'])
            for result in sorted_items(entry['results']):
                res_item = QTreeWidgetItem(item, [' '], 2)
                self.item_map.append(res_item)
                res_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemNeverHasChildren)
                res_item.setData(0, Qt.ItemDataRole.UserRole, result)
                res_item.setData(0, Qt.ItemDataRole.UserRole + 1, self.number_of_results)
                self.number_of_results += 1
                a = result.get('annotation')
                if a and (s := a.get('style')):
                    dec = decoration_for_style(self.palette(), s, self.icon_size, dpr, is_dark)
                    if dec:
                        res_item.setData(0, Qt.ItemDataRole.DecorationRole, dec)

    @property
    def selected_annot_ids(self) -> Iterator[int]:
        for item in self.selectedItems():
            yield item.data(0, Qt.ItemDataRole.UserRole)['id']

    @property
    def selected_annotations(self) -> Iterator[JSONDict]:
        for item in self.selectedItems():
            x = item.data(0, Qt.ItemDataRole.UserRole)
            ans = x['annotation'].copy()
            for key in ('book_id', 'format', 'user_type', 'user'):
                ans[key] = x[key]
            yield ans

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        assert event is not None

        if event.matches(QKeySequence.StandardKey.Delete):
            self.delete_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_F2:
            item = self.currentItem()
            if item:
                self.edit_notes(item)
                event.accept()
                return
        return QTreeWidget.keyPressEvent(self, event)

    @property
    def tree_state(self) -> TreeState:
        ans: TreeState = {'closed': set()}
        item = self.currentItem()
        if item is not None:
            ans['current'] = item.data(0, Qt.ItemDataRole.UserRole)
        for item in (self.topLevelItem(i) for i in range(self.topLevelItemCount())):
            assert item is not None
            if not item.isExpanded():
                ans['closed'].add(item.data(0, Qt.ItemDataRole.UserRole))
        return ans

    @tree_state.setter
    def tree_state(self, state: TreeState) -> None:
        closed = state['closed']
        for item in (self.topLevelItem(i) for i in range(self.topLevelItemCount())):
            assert item is not None
            if item.data(0, Qt.ItemDataRole.UserRole) in closed:
                item.setExpanded(False)

        cur = state.get('current')
        if cur is not None:
            for item in self.item_map:
                if item.data(0, Qt.ItemDataRole.UserRole) == cur:
                    self.setCurrentItem(item)
                    break


class ComboBox(QComboBox):
    def __init__(self, parent: QWidget, label: QLabel) -> None:
        super().__init__(parent)
        self.la = label

    def setVisible(self, visible: bool) -> None:
        super().setVisible(visible)
        self.la.setVisible(visible)


class Restrictions(QWidget):
    restrictions_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None, group_by: QWidget) -> None:
        self.restrict_to_book_ids: frozenset[int] = frozenset()
        self.icon_size = 12
        self.annotation_style_cache: dict[str, dict[str, JSONDict]] = {}
        QWidget.__init__(self, parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        v.addLayout(h)
        self.rla = QLabel(_('Restrict to') + ': ')
        h.addWidget(self.rla)
        la = QLabel(_('Type:'))
        h.addWidget(la)
        self.types_box = tb = ComboBox(self, la)
        tb.currentIndexChanged.connect(self.restrictions_changed)
        connect_lambda(tb.currentIndexChanged, tb, lambda tb: gprefs.set('browse_annots_restrict_to_type', tb.currentData()))
        la.setBuddy(tb)
        tb.setToolTip(_('Show only annotations of the specified type'))
        tb.setMinimumContentsLength(16)
        tb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        h.addWidget(tb)
        la = QLabel(_('User:'))
        h.addWidget(la)
        self.user_box = ub = ComboBox(self, la)
        ub.currentIndexChanged.connect(self.restrictions_changed)
        connect_lambda(ub.currentIndexChanged, ub, lambda ub: gprefs.set('browse_annots_restrict_to_user', ub.currentData()))
        la.setBuddy(ub)
        ub.setToolTip(_('Show only annotations created by the specified user'))
        h.addWidget(ub)
        h.addStretch(10)
        h = QHBoxLayout()
        self.restrict_to_books_cb = cb = QCheckBox('')
        self.update_book_restrictions_text()
        cb.setToolTip(_('Only show annotations from books that have been selected in the calibre library'))
        cb.setChecked(bool(gprefs.get('show_annots_from_selected_books_only', False)))
        cb.stateChanged.connect(self.show_only_selected_changed)
        h.addWidget(cb)
        h.addStretch(10)
        h.addWidget(group_by)
        v.addLayout(h)

    def update_book_restrictions_text(self) -> None:
        if not self.restrict_to_book_ids:
            t = _('&Show results from only selected books')
        else:
            t = ngettext(
                '&Show results from only the selected book',
                '&Show results from only the {} selected books',
                len(self.restrict_to_book_ids),
            ).format(len(self.restrict_to_book_ids))
        self.restrict_to_books_cb.setText(t)

    def show_only_selected_changed(self) -> None:
        self.restrictions_changed.emit()
        gprefs['show_annots_from_selected_books_only'] = bool(self.restrict_to_books_cb.isChecked())

    def selection_changed(self, restrict_to_book_ids: Iterable[int] | None) -> None:
        self.restrict_to_book_ids = frozenset(restrict_to_book_ids or set())
        self.update_book_restrictions_text()
        if self.restrict_to_books_cb.isChecked():
            self.restrictions_changed.emit()

    @property
    def effective_restrict_to_book_ids(self) -> frozenset[int] | None:
        return (self.restrict_to_book_ids or None) if self.restrict_to_books_cb.isChecked() else None

    def re_initialize(self, db: Cache, restrict_to_book_ids: Iterable[int] | None = None) -> None:
        self.restrict_to_book_ids = frozenset(restrict_to_book_ids or set())
        self.update_book_restrictions_text()
        tb = self.types_box
        before = tb.currentData()
        if not before:
            before = gprefs['browse_annots_restrict_to_type']
        tb.blockSignals(True)
        tb.clear()
        tb.addItem(' ', {})
        annotation_types = db.all_annotation_types()
        for atype in annotation_types:
            tb.addItem(annotation_title(atype), {'type': atype})
        if before:
            row = tb.findData(before)
            if row > -1:
                tb.setCurrentIndex(row)

        # Append highlight colors after the 'highlight' entry, if it exists
        highlight_row = tb.findData({'type': 'highlight'})
        if highlight_row > -1:
            from calibre.gui2.viewer.highlights import decoration_for_style

            dpr = self.devicePixelRatioF()
            is_dark = is_dark_theme()
            model = tb.model()
            assert isinstance(model, QStandardItemModel)
            all_styles = self.annotation_style_cache.get(db.library_id)
            if all_styles is None:
                all_styles = self.annotation_style_cache[db.library_id] = db.all_annotation_styles()
            for highlight_color_row, (style_name, style) in enumerate(all_styles.items(), 1):
                item = QStandardItem(highlight_style_title(style_name, style))
                item.setData({'type': 'highlight', 'style': style}, Qt.ItemDataRole.UserRole)
                dec = decoration_for_style(self.palette(), style, self.icon_size, dpr, is_dark)
                if dec:
                    item.setData(dec, Qt.ItemDataRole.DecorationRole)
                model.insertRow(highlight_row + highlight_color_row, item)

        tb.blockSignals(False)
        tb_is_visible = tb.count() > 2
        tb.setVisible(tb_is_visible)
        tb = self.user_box
        before = tb.currentData()
        if not before:
            before = gprefs['browse_annots_restrict_to_user']
        tb.blockSignals(True)
        tb.clear()
        tb.addItem(' ', ' ')
        for user_type, user in db.all_annotation_users():
            display_name = friendly_username(user_type, user)
            tb.addItem(display_name, f'{user_type}:{user}')
        if before:
            row = tb.findData(before)
            if row > -1:
                tb.setCurrentIndex(row)
        tb.blockSignals(False)
        ub_is_visible = tb.count() > 2
        tb.setVisible(ub_is_visible)
        self.rla.setVisible(tb_is_visible or ub_is_visible)
        self.setVisible(True)


def _save_annots_group_by_pref(gb: QComboBox) -> None:
    field = gb.currentData()
    if field:
        current_db().set_pref(BROWSE_ANNOTS_GROUP_BY_PREF, field)


class GroupOptions(QWidget):
    grouping_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None) -> None:
        QWidget.__init__(self, parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        la = QLabel(_('&Group by:'))
        h.addWidget(la)
        self.group_box = gb = QComboBox(self)
        gb.currentIndexChanged.connect(self.grouping_changed)
        connect_lambda(gb.currentIndexChanged, gb, _save_annots_group_by_pref)
        la.setBuddy(gb)
        gb.setToolTip(_('Display annotations grouped by this value'))
        gb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        h.addWidget(gb)

    @property
    def selected_field(self) -> str:
        """Return the currently selected grouping field name (string)."""
        return self.group_box.currentData() or 'title'

    @property
    def group_order(self) -> tuple[str, ...]:
        field = self.selected_field
        if field == 'title':
            return ('title',)
        return (field, 'title')

    def re_initialize(self, db: Cache) -> None:
        gb = self.group_box
        before = gb.currentData() or db.pref(BROWSE_ANNOTS_GROUP_BY_PREF, 'title')
        gb.blockSignals(True)
        gb.clear()
        font = QFont()
        font.setItalic(True)
        font.setBold(True)

        def add(label: str, field: str) -> None:
            gb.addItem(label, field)
            if before == field:
                gb.setItemData(gb.count() - 1, font, Qt.ItemDataRole.FontRole)

        # Title grouping
        add(_('Title'), 'title')
        # Annotation-specific fields first
        for field, display_name in annotation_only_groupings().items():
            add(display_name, field)
        gb.insertSeparator(gb.count())
        # All groupable DB fields
        fm = db.field_metadata
        for field, display_name in iter_all_groups(fm):
            add(display_name, field)
        if before:
            row = gb.findData(before)
            if row > -1:
                gb.setCurrentIndex(row)
        gb.blockSignals(False)


class BrowsePanel(QWidget):
    current_result_changed = pyqtSignal(object)
    open_annotation = pyqtSignal(object, object, object)
    show_book = pyqtSignal(object, object)
    delete_requested = pyqtSignal()
    export_requested = pyqtSignal()
    edit_annotation = pyqtSignal(object, object)

    def __init__(self, parent: AnnotationsBrowser) -> None:
        QWidget.__init__(self, parent)
        self.use_stemmer = parent.use_stemmer
        self.current_query: EffectiveQuery | None = None
        l = QVBoxLayout(self)

        h = QHBoxLayout()
        l.addLayout(h)
        self.search_box = sb = SearchBox(self)
        sb.initialize('library-annotations-browser-search-box')
        sb.cleared.connect(self.cleared, type=Qt.ConnectionType.QueuedConnection)
        le = sb.lineEdit()
        assert le is not None
        le.returnPressed.connect(self.show_next)
        le.setPlaceholderText(_('Enter words to search for'))
        h.addWidget(sb)

        self.next_button = nb = QToolButton(self)
        h.addWidget(nb)
        nb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        nb.setIcon(QIcon.ic('arrow-down.png'))
        nb.clicked.connect(self.show_next)
        nb.setToolTip(_('Find next match'))

        self.prev_button = nb = QToolButton(self)
        h.addWidget(nb)
        nb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        nb.setIcon(QIcon.ic('arrow-up.png'))
        nb.clicked.connect(self.show_previous)
        nb.setToolTip(_('Find previous match'))

        self.group_options = grp = GroupOptions(self)
        grp.grouping_changed.connect(self.grouping_changed)
        self.restrictions = rs = Restrictions(self, grp)
        rs.restrictions_changed.connect(self.effective_query_changed)
        self.use_stemmer.stateChanged.connect(self.effective_query_changed)
        l.addWidget(rs)

        self.results_list = rl = ResultsList(self)
        rl.current_result_changed.connect(self.current_result_changed)
        rl.open_annotation.connect(self.open_annotation)
        rl.show_book.connect(self.show_book)
        rl.edit_annotation.connect(self.edit_annotation)
        rl.delete_requested.connect(self.delete_requested)
        rl.export_requested.connect(self.export_requested)
        l.addWidget(rl)

    def re_initialize(self, restrict_to_book_ids: Iterable[int] | None = None) -> None:
        db = current_db()
        self.search_box.setFocus(Qt.FocusReason.OtherFocusReason)
        self.restrictions.re_initialize(db, restrict_to_book_ids or set())
        self.group_options.re_initialize(db)
        self.current_query = None
        self.results_list.clear()

    def selection_changed(self, restrict_to_book_ids: Iterable[int] | None) -> None:
        self.restrictions.selection_changed(restrict_to_book_ids)

    def grouping_changed(self) -> None:
        self.refresh()

    def sizeHint(self) -> QSize:
        return QSize(450, 600)

    @property
    def restrict_to_user(self) -> tuple[str, str] | None:
        user = self.restrictions.user_box.currentData()
        if user and ':' in user:
            user_type, user_name = user.split(':', 1)
            return user_type, user_name

    @property
    def effective_query(self) -> EffectiveQuery:

        le = self.search_box.lineEdit()
        assert le is not None
        text = le.text().strip()
        data = self.restrictions.types_box.currentData()
        atype, style = '', None
        if isinstance(data, dict):
            atype = data.get('type') or ''
            style = data.get('style')
        return {
            'fts_engine_query': text,
            'annotation_type': atype.strip(),
            'annotation_style': style,
            'restrict_to_user': self.restrict_to_user,
            'use_stemming': bool(self.use_stemmer.isChecked()),
            'restrict_to_book_ids': self.restrictions.effective_restrict_to_book_ids,
        }

    def cleared(self) -> None:
        self.current_query = None
        self.effective_query_changed()

    def do_find(self, backwards: bool = False) -> int | None:
        q = self.effective_query
        if q == self.current_query:
            self.results_list.show_next(backwards)
            return
        try:
            with BusyCursor():
                db = current_db()
                if not q['fts_engine_query']:
                    results = db.all_annotations(
                        restrict_to_user=q['restrict_to_user'],
                        limit=4096,
                        annotation_type=q['annotation_type'],
                        annotation_style=q['annotation_style'],
                        ignore_removed=True,
                        restrict_to_book_ids=q['restrict_to_book_ids'] or None,
                    )
                else:
                    q2 = q.copy()
                    q2['restrict_to_book_ids'] = q.get('restrict_to_book_ids') or None
                    results = db.search_annotations(highlight_start='\x1d', highlight_end='\x1d', snippet_size=64, ignore_removed=True, **q2)
                group_order = getattr(self.group_options, 'group_order', ('title',))
                self.results_list.set_results(results, bool(q['fts_engine_query']), group_order=group_order)
                self.current_query = q
        except FTSQueryError as err:
            return error_dialog(
                self,
                _('Invalid search expression'),
                '<p>'
                + _(
                    'The search expression: {0} is invalid. The search syntax used is the'
                    ' SQLite Full text Search Query syntax, <a href="{1}">described here</a>.'
                ).format(err.query, 'https://www.sqlite.org/fts5.html#full_text_query_syntax'),
                det_msg=str(err),
                show=True,
            )

    def effective_query_changed(self) -> None:
        self.do_find()

    def refresh(self) -> None:
        vbar = self.results_list.verticalScrollBar()
        if vbar:
            vpos = vbar.value()
        self.current_query = None
        self.do_find()
        vbar = self.results_list.verticalScrollBar()
        if vbar:
            vbar.setValue(vpos)

    def show_next(self) -> None:
        self.do_find()

    def show_previous(self) -> None:
        self.do_find(backwards=True)

    @property
    def selected_annot_ids(self) -> Iterator[int]:
        return self.results_list.selected_annot_ids

    @property
    def selected_annotations(self) -> Iterator[JSONDict]:
        return self.results_list.selected_annotations

    def save_tree_state(self) -> TreeState:
        return self.results_list.tree_state

    def restore_tree_state(self, state: TreeState) -> None:
        self.results_list.tree_state = state


class Details(QTextBrowser):
    def __init__(self, parent: QWidget | None) -> None:
        QTextBrowser.__init__(self, parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setOpenLinks(False)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        palette = self.palette()
        palette.setBrush(QPalette.ColorRole.Base, Qt.GlobalColor.transparent)
        self.setPalette(palette)
        self.setAcceptDrops(False)


class DetailsPanel(QWidget):
    open_annotation = pyqtSignal(object, object, object)
    show_book = pyqtSignal(object, object)
    edit_annotation = pyqtSignal(object, object)
    delete_annotation = pyqtSignal(object)

    def __init__(self, parent: QWidget | None) -> None:
        QWidget.__init__(self, parent)
        self.current_result: JSONDict | None = None
        l = QVBoxLayout(self)
        self.text_browser = tb = Details(self)
        tb.anchorClicked.connect(self.link_clicked)
        l.addWidget(tb)
        self.show_result(None)

    def link_clicked(self, qurl: QUrl) -> None:
        if qurl.scheme() == 'calibre':
            getattr(self, qurl.host())()
        else:
            safe_open_url(qurl)

    def open_result(self) -> None:
        if self.current_result is not None:
            r = self.current_result
            self.open_annotation.emit(r['book_id'], r['format'], r['annotation'])

    def delete_result(self) -> None:
        if self.current_result is not None:
            r = self.current_result
            self.delete_annotation.emit(r['id'])

    def edit_result(self) -> None:
        if self.current_result is not None:
            r = self.current_result
            self.edit_annotation.emit(r['id'], r['annotation'])

    def show_in_library(self) -> None:
        if self.current_result is not None:
            self.show_book.emit(self.current_result['book_id'], self.current_result['format'])

    def sizeHint(self) -> QSize:
        return QSize(450, 600)

    def set_controls_visibility(self, visible: bool) -> None:
        self.text_browser.setVisible(visible)

    def update_notes(self, annot: JSONDict) -> None:
        if self.current_result:
            self.current_result['annotation'] = annot
            self.show_result(self.current_result)

    def show_result(self, result_or_none: JSONDict | None) -> None:
        self.current_result = r = result_or_none
        if r is None:
            self.set_controls_visibility(False)
            return
        self.set_controls_visibility(True)
        db = current_db()
        book_id = r['book_id']
        title, authors = db.field_for('title', book_id), db.field_for('authors', book_id)
        authors = authors_to_string(authors)
        series, sidx = db.field_for('series', book_id), db.field_for('series_index', book_id)
        series_text = ''
        if series:
            use_roman_numbers = config['use_roman_numerals_for_series_number']
            series_text = f'{fmt_sidx(cast("float", sidx), use_roman=use_roman_numbers)} of {series}'  # series_index is a float
        annot = r['annotation']
        atype = annotation_title(annot['type'], singular=True)
        book_format = r['format']
        annot_text = ''
        a = prepare_string_for_xml
        highlight_css = ''

        paras: list[str] = []

        def p(text: str, tag: str = 'p') -> None:
            paras.append(f'<{tag}>{a(text)}</{tag}>')

        if annot['type'] == 'bookmark':
            p(annot['title'])
        elif annot['type'] == 'highlight':
            for line in annot['highlighted_text'].splitlines():
                p(line)
            notes = annot.get('notes')
            if notes:
                paras.append(
                    '<h4>{} (<a title="{}" href="calibre://edit_result">{}</a>)</h4>'.format(_('Notes'), _('Edit the notes of this highlight'), _('Edit'))
                )
                paras.extend(render_notes(notes))
            else:
                paras.append('<p><a title="{}" href="calibre://edit_result">{}</a></p>'.format(_('Add notes to this highlight'), _('Add notes')))
            if 'style' in annot:
                highlight_css = css_for_highlight_style(annot['style'])

        annot_text += '\n'.join(paras)
        date = render_timestamp(annot['timestamp'])

        text = '''
        <style>a {{ text-decoration: none }}</style>
        <h2 style="text-align: center">{title} [{book_format}]</h2>
        <div style="text-align: center">{authors}</div>
        <div style="text-align: center">{series}</div>
        <div>&nbsp;</div>
        <div>&nbsp;</div>

        <div>{dt}: {date}</div>
        <div>{ut}: {user}</div>
        <div>
            <a href="calibre://open_result" title="{ovtt}" style="margin-right: 20px">{ov}</a>
            <span>\xa0\xa0\xa0</span>
            <a title="{sictt}" href="calibre://show_in_library">{sic}</a>
        </div>
        <h3 style="text-align: left; {highlight_css}">{atype}</h3>
        {text}
        '''.format(
            title=a(cast('str', title)),
            authors=a(authors),
            series=a(series_text),
            book_format=a(book_format),
            atype=a(atype),
            text=annot_text,
            dt=_('Date'),
            date=a(date),
            ut=a(_('User')),
            user=a(friendly_username(r['user_type'], r['user'])),
            highlight_css=highlight_css,
            ov=a(_('Open in viewer')),
            sic=a(_('Show in calibre')),
            ovtt=a(_('View the book at this annotation in the calibre E-book viewer')),
            sictt=(_('Show this book in the main calibre book list')),
        )
        self.text_browser.setHtml(text)


class EditNotes(Dialog):
    def __init__(self, notes: str | None, parent: QWidget | None = None) -> None:
        self.initial_notes = notes
        Dialog.__init__(self, _('Edit notes for highlight'), 'library-annotations-browser-edit-notes', parent=parent)

    def setup_ui(self) -> None:
        self.notes_edit = QPlainTextEdit(self)
        if self.initial_notes:
            self.notes_edit.setPlainText(self.initial_notes)
        self.notes_edit.setMinimumWidth(400)
        self.notes_edit.setMinimumHeight(300)
        l = QVBoxLayout(self)
        l.addWidget(self.notes_edit)
        l.addWidget(self.bb)

    @property
    def notes(self) -> str:
        return self.notes_edit.toPlainText()


class AnnotationsBrowser(Dialog):
    open_annotation = pyqtSignal(object, object, object)
    show_book = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        self.current_restriction: Iterable[int] | None = None
        Dialog.__init__(
            self,
            _('Annotations browser'),
            'library-annotations-browser',
            parent=parent,
            default_buttons=QDialogButtonBox.StandardButton.Close,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setWindowIcon(QIcon.ic('highlight.png'))

    def do_open_annotation(self, book_id: int, fmt: str, annot: JSONDict) -> None:
        atype = annot['type']
        if atype == 'bookmark':
            if annot['pos_type'] == 'epubcfi':
                self.open_annotation.emit(book_id, fmt, annot['pos'])
        elif atype == 'highlight':
            x = 2 * (annot['spine_index'] + 1)
            self.open_annotation.emit(book_id, fmt, 'epubcfi(/{}{})'.format(x, annot['start_cfi']))

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() not in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            return Dialog.keyPressEvent(self, a0)

    def setup_ui(self) -> None:
        self.use_stemmer = us = QCheckBox(_('&Match on related words'))
        us.setChecked(gprefs['browse_annots_use_stemmer'])
        us.setToolTip(
            '<p>'
            + _(
                'With this option searching for words will also match on any related words (supported in several languages). For'
                ' example, in the English language: <i>correction</i> matches <i>correcting</i> and <i>corrected</i> as well'
            )
        )
        us.stateChanged.connect(lambda state: gprefs.set('browse_annots_use_stemmer', state != Qt.CheckState.Unchecked.value))

        l = QVBoxLayout(self)

        self.splitter = s = QSplitter(self)
        l.addWidget(s)
        s.setChildrenCollapsible(False)

        self.browse_panel = bp = BrowsePanel(self)
        bp.open_annotation.connect(self.do_open_annotation)
        bp.show_book.connect(self.show_book)
        bp.delete_requested.connect(self.delete_selected)
        bp.export_requested.connect(self.export_selected)
        bp.edit_annotation.connect(self.edit_annotation)
        s.addWidget(bp)

        self.details_panel = dp = DetailsPanel(self)
        s.addWidget(dp)
        dp.open_annotation.connect(self.do_open_annotation)
        dp.show_book.connect(self.show_book)
        dp.delete_annotation.connect(self.delete_annotation)
        dp.edit_annotation.connect(self.edit_annotation)
        bp.current_result_changed.connect(dp.show_result)

        h = QHBoxLayout()
        l.addLayout(h)
        h.addWidget(us), h.addStretch(10), h.addWidget(self.bb)
        self.delete_button = b = self.bb.addButton(_('&Delete all selected'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setToolTip(_('Delete the selected annotations'))
        b.setIcon(QIcon.ic('trash.png'))
        b.clicked.connect(self.delete_selected)
        self.export_button = b = self.bb.addButton(_('&Export all selected'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setToolTip(_('Export the selected annotations'))
        b.setIcon(QIcon.ic('save.png'))
        b.clicked.connect(self.export_selected)
        self.refresh_button = b = RightClickButton(self.bb)
        self.bb.addButton(b, QDialogButtonBox.ButtonRole.ActionRole)
        b.setText(_('&Refresh'))
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.refresh_menu = m = QMenu(self)
        act = m.addAction(_('Rebuild search index'))
        assert act is not None
        act.triggered.connect(self.rebuild)
        b.setMenu(m)
        b.setToolTip(_('Refresh annotations in case they have been changed since this window was opened'))
        b.setIcon(QIcon.ic('restart.png'))
        b.setPopupMode(QToolButton.ToolButtonPopupMode.DelayedPopup)
        b.clicked.connect(self.refresh)

    def delete_selected(self) -> int | None:
        ids = frozenset(self.browse_panel.selected_annot_ids)
        if not ids:
            return error_dialog(self, _('No selected annotations'), _('No annotations have been selected'), show=True)
        self.delete_annotations(ids)

    def export_selected(self) -> int | None:
        annots = tuple(self.browse_panel.selected_annotations)
        if not annots:
            return error_dialog(self, _('No selected annotations'), _('No annotations have been selected'), show=True)
        Export(annots, self).exec()

    def delete_annotations(self, ids: frozenset[int]) -> None:
        if confirm(
            ngettext(
                'Are you sure you want to <b>permanently</b> delete this annotation?',
                'Are you sure you want to <b>permanently</b> delete these {} annotations?',
                len(ids),
            ).format(len(ids)),
            'delete-annotation-from-browse',
            parent=self,
        ):
            db = current_db()
            db.delete_annotations(ids)
            self.browse_panel.refresh()

    def delete_annotation(self, annot_id: int) -> None:
        self.delete_annotations(frozenset({annot_id}))

    def edit_annotation(self, annot_id: int, annot: JSONDict) -> int | None:
        if annot.get('type') != 'highlight':
            return error_dialog(
                self,
                _('Cannot edit'),
                _('Editing is only supported for the notes associated with highlights'),
                show=True,
            )
        notes = annot.get('notes')
        d = EditNotes(notes, self)
        if d.exec() == QDialog.DialogCode.Accepted:
            notes = d.notes
            if notes and notes.strip():
                annot['notes'] = notes.strip()
            else:
                annot.pop('notes', None)
            db = current_db()
            db.update_annotations({annot_id: annot})
            self.details_panel.update_notes(annot)

    def show_dialog(self, restrict_to_book_ids: Iterable[int] | None = None) -> None:
        if self.parent() is None:
            self.browse_panel.effective_query_changed()
            self.exec()
        else:
            self.reinitialize(restrict_to_book_ids)
            self.show()
            self.raise_and_focus()
            QTimer.singleShot(80, self.browse_panel.effective_query_changed)

    def selection_changed(self) -> None:
        gui = self.parent()
        if self.isVisible() and gui is not None:
            from calibre.gui2.ui import Main

            assert isinstance(gui, Main)
            self.browse_panel.selection_changed(gui.library_view.get_selected_ids(as_set=True))

    def reinitialize(self, restrict_to_book_ids: Iterable[int] | None = None) -> None:

        self.current_restriction = restrict_to_book_ids
        self.browse_panel.re_initialize(restrict_to_book_ids or set())

    def refresh(self) -> None:
        state = self.browse_panel.save_tree_state()
        self.browse_panel.re_initialize(self.current_restriction)
        self.browse_panel.effective_query_changed()
        self.browse_panel.restore_tree_state(state)

    def rebuild(self) -> None:
        with BusyCursor():
            current_db().reindex_annotations()
        self.refresh()


if __name__ == '__main__':
    from calibre.library import db

    app = Application([])
    setattr(current_db, 'ans', db(os.path.expanduser('~/test library')))
    br = AnnotationsBrowser()
    br.reinitialize()
    br.show_dialog()
    del br
    del app
