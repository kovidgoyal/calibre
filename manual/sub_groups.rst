.. _subgroups-tutorial:

Managing subgroups of books, for example "genre"
==================================================

Some people wish to organize the books in their library into subgroups, similar to subfolders. The most commonly provided reason is to create genre hierarchies, but there are many others. One user asked for a way to organize textbooks by subject and course number. Another wanted to keep track of gifts by subject and recipient. This tutorial will use the genre example for the rest of this post.

Before going on, please note that we are not talking about folders on the hard disk. Subgroups are not file folders. Books will not be copied anywhere. calibre's library file structure is not affected. Instead, we are presenting a way to organize and display subgroups of books within a calibre library.

.. contents::
    :depth: 1
    :local:

.. |sgtree| image:: images/sg_tree.jpg
    :class: float-right-img


The commonly-provided requirements for subgroups such as genres are:

    * A subgroup (e.g., a genre) must contain (point to) books, not categories of books. This is what distinguishes subgroups from calibre user categories.
    * A book can be in multiple subgroups (genres). This distinguishes subgroups from physical file folders.
    * Subgroups (genres) must form a hierarchy; subgroups can contain subgroups.

Tags give you the first two. If you tag a book with the genre then you can use the Tag browser (or search) to find the books with that genre, giving you the first. Many books can have the same tag(s), giving you the second. The problem is that tags don't satisfy the third requirement. They don't provide a hierarchy.

|sgtree| The calibre hierarchy feature gives you the third -- the ability to see the genres in a 'tree' and the ability to easily search for books in genre or sub-genre. For example, assume that your genre structure is similar to the following::

    Genre
        . History
        .. Japanese
        .. Military
        .. Roman
        . Mysteries
        .. English
        .. Vampire
        . Science Fiction
        .. Alternate History
        .. Military
        .. Space Opera
        . Thrillers
        .. Crime
        .. Horror
        etc.

By using the hierarchy feature, you can see these genres in the Tag browser in tree form, as shown in the screen image. In this example the outermost level (Genre) is a custom column that contains the genres. Genres containing sub-genres appear with a small triangle next to them. Clicking on that triangle will open the item and show the sub-genres, as you can see with History and Science Fiction.

Clicking on a genre can search for all books with that genre or children of that genre. For example, clicking on Science Fiction can give all three of the child genres, Alternate History, Military, and Space Opera. Clicking on Alternate History will give books in that genre, ignoring those in Military and Space Opera. Of course, a book can have multiple genres. If a book has both Space Opera and Military genres, then you will see that book if you click on either genre. Searching is discussed in more detail below.

Another thing you can see from the image is that the genre Military appears twice, once under History and once under Science Fiction. Because the genres are in a hierarchy, these are two separate genres. A book can be in one, the other, or (doubtfully in this case) both. For example, the books in Winston Churchill's "The Second World War" could be in "History.Military". David Weber's Honor Harrington books could be in "Science Fiction.Military", and for that matter also in "Science Fiction.Space Opera."

Once a genre exists, that is at least one book has that genre, you can easily apply it to other books by dragging the books from the library view onto the genre you want the books to have. You can also apply genres in the metadata editors; more on this below.

Setup
----------------------------------------

By now, your question might be "How was all of this set up?" There are three steps: 1) create the custom column, 2) tell calibre that the new column is to be treated as a hierarchy, and 3) add genres.

You create the custom column in the usual way, using Preferences -> Add your own columns. This example uses "#genre" as the lookup name and "Genre" as the column heading. It is important that the column type is set to :guilabel:`Comma-separated text, like tags, shown in the Tag browser`.

.. image:: images/sg_cc.jpg
    :align: center

Then after restarting calibre, you must tell calibre that the column is to be treated as a hierarchy.
Go to :guilabel:`Preferences -> Look & feel -> Tag browser -> Hierarchy and searching`
and choose the new Genre column as having hierarchical items.

At this point there are no genres in the column. We are left with the last step: how to apply a genre to a book. A genre does not exist in calibre until it appears on at least one book. To learn how to apply a genre for the first time, we must go into some detail about what a genre looks like in the metadata for a book.

A hierarchy of 'things' is built by creating an item consisting of phrases separated by periods. Continuing the genre example, these items would "History.Military", "Mysteries.Vampire", "Science Fiction.Space Opera", etc. Thus to create a new genre, you pick a book that should have that genre, edit its metadata, and enter the new genre into the column you created. Continuing our example, if you want to assign a new genre "Comics" with a sub-genre "Superheroes" to a book, you would 'edit metadata' for that (comic) book, choose the Custom metadata tab, and then enter "Comics.Superheroes" as shown in the following (ignore the other custom columns):

.. image:: images/sg_genre.jpg
    :align: center

The period is the default separator between the levels of a hierarchy. If the
names of your genres contain periods, for example "Biography.Leaders.U.S.A.",
or you use a hierarchy that is written with another separator, such as the
BISAC subject headings "FICTION / Fantasy / Urban", you can choose a different
separator for the column in :guilabel:`Preferences -> Look & feel -> Tag browser
-> Hierarchy and searching`, below the list of hierarchical categories. The
separator is used everywhere the hierarchy matters: in the Tag browser, the
completion of values when editing metadata, hierarchical searches and the
Content server.

After doing the above, you see in the Tag browser:

.. image:: images/sg_tb.jpg
    :align: center

From here on, to apply this new genre to a book (a comic book, presumably), you can either drag the book onto the genre, or add it to the book using edit metadata in exactly the same way as done above.


.. note::
    Hierarchical display only works if the Tag browser is set to sort items by
    name. This is the default and can be checked by clicking the
    :guilabel:`Configure` button at the bottom of the Tag browser.

Searching
---------------

.. image:: images/sg_search.jpg
    :align: center

The easiest way to search for genres is using the Tag browser, clicking on the genre you wish to see. With the default search order, clicking a genre name once finds books assigned that exact genre. Clicking it again includes all its sub-genres. If books are assigned only to sub-genres, the first click can find no books. This is because a genre with children is still a genre in its own right. For example, a book can have the genre "History" but not "History.Military".

The Tag browser search mechanism knows if an item has children. If it does, clicking on the item cycles through 5 searches instead of the normal three. The first is the normal green plus, which shows you books with that genre only (e.g., History). The second is a doubled plus (shown above), which shows you books with that genre and all sub-genres (e.g., History and History.Military). The third is the normal red minus, which shows you books without that exact genre. The fourth is a doubled minus, which shows you books without that genre or sub-genres. The fifth is back to the beginning, no mark, meaning no search.

Restrictions
---------------

If you search for a genre then create a saved search for it, you can use it as
an additional restriction on the current Virtual library. This is useful if you
want to do other searches within the genre or to manage/update metadata for
books in the genre. Continuing our example, you can create a Saved search named
'History.Japanese' as follows:

    #. Click on the genre Japanese in the Tag browser to get a search into the search field.
    #. Click the :guilabel:`Saved searches` button next to the Search bar and choose :guilabel:`Add Saved search`.
    #. Enter History.Japanese as the name, check the search expression and click :guilabel:`OK`.

After creating the saved search, you can use it as a restriction by clicking the
:guilabel:`Virtual library` button, choosing :guilabel:`Additional restriction`
and then the saved search. See :ref:`virtual_libraries` for details.

Useful template functions
-------------------------

 You might want to use the genre information in a template, such as with save to disk or send to device. The question might then be "How do I get the outermost genre name or names?" A calibre template function, subitems, is provided to make doing this easier.

 For example, assume you want to add the outermost genre level to the save-to-disk template to make genre folders, as in "History/The Gathering Storm - Churchill, Winston". To do this, you must extract the first level of the hierarchy and add it to the front along with a slash to indicate that it should make a folder. The template below accomplishes this::

    {#genre:subitems(0,1)||/}{title} - {authors}

If the column uses a separator other than the period, give it as the fourth
argument, as in ``{#genre:subitems(0,1, / )||/}`` or, in General Program Mode,
``subitems($#genre, 0, 1, ' / ')``. In the GUI and the content server, for
example in the template of a column built from other columns, you can instead
use :ref:`ff_subitems_field`, which uses the separator configured for the
column, as in ``subitems_field('#genre', 0, 1)``.

See :ref:`The template language <templatelangcalibre>` for more information about templates and the :ref:`ff_subitems` function.
