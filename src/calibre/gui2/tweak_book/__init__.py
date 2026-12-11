#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import string
from typing import TYPE_CHECKING, cast

from calibre.spell.dictionary import Dictionaries, parse_lang_code
from calibre.utils.config import JSONConfig
from calibre.utils.localization import _

if TYPE_CHECKING:
    from kgcss import SerializeOptions

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.gui2.tweak_book.editor.image import Editor as ImageEditor
    from calibre.gui2.tweak_book.editor.widget import Editor as TextEditor

    EditorType = TextEditor | ImageEditor

CONTAINER_DND_MIMETYPE = 'application/x-calibre-container-name-list'
tprefs = JSONConfig('tweak_book_gui')
d = tprefs.defaults

d['editor_theme'] = None
d['editor_font_family'] = None
d['editor_font_size'] = 12
d['editor_line_wrap'] = True
d['editor_tab_stop_width'] = 2
d['editor_cursor_width'] = 1
d['editor_show_char_under_cursor'] = True
d['editor_css_color_preview'] = 'underline'
d['replace_entities_as_typed'] = True
d['preview_refresh_time'] = 2
d['choose_tweak_fmt'] = True
d['tweak_fmt_order'] = ['EPUB', 'KEPUB', 'AZW3']
d['update_metadata_from_calibre'] = True
d['nestable_dock_widgets'] = False
d['dock_top_left'] = 'horizontal'
d['dock_top_right'] = 'horizontal'
d['dock_bottom_left'] = 'horizontal'
d['dock_bottom_right'] = 'horizontal'
d['engine_preview_serif_family'] = None
d['engine_preview_sans_family'] = None
d['engine_preview_mono_family'] = None
d['preview_standard_font_family'] = 'serif'
d['preview_base_font_size'] = 18
d['preview_mono_font_size'] = 14
d['preview_minimum_font_size'] = 8
d['preview_sync_context'] = 0
d['preview_background'] = 'auto'
d['preview_foreground'] = 'auto'
d['preview_link_color'] = 'auto'
d['remove_existing_links_when_linking_sheets'] = True
d['charmap_favorites'] = list(
    map(
        ord,
        ('\xa0\u2002\u2003\u2009\xad‘’“”‹›«»‚„—–§¶†‡©®™→⇒•·°±−×÷¼½½¾…µ¢£€¿¡¨´¸ˆ˜ÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØŒŠÙÚÛÜÝŸÞßàáâãäåæçèéêëìíîïðñòóôõöøœšùúûüýÿþªºαΩ∞'),
    )
)
d['folders_for_types'] = {'style': 'styles', 'image': 'images', 'font': 'fonts', 'audio': 'audio', 'video': 'video'}
d['pretty_print_on_open'] = False
d['diff_beautify'] = False
d['diff_ignore_whitespace'] = False
d['disable_completion_popup_for_search'] = False
d['saved_searches'] = []
d['insert_tag_mru'] = ['p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'em', 'strong', 'td', 'tr']
d['manage_tag_list_collapsed_tags'] = []
d['spell_check_case_sensitive_sort'] = False
d['inline_spell_check'] = True
d['inline_grammar_check'] = True
d['grammar_picky'] = False
d['grammar_deep_check'] = False
# Maps the ids of disabled grammar rules to their descriptions
d['grammar_disabled_rules'] = {}
# Whether to use the GPU for the neural networks used for grammar checking: auto, on or off
d['grammar_gpu_mode'] = 'auto'
d['grammar_suggestion_kinds'] = ['grammar', 'fluency', 'clarity']
d['custom_themes'] = {}
d['remove_unused_classes'] = False
d['merge_identical_selectors'] = False
d['merge_identical_selectors'] = False
d['merge_rules_with_identical_properties'] = False
d['remove_unreferenced_sheets'] = True
d['global_book_toolbar'] = [
    'new-file',
    'open-book',
    'save-book',
    None,
    'global-undo',
    'global-redo',
    'create-checkpoint',
    None,
    'donate',
    'user-manual',
]
d['global_tools_toolbar'] = [
    'check-book',
    'spell-check-book',
    'grammar-check-book',
    'edit-toc',
    'insert-character',
    'manage-fonts',
    'smarten-punctuation',
    'remove-unused-css',
    'show-reports',
]
d['global_plugins_toolbar'] = []
d['editor_common_toolbar'] = [('editor-' + x) if x else None for x in ('undo', 'redo', None, 'cut', 'copy', 'paste', 'smart-comment')]
d['editor_css_toolbar'] = ['pretty-current', 'editor-sort-css', 'insert-image']
d['editor_xml_toolbar'] = ['pretty-current', 'insert-tag']
d['editor_html_toolbar'] = [
    'fix-html-current',
    'pretty-current',
    'insert-image',
    'insert-hyperlink',
    'insert-tag',
    'change-paragraph',
]
d['editor_format_toolbar'] = [
    ('format-text-' + x) if x else x
    for x in (
        'bold',
        'italic',
        'underline',
        'strikethrough',
        'subscript',
        'superscript',
        None,
        'color',
        'background-color',
        None,
        'justify-left',
        'justify-center',
        'justify-right',
        'justify-fill',
    )
]
d['spell_check_case_sensitive_search'] = False
d['add_cover_preserve_aspect_ratio'] = False
d['templates'] = {}
d['auto_close_tags'] = True
d['restore_book_state'] = True
d['editor_accepts_drops'] = True
d['toolbar_icon_size'] = 24
d['insert_full_screen_image'] = False
d['preserve_aspect_ratio_when_inserting_image'] = False
d['file_list_shows_full_pathname'] = False
d['auto_link_stylesheets'] = True
d['check_external_link_anchors'] = True
d['remove_ncx'] = True
d['html_transform_scope'] = 'current'
d['check_book_skipped_rules'] = {}
d['check_book_accessibility'] = False
del d

ucase_map = {l: string.ascii_uppercase[i] for i, l in enumerate(string.ascii_lowercase)}


def capitalize(x: str) -> str:
    return ucase_map[x[0]] + x[1:]


_current_container: Container | None = None


def current_container() -> Container:
    # Callers only use this while a book is open
    return cast('Container', _current_container)


def css_serialize_options() -> SerializeOptions:
    "How stylesheets are written, with the indent of the editor"
    from kgcss import SerializeOptions

    return SerializeOptions(indent=' ' * tprefs['editor_tab_stop_width'])


def apply_css_serialize_options() -> None:
    "Use the editor preferences to write the stylesheets of the current book"
    if _current_container is not None:
        _current_container.css_serialize_options = css_serialize_options()


def set_current_container(container: Container | None) -> None:
    global _current_container
    _current_container = container
    apply_css_serialize_options()


class NonReplaceDict(dict):
    def __setitem__(self, k: object, v: object) -> None:
        if k in self:
            raise ValueError(f'The key {k} is already present')
        dict.__setitem__(self, k, v)


actions = NonReplaceDict()
editors = NonReplaceDict()
toolbar_actions = NonReplaceDict()
editor_toolbar_actions = {
    'format': NonReplaceDict(),
    'html': NonReplaceDict(),
    'xml': NonReplaceDict(),
    'css': NonReplaceDict(),
}

TOP = object()
dictionaries = Dictionaries()


def editor_name(editor: object) -> str | None:
    for n, ed in editors.items():
        if ed is editor:
            return n


def set_book_locale(lang: str | None) -> None:
    dictionaries.initialize()
    try:
        dictionaries.default_locale = parse_lang_code(lang)
        if dictionaries.default_locale.langcode == 'und':
            raise ValueError('')
    except ValueError:
        dictionaries.default_locale = dictionaries.ui_locale
    from calibre.gui2.tweak_book.editor.syntax.html import refresh_spell_check_status

    refresh_spell_check_status()


def verify_link(url: str, name: str | None = None) -> bool | None:
    if _current_container is None or name is None:
        return None
    try:
        target = _current_container.href_to_name(url, name)
    except ValueError:
        return False  # Absolute URLs that point to a different drive on windows cause this
    if _current_container.has_name(target):
        return True
    if url.startswith('#'):
        return True
    if url.partition(':')[0] in {'http', 'https', 'mailto'}:
        return True
    return False


def update_mark_text_action(ed: EditorType | None = None) -> None:
    has_mark = False
    if ed is not None and ed.has_line_numbers:
        # only the text editor has line numbers
        has_mark = bool(ed.selected_text) or not ed.has_marked_text
    ac = actions['mark-selected-text']
    ac.setText(ac.default_text if has_mark else _('&Unmark marked text'))
