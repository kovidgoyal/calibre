.. _virtual_libraries:


Virtual libraries
============================

In calibre, a Virtual library is a way to tell calibre to open only a subset of a
normal library. For example, you might want to only work with books by a certain
author, or books having only a certain tag. Using Virtual libraries is the
preferred way of partitioning your large book collection into smaller sub
collections. It is superior to splitting up your library into multiple smaller
libraries as, when you want to search through your entire collection, you can
simply go back to the full library. There is no way to search through multiple
separate libraries simultaneously in calibre.

A Virtual library is different from a simple search. A search will only restrict
the list of books shown in the book list. A Virtual library does that, and in
addition it also restricts the entries shown in the :guilabel:`Tag browser` to
the left. The Tag browser will only show tags, authors, series, publishers, etc.
that come from the books in the Virtual library. A Virtual library thus behaves
as though the actual library contains only the restricted set of books.

Creating Virtual libraries
----------------------------

.. |vlb| image:: images/virtual_library_button.png
    :class: float-left-img

|vlb| To use a Virtual library click the :guilabel:`Virtual library` button located
to the left of the Search bar and select the :guilabel:`Create Virtual library`
option. As a first example, let's create a Virtual library that shows us only
the books by a particular author. Click the :guilabel:`Authors` link as shown
in the image below and choose the author you want to use and click OK.

.. image:: images/vl_by_author.png
    :align: center

The Create Virtual library dialog has been filled in for you. Click OK and you
will see that a new Virtual library has been created, and automatically
switched to, that displays only the books by the selected author. As far as
calibre is concerned, it is as if your library contains only the books by the
selected author.

You can switch back to the full library at any time by once again clicking the
:guilabel:`Virtual library` and selecting the entry named :guilabel:`<None>`.

Virtual libraries are based on *searches*. You can use any search as the
basis of a Virtual library. The Virtual library will contain only the
books matched by that search. First, type in the search you want to use
in the Search bar or build a search using the :guilabel:`Tag browser`.
When you are happy with the returned results, click the :guilabel:`Virtual library`
button, choose :guilabel:`Create Virtual library` and enter a name for the new Virtual
library. Check the :guilabel:`Search expression` before saving. It combines the
currently selected Virtual library, any additional restriction and the contents
of the Search bar with ``and``. If you want the Virtual library to be based only
on the search you typed, edit the expression accordingly. Searches are very powerful, for examples of the kinds
of things you can do with them, see :ref:`search_interface`.

Examples of useful Virtual libraries
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

  * Books added to calibre today::
        date:today
  * Books added to calibre in the last 30 days, including today::
        date:>30daysago
  * Books added to calibre in the previous calendar month::
        date:lastmonth
  * Books with a rating of 5 stars::
        rating:5
  * Books with a rating of at least 4 stars::
        rating:>=4
  * Books with no rating::
        rating:false
  * Periodicals downloaded by the Fetch News function in calibre::
        tags:=News and author:=calibre

    ``News`` is the tag assigned when the news is downloaded with the English
    user interface. With other interface languages, the tag is translated, so
    substitute the tag actually shown in your library. If you downloaded news
    using different interface languages, combine the tags with ``or`` inside
    parentheses, for example: ``(tags:=News or tags:=Nyheter) and author:=calibre``
  * Books with no tags::
        tags:false
  * Books with no covers::
        cover:false

Working with Virtual libraries
-------------------------------------

You can edit a previously created Virtual library or remove it, by clicking the
:guilabel:`Virtual library` and choosing the appropriate action.

You can tell calibre that you always want to apply a particular Virtual library
when the current library is opened, by going to
:guilabel:`Preferences->Interface->Behavior`.

You can quickly use the current search as a temporary Virtual library by
clicking the :guilabel:`Virtual library` button and choosing the
:guilabel:`*current search` entry.

You can display all available Virtual libraries as tabs above the book list.
This is particularly handy if you like switching between Virtual libraries very
often. Click the :guilabel:`Virtual library` button and select :guilabel:`Show
Virtual libraries as tabs`. You can re-arrange the tabs by drag and drop and
close ones you do not want to see. Closed tabs can be restored by
right-clicking on the tab bar.

Using Virtual libraries in searches
-------------------------------------

You can search for books that are in a Virtual library using the ``vl:`` prefix. For
example, ``vl:Read`` will find all the books in the *Read* Virtual library. The search
``vl:Read and vl:"Science Fiction"`` will find all the books that are in both the *Read* and
*Science Fiction* Virtual libraries.

The value following ``vl:`` must be the name of a Virtual library. If the Virtual library name
contains spaces then surround it with quotes.

One use for a Virtual library search is in the Content server. In
:guilabel:`Preferences->Sharing over the net->Require username and password` you
can limit the calibre libraries visible to a user. For each visible library you
can specify a search expression to further limit which books are seen. Use
``vl:"Virtual library name"`` to limit the books to those in a Virtual library.

Using additional restrictions
-------------------------------

You can further restrict the books shown in a Virtual library by using
:guilabel:`Additional restrictions`. An additional restriction is a saved search
you previously created that can be applied to the current Virtual library to
further restrict the books shown in a Virtual library. For example, say you
have a Virtual library for books tagged as :guilabel:`Historical Fiction` and a
saved search that shows you unread books, you can click the :guilabel:`Virtual
Library` button and choose the :guilabel:`Additional restriction` option to
show only unread Historical Fiction books. To learn about saved searches, see
:ref:`saved_searches`.

You can also use a search without saving it first. Type the search into the
Search bar, then click the :guilabel:`Virtual library` button and choose
:guilabel:`Additional restriction->*current search`. Note that this is
different from the :guilabel:`*current search` entry directly in the
:guilabel:`Virtual library` menu, which replaces the current Virtual library
with a temporary one. To remove just the additional restriction, while keeping
the current Virtual library, choose :guilabel:`Additional restriction-><None>`.
