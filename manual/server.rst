The calibre Content server
==============================

The calibre :guilabel:`Content server` allows you to access your calibre
libraries and read books directly in a browser on your favorite mobile phone or
tablet device. As a result, you do not need to install any dedicated book
reading/management apps on your phone. Just use the browser. The server
downloads and stores the book you are reading in an off-line cache so that you
can read it even when there is no internet connection.

.. contents:: Contents
  :depth: 2
  :local:

To start the server, click the :guilabel:`Connect/share` button and choose
:guilabel:`Start Content server`. You might get a message from your computer's
firewall or anti-virus program asking if it is OK to allow access to
``calibre.exe``. Click the ``Allow`` or ``OK`` button.  Then open a browser
(preferably Chrome or Firefox) in your computer and type in the following
address:

    http://127.0.0.1:8080

This will open a page in the browser showing you your calibre libraries, click
on any one and browse the books in it. Click on a book, and it will show you
all the metadata about the book, along with buttons to :guilabel:`Read` and
:guilabel:`Download` the book. Click the :guilabel:`Read` button to start
reading the book.

.. note:: The address used above ``http://127.0.0.1:8080`` will only work on
    the computer that is running calibre. To access the server from other
    computers/phones/tablets/etc. you will need to do a little more work,
    as described in the next section.


Accessing the Content server from other devices
---------------------------------------------------

There are two types of remote device access that you will typically need. The
first, simpler kind is from within your home network. If you are running
calibre on a computer on your home network and you have also connected your
other devices to the same home network, then you should be easily able to
access the server on those devices.

Accessing the server from devices on your home network
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

After starting the server in calibre as described above, click the
:guilabel:`Connect/share` button again. Instead of the :guilabel:`Start Content
server` action, you should see a :guilabel:`Stop Content server` action
instead. To the right of this action will be listed an IP address
and port number. These look like a bunch of numbers separated by periods. For
example::

    Stop Content server [192.168.1.5, port 8080]

These numbers tell you what address to use to connect to the server in your
devices. Following the example above, the address becomes::

    http://192.168.1.5:8080

The first part of the address is always ``http://`` the next part is the IP
address, which is the numbers before the comma and finally we have the port
number which must be added to the IP address with a colon (``:``). If you are
lucky, that should be all you need and you will be looking at the
calibre libraries on your device. If not, read on.


Trouble-shooting the home network connection
__________________________________________________

If you are unable to access the server from your device, try the following
steps:

  #. Check that the server is running by opening the address
     ``http://127.0.0.1:8080`` in a browser running on the same computer as
     the server.

  #. Check that your firewall/anti-virus is allowing connections to your
     computer on the port ``8080`` and to the calibre program. The
     easiest way to eliminate the firewall/anti-virus as the source of
     problems is to temporarily turn them both off and then try connecting. You
     should first disconnect from the internet, before turning off the
     firewall, to keep your computer safe.

  #. Check that your device and computer are on the same network. This means
     they should both be connected to the same wireless router. In particular
     neither should be using a cellular or ISP provided direct-WiFi connection.

  #. If you have non-standard networking setup, it might be that the IP
     address shown on the :guilabel:`Connect/share` menu is incorrect.
     In such a case you will have to figure out what the correct IP address
     to use is, yourself. Unfortunately, given the infinite diversity of
     network configurations possible, it is not possible to give you a
     roadmap for doing so.

  #. If you have set up a username and password, first try it without that
     to see if it is causing issues. Some e-ink devices have browsers that
     do not handle authentication. You can sometimes workaround this by
     including the username and password in the URL, for example:
     ``http://username:password@192.168.1.2:8080``.
     If you put your password in the address, anyone you share that address
     with can see the password.

  #. If you are stuck, you can always ask for help in the `calibre user forums <https://www.mobileread.com/forums/forumdisplay.php?f=166>`__.


Accessing the server from anywhere on the internet
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. warning::

    Before doing this you should turn on username/password protection in the
    server, otherwise anyone in the world will be able to access your books.
    Go to :guilabel:`Preferences->Sharing->Sharing over the net` and enable the
    option to :guilabel:`Require username and password to access the content
    server`.

While the particular details on setting up internet access vary depending on
the network configuration and type of computer you are using, the basic schema
is as follows.

  #. Find out the external IP address of the computer you are going to run the
     server on. You can do that by visiting the site `What is my IP address
     <https://www.whatismyip.com/>`_ in a browser running on the computer.

  #. If the computer is behind a router, enable port forwarding on the router
     to forward the port ``8080`` (or whatever port you choose to run the
     calibre Content server on) to the computer.

  #. Make sure the calibre server is allowed through any firewalls/anti-virus
     programs on your computer.

  #. Now you should be able to access the server on any internet-connected
     device using the IP address you found in the first step. For example,
     if the IP address you found was ``123.123.123.123`` and the port you are
     using for the calibre server is ``8080``, the address to use on your
     device becomes: ``http://123.123.123.123:8080``.

  #. Optionally, use a service like `no-ip <https://www.noip.com/free>`_ to
     setup an easy to remember address to use instead of the IP address you
     found in the first step.


.. _cs_https_mode:

.. note::
    For maximum security, you should also enable HTTPS on the Content server.
    You can either do so directly in the server by providing the path to
    the HTTPS certificate to use in the advanced configuration options for
    the server, or you can set up a reverse proxy as described below, to use
    an existing HTTPS setup.


The server interface
-----------------------

The server interface is a simplified version of the main calibre interface,
optimised for use with touch screens. The home screen shows you books
you are currently reading as well as allowing you to choose a calibre library you
want to browse. The server in calibre gives you access to all your libraries,
not just a single one, as before.

The book list
^^^^^^^^^^^^^^

The server book list is a simple grid of covers. Tap on a cover to see the
detailed metadata for a book, or to read the book. If you prefer a more
detailed list, you can change the default view by clicking the three vertical
dots in the top right corner.

Sorting and searching of the book list should be familiar to calibre users.
They can be accessed by clicking their icons in the top right area. They both
work the same as in the main calibre program, except that template searches
(``template:``) are not allowed, for security. The search page even
allows you to construct search queries by clicking on authors/tags/etc., just as
you can using the Tag browser in the main program.

A much loved feature of the main program, :guilabel:`Virtual libraries` is
present in the server interface as well. Click the three vertical dots in the
top right corner to choose a Virtual library.

The book viewer
^^^^^^^^^^^^^^^^

You can read any book in your calibre library by simply tapping on
it and then tapping the :guilabel:`Read` button. The book viewer
is very simple to operate. You can both tap and swipe to turn pages. Swiping
up/down skips between chapters. Tapping the top quarter of the screen gets you
the detailed controls and viewer preferences.

If you leave the Content server running, you can even open the same book on
multiple devices and it will remember your last read position. If it does not
you can force a sync by tapping in the top quarter and choosing
:guilabel:`Sync`.

You can also sync your highlights, bookmarks, last read position and any data
saved by scripts in interactive books between the
browser viewer and the calibre desktop :ref:`E-book viewer <viewer>`. In the
desktop viewer, go to :guilabel:`Preferences->Miscellaneous` and enter the
username of the Content server user you use in the browser in the
:guilabel:`Sync bookmarks/highlights with Content server user` field. Use the
special value ``*`` if you access the Content server without logging in, as an
anonymous user. Note that syncing only works for books opened in the desktop
viewer from within the calibre program, as the data is synced via the calibre
library, not for standalone files opened directly in the viewer.

Searching book contents in OPDS applications
---------------------------------------------

When full text indexing is enabled for a library, its OPDS catalog offers a
catalog entry titled :guilabel:`Search book contents`. Open this entry and use
the application's search control to find books by words and phrases inside
them, using calibre's existing full text index. Each feed has a single search
link, so clients do not have to choose between multiple search links. Results
contain the normal book information and download links. A book is listed once
even if more than one of its formats matches. Only books available to the
current user are searched.

The original search continues to search book metadata. Content search uses
the same SQLite full text query syntax as calibre's full text search window.
It searches the text indexed so far; books still waiting to be indexed will
not appear yet. The content search entry is absent when indexing is disabled.
Both OPDS 1 and OPDS 2 catalogs support content search, through the normal
search URL with ``full_text=y`` added to its query parameters.


Reading comics in OPDS applications
------------------------------------

Applications that support OPDS 2.0 and the `Readium Divina format
<https://readium.org/webpub-manifest/profiles/divina>`_ can read CBZ comics one
page at a time, without downloading the entire archive. Connect the application
to the server's ``/opds`` catalog. OPDS 2.0 applications request the JSON catalog
using ``Accept: application/opds+json``.

Comic entries link to a Divina manifest. The server lists pages only when the
application opens that manifest, using the same page order as calibre's comic
conversion. Each page offers its original image format, including AVIF and
JPEG XL, and alternate formats the server can produce. GIF pages, which may be
animated, are only offered in their original format. The application chooses
an image format it supports from those links. JPEG is offered as the default
for AVIF and JPEG XL pages when conversion is available.

For manga, a ``ComicInfo.xml`` file with ``Manga`` set to ``YesAndRightToLeft``
tells the application to use right-to-left reading direction. The file can be
in the root of the archive or in the folder containing the page images. Page
images remain in their original order. The reading direction is only given in
the comic manifest, not in OPDS feeds, as finding it requires opening the
archive.

The normal username/password and library restrictions apply to manifests and
page images. Complete archive downloads remain available. This feature supports
CBZ archives; CBR and CB7 comics can still be downloaded as complete files.


Browser support
------------------

The new calibre server makes lots of use of advanced HTML 5 and CSS 3 features.
As such it requires an up-to-date browser to use. It has been tested on Android
Chrome and iOS Safari as well as Chrome and Firefox on the desktop.

The server is careful to use functionality that has either been already
standardised or is on the standards track. As such if it does not currently
work with your favorite browser, it probably will once that browser has caught
up.

If you are using a particularly old or limited browser or you don't like to run
JavaScript, you can use the *mobile* view, by simply adding ``/mobile`` to the
server address.

.. note::
    On iOS, Apple allows only a single browser engine, so Firefox, Chrome and
    Safari are all actually the same browser under the hood. The new server
    interface requires iOS 10.3.2 or newer. On Android, the server has been
    tested with Chrome version 58 and newer.

Enabling offline support
---------------------------

The server has full support for offline mode, you can open a book and once it
is loaded, continue reading it offline. However, typical browsers require the
use of HTTPS connections to enable offline mode (service workers).
So :ref:`setup HTTPS support <cs_https_mode>` as described above. Scroll to the
bottom of the home page and you will see a message about the status of offline
mode.

Alternately, you can open a book and keep the browser tab open. As long as the
tab stays open you can continue reading the book, even when offline.

.. note::
    Books you open are stored in your browser, so anyone using the same browser
    profile can read them without logging in, even if the server requires a
    username and password. On shared computers, use a private browsing window,
    or delete the stored books when you are done, by clicking
    :guilabel:`Browse all downloaded books` on the home page.

Managing user accounts from the command-line only
-----------------------------------------------------

The calibre program has a nice section in :guilabel:`Preferences` to allow you
to manage user accounts for the server. However, if you want to run the
standalone server and cannot run the main calibre program on the same
computer/user account, you can also manage users using just the command-line.

.. note::

   The Content Server stores account passwords in plain text in its user database.
   Keep this file and any backups that contain it private.

You can manage user accounts using the ``--manage-users`` option
to the standalone ``calibre-server`` program. Suppose you want to store
the user database in the folder ``/srv/calibre``, then you create it
by running::

    calibre-server --userdb /srv/calibre/users.sqlite --manage-users

Just follow the prompts to create user accounts, set their permissions, etc.
Once you are done, you can run the server as::

    calibre-server --userdb /srv/calibre/users.sqlite --enable-auth

It will use the user accounts you created in the previous step.

Syncing reading progress with KOReader
-----------------------------------------

The Content server can act as a progress sync server for the `KOReader
<https://koreader.rocks>`_ e-book reader, so that devices running KOReader
can sync your reading position in books with each other. In KOReader, go to
:guilabel:`Tools->Progress sync->Custom sync server` and enter the address of
the Content server followed by ``/kosync``, for example::

    http://192.168.1.2:8080/kosync

If you are :ref:`Using a URL prefix <using-a-url-prefix>`, include it before ``/kosync``.
Then use :guilabel:`Login` with the username and password of a user account on
the Content server. Accounts cannot be created from KOReader, they are managed
by calibre as described above. Users that are only allowed read access cannot
sync their reading positions. If user accounts are not enabled on the server,
any username and password can be used, but reading positions can only be synced
from devices that are allowed to make changes without authentication, see the
:guilabel:`Allow un-authenticated local connections to make changes` and
:guilabel:`Allow un-authenticated connections from specific IP addresses to make changes`
options. Reading positions synced while user accounts are not enabled are kept
separate from those of user accounts. The reading positions of each user are
stored separately in the user database of the server.

By default, KOReader identifies books by a checksum of the book file. The
Content server can change the metadata embedded in books when they are
downloaded, so copies of a book downloaded at different times can have
different checksums. Once KOReader has synced with the server, it remembers the
checksums of downloaded books and of the library files they were created from,
so that all copies of the same format of a book share one reading position.
Different formats of a book have separate reading positions, as positions in
one format cannot be used in another. Copies downloaded before KOReader first
synced with the server, or obtained other than by downloading them from the
server, are not recognized. If reading positions do not sync for such copies,
set :guilabel:`Document matching method` in the KOReader progress sync settings
to :guilabel:`Filename` on all devices and keep the file names of books the
same.


Integrating the calibre Content server into other servers
------------------------------------------------------------

Here, we will show you how to integrate the calibre Content server into another
server. The most common reason for this is to make use of SSL or to serve the
calibre library as part of a larger site. The basic technique is to run the
calibre server and set up a reverse proxy to it from the main server.

A reverse proxy is when your normal server accepts incoming requests and passes
them onto the calibre server. It then reads the response from the calibre
server and forwards it to the client. This means that you can simply run the
calibre server as normal without trying to integrate it closely with your main
server.

Using a full virtual host
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The simplest configuration is to dedicate a full virtual host to the calibre
server. In this case, run the calibre server as::

    calibre-server

Now setup the virtual host in your main server, for example, for nginx::

    http {
        client_max_body_size 64M;  # needed to upload large books

        server {
            listen [::]:80;
            server_name myserver.example.com;

            location / {
                proxy_pass http://127.0.0.1:8080;
            }
        }
    }

Or, for Apache::

    LoadModule proxy_module modules/mod_proxy.so
    LoadModule proxy_http_module modules/mod_proxy_http.so

    <VirtualHost *:80>
        ServerName myserver.example.com
        AllowEncodedSlashes On
        ProxyPreserveHost On
        ProxyPass "/"  "http://localhost:8080/"
    </VirtualHost>



.. _using-a-url-prefix:

Using a URL prefix
^^^^^^^^^^^^^^^^^^^^^^^

If you do not want to dedicate a full virtual host to calibre, you can have it
use a URL prefix. Start the calibre server as::

    calibre-server --url-prefix /calibre --port 8080

The key parameter here is ``--url-prefix /calibre``. This causes the Content server to serve all URLs prefixed by ``/calibre``. To see this in action, visit ``http://localhost:8080/calibre`` in your browser. You should see the normal Content server website, but now it will run under ``/calibre``.

With nginx, the required configuration is::

    http {
        client_max_body_size 64M;  # needed to upload large books

        server {
            # Your existing server settings such as listen and server_name go here

            proxy_set_header X-Forwarded-For $remote_addr;
            location /calibre/ {
                proxy_buffering off;
                proxy_pass http://127.0.0.1:8080$request_uri;
            }
            location /calibre {
                # we need a trailing slash for the Application Cache to work
                rewrite /calibre /calibre/ permanent;
            }
        }
    }


For Apache, first enable the proxy modules in Apache, by adding the following to :file:`httpd.conf`::

    LoadModule proxy_module modules/mod_proxy.so
    LoadModule proxy_http_module modules/mod_proxy_http.so

The exact technique for enabling the proxy modules will vary depending on your Apache installation. Once you have the proxy modules enabled, add the following rules to :file:`httpd.conf` (or if you are using virtual hosts to the conf file for the virtual host in question)::

    AllowEncodedSlashes On
    RewriteEngine on
    RewriteRule ^/calibre/(.*) http://127.0.0.1:8080/calibre/$1 [proxy]
    RedirectMatch permanent ^/calibre$ /calibre/

That's all, you will now be able to access the calibre Content server under the ``/calibre`` URL in your main server. The above rules pass all requests under ``/calibre`` to the calibre server running on port 8080 and thanks to the ``--url-prefix`` option above, the calibre server handles them transparently.


Authenticating using a reverse proxy
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

If your reverse proxy already authenticates users, you can have it pass the authenticated username to calibre in the
``Remote-User`` HTTP header. Run the calibre server with ``--enable-auth`` and
``--enable-remote-user-behind-reverse-proxy``::

    calibre-server --listen-on 127.0.0.1 --userdb /srv/calibre/users.sqlite \
        --enable-auth --enable-remote-user-behind-reverse-proxy

The username in the ``Remote-User`` header must exactly match a user in the calibre user database, including letter
case. Some identity providers may alter the case of usernames. If yours does, configure it or the reverse proxy to send
the exact username stored in calibre. The password for the reverse proxy and the calibre password can be different.
Users still need a password in the calibre user database for KOReader sync, which does not use the reverse proxy's
authentication.

calibre only accepts these headers from the addresses of trusted reverse proxies, by default ``127.0.0.1,::1``, that
is, a reverse proxy running on the same computer. If your reverse proxy connects from elsewhere, for example from
another computer or container, specify its address with ``--trusted-proxies``, which takes a comma separated list of
addresses and networks, such as ``--trusted-proxies=192.168.1.5,172.18.0.0/16``. From other addresses, the
``Remote-User`` header is ignored and users must log in with their calibre password.

.. warning::

    Anyone who can connect to the calibre server from a trusted address can impersonate any user by sending a
    ``Remote-User`` header. Trust only your reverse proxy, not networks that also contain clients, and remember that
    with the default this includes every program running on the computer with the server.

    The reverse proxy must replace or remove any ``Remote-User`` header sent by the client before forwarding the
    request to calibre. It must also set the ``X-Forwarded-For`` header, replacing it or appending the client's address
    to it, as calibre uses it to ban clients after repeated login failures.

The reverse proxy should authenticate all requests, except those for the KOReader sync service under ``/kosync``, which
authenticates directly against the calibre user database. The web server must still remove any client-supplied
``Remote-User`` header on ``/kosync``. If you use a :ref:`URL prefix <using-a-url-prefix>`, add it to the path in the
configuration, for example ``/calibre/kosync``. OPDS applications log in to the reverse proxy, see
:ref:`reverse-proxy-auth-apps` if yours cannot.

The examples below use HTTP Basic authentication. You can replace it with another method supported by your web server,
such as LDAP or another external user database, as long as it authenticates the user and supplies the username in
``Remote-User``.

You must use TLS with reverse proxy authentication to avoid sending passwords in clear text. The nginx and Apache
examples redirect HTTP to HTTPS and use the certificate paths shown; replace those paths with your own. Free TLS
certificates can be obtained and automatically renewed from `Let's Encrypt <https://letsencrypt.org>`_. Caddy obtains
certificates and redirects to HTTPS automatically. Both nginx and Apache use a password file created with ``htpasswd``,
while Caddy keeps password hashes, generated with ``caddy hash-password``, in its configuration file.

If the reverse proxy is itself behind other proxies, add their addresses to ``--trusted-proxies`` as well, and have each
proxy append to the ``X-Forwarded-For`` header rather than replace it, so that calibre can find the address of the
client. In nginx use ``$proxy_add_x_forwarded_for``, in Apache do not unset the header and in Caddy use the
``trusted_proxies`` option.

For nginx with HTTP Basic authentication and an external password file::

    http {
        server {
            listen 80;
            listen [::]:80;
            server_name myserver.example.com;
            return 301 https://$host$request_uri;
        }

        server {
            listen 443 ssl;
            listen [::]:443 ssl;
            server_name myserver.example.com;
            ssl_certificate /etc/nginx/tls/fullchain.pem;
            ssl_certificate_key /etc/nginx/tls/privkey.pem;
            ssl_protocols TLSv1.2 TLSv1.3;
            client_max_body_size 64M;  # needed to upload large books

            location / {
                auth_basic "calibre";
                auth_basic_user_file /etc/nginx/calibre.htpasswd;
                proxy_set_header Remote-User $remote_user;
                proxy_set_header X-Forwarded-For $remote_addr;
                proxy_pass http://127.0.0.1:8080;
            }

            location ~ ^/kosync(/|$) {
                auth_basic off;
                proxy_set_header Remote-User "";
                proxy_set_header X-Forwarded-For $remote_addr;
                proxy_pass http://127.0.0.1:8080;
            }
        }
    }

For Apache with HTTP Basic authentication and an external password file, with the proxy, headers, and SSL modules
enabled::

    LoadModule proxy_module modules/mod_proxy.so
    LoadModule proxy_http_module modules/mod_proxy_http.so
    LoadModule headers_module modules/mod_headers.so
    LoadModule ssl_module modules/mod_ssl.so

    <VirtualHost *:80>
        ServerName myserver.example.com
        Redirect permanent "/" "https://myserver.example.com/"
    </VirtualHost>

    <VirtualHost *:443>
        ServerName myserver.example.com
        SSLEngine on
        SSLCertificateFile /etc/apache2/tls/fullchain.pem
        SSLCertificateKeyFile /etc/apache2/tls/privkey.pem
        SSLProtocol TLSv1.2 TLSv1.3
        AllowEncodedSlashes On
        ProxyPreserveHost On

        # Remove headers sent by the client. mod_proxy adds X-Forwarded-For.
        RequestHeader unset Remote-User early
        RequestHeader unset X-Forwarded-For early

        ProxyPass "/" "http://127.0.0.1:8080/"
        ProxyPassReverse "/" "http://127.0.0.1:8080/"

        <LocationMatch "^/(?!kosync(/|$))">
            AuthType Basic
            AuthName "calibre"
            AuthBasicProvider file
            AuthUserFile /etc/apache2/calibre.htpasswd
            Require valid-user
            RequestHeader set Remote-User "%{REMOTE_USER}s"
        </LocationMatch>
    </VirtualHost>

For Caddy with HTTP Basic authentication (versions of Caddy older than 2.8 call ``basic_auth`` ``basicauth``)::

    myserver.example.com {
        @kosync path /kosync /kosync/*

        handle @kosync {
            reverse_proxy 127.0.0.1:8080 {
                header_up -Remote-User
            }
        }

        handle {
            basic_auth {
                # username and the output of: caddy hash-password
                alice $2a$14$replace.this.with.your.password.hash
            }
            reverse_proxy 127.0.0.1:8080 {
                header_up Remote-User {http.auth.user.id}
            }
        }
    }


.. _reverse-proxy-auth-apps:

Applications that cannot log in to the reverse proxy
''''''''''''''''''''''''''''''''''''''''''''''''''''''''

Some methods of authentication, such as single sign-on using a login page in the browser, do not work with OPDS
applications. In that case, give such applications a separate hostname, on which the reverse proxy does no
authentication, so that calibre asks for the username and password from its own user database. The reverse proxy must
remove any client-supplied ``Remote-User`` header on this hostname as well. For example, with nginx, add::

    server {
        listen 443 ssl;
        listen [::]:443 ssl;
        server_name apps.example.com;
        ssl_certificate /etc/nginx/tls/fullchain.pem;
        ssl_certificate_key /etc/nginx/tls/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;

        location / {
            proxy_set_header Remote-User "";
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_pass http://127.0.0.1:8080;
        }
    }

If your application only supports Basic authentication, also run the calibre server with ``--auth-mode=basic``.


.. note::

    When using a reverse proxy, you should tell the calibre Content server to
    only listen on localhost, by using ``--listen-on 127.0.0.1``. That way,
    the server will only listen for connections coming from the same computer,
    i.e. from the reverse proxy.

.. note::

    If you have set up SSL for your main server, you should tell the calibre
    server to use basic authentication instead of digest authentication, as it
    is faster. To do so, pass the ``--auth-mode=basic`` option to
    ``calibre-server``.



Creating a service for the calibre server on a modern Linux system
--------------------------------------------------------------------

You can easily create a service to run calibre at boot on a modern
(`systemd <https://www.freedesktop.org/wiki/Software/systemd/>`_)
based Linux system. Just create the file
``/etc/systemd/system/calibre-server.service`` with the contents shown below::

    [Unit]
    Description=calibre Content server
    After=network.target

    [Service]
    Type=simple
    User=mylinuxuser
    Group=mylinuxgroup
    ExecStart=/opt/calibre/calibre-server "/path/to/calibre library folder"

    [Install]
    WantedBy=multi-user.target


Change ``mylinuxuser`` and ``mylinuxgroup`` to whatever user and group you want
the server to run as. This should be the same user and group that own the files
in the calibre library folder. Note that it is generally not a good idea to
run the server as root. Also change the path to the calibre library
folder to suit your system. You can add multiple libraries if needed. See
the help for the ``calibre-server`` command.

Now run::

    sudo systemctl start calibre-server

to start the server. Check its status with::

    sudo systemctl status calibre-server

To make it start at boot, run::

    sudo systemctl enable calibre-server

.. note::

    The calibre server *does not* need a running X server, but it does need
    the X libraries installed as some components it uses link against them.

.. note::

    The calibre server also supports systemd socket activation, so you can use
    that, if needed, as well.
