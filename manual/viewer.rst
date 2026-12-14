.. _viewer:

The E-book viewer
=============================

calibre includes a built-in E-book viewer that can view all the major e-book formats.
The E-book viewer is highly customizable and has many advanced features.

.. contents::
    :depth: 1
    :local:

Starting the E-book viewer
-----------------------------

You can view any of the books in your calibre library by selecting the book and
pressing the :guilabel:`View` button. This will open up the book in the E-book
viewer. You can also launch the E-book viewer by itself from the Start menu in
Windows.  On macOS, you can pin it to the dock and launch it from there. On
Linux you can use its launcher in the desktop menus or run the command
:command:`ebook-viewer`.


Navigating around an e-book
-----------------------------

You can "turn pages" in a book by either:

  - Clicking in the left or right margin or the page with the mouse
  - Pressing the :kbd:`spacebar`, :kbd:`page up`, :kbd:`page down` or arrow keys
  - On a touchscreen tapping on the text or swiping left and right


You can access the viewer controls by either:

  - Right clicking on the text
  - Pressing the :kbd:`Esc` or :kbd:`Menu` keys
  - On a touchscreen by tapping the top 1/3rd of the screen


The viewer has two modes, "paged" and "flow". In paged mode the book content
is presented as pages, similar to a paper book. In flow mode the text is
presented continuously, like in a web browser. You can switch between them
using the viewer :guilabel:`Preferences` under :guilabel:`Page layout` or by pressing the
:kbd:`Ctrl+M` key.

In paged mode, page turns can optionally be animated, with the page sliding,
covering the previous page, fading in or, in the calibre E-book viewer
program, curling over like the page of a paper book. You can choose the animation and its
duration in the viewer :guilabel:`Preferences` under :guilabel:`Scrolling
behavior`. Animations are off by default and are used only for page turns
made with the keyboard, mouse, touch gestures or clicks in the margins, not
when jumping to a different location in the book.


Bookmarks
^^^^^^^^^^^^

When you are in the middle of a book and close the E-book viewer, it will remember
where you stopped reading and return there the next time you open the book. You
can also set bookmarks in the book by using the :guilabel:`Bookmarks` button in
the E-book viewer controls or pressing :kbd:`Ctrl+B`. When viewing EPUB format books,
these bookmarks are actually saved in the EPUB file itself. You can add
bookmarks, then send the file to a friend.  When they open the file, they will
be able to see your bookmarks. You can turn off this behavior in the
:guilabel:`Miscellaneous` section of the viewer preferences. Note that
highlights, including any notes attached to them, and the last read position
are also saved in the file. Turning off this behavior only stops future updates,
it does not remove the annotations already saved in the file.


Table of Contents
^^^^^^^^^^^^^^^^^^^^

If the book you are reading defines a Table of Contents, you can access it by
pressing the :guilabel:`Table of Contents` button. This will bring up a list
of sections in the book. You can click on any of them to jump to that portion
of the book.


Navigating by location
^^^^^^^^^^^^^^^^^^^^^^^^

E-books, unlike paper books, have no concept of pages. You can refer to precise
locations in e-books using the :guilabel:`Go to->Location` functionality in the
viewer controls.

You can use this location information to unambiguously refer to parts of the
books when discussing it with friends or referring to it in other works. You
can enter these locations under :guilabel:`Go to->Location` in the viewer
controls. To jump halfway through the book, enter ``50%``. Decimal percentages
such as ``37.5%`` also work.

If the book is part of a calibre library, there is also a :guilabel:`URL for
this position` you can copy to the clipboard and paste into other programs or
documents. Clicking on this URL will open the book in the calibre E-book viewer
at the current location. For a book opened from outside a calibre library, no
such URL is available. Instead, you can copy the :guilabel:`Current location`
value, and later, after opening the same book, enter it in :guilabel:`Go
to->Location` to return to that location.

If you click on links inside the e-book to take you to different parts of the
book, such as an endnote, you can use the :guilabel:`Back` and
:guilabel:`Forward` buttons in the top left corner of the viewer controls.
These buttons behave just like those in a web browser.

Reference mode
^^^^^^^^^^^^^^^^^

calibre also has a very handy :guilabel:`Reference mode`. You can turn it on
by clicking the :guilabel:`Reference mode` button in the viewer controls.  Once
you do this, every paragraph will have a unique number displayed at the start,
made up of the section and paragraph numbers.

You can use this number to unambiguously refer to parts of the books when
discussing it with friends or referring to it in other works. You can enter
these numbers in :guilabel:`Go to->Location` to navigate to a particular
reference location, by prefixing them with ``ref:``. For example, if
:guilabel:`Reference mode` shows ``2.3`` beside a paragraph, enter ``ref:2.3``
in :guilabel:`Go to->Location` to return to that paragraph. Without the prefix,
the number is interpreted as a book position instead.


Highlighting text
----------------------

When you select text in the viewer, a little popup bar appears next to the
selection. You can click the highlight button in that bar to create a
highlight. You can add notes and change the color of the highlight. On a touch
screen, long tap a word to select it and show the popup bar. Once in highlight
mode you can change what text is selected, using touch screen friendly selection
handles. Drag the handles to the top or bottom margins to scroll while selecting.
You can also :kbd:`Shift+click` or :kbd:`right click` to extend the selection,
particularly useful for multi-page selections.

You can use the :guilabel:`Highlights` button in the viewer
controls to show a separate panel with a list of all highlights in the book,
sorted by chapter.

You can browse *all highlights* in your entire calibre library by right
clicking the :guilabel:`View` button and choosing :guilabel:`Browse
annotations`.

Finally, if you use the calibre Content server's in browser viewer, you can
have the viewer sync its annotations with the browser viewer by going to
:guilabel:`Preferences->Miscellaneous` in the viewer preferences and entering
the username of the Content server viewer to sync with. Use the special value
``*`` to sync with anonymous users.


Accessibility information
---------------------------

For EPUB books, open :guilabel:`Go to->Metadata` in the viewer controls to see
the book's declared accessibility information. This can include a summary,
available reading modes, navigation features and hazards such as flashing
content. If the book supplies no information about hazards, the viewer reports
that separately from an explicit declaration of no hazards.

.. _viewer_read_aloud:

Read aloud
------------

The viewer can read book text aloud. To use it you can simply click the
:guilabel:`Read aloud` button in the viewer controls to start reading book text
aloud. The word or sentence being currently read is highlighted. Speech is
synthesized from the text using either the `Piper
<https://github.com/rhasspy/piper>`__ neural text-to-speech engine or your
operating system services for text-to-speech. You can change the backend and
the voice being used by clicking the gear icon in the bar that is displayed
while :guilabel:`Read aloud` is active.

To have reading pause by itself after a while, for example when listening in
bed, click the moon icon in the :guilabel:`Read aloud` bar and choose how long
to read for. When the time is up, reading pauses and you can continue from
the same place by clicking :guilabel:`Resume reading`. Click the moon icon
again to see when reading will pause, change the time or turn the timer off.

While reading is paused, you can select text to look it up, highlight it and
so on, by dragging over it with the mouse or by long pressing on a word. The
selection bar is shown for the selected text, press :kbd:`L` to look it up.
Press :kbd:`Esc` to clear the selection, then continue reading from where you
paused by clicking :guilabel:`Resume reading`. Clicking or tapping on a word
still continues reading from that word.

You can also read aloud highlighted passages by adding the :guilabel:`Read aloud` button to
the selection bar in the viewer preferences under :guilabel:`Selection
behavior`.


.. note:: Support for text-to-speech in browsers is very incomplete and
   bug-ridden so how well :guilabel:`Read aloud` will work in the in-browser
   viewer is dependent on how well the underlying browser supports
   text-to-speech.

Searching the text
--------------------------

The viewer has very powerful search capabilities. Press the :kbd:`Ctrl+F` key
or access the viewer controls and click search. The simplest form of searching is
to just search for whatever text you enter in the text box. The different forms
of searching are chosen by the search mode box below the search input.
Available modes are:

#. :guilabel:`Contains` - The simplest default mode. The text entered in the search box
   is searched for anywhere. All punctuation, accents and spaces are ignored.
   For example, the search: ``Pena`` will match all of the following:
   ``penal, pen a, pen.a and Peña``. If you select the :guilabel:`Case sensitive` box
   then accents, spaces and punctuation are no longer ignored. However, even
   then, straight quotation marks in the search text also match curly
   quotation marks and spaces match any run of whitespace, including
   non-breaking spaces. Use :guilabel:`Regex` mode to distinguish these
   characters.

#. :guilabel:`Whole words` - Searches for whole words. So for example, the search
   ``pena`` will match the word ``Peña`` but not the word ``Penal``. As with
   :guilabel:`Contains` searches above, accents and punctuation are ignored
   unless the :guilabel:`Case sensitive` box is checked, and straight
   quotation marks and spaces match their variants even when it is checked.

#. :guilabel:`Nearby words` - Searches for whole words that are near each other. So for example,
   the search ``calibre cool`` will match places where the words ``calibre``
   and ``cool`` occur within sixty characters of each other. To change the
   number of characters add the new number to the end of the list of words. For
   instance, ``calibre cool awesome 120`` will match places where the three
   words occur with at most 120 characters between each word and the next one
   in the text. Note that the limit applies to the gap between consecutive
   matched words, so the first and last words can be further apart than the
   limit. The words can occur in the text in any order, not necessarily the
   order in which they are entered. Note that punctuation and accents are *not*
   ignored for these searches.

#. :guilabel:`Regex` - Interprets the search text as a *regular expression*.
   To learn more about using regular expressions, see :doc:`the tutorial
   <regexp>`.

By default, the whole book is searched. To search only the chapter you are
reading, change :guilabel:`Entire book` to :guilabel:`Current chapter` in the
box below the search mode box. The chapter is the top level entry in the
:guilabel:`Table of Contents` that contains the current position, including all
its sub-sections. If the book has a single top level entry containing all the
others, such as one for the book title, its sub-entries are used as the
chapters instead. If the book has no Table of Contents or the current position
is before its first entry, the whole book is searched.


Following links using only the keyboard
-----------------------------------------------

The E-book viewer has a :guilabel:`Hints mode` that allows you to click links
in the text without using the mouse. Press the :kbd:`Alt+F` key and all links
in the current screen will be highlighted with a number or letter over them.
Press the letter on your keyboard to click the link. Pressing the :kbd:`Esc`
key will abort the :guilabel:`Hints mode` without selecting any link.

If more than thirty five links are on-screen then some of them will have
multiple letters. Type the letters shown for the link you want, it is activated
as soon as what you have typed matches only a single link. If the letters of a
shorter hint are also the start of longer hints, press :kbd:`Enter` after
typing them to activate the link with the shorter hint. For example, type
:kbd:`1` and then :kbd:`Enter` to activate the link with the hint ``1`` and
:kbd:`1` and then :kbd:`0` to activate the link with the hint ``10``. You can
also use the :kbd:`Backspace` key to undo a mistake in typing.


Customizing the look and feel of your reading experience
------------------------------------------------------------

You can change font sizes on the fly by using :guilabel:`Font size` in the viewer controls or
:kbd:`Ctrl++` or :kbd:`Ctrl+-` or holding the :kbd:`Ctrl` key and using the
mouse wheel.

Colors can be changed in the :guilabel:`Colors` section of the viewer
preferences.

You can change the number of pages displayed on the screen as well as page
margins in :guilabel:`Page layout` in the viewer preferences.

You can display custom headers and footers such as time left to read, current
chapter title, book position, etc. via the :guilabel:`Headers and footers`
section of the viewer preferences.

More advanced customization can be achieved by the :guilabel:`Styles` settings.
Here you can specify a background image to display under the text and also a
stylesheet you can set that will be applied to every book. Using it you can do
things like change paragraph styles, text justification, etc.  For examples of
custom stylesheets used by calibre's users, see `the forums
<https://www.mobileread.com/forums/showthread.php?t=51500>`_.

Dictionary lookup
-------------------

You can look up the meaning of words in the current book by double clicking
or long tapping the word you want to lookup and then clicking the lookup button
that looks like a library.

You can also look up words while :guilabel:`Read aloud` is paused, without
losing your place. Drag over the text or long press on the word, then click the
lookup button or press :kbd:`L`. See :ref:`Read aloud <viewer_read_aloud>` for
details.

Custom lookup sources
^^^^^^^^^^^^^^^^^^^^^^

In addition to the built-in sources (such as Google dictionary and Wordnik), you
can add your own. In the :guilabel:`Lookup` panel, click :guilabel:`Add sources`,
then :guilabel:`Add`, and enter a name and a URL template. The placeholder
:code:`{word}` in the URL is replaced with the selected word at lookup time. You
can also restrict a source to specific book languages so that it is only used
when the book matches.

This can be used to point the viewer at any web dictionary that exposes a
per-word URL, or at a local HTTP server running on your machine. For example, a
URL template like :code:`http://127.0.0.1:8000/{word}` will query a dictionary
server running locally, which is useful for offline reading or for using
dictionaries that are not available online.


Copying text and images
-------------------------

You can select text and images by dragging the content with your mouse and then
right clicking and selecting :guilabel:`Copy` to copy to the clipboard.  The copied
material can be pasted into another application as plain text and images.


Zooming in on images
----------------------------

You can zoom in to show an image at full size in a separate window by either
double clicking or long tapping on it. You can also right click on it and
choose :guilabel:`View image`.


Viewing large tables
----------------------

Tables cannot be reflowed, so in paged mode, large tables can get cut off. To
see the entire table, right click on it and choose :guilabel:`View table`. This
will show the table in a popup window that can be scrolled. Alternatively,
switch to flow mode, in which tables are never cut off.


Syncing with a paper edition of the current book
----------------------------------------------------

Some e-books, that have corresponding print editions, include metadata that
marks the start of each paper page. For such e-books, the viewer allows you to
jump to a particular paper edition page via the :guilabel:`Go to` button in the
viewer controls. You can also optionally display the paper page corresponding
to the current location in the book's headers or footers via the viewer
settings, by adding :guilabel:`Pages from paper edition` to either the header
or the footer.

.. _viewer_shortcuts:

Keyboard shortcuts
-----------------------

The viewer has extensive keyboard shortcuts, like the rest of calibre. They can
be customised in the viewer :guilabel:`Preferences`. The default shortcuts are listed below:


.. list-table:: Keyboard shortcuts for the calibre E-book viewer
    :widths: 10 100
    :header-rows: 1

    * - Keyboard shortcut
      - Action
    * - :kbd:`Home, Ctrl+ArrowUp, Ctrl+ArrowLeft`
      - Scroll to the start of the current file in a multi-file book
    * - :kbd:`Ctrl+Home`
      - Scroll to the beginning of the book
    * - :kbd:`Ctrl+End`
      - Scroll to the end of the book
    * - :kbd:`End, Ctrl+ArrowDown, Ctrl+ArrowRight`
      - Scroll to the end of the current file in a multi-file book
    * - :kbd:`ArrowUp`
      - Scroll backwards, smoothly in flow mode and by screen fulls in paged mode
    * - :kbd:`ArrowDown`
      - Scroll forwards, smoothly in flow mode and by screen fulls in paged mode
    * - :kbd:`ArrowLeft`
      - Scroll leftwards by a little in flow mode and by a page in paged mode
    * - :kbd:`ArrowRight`
      - Scroll rightwards by a little in flow mode and by a page in paged mode
    * - :kbd:`PageUp, Shift+Spacebar`
      - Scroll backwards by screen-fulls
    * - :kbd:`PageDown, Spacebar`
      - Scroll forwards by screen-fulls
    * - :kbd:`Ctrl+PageUp`
      - Scroll to the previous section
    * - :kbd:`Ctrl+PageDown`
      - Scroll to the next section
    * - :kbd:`Alt+ArrowLeft`
      - Back
    * - :kbd:`Alt+ArrowRight`
      - Forward
    * - :kbd:`Ctrl+T`
      - Toggle Table of Contents
    * - :kbd:`Ctrl+S`
      - Read aloud
    * - :kbd:`Alt+P`
      - Change settings quickly by creating and switching to :guilabel:`profiles`
    * - :kbd:`Alt+f`
      - Follow links with the keyboard
    * - :kbd:`Ctrl+C`
      - Copy to clipboard
    * - :kbd:`Alt+C`
      - Copy current location to clipboard
    * - :kbd:`Ctrl+Shift+C`
      - Copy current location as calibre:// URL to clipboard
    * - :kbd:`/, Ctrl+f, Cmd+f`
      - Start search
    * - :kbd:`F3, Enter`
      - Find next
    * - :kbd:`Shift+F3, Shift+Enter`
      - Find previous
    * - :kbd:`Ctrl+Plus, Meta+Plus`
      - Increase font size
    * - :kbd:`Ctrl+Minus, Meta+Minus`
      - Decrease font size
    * - :kbd:`Ctrl+0`
      - Restore default font size
    * - :kbd:`Ctrl+]`
      - Increase number of pages per screen
    * - :kbd:`Ctrl+[`
      - Decrease number of pages per screen
    * - :kbd:`Ctrl+Alt+C`
      - Make number of pages per screen automatic
    * - :kbd:`F11, Ctrl+Shift+F`
      - Toggle full screen
    * - :kbd:`Ctrl+M`
      - Toggle between Paged mode and Flow mode for text layout
    * - :kbd:`Ctrl+W`
      - Toggle the scrollbar
    * - :kbd:`Ctrl+X`
      - Toggle the Reference mode
    * - :kbd:`Ctrl+B`
      - Show/hide bookmarks
    * - :kbd:`Ctrl+Alt+B`
      - New bookmark
    * - :kbd:`Ctrl+N, Ctrl+E`
      - Show the book metadata
    * - :kbd:`Ctrl+Alt+F5, Ctrl+Alt+R`
      - Reload book
    * - :kbd:`Ctrl+Shift+ArrowRight`
      - Alter the current selection forward by a word
    * - :kbd:`Ctrl+Shift+ArrowLeft`
      - Alter the current selection backwards by a word
    * - :kbd:`Shift+ArrowRight`
      - Alter the current selection forward by a character
    * - :kbd:`Shift+ArrowLeft`
      - Alter the current selection backwards by a character
    * - :kbd:`Shift+ArrowDown`
      -  Alter the current selection forward by a line
    * - :kbd:`Shift+Home`
      -  Extend the current selection to the start of the line
    * - :kbd:`Shift+End`
      - Extend the current selection to the end of the line
    * - :kbd:`Ctrl+A`
      - Select all
    * - :kbd:`Shift+ArrowUp`
      - Alter the current selection backwards by a line
    * - :kbd:`Ctrl+Shift+ArrowDown`
      - Alter the current selection forward by a paragraph
    * - :kbd:`Ctrl+Shift+ArrowUp`
      - Alter the current selection backwards by a paragraph
    * - :kbd:`Esc, MenuKey`
      - Show the E-book viewer controls
    * - :kbd:`Ctrl+Comma, Ctrl+Esc, Meta+Esc, Meta+Comma`
      - Show E-book viewer preferences
    * - :kbd:`Ctrl+G, ;, :`
      - Go to a specified book location or position
    * - :kbd:`Ctrl+Spacebar`
      - Toggle auto-scroll
    * - :kbd:`Alt+ArrowUp`
      - Auto scroll faster
    * - :kbd:`Alt+ArrowDown`
      - Auto scroll slower
    * - :kbd:`Ctrl+I`
      - Show/hide Inspector
    * - :kbd:`Ctrl+L`
      -  Show/hide the word lookup panel
    * - :kbd:`Ctrl+Q (Cmd+Q on macOS)`
      - Quit
    * - :kbd:`Ctrl+P`
      - Print book to PDF
    * - :kbd:`Ctrl+F11`
      - Toggle the toolbar
    * - :kbd:`Ctrl+H`
      - Toggle the highlights panel
    * - :kbd:`Ctrl+D`
      - Edit this book

Non re-flowable content
--------------------------

Some books have very wide content that cannot be broken up at page boundaries.
For example tables or :code:`<pre>` tags. In such cases, you should switch the
viewer to *flow mode* by pressing :kbd:`Ctrl+M` to read this content.
Alternately, you can also add the following CSS to the :guilabel:`Styles` section of the
viewer preferences to force the viewer to break up lines of text in
:code:`<pre>` tags::

    code, pre { white-space: pre-wrap }


Designing your book to work well with the calibre E-book viewer
-----------------------------------------------------------------

The calibre E-book viewer will set the ``is-calibre-viewer`` class on the root
element. So you can write CSS rules that apply only for it. Additionally,
the viewer will set the following classes on the ``body`` element:

``body.calibre-viewer-dark-colors``
    Set when using a dark color scheme

``body.calibre-viewer-light-colors``
    Set when using a light color scheme

``body.calibre-viewer-paginated``
    Set when in paged mode

``body.calibre-viewer-scrolling``
    Set when in flow (non-paginated) mode

``body.calibre-footnote-container``
    Set when displaying a popup footnote

Finally, you can use the calibre color scheme colors via `CSS variables
<https://developer.mozilla.org/en-US/docs/Web/CSS/Using_CSS_custom_properties>`_.
The calibre E-book viewer defines the following variables:
``--calibre-viewer-background-color``, ``--calibre-viewer-foreground-color``
and optionally ``--calibre-viewer-link-color`` in color themes that define
a link color.
