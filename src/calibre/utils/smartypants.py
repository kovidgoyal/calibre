#!/usr/bin/env python

__author__ = 'Chad Miller <smartypantspy@chad.org>, Kovid Goyal <kovid at kovidgoyal.net>'
__description__ = 'Smart-quotes, smart-ellipses, and smart-dashes for weblog entries in pyblosxom'

r'''
==============
smartypants.py
==============

----------------------------
SmartyPants ported to Python
----------------------------

Ported by `Chad Miller`_
Copyright (c) 2004, 2007 Chad Miller

original `SmartyPants`_ by `John Gruber`_
Copyright (c) 2003 John Gruber

Synopsis
========

A smart-quotes plugin for Pyblosxom_.

The priginal "SmartyPants" is a free web publishing plug-in for Movable Type,
Blosxom, and BBEdit that easily translates plain ASCII punctuation characters
into "smart" typographic punctuation HTML entities.

This software, *smartypants.py*, endeavours to be a functional port of
SmartyPants to Python, for use with Pyblosxom_.

Description
===========

SmartyPants can perform the following transformations:

- Straight quotes ( " and ' ) into "curly" quote HTML entities
- Backticks-style quotes (\`\`like this'') into "curly" quote HTML entities
- Dashes (``--`` and ``---``) into en- and em-dash entities
- Three consecutive dots (``...`` or ``. . .``) into an ellipsis entity

This means you can write, edit, and save your posts using plain old
ASCII straight quotes, plain dashes, and plain dots, but your published
posts (and final HTML output) will appear with smart quotes, em-dashes,
and proper ellipses.

SmartyPants does not modify characters within ``<pre>``, ``<code>``, ``<kbd>``,
``<math>`` or ``<script>`` tag blocks. Typically, these tags are used to
display text where smart quotes and other "smart punctuation" would not be
appropriate, such as source code or example markup.

Backslash Escapes
=================

If you need to use literal straight quotes (or plain hyphens and
periods), SmartyPants accepts the following backslash escape sequences
to force non-smart punctuation. It does so by transforming the escape
sequence into a decimal-encoded HTML entity:

(FIXME:  table here.)

.. comment    It sucks that there's a disconnect between the visual layout and table markup when special characters are involved.
.. comment ======  =====  =========
.. comment Escape  Value  Character
.. comment ======  =====  =========
.. comment \\\\\\\\    &#92;  \\\\
.. comment \\\\"     &#34;  "
.. comment \\\\'     &#39;  '
.. comment \\\\.     &#46;  .
.. comment \\\\-     &#45;  \-
.. comment \\\\`     &#96;  \`
.. comment ======  =====  =========

This is useful, for example, when you want to use straight quotes as
foot and inch marks: 6'2" tall; a 17" iMac.

Options
=======

For Pyblosxom users, the ``smartypants_attributes`` attribute is where you
specify configuration options.

Numeric values are the easiest way to configure SmartyPants' behavior:

"0"
    Suppress all transformations. (Do nothing.)
"1"
    Performs default SmartyPants transformations: quotes (including
    \`\`backticks'' -style), em-dashes, and ellipses. "``--``" (dash dash)
    is used to signify an em-dash; there is no support for en-dashes.

"2"
    Same as smarty_pants="1", except that it uses the old-school typewriter
    shorthand for dashes:  "``--``" (dash dash) for en-dashes, "``---``"
    (dash dash dash)
    for em-dashes.

"3"
    Same as smarty_pants="2", but inverts the shorthand for dashes:
    "``--``" (dash dash) for em-dashes, and "``---``" (dash dash dash) for
    en-dashes.

"-1"
    Stupefy mode. Reverses the SmartyPants transformation process, turning
    the HTML entities produced by SmartyPants into their ASCII equivalents.
    E.g.  "&#8220;" is turned into a simple double-quote ("), "&#8212;" is
    turned into two dashes, etc.

The following single-character attribute values can be combined to toggle
individual transformations from within the smarty_pants attribute. For
example, to educate normal quotes and em-dashes, but not ellipses or
\`\`backticks'' -style quotes:

``py['smartypants_attributes'] = "1"``

"q"
    Educates normal quote characters: (") and (').

"b"
    Educates \`\`backticks'' -style double quotes.

"B"
    Educates \`\`backticks'' -style double quotes and \`single' quotes.

"d"
    Educates em-dashes.

"D"
    Educates em-dashes and en-dashes, using old-school typewriter shorthand:
    (dash dash) for en-dashes, (dash dash dash) for em-dashes.

"i"
    Educates em-dashes and en-dashes, using inverted old-school typewriter
    shorthand: (dash dash) for em-dashes, (dash dash dash) for en-dashes.

"e"
    Educates ellipses.

"w"
    Translates any instance of ``&quot;`` into a normal double-quote character.
    This should be of no interest to most people, but of particular interest
    to anyone who writes their posts using Dreamweaver, as Dreamweaver
    inexplicably uses this entity to represent a literal double-quote
    character. SmartyPants only educates normal quotes, not entities (because
    ordinarily, entities are used for the explicit purpose of representing the
    specific character they represent). The "w" option must be used in
    conjunction with one (or both) of the other quote options ("q" or "b").
    Thus, if you wish to apply all SmartyPants transformations (quotes, en-
    and em-dashes, and ellipses) and also translate ``&quot;`` entities into
    regular quotes so SmartyPants can educate them, you should pass the
    following to the smarty_pants attribute:

The ``smartypants_forbidden_flavours`` list contains pyblosxom flavours for
which no Smarty Pants rendering will occur.

Caveats
=======

Why You Might Not Want to Use Smart Quotes in Your Weblog
---------------------------------------------------------

For one thing, you might not care.

Most normal, mentally stable individuals do not take notice of proper
typographic punctuation. Many design and typography nerds, however, break
out in a nasty rash when they encounter, say, a restaurant sign that uses
a straight apostrophe to spell "Joe's".

If you're the sort of person who just doesn't care, you might well want to
continue not caring. Using straight quotes -- and sticking to the 7-bit
ASCII character set in general -- is certainly a simpler way to live.

Even if you I *do* care about accurate typography, you still might want to
think twice before educating the quote characters in your weblog. One side
effect of publishing curly quote HTML entities is that it makes your
weblog a bit harder for others to quote from using copy-and-paste. What
happens is that when someone copies text from your blog, the copied text
contains the 8-bit curly quote characters (as well as the 8-bit characters
for em-dashes and ellipses, if you use these options). These characters
are not standard across different text encoding methods, which is why they
need to be encoded as HTML entities.

People copying text from your weblog, however, may not notice that you're
using curly quotes, and they'll go ahead and paste the unencoded 8-bit
characters copied from their browser into an email message or their own
weblog. When pasted as raw "smart quotes", these characters are likely to
get mangled beyond recognition.

That said, my own opinion is that any decent text editor or email client
makes it easy to stupefy smart quote characters into their 7-bit
equivalents, and I don't consider it my problem if you're using an
indecent text editor or email client.

Algorithmic Shortcomings
------------------------

One situation in which quotes will get curled the wrong way is when
apostrophes are used at the start of leading contractions. For example:

``'Twas the night before Christmas.``

In the case above, SmartyPants will turn the apostrophe into an opening
single-quote, when in fact it should be a closing one. I don't think
this problem can be solved in the general case -- every word processor
I've tried gets this wrong as well. In such cases, it's best to use the
proper HTML entity for closing single-quotes (``&#8217;``) by hand.

Bugs
====

To file bug reports or feature requests (other than topics listed in the
Caveats section above) please send email to: mailto:smartypantspy@chad.org

If the bug involves quotes being curled the wrong way, please send example
text to illustrate.

To Do list
----------

- Provide a function for use within templates to quote anything at all.

Version History
===============

1.5_1.6: Fri, 27 Jul 2007 07:06:40 -0400
    - Fixed bug where blocks of precious unalterable text was instead
      interpreted.  Thanks to Le Roux and Dirk van Oosterbosch.

1.5_1.5: Sat, 13 Aug 2005 15:50:24 -0400
    - Fix bogus magical quotation when there is no hint that the
      user wants it, e.g., in "21st century".  Thanks to Nathan Hamblen.
    - Be smarter about quotes before terminating numbers in an en-dash'ed
      range.

1.5_1.4: Thu, 10 Feb 2005 20:24:36 -0500
    - Fix a date-processing bug, as reported by jacob childress.
    - Begin a test-suite for ensuring correct output.
    - Removed import of "string", since I didn't really need it.
      (This was my first every Python program.  Sue me!)

1.5_1.3: Wed, 15 Sep 2004 18:25:58 -0400
    - Abort processing if the flavour is in forbidden-list.  Default of
      [ "rss" ]   (Idea of Wolfgang SCHNERRING.)
    - Remove stray virgules from en-dashes.  Patch by Wolfgang SCHNERRING.

1.5_1.2: Mon, 24 May 2004 08:14:54 -0400
    - Some single quotes weren't replaced properly.  Diff-tesuji played
      by Benjamin GEIGER.

1.5_1.1: Sun, 14 Mar 2004 14:38:28 -0500
    - Support upcoming pyblosxom 0.9 plugin verification feature.

1.5_1.0: Tue, 09 Mar 2004 08:08:35 -0500
    - Initial release

Version Information
-------------------

Version numbers will track the SmartyPants_ version numbers, with the addition
of an underscore and the smartypants.py version on the end.

New versions will be available at `http://wiki.chad.org/SmartyPantsPy`_

.. _http://wiki.chad.org/SmartyPantsPy: http://wiki.chad.org/SmartyPantsPy

Authors
=======

`John Gruber`_ did all of the hard work of writing this software in Perl for
`Movable Type`_ and almost all of this useful documentation.  `Chad Miller`_
ported it to Python to use with Pyblosxom_.

Additional Credits
==================

Portions of the SmartyPants original work are based on Brad Choate's nifty
MTRegex plug-in.  `Brad Choate`_ also contributed a few bits of source code to
this plug-in.  Brad Choate is a fine hacker indeed.

`Jeremy Hedley`_ and `Charles Wiltgen`_ deserve mention for exemplary beta
testing of the original SmartyPants.

`Rael Dornfest`_ ported SmartyPants to Blosxom.

.. _Brad Choate: http://bradchoate.com/
.. _Jeremy Hedley: http://antipixel.com/
.. _Charles Wiltgen: http://playbacktime.com/
.. _Rael Dornfest: http://raelity.org/

Copyright and License
=====================

SmartyPants_ license::

    Copyright (c) 2003 John Gruber
    (https://daringfireball.net/)
    All rights reserved.

    Redistribution and use in source and binary forms, with or without
    modification, are permitted provided that the following conditions are
    met:

    *   Redistributions of source code must retain the above copyright
        notice, this list of conditions and the following disclaimer.

    *   Redistributions in binary form must reproduce the above copyright
        notice, this list of conditions and the following disclaimer in
        the documentation and/or other materials provided with the
        distribution.

    *   Neither the name "SmartyPants" nor the names of its contributors
        may be used to endorse or promote products derived from this
        software without specific prior written permission.

    This software is provided by the copyright holders and contributors "as
    is" and any express or implied warranties, including, but not limited
    to, the implied warranties of merchantability and fitness for a
    particular purpose are disclaimed. In no event shall the copyright
    owner or contributors be liable for any direct, indirect, incidental,
    special, exemplary, or consequential damages (including, but not
    limited to, procurement of substitute goods or services; loss of use,
    data, or profits; or business interruption) however caused and on any
    theory of liability, whether in contract, strict liability, or tort
    (including negligence or otherwise) arising in any way out of the use
    of this software, even if advised of the possibility of such damage.

smartypants.py license::

    smartypants.py is a derivative work of SmartyPants.

    Redistribution and use in source and binary forms, with or without
    modification, are permitted provided that the following conditions are
    met:

    *   Redistributions of source code must retain the above copyright
        notice, this list of conditions and the following disclaimer.

    *   Redistributions in binary form must reproduce the above copyright
        notice, this list of conditions and the following disclaimer in
        the documentation and/or other materials provided with the
        distribution.

    This software is provided by the copyright holders and contributors "as
    is" and any express or implied warranties, including, but not limited
    to, the implied warranties of merchantability and fitness for a
    particular purpose are disclaimed. In no event shall the copyright
    owner or contributors be liable for any direct, indirect, incidental,
    special, exemplary, or consequential damages (including, but not
    limited to, procurement of substitute goods or services; loss of use,
    data, or profits; or business interruption) however caused and on any
    theory of liability, whether in contract, strict liability, or tort
    (including negligence or otherwise) arising in any way out of the use
    of this software, even if advised of the possibility of such damage.

.. _John Gruber: https://daringfireball.net/
.. _Chad Miller: http://web.chad.org/

.. _Pyblosxom: http://roughingit.subtlehints.net/pyblosxom
.. _SmartyPants: https://daringfireball.net/projects/smartypants/
.. _Movable Type: http://www.movabletype.org/

'''

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import unittest

# style added by Kovid
tags_to_skip_regex = re.compile(r'<(/)?(style|pre|code|kbd|script|math)[^>]*>', re.IGNORECASE)
self_closing_regex = re.compile(r'/\s*>$')
# Tags that start or end a line of text. Table cells are left out as a lone quote in them is usually a ditto mark
new_line_regex = re.compile(r'</?(?:address|article|aside|blockquote|body|br|(?:fig)?caption|d[dt]|div|footer|h[1-6r]|header|li|p|section)\b', re.IGNORECASE)
# The content of these elements is not markup, so < in it does not start a tag
raw_text_tag_regex = re.compile(r'<(script|style)(?=[\s/>])', re.IGNORECASE)

# internal functions below here


def parse_attr(attr: str) -> tuple[int, int, int, int, int]:
    do_dashes = do_backticks = do_quotes = do_ellipses = do_stupefy = 0

    if attr == '1':
        do_quotes = 1
        do_backticks = 1
        do_dashes = 1
        do_ellipses = 1
    elif attr == '2':
        # Do everything, turn all options on, use old school dash shorthand.
        do_quotes = 1
        do_backticks = 1
        do_dashes = 2
        do_ellipses = 1
    elif attr == '3':
        # Do everything, turn all options on, use inverted old school dash shorthand.
        do_quotes = 1
        do_backticks = 1
        do_dashes = 3
        do_ellipses = 1
    elif attr == '-1':
        # Special "stupefy" mode.
        do_stupefy = 1
    else:
        for c in attr:
            if c == 'q':
                do_quotes = 1
            elif c == 'b':
                do_backticks = 1
            elif c == 'B':
                do_backticks = 2
            elif c == 'd':
                do_dashes = 1
            elif c == 'D':
                do_dashes = 2
            elif c == 'i':
                do_dashes = 3
            elif c == 'e':
                do_ellipses = 1
            else:
                pass
                # ignore unknown option
    return do_dashes, do_backticks, do_quotes, do_ellipses, do_stupefy


def smartyPants(text: str, attr: str = '1') -> str:
    # Parse attributes:
    # 0 : do nothing
    # 1 : set all
    # 2 : set all, using old school en- and em- dash shortcuts
    # 3 : set all, using inverted old school en and em- dash shortcuts
    #
    # q : quotes
    # b : backtick quotes (``double'' only)
    # B : backtick quotes (``double'' and `single')
    # d : dashes
    # D : old school dashes
    # i : inverted old school dashes
    # e : ellipses

    if attr == '0':
        # Do nothing.
        return text

    do_dashes, do_backticks, do_quotes, do_ellipses, do_stupefy = parse_attr(attr)
    dashes_func = {1: educateDashes, 2: educateDashesOldSchool, 3: educateDashesOldSchoolInverted}.get(do_dashes, lambda x: x)
    backticks_func = {1: educateBackticks, 2: lambda x: educateSingleBackticks(educateBackticks(x))}.get(do_backticks, lambda x: x)
    ellipses_func = {1: educateEllipses}.get(do_ellipses, lambda x: x)
    stupefy_func = {1: stupefyEntities}.get(do_stupefy, lambda x: x)
    skipped_tag_stack = []
    tokens = _tokenize(text)
    result = []
    in_pre = False

    prev_token_last_char = ''
    last_text_char = ''  # like prev_token_last_char but not reset at the end of a line
    after_opening_tag = False
    # This is a cheat, used to get some context
    # for one-character tokens that consist of
    # just a quote char. What we do is remember
    # the last character of the previous text
    # token, to use as context to curl single-
    # character quote tokens correctly.

    for i, cur_token in enumerate(tokens):
        if cur_token[0] == 'tag':
            # Don't mess with quotes inside some tags.  This does not handle self <closing/> tags!
            result.append(cur_token[1])
            if not cur_token[1].startswith(('<!', '<?')):
                after_opening_tag = not cur_token[1].startswith('</') and self_closing_regex.search(cur_token[1]) is None
            if new_line_regex.match(cur_token[1]) is not None:
                prev_token_last_char = ''
            skip_match = tags_to_skip_regex.match(cur_token[1])
            if skip_match is not None:
                is_self_closing = self_closing_regex.search(cur_token[1]) is not None
                if not is_self_closing:
                    if not skip_match.group(1):
                        skipped_tag_stack.append(skip_match.group(2).lower())
                        in_pre = True
                    else:
                        if len(skipped_tag_stack) > 0:
                            if skip_match.group(2).lower() == skipped_tag_stack[-1]:
                                skipped_tag_stack.pop()
                            else:
                                pass
                                # This close doesn't match the open.  This isn't XHTML.  We should barf here.
                        if len(skipped_tag_stack) == 0:
                            in_pre = False
        else:
            t = cur_token[1]
            last_char = t[-1:]  # Remember last char of this token before processing.
            if not in_pre:
                t = processEscapes(t)

                t = t.replace('&quot;', '"')
                t = dashes_func(t)
                t = ellipses_func(t)
                # Note: backticks need to be processed before quotes.
                t = backticks_func(t)

                if do_quotes != 0:
                    context = prev_token_last_char
                    if t in ('"', "'"):
                        next_tag = tokens[i + 1][1] if i + 1 < len(tokens) else ''
                        if next_tag.startswith('</') and new_line_regex.match(next_tag) is not None:
                            # A quote ending a line closes, it is usually a ditto mark when alone on it
                            context = last_text_char
                    if t == "'":
                        # Special case: single-character ' token
                        if re.match(r'\S', context):
                            t = '&#8217;'
                        else:
                            t = '&#8216;'
                    elif t == '"':
                        # Special case: single-character " token
                        if re.match(r'\S', context):
                            t = '&#8221;'
                        else:
                            t = '&#8220;'

                    else:
                        # Normal case:
                        t = educateQuotes(t, prev_token_last_char, after_opening_tag)

                t = stupefy_func(t)

            prev_token_last_char = last_text_char = last_char
            result.append(t)

    return ''.join(result)


def educateQuotes(text: str, prev_char: str = '', after_opening_tag: bool = False) -> str:
    '''
    Parameter:  String, the character before it, if any, and whether an opening tag precedes it.

    Returns:    The string, with "educated" curly quote HTML entities.

    Example input:  "Isn't this fun?"
    Example output: &#8220;Isn&#8217;t this fun?&#8221;
    '''

    # Special case if the very first character is a quote that directly follows
    # the text before a tag, for example: "<i>Emma</i>", or <i>Emma</i>'s. It is
    # left alone if a word follows it, even after an ellipsis: <b>Emma:</b>"...no"
    # After an opening tag it may well be an opening quote, so leave it alone
    # before a dash or quoted punctuation: <span>"-5"</span> or <i>"?"</i>
    if re.match(r'''[^\s"'(\[{]''', prev_char) is not None:
        for quote, entity, extra in (("'", '&#8217;', r'|(?i:[dmst]|ll|re|ve)\b'), ('"', '&#8221;', '')):
            closes = r'\s|&nbsp;|(?!(?:&#8230;|\.\.\.)\w)'
            if after_opening_tag:
                closes += rf'(?![–—-]|&[mn]dash;|&#821[12];|(?:[?!*#.]|&#8230;|\. (?=\.))+{quote})\W\B'
            else:
                closes += r'\W\B|[–—-]|&[mn]dash;'
            text = re.sub(rf'^{quote}(?={closes}{extra})', entity, text)

    # Special case for double sets of quotes, e.g.:
    #   <p>He said, "'Quoted' words in a larger quote."</p>
    text = re.sub(r'''"'(?=\w)''', '''&#8220;&#8216;''', text)
    text = re.sub(r''''"(?=\w)''', '''&#8216;&#8220;''', text)
    text = re.sub(r'''""(?=\w)''', '''&#8220;&#8220;''', text)
    text = re.sub(r'''''(?=\w)''', '''&#8216;&#8216;''', text)
    text = text.replace('"\'', '&#8221;&#8217;')
    text = text.replace('\'"', '''&#8217;&#8221;''')
    text = text.replace('""', '&#8221;&#8221;')
    text = text.replace(r"""''""", '''&#8217;&#8217;''')

    # Special case for decade abbreviations (the '80s --> ’80s):
    # See http://practicaltypography.com/apostrophes.html
    text = re.sub(r'''(\W|^)'(?=\d{2}s)''', r'''\1&#8217;''', text)
    # Measurements in feet and inches or longitude/latitude: 19' 43.5" --> 19′ 43.5″
    text = re.sub(r'''(\W|^)([-0-9.]+\s*)'(\s*[-0-9.]+)"''', r'\1\2&#8242;\3&#8243;', text)

    # Special case for Quotes at inside of other entities, e.g.:
    #   <p>A double quote--"within dashes"--would be nice.</p>
    text = re.sub(r'''(?<=\W)"(?=\w)''', r'''&#8220;''', text)
    text = re.sub(r'''(?<=\W)'(?=\w)''', r'''&#8216;''', text)
    text = re.sub(r'''(?<=\w)"(?=\W)''', r'''&#8221;''', text)
    text = re.sub(r'''(?<=\w)'(?=\W)''', r'''&#8217;''', text)

    # The following are commented out as smartypants tokenizes text by
    # stripping out html tags. Therefore, there is no guarantee that the
    # start-of-line and end-ol-line regex operators will match anything
    # meaningful

    # Special case for Quotes at end of line with a preceding space (may change just to end of line)
    # text = re.sub(r'''(?<=\s)"$''', r'''&#8221;''', text)
    # text = re.sub(r'''(?<=\s)'$''', r'''&#8217;''', text)

    # Special case for Quotes at beginning of line with a space - multiparagraph quoted text:
    # text = re.sub(r'''^"(?=\s)''', r'''&#8220;''', text)
    # text = re.sub(r'''^'(?=\s)''', r'''&#8216;''', text)

    close_class = r'''[^\ \t\r\n\[\{\(\-]'''
    dec_dashes = r'''&#8211;|&#8212;'''

    # Get most opening single quotes:
    opening_single_quotes_regex = re.compile(
        rf'''
            (
                \s          |   # a whitespace char, or
                &nbsp;      |   # a non-breaking space entity, or
                --          |   # dashes, or
                &[mn]dash;  |   # named dash entities
                {dec_dashes}          |   # or decimal entities
                &\#x201[34];    # or hex
            )
            '                 # the quote
            (?=\w)            # followed by a word character
            ''',
        re.VERBOSE,
    )
    text = opening_single_quotes_regex.sub(r'''\1&#8216;''', text)

    closing_single_quotes_regex = re.compile(
        rf'''
            ({close_class})
            '
            (?!\s | s\b | \d)
            ''',
        re.VERBOSE,
    )
    text = closing_single_quotes_regex.sub(r'''\1&#8217;''', text)

    closing_single_quotes_regex = re.compile(
        rf'''
            ({close_class})
            '
            (\s | s\b)
            ''',
        re.VERBOSE,
    )
    text = closing_single_quotes_regex.sub(r'''\1&#8217;\2''', text)

    # Any remaining single quotes should be opening ones:
    text = text.replace("'", '&#8216;')

    # Get most opening double quotes:
    opening_double_quotes_regex = re.compile(
        rf'''
            (
                \s          |   # a whitespace char, or
                &nbsp;      |   # a non-breaking space entity, or
                --          |   # dashes, or
                &[mn]dash;  |   # named dash entities
                {dec_dashes}          |   # or decimal entities
                &\#x201[34];    # or hex
            )
            "                 # the quote
            (?=\w)            # followed by a word character
            ''',
        re.VERBOSE,
    )
    text = opening_double_quotes_regex.sub(r'''\1&#8220;''', text)

    # Double closing quotes:
    closing_double_quotes_regex = re.compile(
        rf'''
            #({close_class})?   # character that indicates the quote should be closing
            "
            (?=\s)
            ''',
        re.VERBOSE,
    )
    text = closing_double_quotes_regex.sub(r'''&#8221;''', text)

    closing_double_quotes_regex = re.compile(
        rf'''
            ({close_class})   # character that indicates the quote should be closing
            "
            ''',
        re.VERBOSE,
    )
    text = closing_double_quotes_regex.sub(r'''\1&#8221;''', text)

    if text.endswith('-"'):
        # A string that endswith -" is sometimes used for dialogue
        text = text[:-1] + '&#8221;'

    # Any remaining quotes should be opening ones.
    text = text.replace('"', '&#8220;')

    return text


def educateBackticks(text: str) -> str:
    """
    Parameter:  String.
    Returns:    The string, with ``backticks'' -style double quotes
                translated into HTML curly quote entities.
    Example input:  ``Isn't this fun?''
    Example output: &#8220;Isn't this fun?&#8221;
    """

    text = text.replace('``', '&#8220;')
    text = text.replace("''", '&#8221;')
    return text


def educateSingleBackticks(text: str) -> str:
    """
    Parameter:  String.
    Returns:    The string, with `backticks' -style single quotes
                translated into HTML curly quote entities.

    Example input:  `Isn't this fun?'
    Example output: &#8216;Isn&#8217;t this fun?&#8217;
    """

    text = text.replace('`', '&#8216;')
    text = text.replace("'", '&#8217;')
    return text


def educateDashes(text: str) -> str:
    '''
    Parameter:  String.

    Returns:    The string, with each instance of "--" translated to
                an em-dash HTML entity.
    '''

    text = text.replace('---', '&#8211;')  # en  (yes, backwards)
    text = text.replace('--', '&#8212;')  # em (yes, backwards)
    return text


def educateDashesOldSchool(text: str) -> str:
    '''
    Parameter:  String.

    Returns:    The string, with each instance of "--" translated to
                an en-dash HTML entity, and each "---" translated to
                an em-dash HTML entity.
    '''

    text = text.replace('---', '&#8212;')  # em (yes, backwards)
    text = text.replace('--', '&#8211;')  # en (yes, backwards)
    return text


def educateDashesOldSchoolInverted(text: str) -> str:
    '''
    Parameter:  String.

    Returns:    The string, with each instance of "--" translated to
                an em-dash HTML entity, and each "---" translated to
                an en-dash HTML entity. Two reasons why: First, unlike the
                en- and em-dash syntax supported by
                EducateDashesOldSchool(), it's compatible with existing
                entries written before SmartyPants 1.1, back when "--" was
                only used for em-dashes.  Second, em-dashes are more
                common than en-dashes, and so it sort of makes sense that
                the shortcut should be shorter to type. (Thanks to Aaron
                Swartz for the idea.)
    '''
    text = text.replace('---', '&#8211;')  # em
    text = text.replace('--', '&#8212;')  # en
    return text


def educateEllipses(text: str) -> str:
    '''
    Parameter:  String.
    Returns:    The string, with each instance of "..." translated to
                an ellipsis HTML entity.

    Example input:  Huh...?
    Example output: Huh&#8230;?
    '''

    text = text.replace('...', '&#8230;')
    text = text.replace('. . .', '&#8230;')
    return text


def stupefyEntities(text: str) -> str:
    '''
    Parameter:  String.
    Returns:    The string, with each SmartyPants HTML entity translated to
                its ASCII counterpart.

    Example input:  &#8220;Hello &#8212; world.&#8221;
    Example output: "Hello -- world."
    '''

    text = text.replace('&#8211;', '-')  # en-dash
    text = text.replace('&#8212;', '--')  # em-dash

    text = text.replace('&#8216;', "'")  # open single quote
    text = text.replace('&#8217;', "'")  # close single quote

    text = text.replace('&#8220;', '"')  # open double quote
    text = text.replace('&#8221;', '"')  # close double quote

    text = text.replace('&#8230;', '...')  # ellipsis

    return text


def processEscapes(text: str) -> str:
    r'''
    Parameter:  String.
    Returns:    The string, with after processing the following backslash
                escape sequences. This is useful if you want to force a "dumb"
                quote or other character to appear.

                Escape  Value
                ------  -----
                \\      &#92;
                \"      &#34;
                \'      &#39;
                \.      &#46;
                \-      &#45;
                \`      &#96;
    '''
    text = text.replace(r'\\', '&#92;')
    text = text.replace(r'\"', '&#34;')
    text = text.replace(r"\'", '&#39;')
    text = text.replace(r'\.', '&#46;')
    text = text.replace(r'\-', '&#45;')
    text = text.replace(r'\`', '&#96;')

    return text


def _tokenize(html: str) -> list[list[str]]:
    '''
    Parameter:  String containing HTML markup.
    Returns:    Reference to an array of the tokens comprising the input
                string. Each token is either a tag (possibly with nested,
                tags contained therein, such as <a href="<MTFoo>">, or a
                run of text between tags. Each element of the array is a
                two-element array; the first is either 'tag' or 'text';
                the second is the actual value.

    Based on the _tokenize() subroutine from Brad Choate's MTRegex plugin.
        <http://www.bradchoate.com/past/mtregex.php>
    '''

    tokens = []

    # depth = 6
    # nested_tags = "|".join(['(?:<(?:[^<>]',] * depth) + (')*>)' * depth)
    # match = r'''(?: <! ( -- .*? -- \s* )+ > ) |  # comments
    # (?: <\? .*? \?> ) |  # directives
    # %s  # nested tags       ''' % (nested_tags,)
    # The first alternative matches only well formed start tags, as their quoted
    # attribute values can contain >. Everything else ends at the first >, so
    # that a stray < or quote cannot swallow the markup that follows it.
    tag_soup = re.compile(
        r'''
        ([^<]*)
        (
            <[a-zA-Z][^\s/<>"'=]*+
            (?: \s++ [^\s/<>"'=]++ (?: \s*+ = \s*+ (?: "[^"]*+" | '[^']*+' | [^\s"'<>`]++ ) )?+ )*+
            \s*+ /?+ >
        |
            <[^>]*>
        )
        ''',
        re.VERBOSE,
    )

    token_match = tag_soup.search(html)

    previous_end = 0
    while token_match is not None:
        if token_match.group(1):
            tokens.append(['text', token_match.group(1)])

        tag = token_match.group(2)
        tokens.append(['tag', tag])

        previous_end = token_match.end()
        raw_match = raw_text_tag_regex.match(tag)
        if raw_match is not None and self_closing_regex.search(tag) is None:
            end_tag = re.compile(rf'</{raw_match.group(1)}(?=[\s/>])', re.IGNORECASE).search(html, previous_end)
            if end_tag is not None:
                content = html[previous_end : end_tag.start()]
                # A nested tag of the same name, as used with document.write(), must
                # be tokenized so that it is paired with its own end tag
                if content and re.search(rf'<{raw_match.group(1)}(?=[\s/>])', content, re.IGNORECASE) is None:
                    tokens.append(['text', content])
                    previous_end = end_tag.start()
        token_match = tag_soup.search(html, previous_end)

    if previous_end < len(html):
        tokens.append(['text', html[previous_end:]])

    return tokens


def run_tests(return_tests: bool = False) -> unittest.TestSuite | None:
    import html
    import unittest

    sp = smartyPants

    class TestSmartypantsAllAttributes(unittest.TestCase):
        # the default attribute is "1", which means "all".

        def test_dates(self) -> None:
            self.assertEqual(sp("one two '60s"), 'one two &#8217;60s')
            self.assertEqual(sp("1440-80's"), '1440-80&#8217;s')
            self.assertEqual(sp("1440-'80s"), '1440-&#8217;80s')
            self.assertEqual(sp("1440---'80s"), '1440&#8211;&#8217;80s')
            self.assertEqual(sp('1960s'), '1960s')  # no effect.
            self.assertEqual(sp("1960's"), '1960&#8217;s')
            self.assertEqual(sp("one two '60s"), 'one two &#8217;60s')
            self.assertEqual(sp("'60s"), '&#8217;60s')

        def test_measurements(self) -> None:
            ae = self.assertEqual
            ae(sp("one two 1.1'2.2\""), 'one two 1.1&#8242;2.2&#8243;')
            ae(sp("1' 2\""), '1&#8242; 2&#8243;')

        def test_skip_tags(self) -> None:
            self.assertEqual(
                sp(
                    '''<script type="text/javascript">\n<!--\nvar href = "http://www.google.com";\nvar linktext = "google";\ndocument.write('<a href="' + href + '">' + linktext + "</a>");\n//-->\n</script>'''  # ruff: ignore[line-too-long]
                ),
                '''<script type="text/javascript">\n<!--\nvar href = "http://www.google.com";\nvar linktext = "google";\ndocument.write('<a href="' + href + '">' + linktext + "</a>");\n//-->\n</script>''',  # ruff: ignore[line-too-long]
            )
            self.assertEqual(
                sp('''<p>He said &quot;Let's write some code.&quot; This code here <code>if True:\n\tprint &quot;Okay&quot;</code> is python code.</p>'''),
                '''<p>He said &#8220;Let&#8217;s write some code.&#8221; This code here <code>if True:\n\tprint &quot;Okay&quot;</code> is python code.</p>''',
            )

            self.assertEqual(sp('''<script/><p>It's ok</p>'''), '''<script/><p>It&#8217;s ok</p>''')

        def test_attributes_containing_gt(self) -> None:
            for tag in ('<img alt="A -> B"/>', "<img alt='A -> B'/>", '<img alt = "it\'s > B" src="b.png">', '<a href=x?y=z title="a>b">'):
                self.assertEqual(sp(f'<p>{tag}"abc"</p>'), f'<p>{tag}&#8220;abc&#8221;</p>')
            self.assertEqual(sp('<code title="a/>b">"q"</code>'), '<code title="a/>b">"q"</code>')

        def test_malformed_markup_is_contained(self) -> None:
            for prefix in (
                '<p title="unclosed>',
                '<script>if(i<n){s="x>y"}</script>',
                '<script>if(i<n){}</script>',
                '<SCRIPT>s="<code>"</SCRIPT >',
                '<style>a::after{content:"<pre>"}</style>',
            ):
                self.assertEqual(sp(f'{prefix}<p>"abc"</p>'), f'{prefix}<p>&#8220;abc&#8221;</p>')

        def test_nested_raw_text_tags(self) -> None:
            for name in ('script', 'style'):
                element = f'<{name}>w("<{name}></{name}>"); x = "y"</{name}>'
                self.assertEqual(sp(element), element)

        def test_ordinal_numbers(self) -> None:
            self.assertEqual(sp('21st century'), '21st century')  # no effect.
            self.assertEqual(sp('3rd'), '3rd')  # no effect.

        def test_educated_quotes(self) -> None:
            self.assertEqual(sp('''"Isn't this fun?"'''), '''&#8220;Isn&#8217;t this fun?&#8221;''')
            self.assertEqual(sp("'abc'"), '&#8216;abc&#8217;')

        def test_quotes_next_to_tags(self) -> None:
            def ae(src: str, expected: str) -> None:
                self.assertEqual(html.unescape(sp(src)), expected)

            for after, expected in {'.': '.', ', b': ', b', '?': '?', ')': ')', ' b': ' b', '-b': '-b', '--b': '—b', '... b': '… b'}.items():
                ae(f'"<i>a</i>"{after}', f'“<i>a</i>”{expected}')
                ae(f"'<i>a</i>'{after}", f'‘<i>a</i>’{expected}')
            ae("<i>a</i>'s, <i>I</i>'ve, <i>I</i>'M", '<i>a</i>’s, <i>I</i>’ve, <i>I</i>’M')
            ae('<b>a:</b>"b", <b>a:</b>"...b", (<i>"?"</i>)', '<b>a:</b>“b”, <b>a:</b>“…b”, (<i>“?”</i>)')
            for tag in ('<p>', '<p class="a">', '<br/>', '<H1>'):
                ae(f'a{tag}"<i>b</i> c"', f'a{tag}“<i>b</i> c”')
                ae(f'a{tag}"?" b', f'a{tag}“?” b')
            ae('<td>a</td><td>"</td>', '<td>a</td><td>”</td>')
            # Lone quotes ending a line
            for tag in ('li', 'div', 'p'):
                ae(f'<{tag}>a</{tag}><{tag}>"</{tag}>', f'<{tag}>a</{tag}><{tag}>”</{tag}>')
            ae('<p>"a,<br/>"</p>', '<p>“a,<br/>”</p>')
            # Opening quotes after a tag
            for before in ('a.<span>', 'x—<i>', '“<i>', '<ul>', '<tr><td>', '<div>a</div>'):
                ae(f'{before}"?" b', f'{before}“?” b')
            ae('a.<span>"—b."</span>', 'a.<span>“—b.”</span>')
            ae('a.<span>"-5"</span>', 'a.<span>“-5”</span>')
            ae('<td>a</td><td>"—"</td>', '<td>a</td><td>“—”</td>')
            ae("a:<i>'. . .'</i>", 'a:<i>‘…’</i>')
            # Closing quotes and apostrophes at the start of a new element
            ae('<i>a</i><span>", b</span><span>\'s</span>', '<i>a</i><span>”, b</span><span>’s</span>')
            self.assertEqual(html.unescape(sp('<b>a:</b>"...b"', 'q')), '<b>a:</b>“...b”')

    tests = unittest.defaultTestLoader.loadTestsFromTestCase(TestSmartypantsAllAttributes)
    if return_tests:
        return tests
    unittest.TextTestRunner(verbosity=4).run(tests)


if __name__ == '__main__':
    run_tests()
