#!/usr/bin/env python


__license__ = 'GPL v3'
__copyright__ = '2014, Kovid Goyal <kovid at kovidgoyal.net>'

import re

from kgcss import RuleType
from qt.core import QAction, QInputDialog

from calibre.ebooks.oeb.polish.container import OEB_DOCS, OEB_STYLES
from calibre.gui2 import error_dialog

# The base class that all tools must inherit from
from calibre.gui2.tweak_book.plugin import Tool


class DemoTool(Tool):
    #: Set this to a unique name it will be used as a key
    name = 'demo-tool'

    #: If True the user can choose to place this tool in the plugins toolbar
    allowed_in_toolbar = True

    #: If True the user can choose to place this tool in the plugins menu
    allowed_in_menu = True

    def create_action(self, for_toolbar=True):
        # Create an action, this will be added to the plugins toolbar and
        # the plugins menu
        ac = QAction(get_icons('images/icon.png'), 'Magnify fonts', self.gui)  # ruff: ignore[undefined-name]
        if not for_toolbar:
            # Register a keyboard shortcut for this toolbar action. We only
            # register it for the action created for the menu, not the toolbar,
            # to avoid a double trigger
            self.register_shortcut(ac, 'magnify-fonts-tool', default_keys=('Ctrl+Shift+Alt+D',))
        ac.triggered.connect(self.ask_user)
        return ac

    def ask_user(self):
        # Ask the user for a factor by which to multiply all font sizes
        factor, ok = QInputDialog.getDouble(
            self.gui, 'Enter a magnification factor', 'Allow font sizes in the book will be multiplied by the specified factor', value=2, min=0.1, max=4
        )
        if ok:
            # Ensure any in progress editing the user is doing is present in the container
            self.boss.commit_all_editors_to_container()
            try:
                self.magnify_fonts(factor)
            except Exception:
                # Something bad happened report the error to the user
                import traceback

                error_dialog(
                    self.gui,
                    _('Failed to magnify fonts'),
                    _('Failed to magnify fonts, click "Show details" for more info'),
                    det_msg=traceback.format_exc(),
                    show=True,
                )
                # Revert to the saved restore point
                self.boss.revert_requested(self.boss.global_undo.previous_container)
            else:
                # Show the user what changes we have made, allowing her to
                # revert them if necessary
                self.boss.show_current_diff()
                # Update the editor UI to take into account all the changes we
                # have made
                self.boss.apply_container_update_to_gui()

    def magnify_fonts(self, factor):
        # Magnify all font sizes defined in the book by the specified factor
        # First we create a restore point so that the user can undo all changes
        # we make.
        self.boss.add_savepoint('Before: Magnify fonts')

        container = self.current_container  # The book being edited as a container object

        # Iterate over all style declarations in the book, this means css
        # stylesheets, <style> tags and style="" attributes
        for name, media_type in container.mime_map.items():
            if media_type in OEB_STYLES:
                # A stylesheet. parsed_stylesheet() gives it as a kgcss
                # Stylesheet object, see https://kgcss.readthedocs.io
                self.magnify_stylesheet(container.parsed_stylesheet(name), factor)
                container.dirty(name)  # Tell the container that we have changed the stylesheet
            elif media_type in OEB_DOCS:
                # A HTML file. Parsed HTML files are lxml elements

                for style_tag in container.parsed(name).xpath('//*[local-name()="style"]'):
                    if style_tag.text and style_tag.get('type', None) in {None, 'text/css'}:
                        # We have an inline CSS <style> tag, parse it into a
                        # stylesheet object
                        sheet = container.parse_stylesheet(style_tag.text)
                        self.magnify_stylesheet(sheet, factor)
                        style_tag.text = sheet.css_text
                        container.dirty(name)  # Tell the container that we have changed the HTML
                for elem in container.parsed(name).xpath('//*[@style]'):
                    # Process inline style attributes
                    block = container.parse_style(elem.get('style'))
                    self.magnify_declaration(block, factor)
                    # The single line form is safe inside an attribute
                    elem.set('style', block.to_css(single_line=True))
                    container.dirty(name)

    def magnify_stylesheet(self, sheet, factor):
        # Magnify all fonts in the specified stylesheet by the specified
        # factor. iter_rules() gives the rules at any depth, including those
        # inside @media rules.
        for rule in sheet.iter_rules(RuleType.STYLE):
            self.magnify_declaration(rule.style, factor)

    def magnify_declaration(self, style, factor):
        # Magnify all fonts in the specified style declaration by the specified
        # factor
        prop = style.get_property('font-size')
        if prop is None:
            return
        # Only scale values that are just a number followed by an absolute
        # unit, such as 12px or 10pt. Relative sizes such as 150% or 1.2em
        # are left unchanged, as they are relative to the size of the parent
        # element, which may itself have been scaled, so scaling them too
        # would compound the factor for nested elements. Expressions such as
        # var() and calc() are also left unchanged.
        m = re.fullmatch(r'([0-9]*\.?[0-9]+)(px|pt|pc|in|cm|mm|q)', prop.value_to_css().strip(), flags=re.IGNORECASE)
        if m is not None:
            num, unit = m.groups()
            # Preserve the priority (!important) of the declaration
            style.set('font-size', f'{float(num) * factor:g}{unit}', prop.priority)
        # We should also be dealing with the font shorthand property and
        # font sizes specified as keywords or expressions, but those are left
        # as exercises for the reader
