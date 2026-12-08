
===============================================
calibre User Manual
===============================================

calibre is an e-book library manager. It can view, convert and catalog e-books in most of the major e-book formats. It can also talk to many e-book reader devices. It can go out to the Internet and fetch metadata for your books. It can download newspapers and convert them into e-books for convenient reading. It is cross platform, running on Linux, Windows and macOS.

You've just started calibre. What do you do now? Before calibre can do anything with your e-books, it first has to know about them. Drag and drop a few e-book files into calibre, or click the "Add books" button and browse for the e-books you want to work with. Once you've added the books, they will show up in the main view looking something like this:

.. image:: images/added_books.png

Once you've admired the list of books you just added to your heart's content, you'll probably want to read one. To read a book on your computer, simply select it and click the "View" button. calibre's built-in E-book viewer can open all the major e-book formats, so, for example, you can read an EPUB immediately after adding it to your library.

If you want to read the book on a reader device, you may need to convert it to a format your reader understands. When first running calibre, the :guilabel:`Welcome wizard` starts and will set up calibre for your reader device. Conversion is a breeze. Just select the book you want to convert then click the "Convert books" button. Ignore all the options for now and click "OK". The little icon in the bottom right corner will start spinning. Once it's finished spinning, your converted book is ready. Then, connect the reader to the computer, wait till calibre detects it (10-20 seconds) and then click the "Send to device" button. Once the icon stops spinning again, disconnect your reader and read away! If you didn't convert the book yourself, calibre will auto convert it to the format your reader device understands.

To get started with more advanced usage, you should read about :doc:`gui`. For even more power and versatility, learn the :doc:`generated/en/cli-index`. You will find the list of :doc:`faq` useful as well.

If you have more questions, or want to discuss calibre with other users or ask
for help with specific things, there are :website:`forums and other help resources
available <help>`.

.. only:: online

    **An e-book version of this User Manual is available in** `EPUB format <calibre.epub>`_,  `AZW3 (Kindle) format <calibre.azw3>`_ and `PDF format <calibre.pdf>`_.

.. rubric:: Sections

.. toctree::
   :maxdepth: 1

   gui
   news
   viewer
   conversion
   edit
   server
   diff
   metadata
   faq
   tutorials
   url_scheme
   customize
   generated/en/cli-index
   develop
   drm
   glossary
