#!/usr/bin/env python
# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import ast
import json
import os
import re
import shutil
import subprocess
import sys

from bypy.constants import LIBDIR, PREFIX, PYTHON, build_dir, islinux, ismacos, worker_env
from bypy.constants import SRC as CALIBRE_DIR
from bypy.utils import run_shell

dlls = [
    'Core',
    'Concurrent',
    'Gui',
    'Network',
    # 'NetworkAuth',
    'PrintSupport',
    'WebChannel',
    # 'WebSockets',
    # 'WebView',
    'Positioning',
    'Sensors',
    'SpatialAudio',
    'Sql',
    'Svg',
    'TextToSpeech',
    'WebChannel',
    'WebEngineCore',
    'WebEngineWidgets',
    'Widgets',
    'Multimedia',
    'MultimediaWidgets',
    'OpenGL',
    'OpenGLWidgets',
    'Quick',
    'QuickWidgets',
    'Qml',
    'QmlMeta',
    'QmlModels',
    'QmlWorkerScript',
    'Xml',
    # 'XmlPatterns',
]

if islinux:
    dlls += ['XcbQpa', 'WaylandClient', 'DBus']
elif ismacos:
    dlls += ['DBus']

QT_MAJOR = 6
QT_DLLS = frozenset(
    f'Qt{QT_MAJOR}' + x for x in dlls
)

QT_PLUGINS = [
    'imageformats',
    'iconengines',
    'tls',
    'multimedia',
    'texttospeech',
    # 'mediaservice',
    'platforms',
    # 'playlistformats',
    'sqldrivers',
    # 'webview',
    # 'audio', 'printsupport', 'bearer', 'position',
]

if islinux:
    QT_PLUGINS += [
        'egldeviceintegrations',
        'platforminputcontexts',
        'platformthemes',
        'wayland-decoration-client',
        'wayland-graphics-integration-client',
        'wayland-shell-integration',
        'xcbglintegrations',
    ]
else:
    QT_PLUGINS.append('styles')

PYQT_MODULES = (
    'Qt',
    'QtCore',
    'QtGui',
    'QtNetwork',
    'QtMultimedia', 'QtMultimediaWidgets',
    'QtTextToSpeech',
    'QtPrintSupport',
    'QtSensors',
    'QtSvg',
    'QtWidgets',
    'QtOpenGL',
    'QtOpenGLWidgets',
    'QtWebEngine',
    'QtWebEngineCore',
    'QtWebEngineWidgets',
    'QtWebChannel',
)
del dlls


def read_cal_file(name):
    with open(os.path.join(CALIBRE_DIR, 'src', 'calibre', name), 'rb') as f:
        return f.read().decode('utf-8')


CLI_ENTRY_POINTS = frozenset({'calibre-debug', 'calibre-parallel', 'calibredb', 'ebook-convert', 'ebook-meta'})


def no_qt_build(args):
    return args.extra_program_data == 'no-qt'


def mark_cli_build(resources):
    # The marker travels with the bundle and also applies to spawned workers.
    with open(os.path.join(resources, 'cli-only'), 'w'):
        pass


def omit_qt_packages(python_dir):
    for entry in os.scandir(python_dir):
        if entry.is_dir() and is_qt_package(entry.name):
            shutil.rmtree(entry.path)


def is_qt_package(name):
    return name == 'qt' or name.lower().startswith('pyqt6')


def initialize_constants(cli_only=False):
    calibre_constants = {}
    src = read_cal_file('constants.py')
    nv = re.search(r'numeric_version\s+=\s+\((\d+), (\d+), (\d+)\)', src)
    assert nv is not None
    calibre_constants['version'
                      ] = '%s.%s.%s' % (nv.group(1), nv.group(2), nv.group(3))
    def get_str_assign(which):
        pat = r'__appname__\s+=\s+(u{0,1})[\'"]([^\'"]+)[\'"]'.replace('__appname__', which)
        m = re.search(pat, src)
        assert m is not None
        return m.group(2)

    calibre_constants['appname'] = get_str_assign('__appname__')
    calibre_constants['MAIN_APP_UID'] = get_str_assign('MAIN_APP_UID')
    calibre_constants['VIEWER_APP_UID'] = get_str_assign('VIEWER_APP_UID')
    calibre_constants['EDITOR_APP_UID'] = get_str_assign('EDITOR_APP_UID')
    ep_match = re.compile(r'entry_points = (\{.*?\})',
                          re.DOTALL).search(read_cal_file('linux.py'))
    assert ep_match is not None
    epsrc = ep_match.group(1)
    epsrc = epsrc.replace('__appname__ +', repr(calibre_constants['appname']))
    try:
        entry_points = ast.literal_eval(epsrc)
    except Exception as e:
        raise ValueError(f'could not evaluate {epsrc}') from e

    def e2b(ep):
        m = re.search(r'\s*(.*?)\s*=', ep)
        assert m is not None
        return m.group(1).strip()

    def e2s(ep, base='src'):
        m = re.search(r'.*=\s*(.*?):', ep)
        assert m is not None
        return (base + os.path.sep + m.group(1).replace('.', '/') + '.py').strip()

    def e2m(ep):
        m = re.search(r'.*=\s*(.*?)\s*:', ep)
        assert m is not None
        return m.group(1).strip()

    def e2f(ep):
        return ep[ep.rindex(':') + 1:].strip()

    calibre_constants['basenames'] = basenames = {}
    calibre_constants['functions'] = functions = {}
    calibre_constants['modules'] = modules = {}
    calibre_constants['scripts'] = scripts = {}
    for x in ('console', 'gui'):
        y = x + '_scripts'
        eps = entry_points[y]
        if cli_only:
            eps = [ep for ep in eps if x == 'console' and e2b(ep) in CLI_ENTRY_POINTS]
        basenames[x] = list(map(e2b, eps))
        functions[x] = list(map(e2f, eps))
        modules[x] = list(map(e2m, eps))
        scripts[x] = list(map(e2s, eps))

    src = read_cal_file('ebooks/__init__.py')
    be_match = re.search(
        r'^BOOK_EXTENSIONS\s*=\s*(\[.+?\])', src, flags=re.DOTALL | re.MULTILINE
    )
    assert be_match is not None
    be = be_match.group(1)
    calibre_constants['book_extensions'] = ast.literal_eval(be)
    return calibre_constants


def worker_environ(**extra_env):
    env = os.environ.copy()
    env.update(worker_env)
    env.update(extra_env)
    env['SW'] = PREFIX
    env['LD_LIBRARY_PATH'] = LIBDIR
    env['SIP_BIN'] = os.path.join(PREFIX, 'bin', 'sip')
    env['QMAKE'] = os.path.join(PREFIX, 'qt', 'bin', 'qmake')
    return env


def run(*args, **extra_env):
    return subprocess.call(list(args), env=worker_environ(**extra_env), cwd=CALIBRE_DIR)


def copy_langtool_resources(dest):
    '''
    Copy the data files langtool needs at runtime (rules, the precompiled
    .ltrt rule tables and the package manifest) into dest, using the freezing
    support in langtool. The files must be real files, not frozen, as the rule
    tables are memory mapped. Returns the list of copied files as paths
    relative to dest, which are also the paths relative to the langtool
    package directory. At runtime, LANGTOOL_RESOURCE_DIR is set to point to
    dest by site.py.
    '''
    script = 'import json, sys; from langtool.freeze import copy_resources; json.dump(copy_resources(sys.argv[-1]), sys.stdout)'
    try:
        raw = subprocess.check_output([PYTHON, '-c', script, dest], env=worker_environ(), cwd=CALIBRE_DIR)
    except subprocess.CalledProcessError as err:
        raise SystemExit(f'Copying langtool resources to {dest} failed with return code: {err.returncode}')
    copied = json.loads(raw)
    if not any(x.endswith('.ltrt') for x in copied):
        raise SystemExit(f'No precompiled langtool rule tables found, copied files: {copied}')
    return copied


def remove_langtool_resources(package_dir, copied):
    ' Remove the langtool data files copied by copy_langtool_resources() from the langtool package in package_dir so they are not frozen '
    for top in {x.split('/')[0] for x in copied}:
        path = os.path.join(package_dir, top)
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)


def build_c_extensions(ext_dir, args):
    bdir = os.path.join(build_dir(), 'calibre-extension-objects')
    cmd = [
        PYTHON, 'setup.py', 'build',
        '--output-dir', ext_dir, '--build-dir', bdir,
    ]
    if args.build_only:
        cmd.extend(('--only', args.build_only))
    if no_qt_build(args):
        cmd.append('--no-qt')
    rc = run(*cmd, COMPILER_CWD=bdir)
    if rc != 0:
        print('Building of calibre C extensions failed, returncode:', rc, 'Failing cmd:', cmd, file=sys.stderr)
        os.chdir(CALIBRE_DIR)
        run_shell()
        raise SystemExit('Building of calibre C extensions failed')
    return ext_dir


def run_tests(path_to_calibre_debug, cwd_on_failure, cli_only=False):
    if cli_only:
        ret = run(PYTHON, os.path.join(CALIBRE_DIR, 'bypy', 'cli_smoke.py'), path_to_calibre_debug)
    else:
        ret = run(path_to_calibre_debug, '--test-build')
    if ret != 0:
        os.chdir(cwd_on_failure)
        print(
            'running calibre build tests failed with return code:', ret, 'and exe:', path_to_calibre_debug, file=sys.stderr)
        run_shell()
        raise SystemExit('running calibre build tests failed')


if __name__ == 'program':
    calibre_constants = initialize_constants()
