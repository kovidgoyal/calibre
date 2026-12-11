#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from calibre.constants import isfrozen, ismacos, iswindows
from calibre.ptempfile import PersistentTemporaryFile, base_dir
from calibre.utils.config import prefs
from calibre.utils.serialize import msgpack_dumps
from polyglot.binary import as_hex_unicode
from polyglot.builtins import environ_item

if TYPE_CHECKING:
    from collections.abc import Sequence

if iswindows:
    try:
        windows_null_file = open(os.devnull, 'wb')  # ruff: ignore[open-file-without-context-manager]
    except Exception:
        raise RuntimeError(
            'NUL file missing in windows. This indicates a'
            ' corrupted windows. You should contact Microsoft'
            ' for assistance and/or follow the steps described here: https://bytes.com/topic/net/answers/264804-compile-error-null-device-missing'
        )


def renice(niceness: int) -> None:
    try:
        os.nice(niceness)
    except Exception:
        pass


def macos_viewer_bundle_path() -> str:
    base = os.path.dirname(getattr(sys, 'executables_location'))
    return os.path.join(base, 'ebook-viewer.app/Contents/MacOS/')


def macos_edit_book_bundle_path() -> str:
    base = os.path.dirname(getattr(sys, 'executables_location'))
    return os.path.join(base, 'ebook-viewer.app/Contents/ebook-edit.app/Contents/MacOS/')


def macos_headless_bundle_path() -> str:
    base = os.path.dirname(getattr(sys, 'executables_location'))
    return os.path.join(base, 'ebook-viewer.app/Contents/ebook-edit.app/Contents/headless.app/Contents/MacOS/')


def exe_path(exe_name: str) -> str | list[str]:
    if hasattr(sys, 'running_from_setup'):
        return [sys.executable, os.path.join(sys.setup_dir, 'run-calibre-worker.py')]
    if getattr(sys, 'run_local', False):
        return [sys.executable, getattr(sys, 'run_local'), exe_name]
    e = exe_name
    if iswindows:
        return os.path.join(os.path.dirname(sys.executable), e + '.exe' if isfrozen else f'Scripts\\{e}.exe')
    if ismacos:
        return os.path.join(getattr(sys, 'executables_location'), e)

    if isfrozen:
        return os.path.join(getattr(sys, 'executables_location'), e)

    if hasattr(sys, 'executables_location'):
        c = os.path.join(getattr(sys, 'executables_location'), e)
        if os.access(c, os.X_OK):
            return c
    return e


def headless_exe_path(exe_name: str = 'calibre-parallel') -> str | list[str]:
    if ismacos and not hasattr(sys, 'running_from_setup'):
        return os.path.join(macos_headless_bundle_path(), exe_name)
    return exe_path(exe_name)


def windows_creationflags_for_worker_process(priority: str = 'normal') -> int:
    return {
        'high': subprocess.HIGH_PRIORITY_CLASS,
        'normal': subprocess.NORMAL_PRIORITY_CLASS,
        'low': subprocess.IDLE_PRIORITY_CLASS,
    }[priority] | subprocess.DETACHED_PROCESS


class Worker:
    """
    Platform independent object for launching child processes. All processes
    have the environment variable :envvar:`CALIBRE_WORKER` set.

    Useful attributes: ``is_alive``, ``returncode``, ``pid``
    Useful methods: ``kill``

    To launch child simply call the Worker object. By default, the child's
    output is redirected to an on disk file, the path to which is returned by
    the call.
    """

    exe_name = 'calibre-parallel'

    @property
    def executable(self) -> str | list[str]:
        return headless_exe_path(self.exe_name)

    @property
    def gui_executable(self) -> str | list[str]:
        if ismacos and not hasattr(sys, 'running_from_setup'):
            if self.job_name == 'ebook-viewer':
                return os.path.join(macos_viewer_bundle_path(), self.exe_name)
            if self.job_name == 'ebook-edit':
                return os.path.join(macos_edit_book_bundle_path(), self.exe_name)

            return os.path.join(getattr(sys, 'executables_location'), self.exe_name)

        return self.executable

    @property
    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        env['CALIBRE_WORKER'] = environ_item('1')
        td = as_hex_unicode(msgpack_dumps(base_dir()))
        env['CALIBRE_WORKER_TEMP_DIR'] = environ_item(td)
        env.update(self._env)
        return env

    @property
    def is_alive(self) -> bool:
        return hasattr(self, 'child') and self.child.poll() is None

    @property
    def returncode(self) -> int | None:
        if not hasattr(self, 'child'):
            return None
        self.child.poll()
        return self.child.returncode

    @property
    def pid(self) -> int | None:
        if not hasattr(self, 'child'):
            return None
        return getattr(self.child, 'pid', None)

    def close_log_file(self) -> None:
        try:
            self._file.close()
        except Exception:
            pass

    def kill(self) -> None:
        self.close_log_file()
        try:
            if self.is_alive:
                if iswindows:
                    return self.child.kill()
                try:
                    self.child.terminate()
                    st = time.time()
                    while self.is_alive and time.time() - st < 2:
                        time.sleep(0.2)
                finally:
                    if self.is_alive:
                        self.child.kill()
        except Exception:
            pass

    def __init__(self, env: dict[str, str] | None = None, gui: bool = False, job_name: str | None = None) -> None:
        self.gui = gui
        self.job_name = job_name
        self._env = (env or {}).copy()

    def __call__(self, redirect_output: bool = True, cwd: str | None = None, priority: str | None = None, pass_fds: Sequence[int] = ()) -> str | None:
        """
        If redirect_output is True, output from the child is redirected
        to a file on disk and this method returns the path to that file.
        """
        exe = self.gui_executable if self.gui else self.executable
        env = self.env
        try:
            origwd = cwd or os.path.abspath(os.getcwd())
        except OSError:
            # cwd no longer exists
            origwd = cwd or os.path.expanduser('~')
        env['ORIGWD'] = environ_item(as_hex_unicode(msgpack_dumps(origwd)))
        _cwd = cwd
        if priority is None:
            priority = prefs['worker_process_priority']
        cmd = [exe] if isinstance(exe, (str, bytes)) else exe
        args = {
            'env': env,
            'cwd': _cwd,
        }
        if iswindows:
            args['creationflags'] = windows_creationflags_for_worker_process(priority)
        else:
            niceness = {
                'normal': 0,
                'low': 10,
                'high': 20,
            }[priority]
            args['env']['CALIBRE_WORKER_NICENESS'] = str(niceness)
        ret = None
        if redirect_output:
            self._file = PersistentTemporaryFile('_worker_redirect.log')
            args['stdout'] = self._file._fd
            args['stderr'] = subprocess.STDOUT
            if iswindows:
                args['stdin'] = subprocess.PIPE
            ret = self._file.name

        if iswindows and 'stdin' not in args:
            # On windows when using the pythonw interpreter,
            # stdout, stderr and stdin may not be valid
            args['stdin'] = subprocess.PIPE
            args['stdout'] = windows_null_file
            args['stderr'] = subprocess.STDOUT

        args['close_fds'] = True
        try:
            if pass_fds:
                if iswindows:
                    for fd in pass_fds:
                        os.set_handle_inheritable(fd, True)
                    args['startupinfo'] = subprocess.STARTUPINFO(lpAttributeList={'handle_list': pass_fds})
                else:
                    args['pass_fds'] = pass_fds
            self.child = subprocess.Popen(cmd, **args)  # type: ignore
        finally:
            if iswindows and pass_fds:
                for fd in pass_fds:
                    os.set_handle_inheritable(fd, False)
        if 'stdin' in args:
            assert self.child.stdin is not None
            self.child.stdin.close()

        self.log_path = ret
        return ret
