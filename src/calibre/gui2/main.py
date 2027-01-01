#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import atexit
import os
import re
import sys
import time
import traceback
from typing import TYPE_CHECKING, Never, cast

import apsw
from qt.core import QCoreApplication, QIcon, QObject, QTimer, sip

from calibre import force_unicode, prints, timed_print
from calibre.constants import DEBUG, MAIN_APP_UID, __appname__, filesystem_encoding, get_portable_base, islinux, ismacos, iswindows
from calibre.gui2 import Application, choose_dir, error_dialog, gprefs, initialize_file_icon_provider, question_dialog, setup_gui_option_parser
from calibre.gui2.listener import send_message_in_process
from calibre.gui2.main_window import option_parser as _option_parser
from calibre.gui2.splash_screen import SplashScreen
from calibre.utils.config import dynamic, prefs
from calibre.utils.localization import _
from calibre.utils.lock import SingleInstance
from calibre.utils.monotonic import monotonic
from calibre.utils.resources import get_image_path as I
from polyglot.builtins import as_bytes, environ_item

if TYPE_CHECKING:
    from optparse import Values

    from qt.core import QAction

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.ui import Main
    from calibre.utils.config import OptionParser

after_quit_actions = {'debug_on_restart': False, 'restart_after_quit': False, 'no_plugins_on_restart': False}
if iswindows:
    from calibre_extensions import winutil


class AbortInit(Exception):
    pass


def option_parser() -> OptionParser:
    parser = _option_parser(
        _('''\
%prog [options] [path_to_ebook or calibre url ...]

Launch the main calibre Graphical User Interface and optionally add the e-book at
path_to_ebook to the database. You can also specify calibre URLs to perform various
different actions, than just adding books. For example:

calibre://view-book/test_library/1842/epub

Will open the book with id 1842 in the EPUB format from the library
"test_library" in the calibre E-book viewer. Library names are the folder names of the
libraries with spaces replaced by underscores. A full description of the
various URL based actions is in the User Manual.
''')
    )
    parser.add_option('--with-library', default=None, action='store', help=_('Use the library located at the specified path.'))
    parser.add_option('--start-in-tray', default=False, action='store_true', help=_('Start minimized to system tray.'))
    parser.add_option('-v', '--verbose', default=0, action='count', help=_('Ignored, do not use. Present only for legacy reasons'))
    parser.add_option('--no-update-check', default=False, action='store_true', help=_('Do not check for updates'))
    parser.add_option(
        '--ignore-plugins',
        default=False,
        action='store_true',
        help=_('Ignore custom plugins, useful if you installed a plugin that is preventing calibre from starting'),
    )
    parser.add_option(
        '-s',
        '--shutdown-running-calibre',
        default=False,
        action='store_true',
        help=_(
            'Cause a running calibre instance, if any, to be shutdown. Note that if there are running jobs, they will be silently aborted, so use with care.'
        ),
    )
    parser.add_option(
        '--add-and-delete',
        default=[],
        action='append',
        dest='add_and_delete',
        help=_(
            'Add the book at the specified path to the library and then delete it. The file is deleted even if adding it fails or is canceled.'
            ' Works only for files inside the temporary folder of the system.'
        ),
    )
    setup_gui_option_parser(parser)
    return parser


# Books to be added and deleted are passed on as arguments in this form, so
# that they reach both a newly started calibre GUI and, via communicate(), one
# that is already running.
ADD_AND_DELETE_PREFIX = '--add-and-delete='


def args_for_add_and_delete(paths: list[str]) -> list[str]:
    from calibre.ptempfile import is_in_system_tempdir

    ans = []
    for path in paths:
        path = os.path.abspath(os.path.expanduser(path))
        # Deleting files is only safe to do for the temporary files this option
        # exists for, see calibre.gui2.cyoa.read.ReadStoryDialog.export_epub()
        if is_in_system_tempdir(path) and os.path.isfile(path):
            ans.append(ADD_AND_DELETE_PREFIX + path)
        else:
            prints(f'Ignoring {path!r} as it is not a file in the temporary folder of the system', file=sys.stderr)
    return ans


def find_portable_library() -> None:
    base = get_portable_base()
    if base is None:
        return
    import glob

    candidates = [os.path.basename(os.path.dirname(x)) for x in glob.glob(os.path.join(base, f'*{os.sep}metadata.db'))]
    if not candidates:
        candidates = ['Calibre Library']
    lp = prefs['library_path']
    if not lp:
        lib = os.path.join(base, candidates[0])
    else:
        lib = None
        q = os.path.basename(lp)
        for c in candidates:
            if c.lower() == q.lower():
                lib = os.path.join(base, c)
                break
        if lib is None:
            lib = os.path.join(base, candidates[0])

    if len(lib) > 74:
        error_dialog(
            None,
            _('Path too long'),
            _('Path to Calibre Portable (%s) too long. It must be less than 59 characters.') % base,
            show=True,
        )
        raise AbortInit()

    prefs.set('library_path', lib)
    if not os.path.exists(lib):
        os.mkdir(lib)


def init_qt(args: list[str]) -> tuple[Application, Values, list[str]]:
    parser = option_parser()
    opts, args = parser.parse_args(args)
    from calibre.customize import ignore_custom_plugins, set_ignore_custom_plugins

    if opts.ignore_plugins and not ignore_custom_plugins():
        # Not launched via calibre.gui_launch so plugins are already loaded,
        # reload without custom plugins
        from calibre.customize.ui import initialize_plugins

        set_ignore_custom_plugins()
        initialize_plugins()
    find_portable_library()
    if opts.with_library is not None:
        libpath = os.path.expanduser(opts.with_library)
        if not os.path.exists(libpath):
            os.makedirs(libpath)
        if os.path.isdir(libpath):
            prefs.set('library_path', os.path.abspath(libpath))
            prints('Using library at', prefs['library_path'])
    if opts.add_and_delete:
        args += args_for_add_and_delete(opts.add_and_delete)
    override = 'calibre-gui' if islinux else None
    app = Application(args, override_program_name=override, windows_app_uid=MAIN_APP_UID, should_handle_calibre_urls=True)

    app.file_event_hook = EventAccumulator()
    try:
        is_x11 = app.platformName() == 'xcb'
    except Exception:
        import traceback

        traceback.print_exc()
        is_x11 = False
    # Ancient broken VNC servers cannot handle icons of size greater than 256
    # https://www.mobileread.com/forums/showthread.php?t=278447
    ic = 'lt.png' if is_x11 else 'library.png'
    if not ismacos:
        app.setWindowIcon(QIcon(I(ic, allow_user_override=False)))
    return app, opts, args


def get_default_library_path() -> str:
    fname = _('Calibre Library')
    if iswindows:
        fname = 'Calibre Library'
    if isinstance(fname, str):
        try:
            fname.encode(filesystem_encoding)
        except Exception:
            fname = 'Calibre Library'
    x = os.path.expanduser(os.path.join('~', fname))
    if not os.path.exists(x):
        try:
            os.makedirs(x)
        except Exception:
            x = os.path.expanduser('~')
    return x


def try_other_known_library_paths() -> str | None:
    stats = gprefs.get('library_usage_stats', {})
    if stats:
        for candidate in sorted(stats.keys(), key=stats.__getitem__, reverse=True):
            candidate = os.path.abspath(candidate)
            if os.path.exists(candidate):
                return candidate


def get_library_path(gui_runner: GuiRunner) -> str | None:
    library_path = prefs['library_path']
    if library_path is None:  # Need to migrate to new database layout
        base = os.path.expanduser('~')
        if not base or not os.path.exists(base):
            from qt.core import QDir

            base = str(QDir.homePath()).replace('/', os.sep)
        candidate = gui_runner.choose_dir(base)
        if not candidate:
            candidate = os.path.join(base, 'Calibre Library')
        library_path = os.path.abspath(candidate)
    elif not os.path.exists(library_path):
        q = try_other_known_library_paths()
        if q:
            library_path = q
    if not os.path.exists(library_path):
        try:
            os.makedirs(library_path)
        except Exception:
            gui_runner.show_error(
                _('Failed to create library'),
                _('Failed to create calibre library at: %r.\nYou will be asked to choose a new library location.') % library_path,
                det_msg=traceback.format_exc(),
            )
            library_path = gui_runner.choose_dir(get_default_library_path())
    return library_path


def repair_library(library_path: str) -> bool:
    from calibre.gui2.dialogs.restore_library import repair_library_at

    return repair_library_at(library_path)


def windows_repair(library_path: str | None = None) -> None:
    import subprocess

    from calibre.utils.serialize import json_dumps, json_loads
    from polyglot.binary import as_hex_unicode, from_hex_bytes

    if library_path:
        library_path = as_hex_unicode(json_dumps(library_path))
        winutil.prepare_for_restart()
        os.environ['CALIBRE_REPAIR_CORRUPTED_DB'] = environ_item(library_path)
        subprocess.Popen([sys.executable])
    else:
        try:
            app = Application([])
            from calibre.gui2.dialogs.restore_library import repair_library_at

            library_path = json_loads(from_hex_bytes(os.environ.pop('CALIBRE_REPAIR_CORRUPTED_DB')))
            done = repair_library_at(library_path, wait_time=4)
        except Exception:
            done = False
            error_dialog(
                None,
                _('Failed to repair library'),
                _('Could not repair library. Click "Show details" for more information.'),
                det_msg=traceback.format_exc(),
                show=True,
            )
        if done:
            subprocess.Popen([sys.executable])
        app.quit()


class EventAccumulator:
    def __init__(self) -> None:
        self.events: list[list[str]] = []

    def __call__(self, ev: list[str]) -> None:
        self.events.append(ev)


class GuiRunner(QObject):
    """Make sure an event loop is running before starting the main work of
    initialization"""

    def __init__(self, opts: Values, args: list[str], actions: tuple[QAction, ...], app: Application, gui_debug: str | None = None) -> None:
        self.startup_time = monotonic()
        timed_print('Starting up...')
        self.opts, self.args, self.app = opts, args, app
        self.gui_debug = gui_debug
        self.actions = actions
        self.main: Main | None = None
        QObject.__init__(self)
        self.splash_screen: SplashScreen | None = None
        self.timer = QTimer.singleShot(1, self.initialize)

    def start_gui(self, db: LibraryDatabase) -> None:
        from calibre.gui2.ui import Main

        timed_print('Constructing main UI...')
        if self.splash_screen is not None:
            self.splash_screen.show_message(_('Initializing user interface...'))
        main = self.main = Main(self.opts, gui_debug=self.gui_debug)
        try:
            with gprefs:  # Only write gui.json after initialization is complete
                main.initialize(self.library_path, db, self.actions)
        finally:
            timed_print('main UI initialized...')
            if self.splash_screen is not None:
                timed_print('Hiding splash screen')
                self.splash_screen.finish(main)
                timed_print('splash screen hidden')
            self.splash_screen = None
        timed_print(f'Started up in {monotonic() - self.startup_time:.2f} seconds', 'with', len(db.data), 'books')
        main.set_exception_handler()
        if len(self.args) > 1:
            main.handle_cli_args(self.args[1:])
        for event in cast('EventAccumulator', self.app.file_event_hook).events:
            main.handle_cli_args(event)
        self.app.file_event_hook = main.handle_cli_args

    def choose_dir(self, initial_dir: str) -> str | None:
        self.hide_splash_screen()
        return choose_dir(
            self.splash_screen,
            'choose calibre library',
            _('Choose a location for your new calibre e-book library'),
            default_dir=initial_dir,
        )

    def show_error(self, title: str, msg: str, det_msg: str = '') -> None:
        print(det_msg, file=sys.stderr)
        self.hide_splash_screen()
        with self.app:
            error_dialog(self.splash_screen, title, msg, det_msg=det_msg, show=True)

    def initialization_failed(self) -> Never:
        print('Catastrophic failure initializing GUI, bailing out...')
        QCoreApplication.exit(1)
        raise SystemExit(1)

    def initialize_db_stage2(self, db: LibraryDatabase | None, tb: str | None) -> None:
        from calibre.db.legacy import LibraryDatabase

        if db is None and tb is not None:
            # DB Repair failed
            self.show_error(_('Repairing failed'), _('The database repair failed. Starting with a new empty library.'), det_msg=tb)
        if db is None:
            candidate = self.choose_dir(get_default_library_path())
            if not candidate:
                self.initialization_failed()

            try:
                self.library_path = candidate
                db = LibraryDatabase(candidate)
            except Exception:
                self.show_error(
                    _('Bad database location'),
                    _('Bad database location %r. calibre will now quit.') % self.library_path,
                    det_msg=traceback.format_exc(),
                )
                self.initialization_failed()

        timed_print('db initialized')
        try:
            self.start_gui(db)
        except Exception:
            try:
                details = traceback.format_exc()
            except Exception:
                details = ''
            self.show_error(
                _('Startup error'),
                _('There was an error during {0} startup. Parts of {0} may not function. Click "Show details" to learn more.').format(__appname__),
                det_msg=details,
            )

    def initialize_db(self) -> None:
        from calibre.db.legacy import LibraryDatabase

        db = None
        timed_print('Initializing db...')
        try:
            db = LibraryDatabase(self.library_path)
        except apsw.BusyError:
            self.show_error(
                _('Library is locked'),
                _('The library database at %s is locked by another program. Close that program and start calibre again.')
                % force_unicode(self.library_path, filesystem_encoding),
                det_msg=traceback.format_exc(),
            )
            self.initialization_failed()
        except apsw.Error:
            with self.app:
                self.hide_splash_screen()
                repair = question_dialog(
                    self.splash_screen,
                    _('Corrupted database'),
                    _(
                        'The library database at %s appears to be corrupted. Do '
                        'you want calibre to try and rebuild it automatically? '
                        'The rebuild may not be completely successful. '
                        'If you say No, a new empty calibre library will be created.'
                    )
                    % force_unicode(self.library_path, filesystem_encoding),
                    det_msg=traceback.format_exc(),
                )
            if repair:
                if iswindows:
                    # On some windows systems the existing db file gets locked
                    # by something when running restore from the main process.
                    # So run the restore in a separate process.
                    atexit.register(windows_repair, self.library_path)
                    self.app.quit()
                    return
                if repair_library(self.library_path):
                    db = LibraryDatabase(self.library_path)
        except Exception:
            self.show_error(
                _('Bad database location'),
                _('Bad database location %r. Will start with  a new, empty calibre library') % self.library_path,
                det_msg=traceback.format_exc(),
            )

        self.initialize_db_stage2(db, None)

    def show_splash_screen(self) -> None:
        timed_print('Showing splash screen...')
        self.splash_screen = SplashScreen()
        self.splash_screen.show()
        self.splash_screen.show_message(_('Starting %s: Loading books...') % __appname__)
        timed_print('splash screen shown')

    def hide_splash_screen(self) -> None:
        if self.splash_screen is not None:
            self.splash_screen.hide()
        self.splash_screen = None

    def initialize(self, *args: object) -> None:
        if gprefs['show_splash_screen'] and not self.opts.start_in_tray:
            self.show_splash_screen()
        library_path = get_library_path(self)
        if not library_path:
            self.initialization_failed()
        self.library_path = library_path

        self.initialize_db()


def run_in_debug_mode() -> None:
    import subprocess

    from calibre.constants import cache_dir
    from calibre.debug import run_calibre_debug

    logpath = os.path.join(cache_dir(), 'calibre-debug-log.txt')
    with open(logpath, 'wb') as log:
        run_calibre_debug('--gui-debug', logpath, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)


def run_gui(opts: Values, args: list[str], app: Application, gui_debug: str | None = None) -> int | None:
    with SingleInstance('db') as si:
        if not si:
            ext = '.exe' if iswindows else ''
            error_dialog(
                None,
                _('Cannot start calibre'),
                _(
                    'Another calibre program that can modify calibre libraries, such as,'
                    ' {0} or {1} is already running. You must first shut it down, before'
                    ' starting the main calibre program. If you are sure no such'
                    ' program is running, try restarting your computer.'
                ).format('calibre-server' + ext, 'calibredb' + ext),
                show=True,
            )
            return 1
        run_gui_(opts, args, app, gui_debug)


def workaround_windows_shutdown_hang(timeout: float = 1.0, exit_code: int = 0) -> None:
    # On Windows we get a mysterious deadlock that hangs the process on
    # exit even if we call os._exit(0), once the wireless device driver connects.
    # See https://bugs.launchpad.net/bugs/2141994
    # Started in calibre 9 probably because of a new regression in Python/Qt
    # Getting process properties via process explorer causes the process to exit.
    # So it is likely a hang in the Loader Lock. Or memory corruption during exit.
    # So we run a child process that will wait a second for the parent process
    # to exit and if it hasnt, will kill it.
    # We pass an inheritable process handle so the child does not accidentally
    # kill the wrong process due to PID reuse.
    import ctypes

    from calibre.utils.ipc.simple_worker import start_pipe_worker

    SYNCHRONIZE = 0x00100000
    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.windll.kernel32
    # Use OpenProcess on our own PID with bInheritHandle=True to get a real,
    # inheritable handle. We set the restype to c_void_p so the 64-bit handle
    # value is not truncated on x64 systems.
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, True, os.getpid())
    if handle:
        try:
            start_pipe_worker(
                f'from calibre.utils import *; kill_parent_if_needed({handle!r}, {timeout!r}, {exit_code!r})',
                pass_fds=(handle,),
            )
        finally:
            kernel32.CloseHandle(handle)


def run_gui_(opts: Values, args: list[str], app: Application, gui_debug: str | None = None) -> int:
    initialize_file_icon_provider()
    app.load_builtin_fonts(scan_for_fonts=True)
    if not dynamic.get('welcome_wizard_was_run', False):
        from calibre.gui2.wizard import wizard

        wizard().exec()
        dynamic.set('welcome_wizard_was_run', True)
    if iswindows:
        # registered first so it runs last
        atexit.register(workaround_windows_shutdown_hang)
    from calibre.gui2.ui import Main

    if ismacos:
        actions = tuple(Main.create_application_menubar())
    else:
        actions = tuple(Main.get_menubar_actions())
    runner = GuiRunner(opts, args, actions, app, gui_debug=gui_debug)
    ret = app.exec()
    timed_print('Application event loop quit')
    if getattr(runner.main, 'run_wizard_b4_shutdown', False):
        from calibre.gui2.wizard import wizard

        wizard().exec()
    if getattr(runner.main, 'restart_after_quit', False):
        after_quit_actions['restart_after_quit'] = True
        after_quit_actions['debug_on_restart'] = getattr(runner.main, 'debug_on_restart', False) or gui_debug is not None
        after_quit_actions['no_plugins_on_restart'] = getattr(runner.main, 'no_plugins_on_restart', False)
    elif iswindows:
        try:
            _main = runner.main
            assert _main is not None
            _tray = _main.system_tray_icon
            assert _tray is not None
            _tray.hide()
        except Exception:
            pass
    if getattr(runner.main, 'gui_debug', None) is not None:
        _main_ref = runner.main
        assert _main_ref is not None
        debugfile = _main_ref.gui_debug
        assert debugfile is not None
        from calibre.gui2.dialogs.debug_log import show_debug_log

        if iswindows:
            # detach the stdout/stderr/stdin handles
            winutil.prepare_for_restart()
            assert isinstance(debugfile, str)
            with open(debugfile, 'r+b') as f:
                raw = f.read()
                raw = re.sub(rb'(?<!\r)\n', b'\r\n', raw)
                f.seek(0)
                f.truncate()
                f.write(raw)
        show_debug_log(debugfile)
    if runner.main:
        sip.delete(runner.main)
        runner.main = None
    del runner
    return ret


singleinstance_name = 'GUI'


def send_message(msg: str | bytes) -> bool:
    fail_err = None
    try:
        send_message_in_process(msg)
        return True
    except Exception:
        # can happen if Qt LocalServer has not yet started, typically happens on Windows
        st = time.monotonic()
        while time.monotonic() - st < 6:
            try:
                send_message_in_process(msg)
                return True
            except Exception as err:
                fail_err = err
                time.sleep(0.05)
                with SingleInstance(singleinstance_name) as si:
                    if si:
                        print(_('Other instance of calibre shutdown'), file=sys.stderr)
                        raise SystemExit(0)

    print(_('Failed to contact running instance of calibre'), file=sys.stderr, flush=True)
    print(fail_err, file=sys.stderr, flush=True)
    if Application.instance():
        error_dialog(
            None,
            _('Contacting calibre failed'),
            _('Failed to contact running instance of calibre, try restarting calibre'),
            det_msg=str(fail_err or '') + '\n\n' + repr(msg),
            show=True,
        )
    return False


def shutdown_other() -> None:
    if send_message('shutdown:'):
        print(_('Shutdown command sent, waiting for shutdown...'), flush=True)
        for i in range(50):
            with SingleInstance(singleinstance_name) as si:
                if si:
                    return
            time.sleep(0.1)
        raise SystemExit(_('Failed to shutdown running calibre instance'))


def communicate(opts: Values, args: list[str]) -> Never:
    if opts.shutdown_running_calibre:
        shutdown_other()
    else:
        if len(args) > 1:
            args[1:] = [os.path.abspath(x) if os.path.exists(x) else x for x in args[1:]]
        if opts.with_library and os.path.isdir(os.path.expanduser(opts.with_library)):
            libpath = os.path.abspath(os.path.expanduser(opts.with_library))
            args.insert(1, 'calibre://switch-library-by-path/_hex_-' + libpath.encode('utf-8').hex())
        import json

        if not send_message(b'launched:' + as_bytes(json.dumps(args))):
            raise SystemExit(_('Failed to contact running instance of calibre'))
    raise SystemExit(0)


def restart_after_quit() -> None:
    e = sys.executable if getattr(sys, 'frozen', False) else sys.argv[0]
    is_calibre_debug_exe = os.path.splitext(e)[0].endswith('-debug')
    if iswindows and not is_calibre_debug_exe:
        # detach the stdout/stderr/stdin handles
        winutil.prepare_for_restart()
    from calibre.customize import set_ignore_custom_plugins

    # The restarted calibre inherits our environment, so this both enables
    # and, for a normal restart, clears ignoring of custom plugins
    set_ignore_custom_plugins(after_quit_actions['no_plugins_on_restart'])
    if after_quit_actions['debug_on_restart']:
        run_in_debug_mode()
        return
    if hasattr(sys, 'frameworks_dir'):
        app = os.path.dirname(os.path.dirname(os.path.realpath(sys.frameworks_dir)))
        from calibre.debug import run_calibre_debug

        prints('Restarting with:', app)
        run_calibre_debug('-c', 'import sys, os, time; time.sleep(3); os.execlp("open", "open", sys.argv[-1])', app)
    else:
        import subprocess

        if hasattr(sys, 'run_local'):
            cmd = [sys.run_local]
            if DEBUG:
                cmd += ['calibre-debug', '-g']
            else:
                cmd.append('calibre')
        else:
            cmd = [e]
            if is_calibre_debug_exe:
                cmd.append('-g')
        prints('Restarting with:', ' '.join(cmd))
        subprocess.Popen(cmd)


def main(args: list[str] = sys.argv) -> int | None:
    if iswindows and 'CALIBRE_REPAIR_CORRUPTED_DB' in os.environ:
        windows_repair()
        return 0
    gui_debug = None
    if args[0] == '__CALIBRE_GUI_DEBUG__':
        gui_debug = args[1]
        args = ['calibre']

    try:
        app, opts, args = init_qt(args)
    except AbortInit:
        return 1
    with SingleInstance(singleinstance_name) as si:
        if si and opts.shutdown_running_calibre:
            return 0
        run_main(app, opts, args, gui_debug, si)
    if after_quit_actions['restart_after_quit']:
        restart_after_quit()
    sip.delete(app)
    del app
    import gc

    gc.collect(), gc.collect()


def run_main(app: Application, opts: Values, args: list[str], gui_debug: str | None, si: bool) -> int | None:
    if si:
        return run_gui(opts, args, app, gui_debug=gui_debug)
    communicate(opts, args)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as err:
        if not iswindows:
            raise
        tb = traceback.format_exc()
        from qt.core import QErrorMessage

        logfile = os.path.join(os.path.expanduser('~'), 'calibre.log')
        if os.path.exists(logfile):
            with open(logfile) as f:
                log = f.read()
            d = QErrorMessage()
            d.showMessage(
                ('<b>Error:</b>{}<br><b>Traceback:</b><br>{}<b>Log:</b><br>{}').format(str(err), str(tb).replace('\n', '<br>'), log.replace('\n', '<br>'))
            )
