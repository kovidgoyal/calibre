#!/usr/bin/env python
# Copyright (C) 2006-2010 Søren Roug, European Environment Agency
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA
#
# Contributor(s):
#
# import pdb
# pdb.set_trace()

import re
from collections import defaultdict
from xml.dom import Node
from xml.sax import handler
from xml.sax.saxutils import escape, quoteattr

from .namespaces import (  # ruff: ignore[unused-import]
    ANIMNS,
    CHARTNS,
    CONFIGNS,
    DCNS,
    DR3DNS,
    DRAWNS,
    FONS,
    FORMNS,
    LOEXTNS,
    MATHNS,
    METANS,
    NUMBERNS,
    OFFICENS,
    PRESENTATIONNS,
    SCRIPTNS,
    SMILNS,
    STYLENS,
    SVGNS,
    TABLENS,
    TEXTNS,
    XLINKNS,
)
from .opendocument import load
from .text import H, P

# Handling of styles
#
# First there are font face declarations. These set up a font style that will be
# referenced from a text-property. The declaration describes the font making
# it possible for the application to find a similar font should the system not
# have that particular one. The StyleToCSS stores these attributes to be used
# for the CSS2 font declaration.
#
# Then there are default-styles. These set defaults for various style types:
#  "text", "paragraph", "section", "ruby", "table", "table-column", "table-row",
#  "table-cell", "graphic", "presentation", "drawing-page", "chart".
# Since CSS2 can't refer to another style, ODF2XHTML add these to all
# styles unless overridden.
#
# The real styles are declared in the <style:style> element. They have a
# family referring to the default-styles, and may have a parent style.
#
# Styles have scope. The same name can be used for both paragraph and
# character etc. styles Since CSS2 has no scope we use a prefix. (Not elegant)
# In ODF a style can have a parent, these parents can be chained.


def direction(ruleset):
    """The text direction set in a style, or None to use the direction of the surrounding element"""
    return {'rl': 'rtl', 'lr': 'ltr'}.get(ruleset.get((STYLENS, 'writing-mode'), '')[:2])


def swap_sides(css, *properties):
    """Swap the left and right side of the properties"""
    ans = {}
    for name, val in css.items():
        if name.startswith(properties):
            if name.endswith('-left'):
                name = name[: -len('left')] + 'right'
            elif name.endswith('-right'):
                name = name[: -len('right')] + 'left'
        ans[name] = val
    return ans


class StyleToCSS:
    """The purpose of the StyleToCSS class is to contain the rules to convert
    ODF styles to CSS2. Since it needs the generic fonts, it would probably
    make sense to also contain the Styles in a dict as well..
    """

    def __init__(self):
        # Font declarations
        self.fontdict = {}

        # Fill-images from presentations for backgrounds
        self.fillimages = {}

        # Whether the text alignments start and end mean left and right in all text
        self.physical_align = False

        self.ruleconversions = {
            (DRAWNS, 'fill-image-name'): self.c_drawfillimage,
            (FONS, 'background-color'): self.c_fo,
            (FONS, 'border'): self.c_fo,
            (FONS, 'border-bottom'): self.c_fo,
            (FONS, 'border-left'): self.c_fo,
            (FONS, 'border-right'): self.c_fo,
            (FONS, 'border-top'): self.c_fo,
            (FONS, 'break-after'): self.c_break,  # Added by Kovid
            (FONS, 'break-before'): self.c_break,  # Added by Kovid
            (FONS, 'color'): self.c_fo,
            (FONS, 'font-family'): self.c_fo,
            (FONS, 'font-size'): self.c_fo,
            (FONS, 'font-style'): self.c_fo,
            (FONS, 'font-variant'): self.c_fo,
            (FONS, 'font-weight'): self.c_fo,
            (FONS, 'line-height'): self.c_fo,
            (FONS, 'margin'): self.c_fo,
            (FONS, 'margin-bottom'): self.c_fo,
            (FONS, 'margin-left'): self.c_fo,
            (FONS, 'margin-right'): self.c_fo,
            (FONS, 'margin-top'): self.c_fo,
            (FONS, 'min-height'): self.c_fo,
            (FONS, 'padding'): self.c_fo,
            (FONS, 'padding-bottom'): self.c_fo,
            (FONS, 'padding-left'): self.c_fo,
            (FONS, 'padding-right'): self.c_fo,
            (FONS, 'padding-top'): self.c_fo,
            (FONS, 'page-width'): self.c_page_width,
            (FONS, 'page-height'): self.c_page_height,
            (FONS, 'text-align'): self.c_text_align,
            (FONS, 'text-indent'): self.c_fo,
            (TABLENS, 'border-model'): self.c_border_model,
            (STYLENS, 'column-width'): self.c_width,
            (STYLENS, 'font-name'): self.c_fn,
            (STYLENS, 'horizontal-pos'): self.c_hp,
            (STYLENS, 'text-position'): self.c_text_position,
            (STYLENS, 'text-line-through-style'): self.c_text_line_through_style,
            (STYLENS, 'text-underline-style'): self.c_text_underline_style,
            (STYLENS, 'width'): self.c_width,
            # FIXME Should do style:vertical-pos here
        }

    def save_font(self, name, family, generic):
        """It is possible that the HTML browser doesn't know how to
        show a particular font. Fortunately ODF provides generic fallbacks.
        Unfortunately they are not the same as CSS2.
        CSS2: serif, sans-serif, cursive, fantasy, monospace
        ODF: roman, swiss, modern, decorative, script, system
        This method put the font and fallback into a dictionary
        """
        htmlgeneric = 'sans-serif'
        if generic == 'roman':
            htmlgeneric = 'serif'
        elif generic == 'swiss':
            htmlgeneric = 'sans-serif'
        elif generic == 'modern':
            htmlgeneric = 'monospace'
        elif generic == 'decorative':
            htmlgeneric = 'sans-serif'
        elif generic == 'script':
            htmlgeneric = 'monospace'
        elif generic == 'system':
            htmlgeneric = 'serif'
        self.fontdict[name] = (family, htmlgeneric)

    def c_drawfillimage(self, ruleset, sdict, rule, val):
        """Fill a figure with an image. Since CSS doesn't let you resize images
        this should really be implemented as an absolutely position <img>
        with a width and a height
        """
        # LibreOffice also writes the name of an image that is not in the file, for frames without a fill
        if val in self.fillimages and ruleset.get((DRAWNS, 'fill'), 'bitmap') == 'bitmap':
            sdict['background-image'] = f"url('{self.fillimages[val]}')"

    def c_fo(self, ruleset, sdict, rule, val):
        """XSL formatting attributes"""
        selector = rule[1]
        sdict[selector] = val

    def c_break(self, ruleset, sdict, rule, val):  # Added by Kovid
        property = 'page-' + rule[1]
        values = {
            'auto': 'auto',
            'column': 'always',
            'page': 'always',
            'even-page': 'left',
            'odd-page': 'right',
            'inherit': 'inherit',
        }
        sdict[property] = values.get(val, 'auto')

    def c_border_model(self, ruleset, sdict, rule, val):
        """Convert to CSS2 border model"""
        if val == 'collapsing':
            sdict['border-collapse'] = 'collapse'
        else:
            sdict['border-collapse'] = 'separate'

    def c_width(self, ruleset, sdict, rule, val):
        """Set width of box"""
        sdict['width'] = val

    def c_text_align(self, ruleset, sdict, rule, align):
        """Text align"""
        rtl = direction(ruleset) == 'rtl' and not self.physical_align
        if align == 'start':
            align = 'right' if rtl else 'left'
        elif align == 'end':
            align = 'left' if rtl else 'right'
        sdict['text-align'] = align

    def c_fn(self, ruleset, sdict, rule, fontstyle):
        """Generate the CSS font family
        A generic font can be found in two ways. In a <style:font-face>
        element or as a font-family-generic attribute in text-properties.
        """
        generic = ruleset.get((STYLENS, 'font-family-generic'))
        if generic is not None:
            self.save_font(fontstyle, fontstyle, generic)
        family, htmlgeneric = self.fontdict.get(fontstyle, (fontstyle, 'serif'))
        sdict['font-family'] = f'{family}, {htmlgeneric}'

    def c_text_position(self, ruleset, sdict, rule, tp):
        """Text position. This is used e.g. to make superscript and subscript
        This attribute can have one or two values.

        The first value must be present and specifies the vertical
        text position as a percentage that relates to the current font
        height or it takes one of the values sub or super. Negative
        percentages or the sub value place the text below the
        baseline. Positive percentages or the super value place
        the text above the baseline. If sub or super is specified,
        the application can choose an appropriate text position.

        The second value is optional and specifies the font height
        as a percentage that relates to the current font-height. If
        this value is not specified, an appropriate font height is
        used. Although this value may change the font height that
        is displayed, it never changes the current font height that
        is used for additional calculations.
        """
        textpos = tp.split(' ')
        if len(textpos) == 2 and textpos[0] != '0%':
            # Bug in OpenOffice. If vertical-align is 0% - ignore the text size.
            sdict['font-size'] = textpos[1]
        if textpos[0] == 'super':
            sdict['vertical-align'] = '33%'
        elif textpos[0] == 'sub':
            sdict['vertical-align'] = '-33%'
        else:
            sdict['vertical-align'] = textpos[0]

    def c_hp(self, ruleset, sdict, rule, hpos):
        # FIXME: Frames wrap-style defaults to 'parallel', graphics to 'none'.
        # It is properly set in the parent-styles, but the program doesn't
        # collect the information.
        wrap = ruleset.get((STYLENS, 'wrap'), 'parallel')
        # Can have: from-left, left, center, right, from-inside, inside, outside
        if hpos == 'center':
            sdict['margin-left'] = 'auto'
            sdict['margin-right'] = 'auto'
        # else:
        #     # force it to be *something* then delete it
        #     sdict['margin-left'] = sdict['margin-right'] = ''
        #     del sdict['margin-left'], sdict['margin-right']

        if hpos in ('right', 'outside'):
            if wrap in ('left', 'parallel', 'dynamic'):
                sdict['float'] = 'right'
            elif wrap == 'run-through':
                sdict['position'] = 'absolute'  # Simulate run-through
                sdict['top'] = '0'
                sdict['right'] = '0'
            else:  # No wrapping
                sdict['margin-left'] = 'auto'
                sdict['margin-right'] = '0px'
        elif hpos in ('left', 'inside'):
            if wrap in ('right', 'parallel', 'dynamic'):
                sdict['float'] = 'left'
            elif wrap == 'run-through':
                sdict['position'] = 'absolute'  # Simulate run-through
                sdict['top'] = '0'
                sdict['left'] = '0'
            else:  # No wrapping
                sdict['margin-left'] = '0px'
                sdict['margin-right'] = 'auto'
        elif hpos in ('from-left', 'from-inside'):
            if wrap in ('right', 'parallel'):
                sdict['float'] = 'left'
            else:
                sdict['position'] = 'relative'  # No wrapping
                if (SVGNS, 'x') in ruleset:
                    sdict['left'] = ruleset[(SVGNS, 'x')]

    def c_page_width(self, ruleset, sdict, rule, val):
        """Set width of box
        HTML doesn't really have a page-width. It is always 100% of the browser width
        """
        sdict['width'] = val

    def c_text_underline_style(self, ruleset, sdict, rule, val):
        """Set underline decoration
        HTML doesn't really have a page-width. It is always 100% of the browser width
        """
        if val and val != 'none':
            sdict['text-decoration'] = 'underline'

    def c_text_line_through_style(self, ruleset, sdict, rule, val):
        """Set underline decoration
        HTML doesn't really have a page-width. It is always 100% of the browser width
        """
        if val and val != 'none':
            sdict['text-decoration'] = 'line-through'

    def c_page_height(self, ruleset, sdict, rule, val):
        """Set height of box"""
        sdict['height'] = val

    def convert_styles(self, ruleset):
        """Rule is a tuple of (namespace, name). If the namespace is '' then
        it is already CSS2
        """
        sdict = {}
        for rule, val in ruleset.items():
            if rule[0] == '':
                sdict[rule[1]] = val
                continue
            method = self.ruleconversions.get(rule, None)
            if method:
                method(ruleset, sdict, rule, val)
        return sdict


class TagStack:
    def __init__(self):
        self.stack = []

    def push(self, tag, attrs):
        self.stack.append((tag, attrs))

    def pop(self):
        item = self.stack.pop()
        return item

    def stackparent(self):
        item = self.stack[-1]
        return item[1]

    def rfindattr(self, attr):
        """Find a tag with the given attribute"""
        for tag, attrs in self.stack:
            if attr in attrs:
                return attrs[attr]
        return None

    def count_tags(self, tag):
        c = 0
        for ttag, tattrs in self.stack:
            if ttag == tag:
                c = c + 1
        return c


special_styles = {
    'S-Emphasis': 'em',
    'S-Citation': 'cite',
    'S-Strong_20_Emphasis': 'strong',
    'S-Variable': 'var',
    'S-Definition': 'dfn',
    'S-Teletype': 'tt',
    'P-Heading_20_1': 'h1',
    'P-Heading_20_2': 'h2',
    'P-Heading_20_3': 'h3',
    'P-Heading_20_4': 'h4',
    'P-Heading_20_5': 'h5',
    'P-Heading_20_6': 'h6',
    # 'P-Caption':'caption',
    'P-Addressee': 'address',
    # 'P-List_20_Heading':'dt',
    # 'P-List_20_Contents':'dd',
    'P-Preformatted_20_Text': 'pre',
    # 'P-Table_20_Heading':'th',
    # 'P-Table_20_Contents':'td',
    # 'P-Text_20_body':'p'
}

# -----------------------------------------------------------------------------
#
# ODFCONTENTHANDLER
#
# -----------------------------------------------------------------------------


def positive_integer(val):
    """Parse an ODF positiveInteger attribute value, returning None if it is
    missing or invalid"""
    if val and val.isascii() and val.isdigit():
        ans = int(val)
        if ans > 0:
            return ans
    return None


class ODF2XHTML(handler.ContentHandler):
    """The ODF2XHTML parses an ODF file and produces XHTML"""

    def __init__(self, generate_css=True, embedable=False):
        # Tags
        self.generate_css = generate_css
        self.frame_stack = []
        self.list_number_map = defaultdict(lambda: 1)
        self.list_id_map = {}
        self.list_class_stack = []
        self.has_rtl_text = False
        self.page_direction = None
        self.elements = {
            (DCNS, 'title'): (self.s_processcont, self.e_dc_title),
            (DCNS, 'language'): (self.s_processcont, self.e_dc_contentlanguage),
            (DCNS, 'creator'): (self.s_processcont, self.e_dc_creator),
            (DCNS, 'description'): (self.s_processcont, self.e_dc_metatag),
            (DCNS, 'date'): (self.s_processcont, self.e_dc_metatag),
            (DRAWNS, 'custom-shape'): (self.s_custom_shape, self.e_custom_shape),
            (DRAWNS, 'frame'): (self.s_draw_frame, self.e_draw_frame),
            (DRAWNS, 'image'): (self.s_draw_image, None),
            (DRAWNS, 'fill-image'): (self.s_draw_fill_image, None),
            (DRAWNS, 'layer-set'): (self.s_ignorexml, None),
            (DRAWNS, 'object'): (self.s_draw_object, None),
            (DRAWNS, 'object-ole'): (self.s_draw_object_ole, None),
            (DRAWNS, 'page'): (self.s_draw_page, self.e_draw_page),
            (DRAWNS, 'text-box'): (self.s_draw_textbox, self.e_draw_textbox),
            (METANS, 'creation-date'): (self.s_processcont, self.e_dc_metatag),
            (METANS, 'generator'): (self.s_processcont, self.e_meta_generator),
            (METANS, 'initial-creator'): (self.s_processcont, self.e_dc_metatag),
            (METANS, 'keyword'): (self.s_processcont, self.e_dc_metatag),
            (NUMBERNS, 'boolean-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'currency-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'date-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'number-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'text-style'): (self.s_ignorexml, None),
            (OFFICENS, 'annotation'): (self.s_ignorexml, None),
            (OFFICENS, 'automatic-styles'): (self.s_office_automatic_styles, None),
            (OFFICENS, 'binary-data'): (self.s_ignorecont, None),
            (OFFICENS, 'document'): (self.s_office_document_content, self.e_office_document_content),
            (OFFICENS, 'document-content'): (self.s_office_document_content, self.e_office_document_content),
            (OFFICENS, 'forms'): (self.s_ignorexml, None),
            (OFFICENS, 'master-styles'): (self.s_office_master_styles, None),
            (OFFICENS, 'meta'): (self.s_ignorecont, None),
            (OFFICENS, 'presentation'): (self.s_office_presentation, self.e_office_presentation),
            (OFFICENS, 'spreadsheet'): (self.s_office_spreadsheet, self.e_office_spreadsheet),
            (OFFICENS, 'styles'): (self.s_office_styles, None),
            (OFFICENS, 'text'): (self.s_office_text, self.e_office_text),
            (OFFICENS, 'scripts'): (self.s_ignorexml, None),
            (OFFICENS, 'settings'): (self.s_ignorexml, None),
            (PRESENTATIONNS, 'notes'): (self.s_ignorexml, None),
            # (STYLENS, "default-page-layout"):(self.s_style_default_page_layout, self.e_style_page_layout),
            (STYLENS, 'default-page-layout'): (self.s_ignorexml, None),
            (STYLENS, 'default-style'): (self.s_style_default_style, self.e_style_default_style),
            (STYLENS, 'drawing-page-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'font-face'): (self.s_style_font_face, None),
            # (STYLENS, "footer"):(self.s_style_footer, self.e_style_footer),
            # (STYLENS, "footer-style"):(self.s_style_footer_style, None),
            (STYLENS, 'graphic-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'handout-master'): (self.s_ignorexml, None),
            # (STYLENS, "header"):(self.s_style_header, self.e_style_header),
            # (STYLENS, "header-footer-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "header-style"):(self.s_style_header_style, None),
            (STYLENS, 'master-page'): (self.s_style_master_page, None),
            (STYLENS, 'page-layout-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'page-layout'): (self.s_style_page_layout, self.e_style_page_layout),
            # (STYLENS, "page-layout"):(self.s_ignorexml, None),
            (STYLENS, 'paragraph-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'style'): (self.s_style_style, self.e_style_style),
            (STYLENS, 'table-cell-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'table-column-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'table-properties'): (self.s_style_handle_properties, None),
            (STYLENS, 'text-properties'): (self.s_style_handle_properties, None),
            (SVGNS, 'desc'): (self.s_ignorexml, None),
            (SVGNS, 'title'): (self.s_ignorecont, None),
            (TABLENS, 'covered-table-cell'): (self.s_ignorexml, None),
            (TABLENS, 'table-cell'): (self.s_table_table_cell, self.e_table_table_cell),
            (TABLENS, 'table-column'): (self.s_table_table_column, None),
            (TABLENS, 'table-row'): (self.s_table_table_row, self.e_table_table_row),
            (TABLENS, 'table'): (self.s_table_table, self.e_table_table),
            (TEXTNS, 'a'): (self.s_text_a, self.e_text_a),
            (TEXTNS, 'alphabetical-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'bibliography-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'bibliography-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'bookmark'): (self.s_text_bookmark, None),
            (TEXTNS, 'bookmark-start'): (self.s_text_bookmark, None),
            (TEXTNS, 'reference-mark-start'): (self.s_text_bookmark, None),  # Added by Kovid
            (TEXTNS, 'bookmark-ref'): (self.s_text_bookmark_ref, self.e_text_a),
            (TEXTNS, 'reference-ref'): (self.s_text_bookmark_ref, self.e_text_a),  # Added by Kovid
            (TEXTNS, 'bookmark-ref-start'): (self.s_text_bookmark_ref, None),
            (TEXTNS, 'change'): (self.s_text_change, None),
            (TEXTNS, 'deletion'): (self.s_text_deletion, self.e_text_deletion),
            (TEXTNS, 'h'): (self.s_text_h, self.e_text_h),
            (TEXTNS, 'illustration-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'line-break'): (self.s_text_line_break, None),
            (TEXTNS, 'linenumbering-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'list'): (self.s_text_list, self.e_text_list),
            (TEXTNS, 'list-item'): (self.s_text_list_item, self.e_text_list_item),
            (TEXTNS, 'list-level-style-bullet'): (
                self.s_text_list_level_style_bullet,
                self.e_text_list_level_style_bullet,
            ),
            (TEXTNS, 'list-level-style-number'): (
                self.s_text_list_level_style_number,
                self.e_text_list_level_style_number,
            ),
            (TEXTNS, 'list-style'): (None, None),
            (TEXTNS, 'note'): (self.s_text_note, None),
            (TEXTNS, 'note-body'): (self.s_text_note_body, self.e_text_note_body),
            (TEXTNS, 'note-citation'): (self.s_ignorecont, self.e_text_note_citation),
            (TEXTNS, 'notes-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'object-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'p'): (self.s_text_p, self.e_text_p),
            (TEXTNS, 's'): (self.s_text_s, None),
            (TEXTNS, 'span'): (self.s_text_span, self.e_text_span),
            (TEXTNS, 'tab'): (self.s_text_tab, None),
            (TEXTNS, 'table-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'table-of-content-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'user-index-source'): (self.s_text_x_source, self.e_text_x_source),
        }
        if embedable:
            self.set_embedable()
        self._resetobject()

    def set_plain(self):
        """Tell the parser to not generate CSS"""
        self.generate_css = False

    def set_embedable(self):
        """Tells the converter to only output the parts inside the <body>"""
        self.elements[(OFFICENS, 'text')] = (None, None)
        self.elements[(OFFICENS, 'spreadsheet')] = (None, None)
        self.elements[(OFFICENS, 'presentation')] = (None, None)
        self.elements[(OFFICENS, 'document-content')] = (None, None)

    def add_style_file(self, stylefilename, media=None):
        """Add a link to an external style file.
        Also turns of the embedding of styles in the HTML
        """
        self.use_internal_css = False
        self.stylefilename = stylefilename
        if media:
            self.metatags.append(f'<link rel="stylesheet" type="text/css" href="{stylefilename}" media="{media}"/>\n')
        else:
            self.metatags.append(f'<link rel="stylesheet" type="text/css" href="{stylefilename}"/>\n')

    def _resetfootnotes(self):
        # Footnotes and endnotes
        self.notedict = {}
        self.currentnote = 0
        self.notebody: list[str] = []

    def _resetobject(self):
        self.lines = []
        self._wfunc = self._wlines
        self.xmlfile = ''
        self.title = ''
        self.language = ''
        self.creator = ''
        self.data = []
        self.image_title = ''
        self.after_text_box = False  # see e_text_p()
        self.anchor_data = []  # for the anchors of headings, see e_text_h()
        self.deletion_stack = []
        self.deleted_bookmarks = {}  # changed region id -> anchor ids of the bookmarks deleted in it
        self.tagstack = TagStack()
        self.htmlstack = []
        self.pstack = []
        self.processelem = True
        self.processcont = True
        self.listtypes = {}
        self.headinglevels = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]  # level 0 to 10
        self.use_internal_css = True
        self.cs = StyleToCSS()
        self.anchors = {}

        # Style declarations
        self.stylestack = []
        self.styledict = {}
        self.currentstyle = None
        self.list_starts = {}

        self._resetfootnotes()

        # Tags from meta.xml
        self.metatags = []

    def writeout(self, s):
        if s != '':
            self._wfunc(s)

    def writedata(self):
        d = ''.join(self.data)
        if d != '':
            self.writeout(escape(d))

    def opentag(self, tag, attrs=None, block=False):
        """Create an open HTML tag"""
        if attrs is None:
            attrs = {}
        self.htmlstack.append((tag, attrs, block))
        a = []
        for key, val in attrs.items():
            a.append(f'''{key}={quoteattr(val)}''')
        if len(a) == 0:
            self.writeout(f'<{tag}>')
        else:
            self.writeout('<{} {}>'.format(tag, ' '.join(a)))
        if block:
            self.writeout('\n')

    def closetag(self, tag, block=True):
        """Close an open HTML tag"""
        self.htmlstack.pop()
        self.writeout(f'</{tag}>')
        if block:
            self.writeout('\n')

    def emptytag(self, tag, attrs=None):
        if attrs is None:
            attrs = {}
        a = []
        for key, val in attrs.items():
            a.append(f'''{key}={quoteattr(val)}''')
        self.writeout('<{} {}/>\n'.format(tag, ' '.join(a)))

    # --------------------------------------------------
    # Interface to parser
    # --------------------------------------------------
    def characters(self, content):
        if self.processelem:
            self.anchor_data.append(content)
            if self.processcont:
                self.data.append(content)

    def startElementNS(self, name, qname, attrs):
        self.pstack.append((self.processelem, self.processcont))
        if self.processelem:
            method = self.elements.get(name, (None, None))[0]
            if method:
                self.handle_starttag(name, method, attrs)
            else:
                self.unknown_starttag(name, attrs)
        self.tagstack.push(name, attrs)

    def endElementNS(self, name, qname):
        stag, attrs = self.tagstack.pop()
        if self.processelem:
            method = self.elements.get(name, (None, None))[1]
            if method:
                self.handle_endtag(name, attrs, method)
            else:
                self.unknown_endtag(name, attrs)
        self.processelem, self.processcont = self.pstack.pop()

    # --------------------------------------------------
    def handle_starttag(self, tag, method, attrs):
        method(tag, attrs)

    def handle_endtag(self, tag, attrs, method):
        method(tag, attrs)

    def unknown_starttag(self, tag, attrs):
        pass

    def unknown_endtag(self, tag, attrs):
        pass

    def s_ignorexml(self, tag, attrs):
        """Ignore this xml element and all children of it
        It will automatically stop ignoring
        """
        self.processelem = False

    def s_ignorecont(self, tag, attrs):
        """Stop processing the text nodes"""
        self.processcont = False

    def s_processcont(self, tag, attrs):
        """Start processing the text nodes"""
        self.processcont = True

    def classname(self, attrs):
        """Generate a class name from a style name"""
        c = attrs.get((TEXTNS, 'style-name'), '')
        c = c.replace('.', '_')
        return c

    def get_anchor(self, name):
        """Create a unique anchor id for a href name"""
        if name not in self.anchors:
            # Changed by Kovid
            self.anchors[name] = f'anchor{len(self.anchors) + 1}'
        return self.anchors.get(name)

    def purgedata(self):
        self.data = []
        self.anchor_data = []

    # -----------------------------------------------------------------------------
    #
    # Handle meta data
    #
    # -----------------------------------------------------------------------------
    def e_dc_title(self, tag, attrs):
        """Get the title from the meta data and create a HTML <title>"""
        self.title = ''.join(self.data)
        # self.metatags.append('<title>{}</title>\n'.format(escape(self.title)))
        self.purgedata()

    def e_dc_metatag(self, tag, attrs):
        """Any other meta data is added as a <meta> element"""
        self.metatags.append('<meta name="{}" content={}/>\n'.format(tag[1], quoteattr(''.join(self.data))))
        self.purgedata()

    def e_meta_generator(self, tag, attrs):
        # OpenOffice and LibreOffice before 26.2 save left and right as start and
        # end, also in right-to-left text. LibreOffice reads its old files like this too.
        # https://bugs.documentfoundation.org/show_bug.cgi?id=37128
        generator = ''.join(self.data)
        version = re.search(r'/(\d+)\.(\d+)', generator)
        self.cs.physical_align = 'OpenOffice' in generator or (
            'LibreOffice' in generator and version is not None and (int(version[1]), int(version[2])) < (26, 2)
        )
        self.e_dc_metatag(tag, attrs)

    def e_dc_contentlanguage(self, tag, attrs):
        """Set the content language. Identifies the targeted audience"""
        self.language = ''.join(self.data)
        self.metatags.append(f'<meta http-equiv="content-language" content="{escape(self.language)}"/>\n')
        self.purgedata()

    def e_dc_creator(self, tag, attrs):
        """Set the content creator. Identifies the targeted audience"""
        self.creator = ''.join(self.data)
        self.metatags.append(f'<meta http-equiv="creator" content="{escape(self.creator)}"/>\n')
        self.purgedata()

    def s_custom_shape(self, tag, attrs):
        """A <draw:custom-shape> is made into a <div> in HTML which is then styled"""
        anchor_type = attrs.get((TEXTNS, 'anchor-type'), 'notfound')
        htmltag = 'div'
        name = 'G-' + attrs.get((DRAWNS, 'style-name'), '')
        if name == 'G-':
            name = 'PR-' + attrs.get((PRESENTATIONNS, 'style-name'), '')
        name = name.replace('.', '_')
        if anchor_type == 'paragraph':
            style = 'position:absolute;'
        elif anchor_type == 'char':
            style = 'position:absolute;'
        elif anchor_type == 'as-char':
            htmltag = 'div'
            style = ''
        else:
            style = 'position: absolute;'
        if (SVGNS, 'width') in attrs:
            style = style + 'width:' + attrs[(SVGNS, 'width')] + ';'
        if (SVGNS, 'height') in attrs:
            style = style + 'height:' + attrs[(SVGNS, 'height')] + ';'
        if (SVGNS, 'x') in attrs:
            style = style + 'left:' + attrs[(SVGNS, 'x')] + ';'
        if (SVGNS, 'y') in attrs:
            style = style + 'top:' + attrs[(SVGNS, 'y')] + ';'
        if self.generate_css:
            self.opentag(htmltag, {'class': name, 'style': style})
        else:
            self.opentag(htmltag)

    def e_custom_shape(self, tag, attrs):
        """End the <draw:frame>"""
        self.closetag('div')

    def s_draw_frame(self, tag, attrs):
        """A <draw:frame> is made into a <div> in HTML which is then styled"""
        self.frame_stack.append([])
        anchor_type = attrs.get((TEXTNS, 'anchor-type'), 'notfound')
        htmltag = 'div'
        name = 'G-' + attrs.get((DRAWNS, 'style-name'), '')
        if name == 'G-':
            name = 'PR-' + attrs.get((PRESENTATIONNS, 'style-name'), '')
        name = name.replace('.', '_')
        if anchor_type == 'paragraph':
            style = 'position:relative;'
        elif anchor_type == 'char':
            style = 'position:relative;'
        elif anchor_type == 'as-char':
            htmltag = 'div'
            style = ''
        else:
            style = 'position:absolute;'
        if (SVGNS, 'width') in attrs:
            style = style + 'width:' + attrs[(SVGNS, 'width')] + ';'
        if (SVGNS, 'height') in attrs:
            style = style + 'height:' + attrs[(SVGNS, 'height')] + ';'
        if (SVGNS, 'x') in attrs:
            # In right-to-left text the position is counted from the right, but
            # not that of the frames in a group, which have no anchor
            rtl = anchor_type != 'notfound' and next((x[1]['dir'] for x in reversed(self.htmlstack) if 'dir' in x[1]), 'ltr') == 'rtl'
            side = 'right' if rtl and 'float' not in self.cs.convert_styles(self.styledict.get(f'.{name}', {})) else 'left'
            style = style + f'{side}:' + attrs[(SVGNS, 'x')] + ';'
        if (SVGNS, 'y') in attrs:
            style = style + 'top:' + attrs[(SVGNS, 'y')] + ';'
        if self.generate_css:
            self.opentag(htmltag, {'class': name, 'style': style})
        else:
            self.opentag(htmltag)

    def e_draw_frame(self, tag, attrs):
        """End the <draw:frame>"""
        self.closetag('div')
        self.frame_stack.pop()

    def s_draw_fill_image(self, tag, attrs):
        name = attrs.get((DRAWNS, 'name'), 'NoName')
        imghref = attrs[(XLINKNS, 'href')]
        imghref = self.rewritelink(imghref)
        self.cs.fillimages[name] = imghref

    def rewritelink(self, imghref):
        """Intended to be overloaded if you don't store your pictures
        in a Pictures subfolder
        """
        return imghref

    def s_draw_image(self, tag, attrs):
        """A <draw:image> becomes an <img/> element"""
        if self.frame_stack:
            if self.frame_stack[-1]:
                return
            self.frame_stack[-1].append('img')
        parent = self.tagstack.stackparent()
        anchor_type = parent.get((TEXTNS, 'anchor-type'))
        imghref = attrs[(XLINKNS, 'href')]
        imghref = self.rewritelink(imghref)
        style = self.styledict.get('.G-' + parent.get((DRAWNS, 'style-name'), '').replace('.', '_'), {})
        is_decorative = 'true' in (style.get((DRAWNS, 'decorative')), style.get((LOEXTNS, 'decorative')))
        htmlattrs = {'alt': '' if is_decorative else self.image_title, 'src': imghref}
        if self.generate_css:
            if anchor_type != 'char':
                htmlattrs['style'] = 'display: block;'
        self.emptytag('img', htmlattrs)

    def s_draw_object(self, tag, attrs):
        """A <draw:object> is embedded object in the document (e.g. spreadsheet in presentation)."""
        return  # Added by Kovid
        objhref = attrs[(XLINKNS, 'href')]
        # Remove leading "./": from "./Object 1" to "Object 1"
        # objhref = objhref [2:]

        # Not using os.path.join since it fails to find the file on Windows.
        # objcontentpath = '/'.join([objhref, 'content.xml'])

        for c in self.document.childnodes:
            if c.folder == objhref:
                self._walknode(c.topnode)

    def s_draw_object_ole(self, tag, attrs):
        """A <draw:object-ole> is embedded OLE object in the document (e.g. MS Graph)."""
        try:
            class_id = attrs[(DRAWNS, 'class-id')]
        except KeyError:  # Added by Kovid to ignore <draw> without the right
            return  # attributes
        if class_id and class_id.lower() == '00020803-0000-0000-c000-000000000046':  # Microsoft Graph 97 Chart
            tagattrs = {'name': 'object_ole_graph', 'class': 'ole-graph'}
            self.opentag('a', tagattrs)
            self.closetag('a', tagattrs)

    def s_draw_page(self, tag, attrs):
        """A <draw:page> is a slide in a presentation. We use a <fieldset> element in HTML.
        Therefore if you convert a ODP file, you get a series of <fieldset>s.
        Override this for your own purpose.
        """
        name = attrs.get((DRAWNS, 'name'), 'NoName')
        stylename = attrs.get((DRAWNS, 'style-name'), '')
        stylename = stylename.replace('.', '_')
        masterpage = attrs.get((DRAWNS, 'master-page-name'), '')
        masterpage = masterpage.replace('.', '_')
        if self.generate_css:
            self.opentag('fieldset', {'class': f'DP-{stylename} MP-{masterpage}'})
        else:
            self.opentag('fieldset')
        self.opentag('legend')
        self.writeout(escape(name))
        self.closetag('legend')

    def e_draw_page(self, tag, attrs):
        self.closetag('fieldset')

    def s_draw_textbox(self, tag, attrs):
        style = ''
        if (FONS, 'min-height') in attrs:
            style = style + 'min-height:' + attrs[(FONS, 'min-height')] + ';'
        self.opentag('div')
        # self.opentag('div', {'style': style})

    def e_draw_textbox(self, tag, attrs):
        """End the <draw:text-box>"""
        self.closetag('div')

    def html_body(self, tag, attrs):
        self.writedata()
        if self.generate_css and self.use_internal_css:
            self.opentag('style', {'type': 'text/css'}, True)
            self.writeout('/*<![CDATA[*/\n')
            self.generate_stylesheet()
            self.writeout('/*]]>*/\n')
            self.closetag('style')
        self.purgedata()
        self.closetag('head')
        attrs = self.dir_attr(self.first_page_style())
        self.page_direction = attrs.get('dir')
        self.opentag('body', attrs, block=True)

    # background-color: white removed by Kovid for #9118
    # Specifying an explicit bg color prevents ebook readers
    # from successfully inverting colors
    # Added styling for endnotes
    default_styles = '''
img { width: 100%; height: 100%; }
* { padding: 0; margin: 0; }
body { margin: 0 1em; }
ol, ul { padding-left: 2em; }
ol[dir="rtl"], ul[dir="rtl"] { padding-left: 0; padding-right: 2em; }
[dir="rtl"] > li[dir="ltr"] { margin-left: 2em; }
[dir="ltr"] > li[dir="rtl"] { margin-right: 2em; }
[dir="rtl"] > li[dir="rtl"] > p[dir="ltr"] { margin-left: 2em; }
[dir="ltr"] > li[dir="ltr"] > p[dir="rtl"] { margin-right: 2em; }
li[dir] { text-align: start; }
[dir="rtl"] table, [dir="rtl"] div { max-width: 100%; }
[dir="rtl"] td table { width: 100%; }
a.citation { text-decoration: none }
h1.notes-header { page-break-before: always }
dl.notes dt { font-size: large }
dl.notes dt a { text-decoration: none }
dl.notes dd { page-break-after: always }
dl.notes dd:last-of-type { page-break-after: avoid }
'''

    def first_page_style(self):
        """The page style of the first paragraph or table"""

        def first_block(node):
            for x in node.childNodes:
                if x.nodeType == Node.ELEMENT_NODE and x.qname[0] != DRAWNS and x.qname != (TEXTNS, 'tracked-changes'):
                    ans = x if x.qname in ((TEXTNS, 'p'), (TEXTNS, 'h'), (TABLENS, 'table')) else first_block(x)
                    if ans is not None:
                        return ans

        block = first_block(self.document.body)
        if block is not None:
            name = ('T-' if block.qname[0] == TABLENS else 'P-') + (block.getAttrNS(block.qname[0], 'style-name') or '').replace('.', '_')
            page = '.MP-' + self.styledict.get(special_styles.get(name, '.' + name), {}).get('__master-page-name', '').replace('.', '_')
            if page in self.styledict:
                return page
        return '.MP-Standard' if '.MP-Standard' in self.styledict else next((x for x in self.styledict if x.startswith('.MP-')), '')

    def generate_stylesheet(self):
        for name in self.stylestack:
            styles = self.styledict.get(name)
            assert styles is not None
            default_direction = None
            # Preload with the family's default style
            if '__style-family' in styles and styles['__style-family'] in self.styledict:
                familystyle = self.styledict[styles['__style-family']].copy()
                default_direction = familystyle.pop((STYLENS, 'writing-mode'), None)
                del styles['__style-family']
                for style, val in styles.items():
                    familystyle[style] = val
                styles = familystyle
            # Resolve the remaining parent styles
            while '__parent-style-name' in styles and styles['__parent-style-name'] in self.styledict:
                parentstyle = self.styledict[styles['__parent-style-name']].copy()
                del styles['__parent-style-name']
                for style, val in styles.items():
                    parentstyle[style] = val
                styles = parentstyle
            if default_direction:
                # Only if none of the parent styles has a direction
                styles.setdefault((STYLENS, 'writing-mode'), default_direction)
            self.styledict[name] = styles
        # Write the styles to HTML
        self.writeout(self.default_styles)
        # Changed by Kovid to not write out endless copies of the same style
        css_styles = {}
        self.has_rtl_text = any(direction(styles) == 'rtl' for styles in self.styledict.values())
        for name in self.stylestack:
            styles = self.styledict.get(name)
            css2 = self.convert_styles(name, styles)
            css_styles.setdefault(tuple(css2.items()), []).append(name)
            if self.has_rtl_text and styles is not None and direction(styles) is None:
                # The direction comes from the page or table the style is used in
                rtl_css = self.convert_styles(name, styles | {(STYLENS, 'writing-mode'): 'rl-tb'})
                if rtl_css != css2:
                    # Undo the sides that are only in the rule for left-to-right text
                    unset = {k: '0' for k in css2 if k not in rtl_css and k.partition('-')[0] not in rtl_css}
                    # Styles based on a heading style have a class and all its properties
                    selector = f'{name}[dir="rtl"]' if name.startswith('.') else f'{name}[dir="rtl"]:not([class])'
                    css_styles.setdefault(tuple((rtl_css | unset).items()), []).append(selector)

        def filter_margins(css2):
            names = {k for k, v in css2}
            ignore = set()
            if {'margin-left', 'margin-right', 'margin-top', 'margin-bottom'}.issubset(names):
                # These come from XML and we cannot preserve XML attribute
                # order so we assume that margin is to be overridden See
                # https://bugs.launchpad.net/calibre/+bug/941134 and
                # https://bugs.launchpad.net/calibre/+bug/1002702
                ignore.add('margin')
            css2 = sorted(css2, key=lambda x: {'margin': 0}.get(x[0], 1))
            for k, v in css2:
                if k not in ignore:
                    yield k, v

        for css2, names in css_styles.items():
            self.writeout('{} {{\n'.format(', '.join(names)))
            for style, val in filter_margins(css2):
                self.writeout(f'\t{style}: {val};\n')
            self.writeout('}\n')

    def convert_styles(self, name, styles):
        css = self.cs.convert_styles(styles)
        if direction(styles) == 'rtl':
            # In right-to-left text ODF uses left for the side where the text
            # starts, for the margins of paragraphs and for table cells
            if name.startswith('.TD-'):
                css = swap_sides(css, 'border-', 'padding-')
            elif name.startswith('.P-') or name in special_styles.values():
                css = swap_sides(css, 'margin-')
        if self.has_rtl_text and name.startswith('.TC-'):
            if relative := re.fullmatch(r'(\d+(?:\.\d+)?)\*', styles.get((STYLENS, 'rel-column-width'), '')):
                # Writer uses 65535* for the whole table
                css.setdefault('width', f'{float(relative[1]) / 655.35:.4g}%')
        if self.has_rtl_text and name.startswith('.T-'):
            align = styles.get((TABLENS, 'align'))
            if relative := styles.get((STYLENS, 'rel-width')):
                css.setdefault('width', relative)
            if 'width' in css or align == 'margins':
                # Break long words like word processors do. A table that is too wide for a
                # right-to-left page would be cut off on the left in PDF.
                css['overflow-wrap'] = 'anywhere'
            if 'width' in css:
                # Otherwise the direction of the page would move narrow tables to the other side
                if align in ('left', 'center'):
                    css['margin-right'] = 'auto'
                if align in ('right', 'center'):
                    css['margin-left'] = 'auto'
        return css

    def dir_attr(self, name):
        """The dir attribute for elements that use this style"""
        if not self.has_rtl_text:
            return {}
        ans = direction(self.styledict.get(name, {}))
        if ans is None:
            # Use the direction of the cell, table or page
            ans = next((attrs['dir'] for tag, attrs, block in reversed(self.htmlstack) if 'dir' in attrs and tag in ('td', 'table', 'body')), 'ltr')
        return {'dir': ans}

    def generate_footnotes(self):
        if self.currentnote == 0:
            return
        # Changed by Kovid to improve endnote functionality
        from calibre.utils.localization import _

        self.opentag('h1', {'class': 'notes-header'})
        self.writeout(_('Notes'))
        self.closetag('h1')
        self.opentag('dl', {'class': 'notes'})
        for key in range(1, self.currentnote + 1):
            note = self.notedict[key]
            # for key,note in self.notedict.items():
            self.opentag('dt', {'id': f'footnote-{key}'})
            # self.opentag('sup')
            # self.writeout(escape(note['citation']))
            # self.closetag('sup', False)
            self.writeout('[')
            self.opentag('a', {'href': f'#citation-{key}'})
            self.writeout(f'←{key}')
            self.closetag('a')
            self.writeout(']\xa0')
            self.closetag('dt')
            self.opentag('dd')
            self.writeout(note['body'])
            self.closetag('dd')
        self.closetag('dl')

    def s_office_automatic_styles(self, tag, attrs):
        if self.xmlfile == 'styles.xml':
            self.autoprefix = 'A'
        else:
            self.autoprefix = ''

    def s_office_document_content(self, tag, attrs):
        """First tag in the content.xml file"""
        self.writeout('<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" ')
        self.writeout('"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n')
        self.opentag('html', {'xmlns': 'http://www.w3.org/1999/xhtml'}, True)
        self.opentag('head', block=True)
        self.emptytag('meta', {'http-equiv': 'Content-Type', 'content': 'text/html;charset=UTF-8'})
        for metaline in self.metatags:
            self.writeout(metaline)
        self.writeout(f'<title>{escape(self.title)}</title>\n')

    def e_office_document_content(self, tag, attrs):
        """Last tag"""
        self.closetag('html')

    def s_office_master_styles(self, tag, attrs):
        pass

    def s_office_presentation(self, tag, attrs):
        """For some odd reason, OpenOffice Impress doesn't define a default-style
        for the 'paragraph'. We therefore force a standard when we see
        it is a presentation
        """
        self.styledict['p'] = {(FONS, 'font-size'): '24pt'}
        self.styledict['presentation'] = {(FONS, 'font-size'): '24pt'}
        self.html_body(tag, attrs)

    def e_office_presentation(self, tag, attrs):
        self.generate_footnotes()
        self.closetag('body')

    def s_office_spreadsheet(self, tag, attrs):
        self.html_body(tag, attrs)

    def e_office_spreadsheet(self, tag, attrs):
        self.generate_footnotes()
        self.closetag('body')

    def s_office_styles(self, tag, attrs):
        self.autoprefix = ''

    def s_office_text(self, tag, attrs):
        """OpenDocument text"""
        self.styledict['frame'] = {(STYLENS, 'wrap'): 'parallel'}
        self.html_body(tag, attrs)

    def e_office_text(self, tag, attrs):
        self.generate_footnotes()
        self.closetag('body')

    def s_style_handle_properties(self, tag, attrs):
        """Copy all attributes to a struct.
        We will later convert them to CSS2
        """
        if self.currentstyle is None:  # Added by Kovid
            return

        for key, attr in attrs.items():
            self.styledict[self.currentstyle][key] = attr

    familymap = {
        'frame': 'frame',
        'paragraph': 'p',
        'presentation': 'presentation',
        'text': 'span',
        'section': 'div',
        'table': 'table',
        'table-cell': 'td',
        'table-column': 'col',
        'table-row': 'tr',
        'graphic': 'graphic',
    }

    def s_style_default_style(self, tag, attrs):
        """A default style is like a style on an HTML tag"""
        family = attrs[(STYLENS, 'family')]
        htmlfamily = self.familymap.get(family, 'unknown')
        self.currentstyle = htmlfamily
        # self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

    def e_style_default_style(self, tag, attrs):
        self.currentstyle = None

    def s_style_font_face(self, tag, attrs):
        """It is possible that the HTML browser doesn't know how to
        show a particular font. Luckily ODF provides generic fallbacks
        Unfortunately they are not the same as CSS2.
        CSS2: serif, sans-serif, cursive, fantasy, monospace
        ODF: roman, swiss, modern, decorative, script, system
        """
        name = attrs[(STYLENS, 'name')]
        family = attrs[(SVGNS, 'font-family')]
        generic = attrs.get((STYLENS, 'font-family-generic'), '')
        self.cs.save_font(name, family, generic)

    def s_style_footer(self, tag, attrs):
        self.opentag('div', {'id': 'footer'})
        self.purgedata()

    def e_style_footer(self, tag, attrs):
        self.writedata()
        self.closetag('div')
        self.purgedata()

    def s_style_footer_style(self, tag, attrs):
        self.currentstyle = '@print #footer'
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

    def s_style_header(self, tag, attrs):
        self.opentag('div', {'id': 'header'})
        self.purgedata()

    def e_style_header(self, tag, attrs):
        self.writedata()
        self.closetag('div')
        self.purgedata()

    def s_style_header_style(self, tag, attrs):
        self.currentstyle = '@print #header'
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

    def s_style_default_page_layout(self, tag, attrs):
        """Collect the formatting for the default page layout style."""
        self.currentstyle = '@page'
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

    def s_style_page_layout(self, tag, attrs):
        """Collect the formatting for the page layout style.
        This won't work in CSS 2.1, as page identifiers are not allowed.
        It is legal in CSS3, but the rest of the application doesn't specify when to use what page layout
        """
        name = attrs[(STYLENS, 'name')]
        name = name.replace('.', '_')
        self.currentstyle = '.PL-' + name
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

    def e_style_page_layout(self, tag, attrs):
        """End this style"""
        self.currentstyle = None

    def s_style_master_page(self, tag, attrs):
        """Collect the formatting for the page layout style."""
        name = attrs[(STYLENS, 'name')]
        name = name.replace('.', '_')

        self.currentstyle = '.MP-' + name
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {('', 'position'): 'relative'}
        # Then load the pagelayout style if we find it
        pagelayout = attrs.get((STYLENS, 'page-layout-name'), None)
        if pagelayout:
            pagelayout = '.PL-' + pagelayout
            if pagelayout in self.styledict:
                styles = self.styledict[pagelayout]
                for style, val in styles.items():
                    self.styledict[self.currentstyle][style] = val
            else:
                self.styledict[self.currentstyle]['__parent-style-name'] = pagelayout
        self.s_ignorexml(tag, attrs)

    # Short prefixes for class selectors
    _familyshort = {
        'drawing-page': 'DP',
        'paragraph': 'P',
        'presentation': 'PR',
        'text': 'S',
        'section': 'D',
        'table': 'T',
        'table-cell': 'TD',
        'table-column': 'TC',
        'table-row': 'TR',
        'graphic': 'G',
    }

    def s_style_style(self, tag, attrs):
        """Collect the formatting for the style.
        Styles have scope. The same name can be used for both paragraph and
        character styles Since CSS has no scope we use a prefix. (Not elegant)
        In ODF a style can have a parent, these parents can be chained.
        We may not have encountered the parent yet, but if we have, we resolve it.
        """
        name = attrs[(STYLENS, 'name')]
        name = name.replace('.', '_')
        family = attrs[(STYLENS, 'family')]
        htmlfamily = self.familymap.get(family, 'unknown')
        sfamily = self._familyshort.get(family, 'X')
        name = f'{self.autoprefix}{sfamily}-{name}'
        parent = attrs.get((STYLENS, 'parent-style-name'))
        self.currentstyle = special_styles.get(name, '.' + name)
        self.stylestack.append(self.currentstyle)
        if self.currentstyle not in self.styledict:
            self.styledict[self.currentstyle] = {}

        self.styledict[self.currentstyle]['__style-family'] = htmlfamily

        # Then load the parent style if we find it
        if parent:
            parent = parent.replace('.', '_')
            parent = f'{sfamily}-{parent}'
            parent = special_styles.get(parent, '.' + parent)
            if parent in self.styledict:
                styles = self.styledict[parent]
                for style, val in styles.items():
                    self.styledict[self.currentstyle][style] = val
            else:
                self.styledict[self.currentstyle]['__parent-style-name'] = parent

        page = attrs.get((STYLENS, 'master-page-name'))
        if page is not None:
            self.styledict[self.currentstyle]['__master-page-name'] = page

    def e_style_style(self, tag, attrs):
        """End this style"""
        self.currentstyle = None

    def s_table_table(self, tag, attrs):
        """Start a table"""
        c = attrs.get((TABLENS, 'style-name'), None)
        if c and self.generate_css:
            c = c.replace('.', '_')
            self.opentag('table', {'class': f'T-{c}'} | self.dir_attr(f'.T-{c}'))
        else:
            self.opentag('table', self.dir_attr('table'))
        self.purgedata()

    def e_table_table(self, tag, attrs):
        """End a table"""
        self.writedata()
        self.closetag('table')
        self.purgedata()

    def s_table_table_cell(self, tag, attrs):
        """Start a table cell"""
        # FIXME: number-columns-repeated § 8.1.3
        # repeated = int(attrs.get( (TABLENS,'number-columns-repeated'), 1))
        htmlattrs = {}
        rowspan = attrs.get((TABLENS, 'number-rows-spanned'))
        if rowspan:
            htmlattrs['rowspan'] = rowspan
        colspan = attrs.get((TABLENS, 'number-columns-spanned'))
        if colspan:
            htmlattrs['colspan'] = colspan

        c = attrs.get((TABLENS, 'style-name'))
        if c:
            c = c.replace('.', '_')
            htmlattrs['class'] = f'TD-{c}'
            htmlattrs |= self.dir_attr(f'.TD-{c}')
        self.opentag('td', htmlattrs)
        self.purgedata()

    def e_table_table_cell(self, tag, attrs):
        """End a table cell"""
        self.writedata()
        self.closetag('td')
        self.purgedata()

    def s_table_table_column(self, tag, attrs):
        """Start a table column"""
        c = attrs.get((TABLENS, 'style-name'), None)
        repeated = int(attrs.get((TABLENS, 'number-columns-repeated'), 1))
        htmlattrs = {}
        if c:
            htmlattrs['class'] = 'TC-{}'.format(c.replace('.', '_'))
        for x in range(repeated):
            self.emptytag('col', htmlattrs)
        self.purgedata()

    def s_table_table_row(self, tag, attrs):
        """Start a table row"""
        # FIXME: table:number-rows-repeated
        c = attrs.get((TABLENS, 'style-name'), None)
        htmlattrs = {}
        if c:
            htmlattrs['class'] = 'TR-{}'.format(c.replace('.', '_'))
        self.opentag('tr', htmlattrs)
        self.purgedata()

    def e_table_table_row(self, tag, attrs):
        """End a table row"""
        self.writedata()
        self.closetag('tr')
        self.purgedata()

    def s_text_a(self, tag, attrs):
        """Anchors start"""
        self.writedata()
        href = attrs[(XLINKNS, 'href')].split('|')[0]
        if href[:1] == '#':  # Changed by Kovid
            href = '#' + self.get_anchor(href[1:])
        self.opentag('a', {'href': href})
        self.purgedata()

    def e_text_a(self, tag, attrs):
        """End an anchor or bookmark reference"""
        self.writedata()
        self.closetag('a', False)
        self.purgedata()

    def s_text_bookmark(self, tag, attrs):
        """Bookmark definition"""
        name = attrs[(TEXTNS, 'name')]
        html_id = self.get_anchor(name)
        if self.deletion_stack:
            self.deletion_stack[-1][2].append(html_id)
        self.writedata()
        self.opentag('span', {'id': html_id})
        self.closetag('span', False)
        self.purgedata()

    def s_text_bookmark_ref(self, tag, attrs):
        """Bookmark reference"""
        name = attrs[(TEXTNS, 'ref-name')]
        html_id = '#' + self.get_anchor(name)
        self.writedata()
        self.opentag('a', {'href': html_id})
        self.purgedata()

    def s_text_deletion(self, tag, attrs):
        """Text deleted with tracked changes. It is converted like other content, so
        that headings and lists are numbered as before, but nothing is written
        """
        self.deletion_stack.append((self._wfunc, self.currentnote, []))
        self._wfunc = self._writenothing

    def e_text_deletion(self, tag, attrs):
        self._wfunc, num_of_notes, bookmarks = self.deletion_stack.pop()
        for key in range(num_of_notes + 1, self.currentnote + 1):
            del self.notedict[key]
        self.currentnote = num_of_notes
        region_id = self.tagstack.stackparent().get((TEXTNS, 'id'))
        self.deleted_bookmarks[region_id] = bookmarks
        self.purgedata()

    def s_text_change(self, tag, attrs):
        """The position of deleted text. Links to bookmarks in that text go here"""
        bookmarks = self.deleted_bookmarks.pop(attrs.get((TEXTNS, 'change-id')), None)
        if bookmarks:
            self.writedata()
            for html_id in bookmarks:
                self.opentag('span', {'id': html_id})
                self.closetag('span', False)
            self.data = []  # self.anchor_data is still needed for headings

    def s_text_h(self, tag, attrs):
        """Headings start"""
        level = int(attrs[(TEXTNS, 'outline-level')])
        level = min(max(level, 1), 6)  # Heading levels go only to 6 in XHTML
        self.headinglevels[level] = self.headinglevels[level] + 1
        name = self.classname(attrs)
        for x in range(level + 1, 10):
            self.headinglevels[x] = 0
        special = special_styles.get('P-' + name)
        htmlattrs = self.dir_attr(special or f'.P-{name}')
        if not special and self.generate_css:
            htmlattrs['class'] = f'P-{name}'
        self.opentag(f'h{level}', htmlattrs)
        self.purgedata()

    def e_text_h(self, tag, attrs):
        """Headings end
        Side-effect: If there is no title in the metadata, then it is taken
        from the first heading of any level.
        """
        self.writedata()
        level = int(attrs[(TEXTNS, 'outline-level')])
        level = min(level, 6)  # Heading levels go only to 6 in XHTML
        level = max(level, 1)
        lev = self.headinglevels[1 : level + 1]
        outline = '.'.join(map(str, lev))
        heading = ''.join(self.data)
        if self.title == '':
            self.title = heading
        # Changed by Kovid
        # The anchors do not have the text before drawings that contain paragraphs. With the full
        # text, links to a bookmark that has the same name could go to the heading
        tail = ''.join(self.anchor_data)
        anchor = self.get_anchor(f'{outline}.{tail}')
        anchor2 = self.get_anchor(tail)  # Added by kovid to fix #7506
        self.opentag('a', {'id': anchor})
        self.closetag('a', False)
        self.opentag('a', {'id': anchor2})
        self.closetag('a', False)
        self.closetag(f'h{level}')
        self.purgedata()

    def s_text_line_break(self, tag, attrs):
        """Force a line break (<br/>)"""
        self.writedata()
        self.emptytag('br')
        self.purgedata()

    def s_text_list(self, tag, attrs):
        """Start a list (<ul> or <ol>)
        To know which level we're at, we have to count the number
        of <text:list> elements on the tagstack.
        """
        name = attrs.get((TEXTNS, 'style-name'))
        continue_numbering = attrs.get((TEXTNS, 'continue-numbering')) == 'true'
        continue_list = attrs.get((TEXTNS, 'continue-list'))
        list_id = attrs.get(('http://www.w3.org/XML/1998/namespace', 'id'))
        level = self.tagstack.count_tags(tag) + 1
        if name:
            name = name.replace('.', '_')
        else:
            # FIXME: If a list is contained in a table cell or text box,
            # the list level must return to 1, even though the table or
            # textbox itself may be nested within another list.
            name = self.tagstack.rfindattr((TEXTNS, 'style-name'))
        list_class = f'{name}_{level}'
        tag_name = self.listtypes.get(list_class, 'ul')
        number_class = tag_name + list_class
        style_start = self.list_starts.get(list_class, 1)
        if list_id:
            self.list_id_map[list_id] = number_class
        if continue_list:
            if continue_list in self.list_id_map:
                tglc = self.list_id_map[continue_list]
                self.list_number_map[number_class] = self.list_number_map[tglc]
            else:
                self.list_number_map[number_class] = style_start
        elif not continue_numbering or number_class not in self.list_number_map:
            self.list_number_map[number_class] = style_start
        self.list_class_stack.append(number_class)
        attrs = {}
        if tag_name == 'ol' and self.list_number_map[number_class] != 1:
            attrs = {'start': str(self.list_number_map[number_class])}
        if self.generate_css:
            attrs['class'] = list_class
        self.opentag(str(tag_name), attrs)
        self.purgedata()

    def e_text_list(self, tag, attrs):
        """End a list"""
        self.writedata()
        if self.list_class_stack:
            self.list_class_stack.pop()
        name = attrs.get((TEXTNS, 'style-name'))
        level = self.tagstack.count_tags(tag) + 1
        if name:
            name = name.replace('.', '_')
        else:
            # FIXME: If a list is contained in a table cell or text box,
            # the list level must return to 1, even though the table or
            # textbox itself may be nested within another list.
            name = self.tagstack.rfindattr((TEXTNS, 'style-name'))
        list_class = f'{name}_{level}'
        self.closetag(self.listtypes.get(list_class, 'ul'))
        self.purgedata()

    def s_text_list_item(self, tag, attrs):
        """Start list item"""
        number_class = self.list_class_stack[-1] if self.list_class_stack else None
        li_attrs = {}
        if number_class:
            # Invalid (non positive integer) start values are ignored
            start_value = positive_integer(attrs.get((TEXTNS, 'start-value')))
            if start_value is not None and number_class.startswith('ol'):
                self.list_number_map[number_class] = start_value
                li_attrs['value'] = str(start_value)
            self.list_number_map[number_class] += 1
        self.opentag('li', li_attrs)
        self.purgedata()

    def e_text_list_item(self, tag, attrs):
        """End list item"""
        self.writedata()
        self.closetag('li')
        self.purgedata()

    def s_text_list_level_style_bullet(self, tag, attrs):
        """CSS doesn't have the ability to set the glyph
        to a particular character, so we just go through
        the available glyphs
        """
        name = self.tagstack.rfindattr((STYLENS, 'name'))
        level = attrs[(TEXTNS, 'level')]
        self.prevstyle = self.currentstyle
        list_class = f'{name}_{level}'
        self.listtypes[list_class] = 'ul'
        self.currentstyle = '.{}_{}'.format(name.replace('.', '_'), level)
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}

        level = int(level)
        listtype = ('square', 'disc', 'circle')[level % 3]
        self.styledict[self.currentstyle][('', 'list-style-type')] = listtype

    def e_text_list_level_style_bullet(self, tag, attrs):
        self.currentstyle = self.prevstyle
        del self.prevstyle

    def s_text_list_level_style_number(self, tag, attrs):
        name = self.tagstack.stackparent()[(STYLENS, 'name')]
        level = attrs[(TEXTNS, 'level')]
        num_format = attrs.get((STYLENS, 'num-format'), '1')
        start_value = positive_integer(attrs.get((TEXTNS, 'start-value')))
        list_class = f'{name}_{level}'
        self.prevstyle = self.currentstyle
        self.currentstyle = '.{}_{}'.format(name.replace('.', '_'), level)
        if start_value is not None and start_value != 1:
            # Keyed the same way as list_class in s_text_list()
            self.list_starts['{}_{}'.format(name.replace('.', '_'), level)] = start_value
        self.listtypes[list_class] = 'ol'
        self.stylestack.append(self.currentstyle)
        self.styledict[self.currentstyle] = {}
        if num_format == '1':
            listtype = 'decimal'
        elif num_format == 'I':
            listtype = 'upper-roman'
        elif num_format == 'i':
            listtype = 'lower-roman'
        elif num_format == 'A':
            listtype = 'upper-alpha'
        elif num_format == 'a':
            listtype = 'lower-alpha'
        else:
            listtype = 'decimal'
        self.styledict[self.currentstyle][('', 'list-style-type')] = listtype

    def e_text_list_level_style_number(self, tag, attrs):
        self.currentstyle = self.prevstyle
        del self.prevstyle

    def s_text_note(self, tag, attrs):
        self.writedata()
        self.purgedata()
        self.currentnote = self.currentnote + 1
        self.notedict[self.currentnote] = {}
        self.notebody = []

    def e_text_note(self, tag, attrs):
        pass

    def collectnote(self, s):
        if s != '':
            self.notebody.append(s)

    def s_text_note_body(self, tag, attrs):
        self._orgwfunc = self._wfunc
        self._wfunc = self.collectnote

    def e_text_note_body(self, tag, attrs):
        self._wfunc = self._orgwfunc
        self.notedict[self.currentnote]['body'] = ''.join(self.notebody)
        self.notebody = []
        del self._orgwfunc

    def e_text_note_citation(self, tag, attrs):
        # Changed by Kovid to improve formatting and enable backlinks
        mark = ''.join(self.data)
        self.notedict[self.currentnote]['citation'] = mark
        self.opentag('sup')
        self.opentag(
            'a',
            {
                'href': f'#footnote-{self.currentnote}',
                'class': 'citation',
                'id': f'citation-{self.currentnote}',
            },
        )
        # self.writeout( escape(mark) )
        # Since HTML only knows about endnotes, there is too much risk that the
        # marker is reused in the source. Therefore we force numeric markers
        self.writeout(str(self.currentnote))
        self.closetag('a')
        self.closetag('sup')

    def s_text_p(self, tag, attrs):
        """Paragraph"""
        htmlattrs = self.dir_attr('p')
        specialtag = 'p'
        c = attrs.get((TEXTNS, 'style-name'), None)
        if c:
            c = c.replace('.', '_')
            specialtag = special_styles.get('P-' + c)
            htmlattrs = self.dir_attr(specialtag or f'.P-{c}')
            if specialtag is None:
                specialtag = 'p'
                if self.generate_css:
                    htmlattrs['class'] = f'P-{c}'
        self.opentag(specialtag, htmlattrs)
        self.purgedata()
        self.after_text_box = False

    def e_text_p(self, tag, attrs):
        """End Paragraph"""
        specialtag = 'p'
        c = attrs.get((TEXTNS, 'style-name'), None)
        if c:
            c = c.replace('.', '_')
            specialtag = special_styles.get('P-' + c)
            if specialtag is None:
                specialtag = 'p'
        self.writedata()
        # A paragraph that has a box in its text is not empty, and a space after the box would be an empty line
        if not self.data and not self.after_text_box:  # Added by Kovid
            # Give substance to empty paragraphs, as rendered by OOo
            self.writeout('&#160;')
        self.closetag(specialtag)
        self.purgedata()

    def s_text_s(self, tag, attrs):
        # Changed by Kovid to fix non breaking spaces being prepended to
        # element instead of being part of the text flow.
        # We don't use an entity for the nbsp as the contents of self.data will
        # be escaped on writeout.
        """Generate a number of spaces. We use the non breaking space for
        the text:s ODF element.
        """
        try:
            c = int(attrs.get((TEXTNS, 'c'), 1))
        except Exception:
            c = 0
        if c > 0:
            self.characters('\u00a0' * c)

    def s_text_span(self, tag, attrs):
        """The <text:span> element matches the <span> element in HTML. It is
        typically used to properties of the text.
        """
        self.writedata()
        c = attrs.get((TEXTNS, 'style-name'), None)
        htmlattrs = {}
        # Changed by Kovid to handle inline special styles defined on <text:span> tags.
        # Apparently LibreOffice does this.
        special = 'span'
        if c:
            c = c.replace('.', '_')
            special = special_styles.get('S-' + c)
            if special is None:
                special = 'span'
                if self.generate_css:
                    htmlattrs['class'] = f'S-{c}'

        self.opentag(special, htmlattrs)
        self.purgedata()

    def e_text_span(self, tag, attrs):
        """End the <text:span>"""
        self.writedata()
        c = attrs.get((TEXTNS, 'style-name'), None)
        # Changed by Kovid to handle inline special styles defined on <text:span> tags.
        # Apparently LibreOffice does this.
        special = 'span'
        if c:
            c = c.replace('.', '_')
            special = special_styles.get('S-' + c)
            if special is None:
                special = 'span'

        self.closetag(special, False)
        self.purgedata()

    def s_text_tab(self, tag, attrs):
        """Move to the next tabstop. We ignore this in HTML"""
        self.writedata()
        self.writeout(' ')
        self.purgedata()

    def s_text_x_source(self, tag, attrs):
        """Various indexes and tables of contents. We ignore those."""
        self.writedata()
        self.purgedata()
        self.s_ignorexml(tag, attrs)

    def e_text_x_source(self, tag, attrs):
        """Various indexes and tables of contents. We ignore those."""
        self.writedata()
        self.purgedata()

    # -----------------------------------------------------------------------------
    #
    # Reading the file
    #
    # -----------------------------------------------------------------------------

    def load(self, odffile):
        """Loads a document into the parser and parses it.
        The argument can either be a filename or a document in memory.
        """
        self.lines = []
        self._wfunc = self._wlines
        if isinstance(odffile, (bytes, str)) or hasattr(odffile, 'read'):  # Added by Kovid
            self.document = load(odffile)
        else:
            self.document = odffile
        self._walknode(self.document.topnode)

    def _walknode(self, node):
        if node.nodeType == Node.ELEMENT_NODE:
            if node.qname == (DRAWNS, 'image'):
                self.image_title = self._picture_title(node.parentNode)
            # draw:a is a link around a drawing
            is_drawing = node.qname[0] == DRAWNS and node.qname[1] != 'a'
            if is_drawing and self.processelem and (node.getElementsByType(P) or node.getElementsByType(H)):
                self._walk_drawing_with_paragraphs(node)
            else:
                self._walk_element(node)
        if node.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE):
            self.characters(str(node))

    def _walk_element(self, node):
        self.startElementNS(node.qname, node.tagName, node.attributes)
        for c in node.childNodes:
            self._walknode(c)
        self.endElementNS(node.qname, node.tagName)

    def _walk_drawing_with_paragraphs(self, node):
        """The paragraphs in a drawing discard all text collected before them, so keep that text"""
        if node.attributes.get((TEXTNS, 'anchor-type')) == 'as-char':
            self.writedata()
            self.data = []
            self._walk_element(node)
            self.after_text_box = True
        else:
            # The drawing floats, so do not split the text around it
            text_before, self.data = self.data, []
            self._walk_element(node)
            self.data = text_before + self.data

    def _picture_title(self, frame):
        titles = (x for x in frame.childNodes if getattr(x, 'qname', None) == (SVGNS, 'title'))
        return ''.join(str(x).strip() for x in titles)

    def odf2xhtml(self, odffile):
        """Load a file and return the XHTML"""
        self.load(odffile)
        return self.xhtml()

    def _wlines(self, s):
        if s:
            self.lines.append(s)

    def xhtml(self):
        """Returns the xhtml"""
        return ''.join(self.lines)

    def _writecss(self, s):
        if s:
            self._csslines.append(s)

    def _writenothing(self, s):
        pass

    def css(self):
        """Returns the CSS content"""
        self._csslines = []
        self._wfunc = self._writecss
        self.generate_stylesheet()
        res = ''.join(self._csslines)
        self._wfunc = self._wlines
        del self._csslines
        return res

    def save(self, outputfile, addsuffix=False):
        """Save the HTML under the filename.
        If the filename is '-' then save to stdout
        We have the last style filename in self.stylefilename
        """
        if outputfile == '-':
            import sys  # Added by Kovid

            outputfp = sys.stdout
        else:
            if addsuffix:
                outputfile = outputfile + '.html'
            outputfp = open(outputfile, 'wb')  # ruff: ignore[open-file-without-context-manager]
        outputfp.write(self.xhtml().encode('us-ascii', 'xmlcharrefreplace'))
        outputfp.close()


class ODF2XHTMLembedded(ODF2XHTML):
    """The ODF2XHTML parses an ODF file and produces XHTML"""

    def __init__(self, lines, generate_css=True, embedable=False):
        self._resetobject()
        self.lines = lines

        # Tags
        self.generate_css = generate_css
        self.elements = {
            # (DCNS, 'title'): (self.s_processcont, self.e_dc_title),
            # (DCNS, 'language'): (self.s_processcont, self.e_dc_contentlanguage),
            # (DCNS, 'creator'): (self.s_processcont, self.e_dc_metatag),
            # (DCNS, 'description'): (self.s_processcont, self.e_dc_metatag),
            # (DCNS, 'date'): (self.s_processcont, self.e_dc_metatag),
            (DRAWNS, 'frame'): (self.s_draw_frame, self.e_draw_frame),
            (DRAWNS, 'image'): (self.s_draw_image, None),
            (DRAWNS, 'fill-image'): (self.s_draw_fill_image, None),
            (DRAWNS, 'layer-set'): (self.s_ignorexml, None),
            (DRAWNS, 'page'): (self.s_draw_page, self.e_draw_page),
            (DRAWNS, 'object'): (self.s_draw_object, None),
            (DRAWNS, 'object-ole'): (self.s_draw_object_ole, None),
            (DRAWNS, 'text-box'): (self.s_draw_textbox, self.e_draw_textbox),
            # (METANS, 'creation-date'):(self.s_processcont, self.e_dc_metatag),
            # (METANS, 'generator'):(self.s_processcont, self.e_dc_metatag),
            # (METANS, 'initial-creator'): (self.s_processcont, self.e_dc_metatag),
            # (METANS, 'keyword'): (self.s_processcont, self.e_dc_metatag),
            (NUMBERNS, 'boolean-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'currency-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'date-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'number-style'): (self.s_ignorexml, None),
            (NUMBERNS, 'text-style'): (self.s_ignorexml, None),
            # (OFFICENS, "automatic-styles"):(self.s_office_automatic_styles, None),
            # (OFFICENS, "document-content"):(self.s_office_document_content, self.e_office_document_content),
            (OFFICENS, 'forms'): (self.s_ignorexml, None),
            # (OFFICENS, "master-styles"):(self.s_office_master_styles, None),
            (OFFICENS, 'meta'): (self.s_ignorecont, None),
            # (OFFICENS, "presentation"):(self.s_office_presentation, self.e_office_presentation),
            # (OFFICENS, "spreadsheet"):(self.s_office_spreadsheet, self.e_office_spreadsheet),
            # (OFFICENS, "styles"):(self.s_office_styles, None),
            # (OFFICENS, "text"):(self.s_office_text, self.e_office_text),
            (OFFICENS, 'scripts'): (self.s_ignorexml, None),
            (PRESENTATIONNS, 'notes'): (self.s_ignorexml, None),
            # (STYLENS, "default-page-layout"):(self.s_style_default_page_layout, self.e_style_page_layout),
            # (STYLENS, "default-page-layout"):(self.s_ignorexml, None),
            # (STYLENS, "default-style"):(self.s_style_default_style, self.e_style_default_style),
            # (STYLENS, "drawing-page-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "font-face"):(self.s_style_font_face, None),
            # (STYLENS, "footer"):(self.s_style_footer, self.e_style_footer),
            # (STYLENS, "footer-style"):(self.s_style_footer_style, None),
            # (STYLENS, "graphic-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "handout-master"):(self.s_ignorexml, None),
            # (STYLENS, "header"):(self.s_style_header, self.e_style_header),
            # (STYLENS, "header-footer-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "header-style"):(self.s_style_header_style, None),
            # (STYLENS, "master-page"):(self.s_style_master_page, None),
            # (STYLENS, "page-layout-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "page-layout"):(self.s_style_page_layout, self.e_style_page_layout),
            # (STYLENS, "page-layout"):(self.s_ignorexml, None),
            # (STYLENS, "paragraph-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "style"):(self.s_style_style, self.e_style_style),
            # (STYLENS, "table-cell-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "table-column-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "table-properties"):(self.s_style_handle_properties, None),
            # (STYLENS, "text-properties"):(self.s_style_handle_properties, None),
            (SVGNS, 'desc'): (self.s_ignorexml, None),
            (TABLENS, 'covered-table-cell'): (self.s_ignorexml, None),
            (TABLENS, 'table-cell'): (self.s_table_table_cell, self.e_table_table_cell),
            (TABLENS, 'table-column'): (self.s_table_table_column, None),
            (TABLENS, 'table-row'): (self.s_table_table_row, self.e_table_table_row),
            (TABLENS, 'table'): (self.s_table_table, self.e_table_table),
            (TEXTNS, 'a'): (self.s_text_a, self.e_text_a),
            (TEXTNS, 'alphabetical-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'bibliography-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'bibliography-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'h'): (self.s_text_h, self.e_text_h),
            (TEXTNS, 'illustration-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'line-break'): (self.s_text_line_break, None),
            (TEXTNS, 'linenumbering-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'list'): (self.s_text_list, self.e_text_list),
            (TEXTNS, 'list-item'): (self.s_text_list_item, self.e_text_list_item),
            (TEXTNS, 'list-level-style-bullet'): (
                self.s_text_list_level_style_bullet,
                self.e_text_list_level_style_bullet,
            ),
            (TEXTNS, 'list-level-style-number'): (
                self.s_text_list_level_style_number,
                self.e_text_list_level_style_number,
            ),
            (TEXTNS, 'list-style'): (None, None),
            (TEXTNS, 'note'): (self.s_text_note, None),
            (TEXTNS, 'note-body'): (self.s_text_note_body, self.e_text_note_body),
            (TEXTNS, 'note-citation'): (None, self.e_text_note_citation),
            (TEXTNS, 'notes-configuration'): (self.s_ignorexml, None),
            (TEXTNS, 'object-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'p'): (self.s_text_p, self.e_text_p),
            (TEXTNS, 's'): (self.s_text_s, None),
            (TEXTNS, 'span'): (self.s_text_span, self.e_text_span),
            (TEXTNS, 'tab'): (self.s_text_tab, None),
            (TEXTNS, 'table-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'table-of-content-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'user-index-source'): (self.s_text_x_source, self.e_text_x_source),
            (TEXTNS, 'page-number'): (None, None),
        }
