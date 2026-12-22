#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

"""
Embedded console for debugging.
"""

import functools
import os
import sys
from typing import IO, TYPE_CHECKING, Unpack, cast

from calibre import prints
from calibre.constants import iswindows
from calibre.startup import get_debug_executable
from calibre.utils.config import OptionParser
from calibre.utils.localization import _
from polyglot.builtins import exec_path

if TYPE_CHECKING:
    import subprocess
    from types import ModuleType

    from calibre.type_hints import PopenKwargs

    class DebugPopenKwargs(PopenKwargs, total=False):
        headless: bool


def run_calibre_debug(*args: str, **kw: Unpack[DebugPopenKwargs]) -> subprocess.Popen[bytes]:
    import subprocess

    creationflags = 0
    headless = bool(kw.pop('headless', False))
    if iswindows:
        creationflags = subprocess.CREATE_NO_WINDOW
    cmd = get_debug_executable(headless=headless) + list(args)
    kw['creationflags'] = creationflags
    return subprocess.Popen(cmd, **cast('PopenKwargs', kw))


def option_parser() -> OptionParser:
    parser = OptionParser(
        usage=_('''\
{0}

Various command line interfaces useful for debugging calibre. With no options,
this command starts an embedded Python interpreter. You can also run the main
calibre GUI, the calibre E-book viewer and the calibre editor in debug mode.

It also contains interfaces to various bits of calibre that do not have
dedicated command line tools, such as font subsetting, the E-book diff tool and so
on.

You can also use %prog to run standalone scripts. To do that use it like this:

    {1}

Everything after the -- is passed to the script. You can also use calibre-debug
as a shebang in scripts, like this:

    {2}
''').format(
            _('%prog [options]'),
            '%prog -e myscript.py -- --option1 --option2 file1 file2 ...',
            '#!/usr/bin/env -S calibre-debug -e -- --',
        )
    )
    parser.add_option('-c', '--command', help=_('Run Python code.'))
    parser.add_option('-e', '--exec-file', help=_('Run the Python code in file.'))
    parser.add_option(
        '-f',
        '--subset-font',
        action='store_true',
        default=False,
        help=_('Subset the specified font. Use -- after this option to pass option to the font subsetting program.'),
    )
    parser.add_option('-d', '--debug-device-driver', default=False, action='store_true', help=_('Debug device detection'))
    parser.add_option(
        '-g',
        '--gui',
        default=False,
        action='store_true',
        help=_(
            'Run the GUI with debugging enabled. Debug output is '
            'printed to stdout and stderr. To pass command line'
            ' arguments use -- followed by the arguments, for example:'
            ' calibre-debug -g -- /path/to/ebook'
        ),
    )
    parser.add_option(
        '--gui-debug',
        default=None,
        help=_('Run the GUI with a debug console, logging to the specified path. For internal use only, use the -g option to run the GUI in debug mode'),
    )
    parser.add_option('--run-without-debug', default=False, action='store_true', help=_("Don't run with the DEBUG flag set"))
    parser.add_option(
        '-w',
        '--viewer',
        default=False,
        action='store_true',
        help=_('Run the E-book viewer in debug mode. As with -g use -- to pass command line arguments.'),
    )
    parser.add_option(
        '--paths',
        default=False,
        action='store_true',
        help=_('Output the paths necessary to setup the calibre environment'),
    )
    parser.add_option(
        '--add-simple-plugin',
        default=None,
        help=_('Add a simple plugin (i.e. a plugin that consists of only a .py file), by specifying the path to the py file containing the plugin code.'),
    )
    parser.add_option(
        '-m',
        '--inspect-mobi',
        action='store_true',
        default=False,
        help=_('Inspect the MOBI file(s) at the specified path(s)'),
    )
    parser.add_option(
        '-t',
        '--edit-book',
        action='store_true',
        help=_('Launch the calibre "Edit book" tool in debug mode. As with -g use -- to pass command line arguments.'),
    )
    parser.add_option(
        '-x',
        '--explode-book',
        default=False,
        action='store_true',
        help=_(
            'Explode the book into the specified folder.\nUsage: '
            '-x file.epub output_dir\n'
            'Unpacks the book into the specified folder for editing. The files '
            'depend on the input format. For EPUB, AZW3 and HTMLZ files, these are HTML '
            'files and metadata, which you can edit using standard HTML editing tools. '
            'For DOCX files, edit the WordprocessingML in word/document.xml.'
            ' Use an empty folder, as when imploding, all files in the folder are'
            ' included in the book, even ones the book does not reference.'
        ),
    )
    parser.add_option(
        '-i',
        '--implode-book',
        default=False,
        action='store_true',
        help=_(
            'Implode a previously exploded book.\nUsage: -i output_dir file.epub\n'
            'Imports the book from the files in output_dir which must have'
            ' been created by a previous call to --explode-book. Be sure to'
            ' specify the same file type as was used when exploding. Note that'
            ' all files in output_dir are included in the book.'
        ),
    )
    parser.add_option(
        '--export-all-calibre-data',
        default=False,
        action='store_true',
        help=_(
            'Export all calibre data (books/settings/plugins). Normally, you will'
            ' be asked for the export folder and the libraries to export. You can also specify them'
            ' as command line arguments to skip the questions.'
            ' Use absolute paths for the export folder and libraries.'
            ' The special keyword "all" can be used to export all libraries. Examples:\n\n'
            '  calibre-debug --export-all-calibre-data  # for interactive use\n'
            '  calibre-debug --export-all-calibre-data /path/to/empty/export/folder /path/to/library/folder1 /path/to/library2\n'
            '  calibre-debug --export-all-calibre-data /export/folder all  # export all known libraries'
        ),
    )
    parser.add_option('--import-calibre-data', default=False, action='store_true', help=_('Import previously exported calibre data'))
    parser.add_option(
        '--verify-calibre-data',
        default=None,
        metavar='FOLDER',
        help=_(
            'Verify every file in a folder exported by calibre, without restoring it.'
            ' Checks archive parts and file checksums. Returns a nonzero exit status on error'
        ),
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
    parser.add_option('--test-build', help=_('Test binary modules in build'), action='store_true', default=False)
    parser.add_option(
        '-r',
        '--run-plugin',
        help=_(
            'Run a plugin that provides a command line interface. For example:\n'
            'calibre-debug -r "Plugin name" -- file1 --option1\n'
            'Everything after the -- will be passed to the plugin as arguments.'
        ),
    )
    parser.add_option(
        '-t',
        '--run-test',
        help=_(
            'Run the named test(s). Use the special value "all" to run all tests.'
            ' If the test name starts with a period it is assumed to be a module name.'
            ' If the test name starts with @ it is assumed to be a category name.'
        ),
    )
    parser.add_option(
        '--diff',
        action='store_true',
        default=False,
        help=_('Run the calibre diff tool. For example:\ncalibre-debug --diff file1 file2'),
    )
    parser.add_option(
        '--default-programs',
        default=None,
        choices=['register', 'unregister'],
        help=_('(Un)register calibre from Windows Default Programs.') + ' --default-programs=(register|unregister)',
    )
    parser.add_option(
        '--kepubify',
        default=False,
        action='store_true',
        help=_(
            'Convert the specified EPUB file to KEPUB without doing a full conversion. This is what the Kobo driver does when sending files to the device.'
            ' The output is saved next to the input, for example, book.epub is converted to book.kepub.epub. An existing output file is replaced.'
        ),
    )
    parser.add_option(
        '--un-kepubify',
        default=False,
        action='store_true',
        help=_(
            'Convert the specified KEPUB file to EPUB without doing a full conversion. This is what the Kobo driver does when importing files from the device.'
            ' The output is saved next to the input, for example, book.kepub.epub is converted to book.epub. An existing output file is replaced.'
        ),
    )
    parser.add_option(
        '--clear-caches',
        default=False,
        action='store_true',
        help=_(
            'Clear the calibre cache folder and delete the downloaded Camoucat browser and browserforge data, if any.'
            ' A Camoucat browser provided by the system is never deleted.'
        ),
    )
    return parser


def clear_caches() -> int:
    import shutil

    from calibre.constants import existing_cache_dir

    # Not the live version of download_deps, see live_module(), as loading that
    # means reading, and so creating, the cache folder being cleared here,
    # possibly by the uninstaller. Only where things are installed is needed,
    # which the live version cannot usefully change.
    from calibre.web.automate.download_deps import BrowserforgeData, camoucat_installer, system_camoucat

    failures: list[str] = []

    def on_error(func: object, path: str, exc: BaseException) -> None:
        failures.append(f'{path}: {exc}')

    # Dont use cache_dir() as it creates the folder, which is undesirable when
    # called from the uninstaller for a user that has never run calibre
    if cdir := existing_cache_dir():
        # Remove the contents rather than the folder itself as the cache folder
        # may be a symlink or a location chosen via CALIBRE_CACHE_DIRECTORY
        for x in os.listdir(cdir):
            path = os.path.join(cdir, x)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, onexc=on_error)
            else:
                try:
                    os.remove(path)
                except OSError as e:
                    on_error(os.remove, path, e)
        print('Cleared the cache folder:', cdir)

    def is_inside(path: str, parent: str) -> bool:
        path, parent = os.path.realpath(path), os.path.realpath(parent)
        return path == parent or path.startswith(parent + os.sep)

    def contains_system_camoucat(idir: str) -> bool:
        try:
            sc = system_camoucat()
        except Exception as e:
            # Without knowing where the system camoucat is, it is not safe to
            # delete anything that might be it
            failures.append(f'Failed to read the system Camoucat specification with error: {e}')
            return True
        return sc is not None and (is_inside(sc.binary, idir) or is_inside(sc.resource_dir, idir))

    # The data files for browserforge 1 and 2 are installed in different places
    browserforge_installers = (BrowserforgeData(bundled=False), BrowserforgeData(bundled=True))
    for installer, desc in ((camoucat_installer, 'Camoucat browser'),) + tuple((x, 'browserforge data') for x in browserforge_installers):
        idir = installer.install_dir
        if installer is camoucat_installer and contains_system_camoucat(idir):
            print(f'Not deleting {idir} as it may contain the system Camoucat browser')
            continue
        if os.path.lexists(idir):
            shutil.rmtree(idir, onexc=on_error)
            print(f'Deleted the downloaded {desc}:', idir)
    if failures:
        print('Failed to delete some files:', file=sys.stderr)
        for x in failures:
            print(x, file=sys.stderr)
        return 1
    return 0


def debug_device_driver() -> None:
    from calibre.devices import debug

    debug(ioreg_to_tmp=True, buf=sys.stdout)
    if iswindows:  # no2to3
        input('Press Enter to continue...')  # no2to3


def add_simple_plugin(path_to_plugin: str) -> None:
    import shutil
    import tempfile
    import zipfile

    tdir = tempfile.mkdtemp()
    with open(os.path.join(tdir, 'custom_plugin.py'), 'wb') as w:
        with open(path_to_plugin, 'rb') as r:
            w.write(r.read())
    odir = os.getcwd()
    os.chdir(tdir)
    zf = zipfile.ZipFile('plugin.zip', 'w')
    zf.write('custom_plugin.py')
    zf.close()
    from calibre.customize.ui import main

    main(['calibre-customize', '-a', 'plugin.zip'])
    os.chdir(odir)
    shutil.rmtree(tdir)


def print_basic_debug_info(out: IO[str] | None = None) -> None:
    if out is None:
        out = sys.stdout
    pr = functools.partial(prints, file=out)
    import platform

    from calibre.constants import __appname__, get_version, isfrozen, ismacos, isportable
    from calibre.utils.localization import set_translators

    pr(__appname__, get_version(), 'Portable' if isportable else '', 'embedded-python:', isfrozen)
    pr(platform.platform(), platform.system(), platform.architecture())
    pr(platform.system_alias(platform.system(), platform.release(), platform.version()))
    pr('Python', platform.python_version())
    try:
        if iswindows:
            pr('Windows:', platform.win32_ver())
        elif ismacos:
            pr('OSX:', platform.mac_ver())
        else:
            r = platform.freedesktop_os_release()
            pr('Linux:', r.get('PRETTY_NAME', r.get('ID', _('Unknown'))))
    except Exception:
        pass
    pr('Interface language:', str(set_translators.lang))
    pr('EXE path:', sys.executable)
    from calibre.customize.ui import has_external_plugins, ignored_plugins, initialized_plugins

    if has_external_plugins():
        from calibre.customize import PluginInstallationType

        names = (f'{p.name} {p.version}' for p in initialized_plugins() if getattr(p, 'installation_type', None) is not PluginInstallationType.BUILTIN)
        pr('Successfully initialized third party plugins:', ' && '.join(names))
    if ip := ignored_plugins():
        pr('Ignored third party plugins:', ' && '.join(ip))


def run_debug_gui(logpath: str) -> None:
    import time

    time.sleep(3)  # Give previous GUI time to shutdown fully and release locks
    from calibre.constants import __appname__

    prints(__appname__, _('Debug log'))
    print_basic_debug_info()
    from calibre.gui_launch import calibre

    calibre(['__CALIBRE_GUI_DEBUG__', logpath])


def load_user_plugins() -> ModuleType:
    # Load all user defined plugins so the script can import from the
    # calibre_plugins namespace
    import calibre.customize.ui as dummy

    return dummy


def run_script(path: str, args: list[str]) -> None:
    load_user_plugins()
    sys.argv = [path] + args
    ef = os.path.abspath(path)
    if '/src/calibre/' not in ef.replace(os.pathsep, '/'):
        base = os.path.dirname(ef)
        sys.path.insert(0, base)
    g = globals()
    g['__name__'] = '__main__'
    g['__file__'] = ef
    exec_path(ef, g)


def inspect_mobi(path: str) -> None:
    from calibre.ebooks.mobi.debug.main import inspect_mobi

    prints('Inspecting:', path)
    inspect_mobi(path)
    print()


def main(args: list[str] = sys.argv) -> int:
    from calibre.constants import debug

    opts, args = option_parser().parse_args(args)
    if not opts.run_without_debug:
        debug()
    if opts.gui:
        from calibre.gui_launch import calibre

        calibre(['calibre'] + args[1:])
    elif opts.gui_debug is not None:
        run_debug_gui(opts.gui_debug)
    elif opts.viewer:
        from calibre.gui_launch import ebook_viewer

        ebook_viewer(['ebook-viewer'] + args[1:])
    elif opts.command:
        sys.argv = args
        exec(opts.command)
    elif opts.debug_device_driver:
        debug_device_driver()
    elif opts.add_simple_plugin is not None:
        add_simple_plugin(opts.add_simple_plugin)
    elif opts.paths:
        prints('CALIBRE_RESOURCES_PATH=' + getattr(sys, 'resources_location'))
        prints('CALIBRE_EXTENSIONS_PATH=' + getattr(sys, 'extensions_location'))
        prints('CALIBRE_PYTHON_PATH=' + os.pathsep.join(sys.path))
    elif opts.inspect_mobi:
        for path in args[1:]:
            inspect_mobi(path)
    elif opts.edit_book:
        from calibre.gui_launch import ebook_edit

        ebook_edit(['ebook-edit'] + args[1:])
    elif opts.explode_book or opts.implode_book:
        from calibre.ebooks.tweak import explode, implode

        try:
            a1, a2 = args[1:]
        except Exception:
            raise SystemExit('Must provide exactly two arguments')
        f = explode if opts.explode_book else implode
        f(a1, a2)
    elif opts.test_build:
        from calibre.test_build import test, test_multiprocessing

        test_multiprocessing()
        test()
    elif opts.shutdown_running_calibre:
        from calibre.gui2.main import shutdown_other

        shutdown_other()
    elif opts.subset_font:
        from calibre.utils.fonts.sfnt.subset import main

        main(['subset-font'] + args[1:])
    elif opts.exec_file:
        if opts.exec_file == '--':
            run_script(args[1], args[2:])
        else:
            run_script(opts.exec_file, args[1:])
    elif opts.run_plugin:
        from calibre.customize.ui import find_plugin

        plugin = find_plugin(opts.run_plugin)
        if plugin is None:
            prints(_('No plugin named %s found') % opts.run_plugin)
            raise SystemExit(1)
        plugin.cli_main([plugin.name] + args[1:])
    elif opts.run_test:
        debug(False)
        from calibre.utils.run_tests import run_test

        run_test(opts.run_test)
    elif opts.diff:
        from calibre.gui2.tweak_book.diff.main import main

        main(['calibre-diff'] + args[1:])
    elif opts.default_programs:
        if not iswindows:
            raise SystemExit('Can only be run on Microsoft Windows')
        if opts.default_programs == 'register':
            from calibre.utils.winreg.default_programs import register as func
        else:
            from calibre.utils.winreg.default_programs import unregister as func
        print('Running', func.__name__, '...')
        func()
    elif opts.export_all_calibre_data:
        args = args[1:]
        from calibre.utils.exim import run_exporter

        run_exporter(args=args, check_known_libraries=False)
    elif opts.verify_calibre_data is not None:
        from calibre.utils.exim import run_verifier

        if len(args) != 1:
            raise SystemExit(_('Specify only the exported data folder with --verify-calibre-data'))
        if not opts.verify_calibre_data.strip():
            raise SystemExit(_('The exported data folder must not be empty'))
        return run_verifier(opts.verify_calibre_data)
    elif opts.import_calibre_data:
        from calibre.utils.exim import run_importer

        run_importer()
    elif opts.clear_caches:
        return clear_caches()
    elif opts.kepubify:
        from calibre.ebooks.oeb.polish.kepubify import kepubify_main

        kepubify_main(args)
    elif opts.un_kepubify:
        from calibre.ebooks.oeb.polish.kepubify import unkepubify_main

        unkepubify_main(args)
    elif len(args) >= 2 and args[1].rpartition('.')[-1] in {'py', 'recipe'}:
        run_script(args[1], args[2:])
    elif len(args) >= 2 and args[1].rpartition('.')[-1] in {'mobi', 'azw', 'azw3', 'docx', 'odt'}:
        for path in args[1:]:
            ext = path.rpartition('.')[-1]
            if ext in {'docx', 'odt'}:
                from calibre.ebooks.docx.dump import dump

                dump(path)
            elif ext in {'mobi', 'azw', 'azw3'}:
                inspect_mobi(path)
            else:
                print(f'Cannot dump unknown filetype: {path}')
    elif len(args) >= 2 and os.path.exists(os.path.join(args[1], '__main__.py')):
        sys.path.insert(0, args[1])
        run_script(os.path.join(args[1], '__main__.py'), args[2:])
    else:
        load_user_plugins()
        from calibre import ipython

        ipython()

    return 0


if __name__ == '__main__':
    sys.exit(main())
