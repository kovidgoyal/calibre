#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
import signal
import sys
from typing import TYPE_CHECKING, cast

from calibre import as_unicode
from calibre.constants import is_running_from_develop, ismacos, iswindows
from calibre.db.legacy import LibraryDatabase
from calibre.srv.bonjour import BonJour
from calibre.srv.handler import Handler
from calibre.srv.http_response import create_http_handler
from calibre.srv.library_broker import load_gui_libraries
from calibre.srv.loop import BadIPSpec, IncompleteSSLConfig, ServerLoop, parse_trusted_ips
from calibre.srv.manage_users_cli import manage_users_cli
from calibre.srv.opts import opts_to_parser
from calibre.srv.users import connect
from calibre.srv.utils import HandleInterrupt, RotatingLog
from calibre.utils.config import prefs
from calibre.utils.localization import _, localize_user_manual_link
from calibre.utils.lock import singleinstance
from calibre_extensions import speedup
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from collections.abc import Iterable

    from calibre.srv.opts import Options
    from calibre.srv.pool import ServerPlugin
    from calibre.utils.config import OptionParser
    from calibre.utils.logging import Log

    class CLIOptions(Options):
        # The options object created by the parser from create_option_parser(),
        # it has all server options plus the extra options below
        log: str | None
        access_log: str | None
        custom_list_template: str | None
        search_the_net_urls: str | None
        daemonize: bool
        pidfile: str | None
        auto_reload: bool
        manage_users: bool
        # Set in main()
        auto_reload_port: int
        allow_console_print: bool


def daemonize() -> None:  # {{{
    try:
        pid = os.fork()
        if pid > 0:
            # exit first parent
            sys.exit(0)
    except OSError as e:
        raise SystemExit(f'fork #1 failed: {as_unicode(e)}')

    # decouple from parent environment
    os.chdir('/')
    os.setsid()
    os.umask(0)

    # do second fork
    try:
        pid = os.fork()
        if pid > 0:
            # exit from second parent
            sys.exit(0)
    except OSError as e:
        raise SystemExit(f'fork #2 failed: {as_unicode(e)}')

    # Redirect standard file descriptors.
    speedup.detach(os.devnull)


# }}}


class Server:
    def __init__(self, libraries: Iterable[str], opts: CLIOptions) -> None:
        log: Log | None = None
        access_log: Log | None = None
        log_size = opts.max_log_size * 1024 * 1024
        if opts.log:
            log = RotatingLog(opts.log, max_size=log_size)
        if opts.access_log:
            access_log = RotatingLog(opts.access_log, max_size=log_size)
        self.handler = Handler(libraries, opts)
        ctx = self.handler.router.ctx
        assert ctx is not None
        if opts.custom_list_template:
            with open(os.path.expanduser(opts.custom_list_template), 'rb') as f:
                ctx.custom_list_template = json.load(f)
        if opts.search_the_net_urls:
            with open(os.path.expanduser(opts.search_the_net_urls), 'rb') as f:
                ctx.search_the_net_urls = json.load(f)
        plugins: list[ServerPlugin] = []
        if opts.use_bonjour:
            plugins.append(BonJour(wait_for_stop=max(0, opts.shutdown_timeout - 0.2)))
        self.loop = ServerLoop(
            create_http_handler(self.handler.dispatch, body_filter=self.handler.accepts_body), opts=opts, log=log, access_log=access_log, plugins=plugins
        )
        self.handler.set_log(self.loop.log)
        self.handler.set_jobs_manager(self.loop.jobs_manager)
        self.serve_forever = self.loop.serve_forever
        self.stop = self.loop.stop
        if is_running_from_develop:
            from calibre.utils.rapydscript import compile_srv

            compile_srv()


def create_option_parser() -> OptionParser:
    parser = opts_to_parser(
        '%prog '
        + _(
            '''[options] [path to library folder...]

Start the calibre Content server. The calibre Content server exposes your
calibre libraries over the internet. You can specify the path to the library
folders as arguments to %prog. If you do not specify any paths, all the
libraries that the main calibre program knows about will be used.
'''
        )
    )
    parser.add_option(
        '--log',
        default=None,
        help=_('Path to log file for server log. This log contains server information and errors, not access logs. By default it is written to stdout.'),
    )
    parser.add_option(
        '--access-log',
        default=None,
        help=_(
            'Path to the access log file. This log contains information'
            ' about clients connecting to the server and making requests. By'
            ' default no access logging is done.'
        ),
    )
    parser.add_option(
        '--custom-list-template',
        help=_(
            'Path to a JSON file containing a template for the custom book list mode.'
            ' The easiest way to create such a template file is to go to Preferences->'
            ' Sharing over the net-> Book list template in calibre, create the'
            ' template and export it.'
        ),
    )
    parser.add_option(
        '--search-the-net-urls',
        help=_(
            'Path to a JSON file containing URLs for the "Search the internet" feature.'
            ' The easiest way to create such a file is to go to Preferences->'
            ' Sharing over the net->Search the internet in calibre, create the'
            ' URLs and export them.'
        ),
    )

    if not iswindows and not ismacos:
        # Does not work on macOS because if we fork() we cannot connect to Core
        # Serives which is needed by the QApplication() constructor, which in
        # turn is needed by ensure_app()
        parser.add_option(
            '--daemonize',
            default=False,
            action='store_true',
            help=_('Run process in background as a daemon (Linux only).'),
        )
    parser.add_option('--pidfile', default=None, help=_('Write process PID to the specified file'))
    parser.add_option(
        '--auto-reload',
        default=False,
        action='store_true',
        help=_('Automatically reload server when source code changes. Useful for development. You should also specify a small value for the shutdown timeout.'),
    )
    parser.add_option(
        '--manage-users',
        default=False,
        action='store_true',
        help=_(
            'Manage the database of users allowed to connect to this server.'
            ' You can use it in automated mode by adding a --. See {0}'
            ' for details. See also the {1} option.'
        ).format('calibre-server --manage-users -- help', '--userdb'),
    )
    userdb_option = parser.get_option('--userdb')
    assert userdb_option is not None  # added by opts_to_parser()
    userdb_option.help = _(
        'Path to the user database to use for authentication. The database'
        ' is a SQLite file. To create it use {0}. You can read more'
        ' about managing users at: {1}'
    ).format(
        '--manage-users',
        localize_user_manual_link('https://manual.calibre-ebook.com/server.html#managing-user-accounts-from-the-command-line-only'),
    )

    return parser


option_parser = create_option_parser


def ensure_single_instance() -> None:
    if 'CALIBRE_NO_SI_DANGER_DANGER' not in os.environ and not singleinstance('db'):
        ext = '.exe' if iswindows else ''
        raise SystemExit(
            _(
                'Another calibre program such as another instance of {} or the main'
                ' calibre program is running. Having multiple programs that can make'
                ' changes to a calibre library running at the same time is not supported.'
            ).format('calibre-server' + ext)
        )


def main(args: list[str] = sys.argv) -> None:
    opts, args = cast('tuple[CLIOptions, list[str]]', create_option_parser().parse_args(args))
    if opts.remote_user_behind_reverse_proxy and not opts.auth:
        raise SystemExit(_('--enable-remote-user-behind-reverse-proxy requires --enable-auth'))
    if opts.remote_user_behind_reverse_proxy and opts.trusted_proxies:
        try:
            tuple(parse_trusted_ips(opts.trusted_proxies))
        except BadIPSpec as e:
            raise SystemExit(str(e))
    if opts.auto_reload and not opts.manage_users:
        if getattr(opts, 'daemonize', False):
            raise SystemExit('Cannot specify --auto-reload and --daemonize at the same time')
        from calibre.srv.auto_reload import NoAutoReload, auto_reload

        try:
            from calibre.utils.logging import default_log

            return auto_reload(default_log, listen_on=opts.listen_on)
        except NoAutoReload as e:
            raise SystemExit(error_message(e))

    if opts.userdb:
        opts.userdb = os.path.abspath(os.path.expandvars(os.path.expanduser(opts.userdb)))
        connect(opts.userdb, exc_class=SystemExit).close()
    if opts.manage_users:
        try:
            manage_users_cli(opts.userdb, args[1:])
        except KeyboardInterrupt, EOFError:
            raise SystemExit(_('Interrupted by user'))
        raise SystemExit(0)
    ensure_single_instance()

    libraries = args[1:]
    for lib in libraries:
        if not lib or (not LibraryDatabase.exists_at(lib) and not os.environ.get('CALIBRE_OVERRIDE_DATABASE_PATH')):
            raise SystemExit(_('There is no calibre library at: %s') % lib)
    libraries = libraries or load_gui_libraries()
    if not libraries:
        if not prefs['library_path']:
            raise SystemExit(_('You must specify at least one calibre library'))
        libraries = [prefs['library_path']]
    if os.environ.get('CALIBRE_OVERRIDE_DATABASE_PATH'):
        if len(libraries) > 1:
            raise SystemExit(_('Cannot use more than one library with CALIBRE_OVERRIDE_DATABASE_PATH'))
        if not os.path.exists(os.environ['CALIBRE_OVERRIDE_DATABASE_PATH']):
            raise SystemExit(_('No database found at CALIBRE_OVERRIDE_DATABASE_PATH: {}').format(os.environ['CALIBRE_OVERRIDE_DATABASE_PATH']))

    opts.auto_reload_port = int(os.environ.get('CALIBRE_AUTORELOAD_PORT', '0'))
    opts.allow_console_print = 'CALIBRE_ALLOW_CONSOLE_PRINT' in os.environ
    if opts.log and os.path.isdir(opts.log):
        raise SystemExit('The --log option must point to a file, not a directory')
    if opts.access_log and os.path.isdir(opts.access_log):
        raise SystemExit('The --access-log option must point to a file, not a directory')
    try:
        server = Server(libraries, opts)
    except (BadIPSpec, IncompleteSSLConfig) as e:
        raise SystemExit(f'{e}')
    if getattr(opts, 'daemonize', False):
        if not opts.log and not iswindows:
            raise SystemExit('In order to daemonize you must specify a log file, you can use /dev/stdout to log to screen even as a daemon')
        daemonize()
    if opts.pidfile:
        with open(opts.pidfile, 'wb') as f:
            f.write(str(os.getpid()).encode('ascii'))
    signal.signal(signal.SIGTERM, lambda s, f: server.stop())
    if not getattr(opts, 'daemonize', False) and not iswindows:
        signal.signal(signal.SIGHUP, lambda s, f: server.stop())
    # Needed for dynamic cover generation, which uses Qt for drawing
    from calibre.gui2 import ensure_app, load_builtin_fonts

    ensure_app(), load_builtin_fonts()
    with HandleInterrupt(server.stop):
        server.serve_forever()
