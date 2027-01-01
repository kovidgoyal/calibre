# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import json
import os
import pprint
import shutil
import sys
from functools import partial
from optparse import Values
from typing import IO, TYPE_CHECKING, Any, Protocol, cast

from calibre import filesystem_encoding, get_types_map
from calibre.constants import __version__
from calibre.customize.conversion import DummyReporter, OptionRecommendation
from calibre.customize.ui import (
    available_input_formats,
    available_output_formats,
    input_profiles,
    output_profiles,
    plugin_for_input_format,
    plugin_for_output_format,
    run_plugins_on_postprocess,
    run_plugins_on_preprocess,
)
from calibre.ebooks.conversion.archives import ARCHIVE_FMTS, RECIPE_FMTS, unarchive
from calibre.ebooks.conversion.preprocess import HTMLPreProcessor
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils.date import parse_date
from calibre.utils.localization import _
from calibre.utils.zipfile import ZipFile

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from calibre.customize.conversion import InputFormatPlugin, OutputFormatPlugin
    from calibre.customize.profiles import InputProfile, OutputProfile
    from calibre.ebooks.conversion.plugins.recipe_input import RecipeInput
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.base import OEBBook
    from calibre.ebooks.oeb.reader import OEBReader
    from calibre.utils.logging import Log


class ProgressReporter(Protocol):
    def __call__(self, fraction: float, msg: str = '', /) -> None: ...


DEBUG_README = b'''
This debug folder contains snapshots of the e-book as it passes through the
various stages of conversion. The stages are:

    1. input - This is the result of running the input plugin on the source
    file. Use this folder to debug the input plugin.

    2. parsed - This is the result of preprocessing and parsing the output of
    the input plugin. Note that for some input plugins this will be identical to
    the input sub-folder. Use this folder to debug structure detection,
    etc.

    3. structure - This corresponds to the stage in the pipeline when structure
    detection has run, but before the CSS is flattened. Use this folder to
    debug the CSS flattening, font size conversion, etc.

    4. processed - This corresponds to the e-book as it is passed to the output
    plugin. Use this folder to debug the output plugin.

'''


def supported_input_formats() -> set[str]:
    fmts = available_input_formats()
    for x in ('zip', 'rar', 'oebzip'):
        fmts.add(x)
    return fmts


class OptionValues(Values):
    # option values are set dynamically as attributes. Derives from
    # optparse.Values so that it can be passed to conversion plugins, but
    # unlike Values it is hashable and compares by identity.
    __hash__ = object.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other

    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type]
        raise AttributeError(name)

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)


class CompositeProgressReporter:
    def __init__(self, global_min: float, global_max: float, global_reporter: ProgressReporter) -> None:
        self.global_min, self.global_max = global_min, global_max
        self.global_reporter = global_reporter

    def __call__(self, fraction: float, msg: str = '') -> None:
        global_frac = self.global_min + fraction * (self.global_max - self.global_min)
        self.global_reporter(global_frac, msg)


class Plumber:
    """
    The `Plumber` manages the conversion pipeline. An UI should call the methods
    :method:`merge_ui_recommendations` and then :method:`run`. The plumber will
    take care of the rest.
    """

    metadata_option_names = [
        'title',
        'authors',
        'title_sort',
        'author_sort',
        'cover',
        'comments',
        'publisher',
        'series',
        'series_index',
        'rating',
        'isbn',
        'tags',
        'book_producer',
        'language',
        'pubdate',
        'timestamp',
    ]

    def __init__(
        self,
        input: str | bytes,
        output: str | bytes,
        log: Log,
        report_progress: ProgressReporter = DummyReporter(),
        dummy: bool = False,
        merge_plugin_recs: bool = True,
        abort_after_input_dump: bool = False,
        override_input_metadata: bool = False,
        for_regex_wizard: bool = False,
        view_kepub: bool = False,
        allow_local_jacket_images: bool = True,
        allow_recipes: bool = True,
        allow_extra_css_path: bool = True,
    ) -> None:
        """
        :param input: Path to input file.
        :param output: Path to output file/folder
        :param allow_local_jacket_images: If False, images referenced via
            file:// URLs in the metadata (comments) are not embedded in the
            metadata jacket. Used when the metadata is not trusted.
        :param allow_recipes: If False, a ValueError is raised if the input
            file is a recipe, as recipes are python code. Used when the input
            file is not trusted.
        :param allow_extra_css_path: If False, the extra_css option is always
            treated as CSS, never as the path to a file containing CSS. Used
            when the options are not trusted.
        """
        if isinstance(input, bytes):
            input = input.decode(filesystem_encoding)
        if isinstance(output, bytes):
            output = output.decode(filesystem_encoding)
        self.original_input_arg = input
        self.for_regex_wizard = for_regex_wizard
        self.input = os.path.abspath(input)
        self.output = os.path.abspath(output)
        self.log = log
        self.ui_reporter = report_progress
        self.abort_after_input_dump = abort_after_input_dump
        self.override_input_metadata = override_input_metadata
        self.allow_local_jacket_images = allow_local_jacket_images
        self.allow_extra_css_path = allow_extra_css_path

        # Pipeline options {{{
        # Initialize the conversion options that are independent of input and
        # output formats. The input and output plugins can still disable these
        # options via recommendations.
        self.pipeline_options = [
            OptionRecommendation(
                name='verbose',
                recommended_value=0,
                level=OptionRecommendation.LOW,
                short_switch='v',
                help=_(
                    'Level of verbosity. Specify multiple times for greater '
                    'verbosity. Specifying it twice will result in full '
                    'verbosity, once medium verbosity and zero times least verbosity.'
                ),
            ),
            OptionRecommendation(
                name='debug_pipeline',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                short_switch='d',
                help=_(
                    'Save the output from different stages of the conversion '
                    'pipeline to the specified '
                    'folder. Useful if you are unsure at which stage '
                    'of the conversion process a bug is occurring. Use a new, empty folder, as '
                    'any existing input, parsed, structure and processed sub-folders in it '
                    'will be deleted and any existing README.txt file will be overwritten.'
                ),
            ),
            OptionRecommendation(
                name='input_profile',
                recommended_value='default',
                level=OptionRecommendation.LOW,
                choices=[x.short_name for x in input_profiles()],
                help=_(
                    'Specify the input profile. The input profile gives the '
                    'conversion system information on how to interpret '
                    'various information in the input document. For '
                    'example resolution dependent lengths (i.e. lengths in '
                    'pixels). Choices are:'
                )
                + ' '
                + ', '.join([x.short_name for x in input_profiles()]),
            ),
            OptionRecommendation(
                name='output_profile',
                recommended_value='default',
                level=OptionRecommendation.LOW,
                choices=[x.short_name for x in output_profiles()],
                help=_(
                    'Specify the output profile. The output profile '
                    'tells the conversion system how to optimize the '
                    'created document for the specified device. In some cases, '
                    'an output profile can be used to optimize the output for a particular device, but this is rarely necessary. '
                    'Choices are:'
                )
                + ', '.join([x.short_name for x in output_profiles()]),
            ),
            OptionRecommendation(
                name='base_font_size',
                recommended_value=0.0,
                level=OptionRecommendation.LOW,
                help=_(
                    'The base font size in pts. All font sizes in the produced book '
                    'will be rescaled based on this size. By choosing a larger '
                    'size you can make the fonts in the output bigger and vice '
                    'versa. By default, when the value is zero, the base font size is chosen based on '
                    'the output profile you chose, except for PDF output, where the default font size '
                    'from the PDF output options is used.'
                ),
            ),
            OptionRecommendation(
                name='font_size_mapping',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Mapping from CSS font names to font sizes in pts. '
                    'An example setting is 12,12,14,16,18,20,22,24. '
                    'These are the mappings for the sizes xx-small to xx-large, '
                    'with the final size being for huge fonts. The font '
                    'rescaling algorithm uses these sizes to intelligently '
                    'rescale fonts. The default is to use a mapping based on '
                    'the output profile you chose.'
                ),
            ),
            OptionRecommendation(
                name='disable_font_rescaling',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_('Disable all rescaling of font sizes.'),
            ),
            OptionRecommendation(
                name='minimum_line_height',
                recommended_value=120.0,
                level=OptionRecommendation.LOW,
                help=_(
                    "The minimum line height, as a percentage of the element's "
                    'calculated font size. calibre will ensure that every element '
                    'has a line height of at least this setting, irrespective of '
                    'what the input document specifies. Set to zero to disable. '
                    'Default is 120%. Use this setting in preference to '
                    'the direct line height specification, unless you know what '
                    'you are doing. For example, you can achieve "double spaced" '
                    'text by setting this to 240.'
                ),
            ),
            OptionRecommendation(
                name='line_height',
                recommended_value=0,
                level=OptionRecommendation.LOW,
                help=_(
                    'The line height in pts. Controls spacing between consecutive '
                    'lines of text. Only applies to elements that do not define '
                    'their own line height. In most cases, the minimum line height '
                    'option is more useful. '
                    'By default no line height manipulation is performed.'
                ),
            ),
            OptionRecommendation(
                name='embed_font_family',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Embed the specified font family into the book. This specifies '
                    'the "base" font used for the book. If the input document '
                    'specifies its own fonts, they may override this base font. '
                    'You can use the filter style information option to remove fonts from the '
                    'input document. Note that font embedding only works '
                    'with some output formats, principally EPUB, AZW3 and DOCX.'
                ),
            ),
            OptionRecommendation(
                name='embed_all_fonts',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Embed every font that is referenced in the input document '
                    'but not already embedded. This will search your system for the '
                    'fonts, and if found, they will be embedded. Embedding will only work '
                    'if the format you are converting to supports embedded fonts, such as '
                    'EPUB, AZW3, DOCX or PDF. Please ensure that you have the proper license for embedding '
                    'the fonts used in this document.'
                ),
            ),
            OptionRecommendation(
                name='subset_embedded_fonts',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Subset all embedded fonts. Every embedded font is reduced '
                    'to contain only the glyphs used in this document. This decreases '
                    'the size of the font files. Useful if you are embedding a '
                    'particularly large font with lots of unused glyphs.'
                ),
            ),
            OptionRecommendation(
                name='linearize_tables',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Some badly designed documents use tables to control the '
                    'layout of text on the page. When converted these documents '
                    'often have text that runs off the page and other artifacts. '
                    'This option will extract the content from the tables and '
                    'present it in a linear fashion. Note that for MOBI output, this '
                    'only affects the old MOBI 6 part of the file, tables are kept '
                    'in the newer KF8 part. Use AZW3 output to linearize tables in KF8 books.'
                ),
            ),
            OptionRecommendation(
                name='level1_toc',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'XPath expression that specifies all tags that '
                    'should be added to the Table of Contents at level one. If '
                    'this is specified, it takes precedence over other forms '
                    'of auto-detection.'
                    ' See the XPath Tutorial in the calibre User Manual for examples.'
                ),
            ),
            OptionRecommendation(
                name='level2_toc',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'XPath expression that specifies all tags that should be '
                    'added to the Table of Contents at level two. Each entry is added '
                    'under the previous level one entry.'
                    ' See the XPath Tutorial in the calibre User Manual for examples.'
                ),
            ),
            OptionRecommendation(
                name='level3_toc',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'XPath expression that specifies all tags that should be '
                    'added to the Table of Contents at level three. Each entry '
                    'is added under the previous level two entry.'
                    ' See the XPath Tutorial in the calibre User Manual for examples.'
                ),
            ),
            OptionRecommendation(
                name='use_auto_toc',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Normally, if the source file already has a Table of '
                    'Contents, it is used in preference to the auto-generated one. '
                    'With this option, the auto-generated one is used instead, '
                    'unless it has fewer than two entries and the original '
                    'one has more than two entries.'
                ),
            ),
            OptionRecommendation(
                name='no_chapters_in_toc',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_("Don't add auto-detected chapters to the Table of Contents."),
            ),
            OptionRecommendation(
                name='toc_threshold',
                recommended_value=6,
                level=OptionRecommendation.LOW,
                help=_(
                    'If fewer than this number of chapters is added to the Table of Contents, then links are added to the Table of Contents.'
                    ' Note that if detected chapters are not added to the Table of Contents, this count is zero. Default: %default'
                ),
            ),
            OptionRecommendation(
                name='max_toc_links',
                recommended_value=50,
                level=OptionRecommendation.LOW,
                help=_(
                    'Maximum number of links to insert into the TOC. A positive value '
                    'limits how many links are added. Zero allows any number of links. '
                    'To skip link collection, set the chapter threshold to zero. '
                    'Default is: %default. Links are only added to the '
                    'TOC if less than the threshold number of chapters were detected.'
                ),
            ),
            OptionRecommendation(
                name='toc_filter',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Remove entries from the Table of Contents whose titles '
                    'match the specified regular expression. Matching entries and all '
                    'their children are removed.'
                ),
            ),
            OptionRecommendation(
                name='duplicate_links_in_toc',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'When creating a TOC from links in the input document, '
                    'allow duplicate entries, i.e. allow more than one entry '
                    'with the same text, provided that they point to a '
                    'different location.'
                ),
            ),
            OptionRecommendation(
                name='chapter',
                recommended_value="//*[((name()='h1' or name()='h2') and "
                r"re:test(., '\b(chapter|book|section|part|prolog|prologue|epilogue)\b', 'i')) or @class "
                "= 'chapter']",
                level=OptionRecommendation.LOW,
                help=_(
                    'An XPath expression to detect chapter titles. The default '
                    'is to consider <h1> or <h2> tags that contain '
                    'the whole words "chapter", "book", "section", "prolog", "prologue", "epilogue" or "part" as chapter titles as '
                    'well as any tags that have class="chapter". The expression '
                    'used must evaluate to a list of elements. To disable chapter '
                    'detection, use the expression "/". See the XPath Tutorial '
                    'in the calibre User Manual for further help on using this '
                    'feature.'
                ),
            ),
            OptionRecommendation(
                name='chapter_mark',
                recommended_value='pagebreak',
                level=OptionRecommendation.LOW,
                choices=['pagebreak', 'rule', 'both', 'none'],
                help=_(
                    'Specify how to mark detected chapters. A value of '
                    '"pagebreak" will insert page breaks before chapters. '
                    'A value of "rule" will insert a line before chapters. '
                    'A value of "none" will disable chapter marking and a '
                    'value of "both" will use both page breaks and lines '
                    'to mark chapters.'
                ),
            ),
            OptionRecommendation(
                name='start_reading_at',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'An XPath expression to detect the location in the document'
                    ' at which to start reading. Some e-book reading programs'
                    ' (most prominently the Kindle) use this location as the'
                    ' position at which to open the book. See the XPath tutorial'
                    ' in the calibre User Manual for further help using this'
                    ' feature.'
                ),
            ),
            OptionRecommendation(
                name='extra_css',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Either the path to a CSS stylesheet or raw CSS. '
                    'This CSS will be appended to the style rules from '
                    'the source file, so it can be used to override those '
                    'rules.'
                ),
            ),
            OptionRecommendation(
                name='transform_css_rules',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Rules for transforming the styles in this book. These rules are applied after all other CSS processing is done.'),
            ),
            OptionRecommendation(
                name='transform_html_rules',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Rules for transforming the HTML in this book. These rules are applied after the HTML is parsed, but before any other transformations.'),
            ),
            OptionRecommendation(
                name='filter_css',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'A comma separated list of CSS properties that '
                    'will be removed from all CSS style rules. This is useful '
                    'if the presence of some style information prevents it '
                    'from being overridden on your device. '
                    'For example: '
                    'font-family,color,margin-left,margin-right'
                ),
            ),
            OptionRecommendation(
                name='expand_css',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'By default, calibre will use the shorthand form for various'
                    ' CSS properties such as margin, padding, border, etc. This'
                    ' option will cause it to use the full expanded form instead.'
                    ' Note that CSS is always expanded when generating EPUB files'
                    ' with the output profile set to one of the Nook profiles'
                    ' as the Nook cannot handle shorthand CSS.'
                ),
            ),
            OptionRecommendation(
                name='page_breaks_before',
                recommended_value="//*[name()='h1' or name()='h2']",
                level=OptionRecommendation.LOW,
                help=_(
                    'An XPath expression. Page breaks are inserted before the specified elements.'
                    ' Note that no page break is inserted before an <h1> or <h2> tag that immediately follows'
                    ' another <h1> or <h2> tag with only whitespace between them. To disable use the expression: /'
                ),
            ),
            OptionRecommendation(
                name='remove_fake_margins',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_(
                    'Some documents specify page margins by '
                    'specifying a left and right margin on each individual '
                    'paragraph. calibre will try to detect and remove these '
                    'margins. Sometimes, this can cause the removal of '
                    'margins that should not have been removed. In this '
                    'case you can disable the removal.'
                ),
            ),
            OptionRecommendation(
                name='add_alt_text_to_img',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'When an <img> tag has no alt attribute, check the associated image file for metadata that specifies alternate text, and'
                    ' use it to fill in the alt attribute. The alt attribute improves accessibility by providing text descriptions'
                    ' for users who cannot see or fully interpret visual content.'
                ),
            ),
            OptionRecommendation(
                name='margin_top',
                recommended_value=5.0,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the top margin in pts. Default is %default. '
                    'Setting this to less than zero will cause no margin to be set '
                    '(the margin setting in the original document will be preserved). '
                    'Note: Page oriented formats such as PDF and DOCX have their own'
                    ' margin settings that take precedence.'
                ),
            ),
            OptionRecommendation(
                name='margin_bottom',
                recommended_value=5.0,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the bottom margin in pts. Default is %default. '
                    'Setting this to less than zero will cause no margin to be set '
                    '(the margin setting in the original document will be preserved). '
                    'Note: Page oriented formats such as PDF and DOCX have their own'
                    ' margin settings that take precedence.'
                ),
            ),
            OptionRecommendation(
                name='margin_left',
                recommended_value=5.0,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the left margin in pts. Default is %default. '
                    'Setting this to less than zero will cause no margin to be set '
                    '(the margin setting in the original document will be preserved). '
                    'Note: Page oriented formats such as PDF and DOCX have their own'
                    ' margin settings that take precedence. However, for PDF output, this margin'
                    ' is still applied to the text, in addition to the PDF page margin.'
                ),
            ),
            OptionRecommendation(
                name='margin_right',
                recommended_value=5.0,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the right margin in pts. Default is %default. '
                    'Setting this to less than zero will cause no margin to be set '
                    '(the margin setting in the original document will be preserved). '
                    'Note: Page oriented formats such as PDF and DOCX have their own'
                    ' margin settings that take precedence. However, for PDF output, this margin'
                    ' is still applied to the text, in addition to the PDF page margin.'
                ),
            ),
            OptionRecommendation(
                name='change_justification',
                recommended_value='original',
                level=OptionRecommendation.LOW,
                choices=['left', 'justify', 'original'],
                help=_(
                    'Change text justification. A value of "left" converts all'
                    ' justified text in the source to left aligned (i.e. '
                    'unjustified) text. A value of "justify" converts all '
                    'left aligned text to justified. Text with other alignments, '
                    'such as centered or right aligned text, is not changed. A value of "original" '
                    '(the default) does not change justification in the '
                    'source file. Note that only some output formats support '
                    'justification.'
                ),
            ),
            OptionRecommendation(
                name='remove_paragraph_spacing',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Remove spacing between paragraphs. Also sets an indent on '
                    'paragraphs of 1.5em, except for centered and right aligned paragraphs. '
                    'The top and bottom padding and borders of paragraphs are also removed. Spacing removal will not work '
                    'if the source file does not use paragraphs (<p> or <div> tags).'
                ),
            ),
            OptionRecommendation(
                name='remove_paragraph_spacing_indent_size',
                recommended_value=1.5,
                level=OptionRecommendation.LOW,
                help=_(
                    'When calibre removes blank lines between paragraphs, it automatically '
                    'sets a paragraph indent, to ensure that paragraphs can be easily '
                    'distinguished. This option controls the width of that indent (in em). '
                    'If you set this value negative, then the indent specified in the input '
                    'document is used, that is, calibre does not change the indentation. '
                    'For plain TXT output, paragraphs are always indented with a tab, '
                    'regardless of this setting.'
                ),
            ),
            OptionRecommendation(
                name='prefer_metadata_cover',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_('Use the cover detected from the source file in preference to the specified cover.'),
            ),
            OptionRecommendation(
                name='insert_blank_line',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Insert a blank line between paragraphs. The top and bottom padding and borders of paragraphs are removed.'
                    ' Will not work if the source file does not use paragraphs (<p> or <div> tags).'
                ),
            ),
            OptionRecommendation(
                name='insert_blank_line_size',
                recommended_value=0.5,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the height of the inserted blank lines (in em). This is used as the top and bottom margins of every paragraph. '
                    'As the margins of adjacent paragraphs normally overlap, the space between paragraphs will usually be the value set here.'
                ),
            ),
            OptionRecommendation(
                name='remove_first_image',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Remove the first image from the input e-book. Useful if the '
                    'input document has a cover image that is not identified as a cover. '
                    'In this case, if you set a cover in calibre, the output document will '
                    'end up with two cover images if you do not specify this option.'
                ),
            ),
            OptionRecommendation(
                name='insert_metadata',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Insert the book metadata at the start of '
                    'the book. This is useful if your e-book reader does not support '
                    'displaying/searching metadata directly.'
                ),
            ),
            OptionRecommendation(
                name='smarten_punctuation',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_('Convert plain quotes, dashes and ellipsis to their typographically correct equivalents. For details, see: {}').format(
                    'https://daringfireball.net/projects/smartypants.'
                ),
            ),
            OptionRecommendation(
                name='unsmarten_punctuation',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_('Convert fancy quotes, dashes and ellipsis to their plain equivalents.'),
            ),
            OptionRecommendation(
                name='read_metadata_from_opf',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                short_switch='m',
                help=_('Read metadata from the specified OPF file. Metadata read from this file will override any metadata in the source file.'),
            ),
            OptionRecommendation(
                name='asciiize',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=(
                    _(
                        'Transliterate Unicode characters to an ASCII '
                        'representation. Use with care because this will replace '
                        'Unicode characters with ASCII. For instance it will replace "{0}" '
                        'with "{1}". Only text is transliterated, attribute values such as '
                        'link targets and IDs are left unchanged. Also, note that in '
                        'cases where there are multiple representations of a character '
                        '(characters shared by Chinese and Japanese for instance) the '
                        'representation based on the current calibre interface language will be '
                        'used.'
                    ).format('Pelé', 'Pele')
                ),
            ),
            OptionRecommendation(
                name='keep_ligatures',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Preserve ligatures present in the input document. '
                    'A ligature is a combined character of a pair of '
                    'characters like ff, fi, fl et cetera. '
                    'Most readers do not have support for '
                    'ligatures in their default fonts, so they are '
                    'unlikely to render correctly. By default, calibre '
                    'will turn a ligature into the corresponding pair of normal '
                    'characters. Note that ligatures here mean only unicode ligatures '
                    'not ligatures created via CSS or font styles. '
                    'This option will preserve them instead.'
                ),
            ),
            OptionRecommendation(name='title', recommended_value=None, level=OptionRecommendation.LOW, help=_('Set the title.')),
            OptionRecommendation(
                name='authors',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the authors. Multiple authors should be separated by ampersands.'),
            ),
            OptionRecommendation(
                name='title_sort',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('The version of the title to be used for sorting. '),
            ),
            OptionRecommendation(
                name='author_sort',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('String to be used when sorting by author. '),
            ),
            OptionRecommendation(
                name='cover',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the cover to the specified file or URL'),
            ),
            OptionRecommendation(
                name='comments',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the e-book description.'),
            ),
            OptionRecommendation(
                name='publisher',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the e-book publisher.'),
            ),
            OptionRecommendation(
                name='series',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the series this e-book belongs to.'),
            ),
            OptionRecommendation(
                name='series_index',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the index of the book in this series.'),
            ),
            OptionRecommendation(
                name='rating',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the rating as a number of stars between 0.5 and 5.'),
            ),
            OptionRecommendation(name='isbn', recommended_value=None, level=OptionRecommendation.LOW, help=_('Set the ISBN of the book.')),
            OptionRecommendation(
                name='tags',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the tags for the book. Should be a comma separated list.'),
            ),
            OptionRecommendation(
                name='book_producer',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the book producer.'),
            ),
            OptionRecommendation(name='language', recommended_value=None, level=OptionRecommendation.LOW, help=_('Set the language.')),
            OptionRecommendation(
                name='pubdate',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_('Set the publication date (assumed to be in the local timezone, unless the timezone is explicitly specified)'),
            ),
            OptionRecommendation(
                name='timestamp',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Set the book timestamp. For MOBI and AZW3 output, this is used as the'
                    ' publication date if no publication date is available. Use --pubdate'
                    ' to specify the publication date explicitly.'
                ),
            ),
            OptionRecommendation(
                name='enable_heuristics',
                recommended_value=False,
                level=OptionRecommendation.LOW,
                help=_(
                    'Enable heuristic processing. This option must be set for any heuristic processing to take place.'
                    ' Note that each HTML file in the book is checked separately and heuristic processing is skipped'
                    ' for files with fewer than 50 words, even in a longer book.'
                ),
            ),
            OptionRecommendation(
                name='markup_chapter_headings',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_(
                    'Detect unformatted chapter headings and sub headings. Change '
                    'them to h2 and h3 tags.  This setting will not create a TOC, '
                    'but can be used in conjunction with structure detection to create '
                    'one.'
                ),
            ),
            OptionRecommendation(
                name='italicize_common_cases',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_('Look for common words and patterns that denote italics and italicize them.'),
            ),
            OptionRecommendation(
                name='fix_indents',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_('Turn indentation created from multiple non-breaking space entities into CSS indents.'),
            ),
            OptionRecommendation(
                name='html_unwrap_factor',
                recommended_value=0.40,
                level=OptionRecommendation.LOW,
                help=_(
                    'Scale used to determine the length at which a line should '
                    'be unwrapped. Valid values are a decimal between 0 and 1. The '
                    'default is 0.4, just below the median line length.  If only a '
                    'few lines in the document require unwrapping this value should '
                    'be reduced'
                ),
            ),
            OptionRecommendation(
                name='unwrap_lines',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_('Unwrap lines using punctuation and other formatting clues.'),
            ),
            OptionRecommendation(
                name='delete_blank_paragraphs',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_('Remove empty paragraphs from the document when they exist between every other paragraph'),
            ),
            OptionRecommendation(
                name='format_scene_breaks',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_('Left aligned scene break markers are center aligned. Replace soft scene breaks that use multiple blank lines with horizontal rules.'),
            ),
            OptionRecommendation(
                name='replace_scene_breaks',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Replace scene breaks with the specified text. By default, the text from the input document is used.'),
            ),
            OptionRecommendation(
                name='dehyphenate',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_(
                    'Analyze hyphenated words throughout the document.  The '
                    'document itself is used as a dictionary to determine whether hyphens '
                    'should be retained or removed.'
                ),
            ),
            OptionRecommendation(
                name='renumber_headings',
                recommended_value=True,
                level=OptionRecommendation.LOW,
                help=_(
                    'Looks for occurrences of sequential <h1> or <h2> tags. The tags are renumbered to prevent splitting in the middle of chapter headings.'
                ),
            ),
            OptionRecommendation(
                name='sr1_search',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Search pattern (regular expression) to be replaced with sr1-replace.'),
            ),
            OptionRecommendation(
                name='sr1_replace',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Replacement to replace the text found with sr1-search.'),
            ),
            OptionRecommendation(
                name='sr2_search',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Search pattern (regular expression) to be replaced with sr2-replace.'),
            ),
            OptionRecommendation(
                name='sr2_replace',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Replacement to replace the text found with sr2-search.'),
            ),
            OptionRecommendation(
                name='sr3_search',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Search pattern (regular expression) to be replaced with sr3-replace.'),
            ),
            OptionRecommendation(
                name='sr3_replace',
                recommended_value='',
                level=OptionRecommendation.LOW,
                help=_('Replacement to replace the text found with sr3-search.'),
            ),
            OptionRecommendation(
                name='search_replace',
                recommended_value=None,
                level=OptionRecommendation.LOW,
                help=_(
                    'Path to a file containing search and replace regular expressions. '
                    'The file must contain alternating lines of regular expression '
                    'followed by replacement pattern (which can be an empty line). '
                    'Empty lines where a regular expression is expected are ignored. '
                    'The regular expression must be in the Python regex syntax and '
                    'the file must be UTF-8 encoded.'
                ),
            ),
        ]
        # }}}

        input_fmt = os.path.splitext(self.input)[1]
        if not input_fmt:
            raise ValueError('Input file must have an extension')
        input_fmt = input_fmt[1:].lower().removeprefix('original_')
        if view_kepub and input_fmt.lower() == 'kepub':
            input_fmt = 'epub'
        self.archive_input_tdir = None
        self.changed_options = set()
        if input_fmt in ARCHIVE_FMTS:
            self.log('Processing archive...')
            tdir = PersistentTemporaryDirectory('_pl_arc')
            self.input, input_fmt = unarchive(self.input, tdir)
            self.archive_input_tdir = tdir
        if os.access(self.input, os.R_OK):
            nfp = run_plugins_on_preprocess(self.input, input_fmt)
            if nfp != self.input:
                self.input = nfp
                input_fmt = os.path.splitext(self.input)[1]
                if not input_fmt:
                    raise ValueError('Input file must have an extension')
                input_fmt = input_fmt[1:].lower()
        # Must be checked after the actual input format has been fully resolved
        if not allow_recipes and input_fmt in RECIPE_FMTS:
            raise ValueError('Processing recipe files is not allowed here, as they allow code execution')

        if os.path.exists(self.output) and os.path.isdir(self.output):
            output_fmt = 'oeb'
        else:
            output_fmt = os.path.splitext(self.output)[1]
            if not output_fmt:
                output_fmt = '.oeb'
            output_fmt = output_fmt[1:].lower()

        input_plugin = plugin_for_input_format(input_fmt)
        output_plugin = plugin_for_output_format(output_fmt)

        if input_plugin is None:
            raise ValueError('No plugin to handle input format: ' + input_fmt)

        if output_plugin is None:
            raise ValueError('No plugin to handle output format: ' + output_fmt)
        self.input_plugin, self.output_plugin = input_plugin, output_plugin

        self.input_fmt = input_fmt
        self.output_fmt = output_fmt

        self.all_format_options = set()
        self.input_options = set()
        self.output_options = set()
        # Build set of all possible options. Two options are equal if their
        # names are the same.
        if not dummy:
            self.input_options = self.input_plugin.options.union(self.input_plugin.common_options)
            self.output_options = self.output_plugin.options.union(self.output_plugin.common_options)
        else:
            for fmt in available_input_formats():
                input_plugin = plugin_for_input_format(fmt)
                if input_plugin:
                    self.all_format_options = self.all_format_options.union(input_plugin.options.union(input_plugin.common_options))
            for fmt in available_output_formats():
                output_plugin = plugin_for_output_format(fmt)
                if output_plugin:
                    self.all_format_options = self.all_format_options.union(output_plugin.options.union(output_plugin.common_options))

        # Remove the options that have been disabled by recommendations from the
        # plugins.
        for w in ('input_options', 'output_options', 'all_format_options'):
            temp = set()
            for x in getattr(self, w):
                temp.add(x.clone())
            setattr(self, w, temp)
        if merge_plugin_recs:
            self.merge_plugin_recommendations()

    def get_option_by_name(self, name: str) -> OptionRecommendation | None:
        for group in (self.input_options, self.pipeline_options, self.output_options, self.all_format_options):
            for rec in group:
                if rec.option == name:
                    return rec

    def get_option_help(self, name: str) -> str | None:
        rec = self.get_option_by_name(name)
        help = getattr(rec, 'help', None)
        if help is not None:
            assert rec is not None  # help can only be non-None if rec is not None
            return help.replace('%default', str(rec.recommended_value))

    def get_all_help(self) -> dict[str, str]:
        ans = {}
        for group in (self.input_options, self.pipeline_options, self.output_options, self.all_format_options):
            for rec in group:
                help = getattr(rec, 'help', None)
                if help is not None:
                    ans[rec.option.name] = help
        return ans

    def merge_plugin_recs(self, plugin: InputFormatPlugin | OutputFormatPlugin) -> None:
        for name, val, level in plugin.recommendations:
            rec = self.get_option_by_name(name)
            if rec is not None and rec.level <= level:
                rec.recommended_value = val
                rec.level = level

    def merge_plugin_recommendations(self) -> None:
        for source in (self.input_plugin, self.output_plugin):
            self.merge_plugin_recs(source)

    def merge_ui_recommendations(self, recommendations: Iterable[tuple[str, object, int]]) -> None:
        """
        Merge recommendations from the UI. As long as the UI recommendation
        level is >= the baseline recommended level, the UI value is used,
        *except* if the baseline has a recommendation level of `HIGH`.
        """

        def eq(name: str, a: object, b: object) -> bool:
            if name in {
                'sr1_search',
                'sr1_replace',
                'sr2_search',
                'sr2_replace',
                'sr3_search',
                'sr3_replace',
                'filter_css',
                'comments',
            }:
                if not a and not b:
                    return True
            if name in {'transform_css_rules', 'transform_html_rules', 'search_replace'}:
                if b == '[]':
                    b = None
            return a == b

        for name, val, level in recommendations:
            # The same option name can be used by both the input and output
            # plugins, for example, docx_no_cover, so apply to all matches
            for group in (self.input_options, self.pipeline_options, self.output_options, self.all_format_options):
                for rec in group:
                    if rec.option == name and rec.level <= level and rec.level < rec.HIGH:
                        changed = not eq(name, rec.recommended_value, val)
                        rec.recommended_value = val
                        rec.level = level
                        if changed:
                            self.changed_options.add(rec)

    def opts_to_mi(self, mi: Metadata) -> None:
        from calibre.ebooks.metadata import string_to_authors

        for x in self.metadata_option_names:
            val = getattr(self.opts, x, None)
            if val is not None:
                if x == 'authors':
                    val = string_to_authors(val)
                elif x == 'tags':
                    val = [i.strip() for i in val.split(',')]
                elif x in ('rating', 'series_index'):
                    try:
                        val = float(val)
                    except ValueError:
                        self.log.warn(_('Values of series index and rating must be numbers. Ignoring'), val)
                        continue
                    if x == 'rating':
                        if not 0.5 <= val <= 5:
                            self.log.warn(_('The rating must be between 0.5 and 5. Ignoring'), val)
                            continue
                        # The rating is specified in stars, calibre stores ratings out of 10
                        val *= 2
                elif x in ('timestamp', 'pubdate'):
                    try:
                        val = parse_date(val, assume_utc=x == 'timestamp')
                    except Exception:
                        self.log.exception(_('Failed to parse date/time') + ' ' + str(val))
                        continue
                setattr(mi, x, val)

    def download_cover(self, url: str) -> str:
        import io

        from PIL import Image

        from calibre import browser
        from calibre.ptempfile import PersistentTemporaryFile

        self.log(f'Downloading cover from {url!r}')
        br = browser()
        raw = br.open_novisit(url).read()
        buf = io.BytesIO(raw)
        pt = PersistentTemporaryFile('.jpg')
        pt.close()
        img = Image.open(buf)
        img.convert('RGB').save(pt.name)
        return pt.name

    def read_user_metadata(self) -> None:
        """
        Read all metadata specified by the user. Command line options override
        metadata from a specified OPF file.
        """
        from calibre.ebooks.metadata import MetaInformation
        from calibre.ebooks.metadata.opf2 import OPF

        mi = MetaInformation(None, [])
        if isinstance((rpt := self.opts.read_metadata_from_opf), str):
            self.opts.read_metadata_from_opf = os.path.abspath(rpt)
            with open(self.opts.read_metadata_from_opf, 'rb') as stream:
                opf = OPF(stream, os.path.dirname(self.opts.read_metadata_from_opf))
            mi = opf.to_book_metadata()
            if opf.languages_are_fallback:
                # Use the language of the book instead of a guess
                mi.languages = []
        self.opts_to_mi(mi)
        if mi.cover:
            if mi.cover.startswith('http:') or mi.cover.startswith('https:'):
                mi.cover = self.download_cover(mi.cover)
            ext = mi.cover.rpartition('.')[-1].lower().strip()
            if ext not in ('png', 'jpg', 'jpeg', 'gif'):
                ext = 'jpg'
            with open(mi.cover, 'rb') as stream:
                mi.cover_data = (ext, stream.read())
            mi.cover = None
        self.user_metadata = mi

    def setup_options(self) -> None:
        """
        Setup the `self.opts` object.
        """
        self.opts = OptionValues()
        for group in (self.input_options, self.pipeline_options, self.output_options, self.all_format_options):
            for rec in group:
                setattr(self.opts, rec.option.name, rec.recommended_value)

        def set_profile(profiles: Callable[[], Iterable[InputProfile | OutputProfile]], which: str) -> None:
            attr = which + '_profile'
            sval = getattr(self.opts, attr)
            for x in profiles():
                if x.short_name == sval:
                    setattr(self.opts, attr, x)
                    return
            self.log.warn(f'Profile ({which}) {sval!r} is no longer available, using default')
            for x in profiles():
                if x.short_name == 'default':
                    setattr(self.opts, attr, x)
                    break

        set_profile(input_profiles, 'input')
        set_profile(output_profiles, 'output')

        self.read_user_metadata()
        self.opts.no_inline_navbars = self.opts.output_profile.supports_mobi_indexing and self.output_fmt == 'mobi'
        if self.opts.verbose:
            self.log.filter_level = self.log.DEBUG
        if self.changed_options:
            self.log('Conversion options changed from defaults:')
            for rec in self.changed_options:
                if rec.option.name not in ('username', 'password'):
                    self.log(' ', f'{rec.option.name}:', repr(rec.recommended_value))
        if self.opts.verbose > 1:
            self.log.debug('Resolved conversion options')
            try:
                self.log.debug('calibre version:', __version__)
                odict = dict(self.opts.__dict__)
                for x in ('username', 'password'):
                    odict.pop(x, None)
                self.log.debug(pprint.pformat(odict))
            except Exception:
                self.log.exception('Failed to get resolved conversion options')

    def flush(self) -> None:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass

    def dump_oeb(self, oeb: OEBBook, out_dir: str) -> None:
        from calibre.ebooks.oeb.writer import OEBWriter

        w = OEBWriter(pretty_print=self.opts.pretty_print)
        w(oeb, out_dir)

    def dump_input(self, ret: OEBBook | str | bytes | None, output_dir: str) -> None:
        out_dir = os.path.join(self.opts.debug_pipeline, 'input')
        if ret is None or isinstance(ret, (str, bytes)):
            shutil.copytree(output_dir, out_dir)
        else:
            if not os.path.exists(out_dir):
                os.makedirs(out_dir)
            if self.abort_after_input_dump:
                # The dump is used as a book, so note in it if the language is a guess, see OPF.languages_are_fallback
                for lang in ret.metadata.language:
                    if lang.is_fallback:
                        ret.metadata.add('calibre:fallback_language', lang.value)
            self.dump_oeb(ret, out_dir)
        if self.input_fmt == 'recipe':
            zf = ZipFile(os.path.join(self.opts.debug_pipeline, 'periodical.downloaded_recipe'), 'w')
            zf.add_dir(out_dir)
            with self.input_plugin:
                cast('RecipeInput', self.input_plugin).save_download(zf)
            zf.close()

        self.log.info('Input debug saved to:', out_dir)

    def run(self) -> None:
        """
        Run the conversion pipeline
        """
        # Setup baseline option values
        self.setup_options()
        if self.opts.verbose:
            self.log.filter_level = self.log.DEBUG
        if self.for_regex_wizard and hasattr(self.opts, 'no_process'):
            self.opts.no_process = True
        self.flush()
        if self.opts.embed_all_fonts or self.opts.embed_font_family:
            # Start the threaded font scanner now, for performance
            from calibre.utils.fonts.scanner import font_scanner  # ruff: ignore[unused-import]
        get_types_map()  # Ensure the mimetypes module is initialized

        if self.opts.debug_pipeline is not None:
            self.opts.verbose = max(self.opts.verbose, 4)
            self.opts.debug_pipeline = os.path.abspath(self.opts.debug_pipeline)
            if not os.path.exists(self.opts.debug_pipeline):
                os.makedirs(self.opts.debug_pipeline)
            with open(os.path.join(self.opts.debug_pipeline, 'README.txt'), 'wb') as f:
                f.write(DEBUG_README)
            for x in ('input', 'parsed', 'structure', 'processed'):
                x = os.path.join(self.opts.debug_pipeline, x)
                if os.path.exists(x):
                    shutil.rmtree(x)

        # Run any preprocess plugins
        from calibre.customize.ui import run_plugins_on_preprocess

        self.input = run_plugins_on_preprocess(self.input)

        self.flush()
        # Create an OEBBook from the input file. The input plugin does all the
        # heavy lifting.
        accelerators = {}

        tdir = PersistentTemporaryDirectory('_plumber')
        stream = self.input if self.input_fmt == 'recipe' else open(self.input, 'rb')  # ruff: ignore[open-file-without-context-manager]
        if self.input_fmt == 'recipe':
            self.opts.original_recipe_input_arg = self.original_input_arg

        if hasattr(self.opts, 'lrf') and self.output_plugin.file_type == 'lrf':
            self.opts.lrf = True
        if self.input_fmt == 'azw4' and self.output_plugin.file_type == 'pdf':
            self.ui_reporter(
                0.01,
                'AZW4 files are simply wrappers around PDF files. Skipping the conversion and unwrapping the embedded PDF instead',
            )
            from calibre.ebooks.azw4.reader import unwrap

            assert not isinstance(stream, str)  # only recipe input uses a path rather than a stream
            unwrap(stream, self.output)
            self.ui_reporter(1.0)
            self.log(self.output_fmt.upper(), 'output written to', self.output)
            self.flush()
            return

        self.ui_reporter(0.01, _('Converting input to HTML...'))
        ir = CompositeProgressReporter(0.01, 0.34, self.ui_reporter)
        self.input_plugin.report_progress = ir
        # Plugins are shared, so this could have been set by a previous use of the plugin
        self.input_plugin.for_viewer = self.for_regex_wizard
        self.output_plugin.specialize_options(self.log, self.opts, self.input_fmt)
        with self.input_plugin:
            ret = self.input_plugin(stream, self.opts, self.input_fmt, self.log, accelerators, tdir)
            if self.opts.debug_pipeline is not None:
                self.dump_input(ret, tdir)
                if self.abort_after_input_dump:
                    return
            if self.input_fmt in ('recipe', 'downloaded_recipe'):
                self.opts_to_mi(self.user_metadata)
            if hasattr(ret, 'manifest'):
                self.oeb = cast('OEBBook', ret)
            else:
                # The input plugin returned the path to an OPF file
                self.oeb = create_oebbook(
                    self.log,
                    cast('str | None', ret),
                    self.opts,
                    encoding=self.input_plugin.output_encoding,
                    for_regex_wizard=self.for_regex_wizard,
                    removed_items=getattr(self.input_plugin, 'removed_items_to_ignore', ()),
                )
            if self.for_regex_wizard:
                return
            self.input_plugin.postprocess_book(self.oeb, self.opts, self.log)
            self.opts.is_image_collection = self.input_plugin.is_image_collection
            pr = CompositeProgressReporter(0.34, 0.67, self.ui_reporter)
            self.flush()
            if self.opts.debug_pipeline is not None:
                out_dir = os.path.join(self.opts.debug_pipeline, 'parsed')
                self.dump_oeb(self.oeb, out_dir)
                self.log('Parsed HTML written to:', out_dir)
            self.input_plugin.specialize(self.oeb, self.opts, self.log, self.output_fmt)

        pr(0.0, _('Running transforms on e-book...'))

        # dynamic attribute, not declared on OEBBook
        self.oeb.plumber_output_format = self.output_fmt or ''

        if self.opts.transform_html_rules:
            transform_html_rules = self.opts.transform_html_rules
            if isinstance(transform_html_rules, (str, bytes)):
                transform_html_rules = json.loads(transform_html_rules)
            from calibre.ebooks.html_transform_rules import transform_conversion_book

            transform_conversion_book(self.oeb, self.opts, transform_html_rules)

        from calibre.ebooks.oeb.transforms.data_url import DataURL

        DataURL()(self.oeb, self.opts)
        from calibre.ebooks.oeb.transforms.guide import Clean

        Clean()(self.oeb, self.opts)
        pr(0.1)
        self.flush()

        self.opts.source = self.opts.input_profile
        self.opts.dest = self.opts.output_profile

        from calibre.ebooks.oeb.transforms.jacket import RemoveFirstImage

        RemoveFirstImage()(self.oeb, self.opts, self.user_metadata)
        from calibre.ebooks.oeb.transforms.metadata import MergeMetadata

        MergeMetadata()(self.oeb, self.user_metadata, self.opts, override_input_metadata=self.override_input_metadata)
        pr(0.2)
        self.flush()

        from calibre.ebooks.oeb.transforms.structure import DetectStructure

        DetectStructure()(self.oeb, self.opts)
        pr(0.35)
        self.flush()

        if self.output_plugin.file_type not in ('epub', 'kepub'):
            # Remove the toc reference to the html cover, if any, except for
            # epub, as the epub output plugin will do the right thing with it.
            item = getattr(self.oeb.toc, 'item_that_refers_to_cover', None)
            if item is not None and item.count() == 0:
                self.oeb.toc.remove(item)

        from calibre.ebooks.oeb.transforms.flatcss import CSSFlattener

        fbase = self.opts.base_font_size
        # The font size used by the renderer of the output format for the root
        # element, if different from the base font size of the output profile
        rbase = self.output_plugin.renderer_base_font_size(self.opts)
        if self.opts.disable_font_rescaling:
            # Font sizes are left as is, so there is no mapping that needs
            # to account for the renderer
            rbase = None
        if fbase < 1e-4:
            fbase = float(self.opts.dest.fbase)
            # Font sizes are mapped relative to the output profile, and the
            # renderer scales them by rbase / fbase
            root_font_size = fbase
        else:
            # The user specified base font size must be the actual size of the
            # rendered text
            root_font_size = rbase or float(self.opts.dest.fbase)
        fkey = self.opts.font_size_mapping
        if fkey is None:
            fkey = self.opts.dest.fkey
        else:
            try:
                fkey = list(map(float, fkey.split(',')))
            except Exception:
                self.log.error(f'Invalid font size key: {fkey!r} ignoring')
                fkey = self.opts.dest.fkey

        from calibre.ebooks.oeb.transforms.jacket import Jacket

        Jacket(allow_local_images=self.allow_local_jacket_images)(self.oeb, self.opts, self.user_metadata)
        pr(0.37)
        self.flush()

        if self.opts.add_alt_text_to_img:
            from calibre.ebooks.oeb.transforms.alt_text import AddAltText

            AddAltText()(self.oeb, self.opts)
        pr(0.4)
        self.flush()

        if self.opts.debug_pipeline is not None:
            out_dir = os.path.join(self.opts.debug_pipeline, 'structure')
            self.dump_oeb(self.oeb, out_dir)
            self.log('Structured HTML written to:', out_dir)

        if self.allow_extra_css_path and self.opts.extra_css and os.path.exists(self.opts.extra_css):
            with open(self.opts.extra_css, 'rb') as f:
                self.opts.extra_css = f.read().decode('utf-8')

        oibl = self.opts.insert_blank_line
        orps = self.opts.remove_paragraph_spacing
        if self.output_plugin.file_type == 'lrf':
            self.opts.insert_blank_line = False
            self.opts.remove_paragraph_spacing = False
        line_height = self.opts.line_height
        assert isinstance(line_height, (int, float))
        if line_height < 1e-4:
            line_height = None

        if self.opts.linearize_tables and self.output_plugin.file_type not in ('mobi', 'lrf'):
            from calibre.ebooks.oeb.transforms.linearize_tables import LinearizeTables

            LinearizeTables()(self.oeb, self.opts)

        if self.opts.unsmarten_punctuation:
            from calibre.ebooks.oeb.transforms.unsmarten import UnsmartenPunctuation

            UnsmartenPunctuation()(self.oeb, self.opts)

        mobi_file_type = getattr(self.opts, 'mobi_file_type', 'old')
        needs_old_markup = self.output_plugin.file_type == 'lit' or (self.output_plugin.file_type == 'mobi' and mobi_file_type == 'old')
        transform_css_rules = ()
        if self.opts.transform_css_rules:
            transform_css_rules = self.opts.transform_css_rules
            if isinstance(transform_css_rules, (str, bytes)):
                transform_css_rules = json.loads(transform_css_rules)
        flattener = CSSFlattener(
            fbase=fbase,
            fkey=fkey,
            lineh=line_height,
            untable=needs_old_markup,
            unfloat=needs_old_markup,
            page_break_on_body=self.output_plugin.file_type in ('mobi', 'lit'),
            transform_css_rules=transform_css_rules,
            specializer=partial(self.output_plugin.specialize_css_for_output, self.log, self.opts),
            root_font_size=root_font_size,
            renderer_base_font_size=rbase,
        )
        flattener(self.oeb, self.opts)
        self.opts._final_base_font_size = fbase

        self.opts.insert_blank_line = oibl
        self.opts.remove_paragraph_spacing = orps

        from calibre.ebooks.oeb.transforms.page_margin import RemoveAdobeMargins, RemoveFakeMargins

        RemoveFakeMargins()(self.oeb, self.log, self.opts)
        RemoveAdobeMargins()(self.oeb, self.log, self.opts)

        if self.opts.embed_all_fonts:
            from calibre.ebooks.oeb.transforms.embed_fonts import EmbedFonts

            EmbedFonts()(self.oeb, self.log, self.opts)

        if self.opts.subset_embedded_fonts and self.output_plugin.file_type != 'pdf':
            from calibre.ebooks.oeb.transforms.subset import SubsetFonts

            SubsetFonts()(self.oeb, self.log, self.opts)

        pr(0.9)
        self.flush()

        from calibre.ebooks.oeb.transforms.trimmanifest import ManifestTrimmer

        self.log.info('Cleaning up manifest...')
        trimmer = ManifestTrimmer()
        trimmer(self.oeb, self.opts)

        self.oeb.toc.rationalize_play_orders()
        pr(1.0)
        self.flush()

        if self.opts.debug_pipeline is not None:
            out_dir = os.path.join(self.opts.debug_pipeline, 'processed')
            self.dump_oeb(self.oeb, out_dir)
            self.log('Processed HTML written to:', out_dir)

        self.log.info(f'Creating {self.output_plugin.name}...')
        our = CompositeProgressReporter(0.67, 1.0, self.ui_reporter)
        self.output_plugin.report_progress = our
        our(0.0, _('Running %s plugin') % self.output_plugin.name)
        with self.output_plugin:
            self.output_plugin.convert(self.oeb, self.output, self.input_plugin, self.opts, self.log)
        self.oeb.clean_temp_files()
        self.ui_reporter(1.0)
        run_plugins_on_postprocess(self.output, self.output_fmt)

        self.log(self.output_fmt.upper(), 'output written to', self.output)
        self.flush()


# This has to be global as create_oebbook can be called from other locations
# (for example in the html input plugin)
regex_wizard_callback: Callable[[str | None, str], object] | None = None


def set_regex_wizard_callback(f: Callable[[str | None, str], object] | None) -> None:
    global regex_wizard_callback
    regex_wizard_callback = f


def create_oebbook(
    log: Log,
    path_or_stream: str | IO[bytes] | None,
    opts: Values | OptionValues,
    reader: type[OEBReader] | None = None,
    encoding: str | None = 'utf-8',
    populate: bool = True,
    for_regex_wizard: bool = False,
    specialize: Callable[[OEBBook], OEBBook | None] | None = None,
    removed_items: tuple[str, ...] = (),
) -> OEBBook:
    """
    Create an OEBBook.
    """
    from calibre.ebooks.oeb.base import OEBBook

    html_preprocessor = HTMLPreProcessor(log, opts, regex_wizard_callback=regex_wizard_callback)
    if not encoding:
        encoding = None
    oeb = OEBBook(log, html_preprocessor, pretty_print=opts.pretty_print, input_encoding=encoding)
    if not populate:
        return oeb
    if specialize is not None:
        oeb = specialize(oeb) or oeb
    # Read OEB Book into OEBBook
    log('Parsing all content...')
    oeb.removed_items_to_ignore = removed_items
    if reader is None:
        from calibre.ebooks.oeb.reader import OEBReader

        reader = OEBReader

    assert path_or_stream is not None  # only None when populate is False
    reader()(oeb, path_or_stream)
    return oeb


def create_dummy_plumber(input_format: str, output_format: str) -> Plumber:
    from calibre.utils.logging import Log

    input_format = input_format.lower()
    output_format = output_format.lower()
    output_path = 'dummy.' + output_format
    log = Log()
    log.outputs = []
    input_file = 'dummy.' + input_format
    if input_format in ARCHIVE_FMTS:
        input_file = 'dummy.html'
    return Plumber(input_file, output_path, log)
