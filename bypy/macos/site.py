import builtins
import os
import sys

import _sitebuiltins

USER_SITE = None


def nuke_stdout():
    # Redirect stdout, stdin and stderr to /dev/null
    from calibre_extensions.speedup import detach
    detach(os.devnull)


def setup_langtool():
    # The langtool data files, including the precompiled rule tables, are
    # placed in resources/langtool by the freeze scripts, as they must be real
    # files, not frozen
    os.environ['LANGTOOL_RESOURCE_DIR'] = os.path.join(sys.resources_location, 'langtool')


def setup_browserforge():
    # The browserforge data files are placed in resources/browserforge by the
    # freeze scripts, as they are not python modules
    os.environ['BROWSERFORGE_DATA'] = os.path.join(sys.resources_location, 'browserforge')


def set_helper():
    builtins.help = _sitebuiltins._Helper()


def set_quit():
    eof = 'Ctrl-D (i.e. EOF)'
    builtins.quit = _sitebuiltins.Quitter('quit', eof)
    builtins.exit = _sitebuiltins.Quitter('exit', eof)


def exit_code(ret: object) -> int:
    # Entry points may return None or arbitrary non-numeric objects, only
    # integers (including bools) are meaningful as process exit codes
    if isinstance(ret, int):
        return int(ret)
    return 0


def main():
    sys.argv[0] = sys.calibre_basename
    setup_langtool()
    setup_browserforge()
    set_helper()
    set_quit()
    mod = __import__(sys.calibre_module, fromlist=[1])
    func = getattr(mod, sys.calibre_function)
    if sys.gui_app and not (
        sys.stdout.isatty() or sys.stderr.isatty() or sys.stdin.isatty()
    ):
        # this has to be done after calibre is imported and therefore
        # calibre_extensions is available.
        nuke_stdout()
    return func()


if __name__ == '__main__':
    sys.exit(exit_code(main()))
