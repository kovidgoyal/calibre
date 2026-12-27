#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import asyncio
import contextlib
import functools
import http.server
import io
import itertools
import json
import math
import os
import random
import shutil
import socketserver
import struct
import tempfile
import threading
import time
import types
import unittest
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from calibre.constants import cache_dir, ismacos, iswindows
from calibre.web.automate import camoucat, download_deps
from calibre.web.automate.download_deps import (
    VERSION_LOCK_SUFFIX,
    Install,
    VersionLock,
    camoucat_install,
    camoucat_installer,
    camoucat_resource_dir,
    system_camoucat,
)
from calibre.web.automate.test_download_deps import installed_download_deps

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping

TEST_PAGE = '''<!DOCTYPE html><html><head><title>Test Page</title></head><body>
<h1 id="title">Hello</h1>
<div id="container"><p class="para">one</p><p class="para">two</p></div>
<img id="pic" src="pic.svg" alt="a picture">
<script>setTimeout(() => {
    const d = document.createElement('div');
    d.id = 'late'; d.textContent = 'appeared';
    document.body.appendChild(d);
}, 300);</script>
</body></html>'''

CLICK_PAGE = '''<!DOCTYPE html><html><head><title>Click Test</title><style>
body { margin: 0; height: 4000px; }
#btn { position: absolute; left: 40px; top: 30px; width: 120px; height: 40px; }
#far { position: absolute; left: 60px; top: 3000px; }
#hidden { display: none; }
</style></head><body>
<button id="btn">Press me</button>
<a href="#x" id="far">far away</a>
<span id="hidden">invisible</span>
</body></html>'''

# Installed by the tests rather than by the page itself, because scripts in the
# page run in a different JavaScript world from the one evaluate() uses
RECORDER_JS = '''() => {
    window.__moves = [];
    window.__events = [];
    window.__reset = () => { window.__moves = []; window.__events = []; };
    document.addEventListener('mousemove', (e) => window.__moves.push([e.clientX, e.clientY]), true);
    for (const type of ['mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu'])
        document.addEventListener(type, (e) => window.__events.push({
            type: e.type, target: e.target.id, x: e.clientX, y: e.clientY, at: performance.now(),
            button: e.button, buttons: e.buttons, detail: e.detail,
            alt: e.altKey, ctrl: e.ctrlKey, shift: e.shiftKey, meta: e.metaKey}), true);
}'''

RECT_JS = '''(id) => {
    const r = document.getElementById(id).getBoundingClientRect();
    return {left: r.left, top: r.top, right: r.right, bottom: r.bottom};
}'''

TYPE_PAGE = '''<!DOCTYPE html><html><head><title>Type Test</title></head><body>
<form id="form" action="second.html">
<input id="text" name="q" value="old">
<button id="go" type="submit">go</button>
</form>
<textarea id="area"></textarea>
<div id="rich" contenteditable="true">old text</div>
<input id="ro" value="fixed" readonly>
</body></html>'''

KEY_RECORDER_JS = '''() => {
    window.__keys = [];
    window.__inputs = [];
    window.__submitted = false;
    window.__reset = () => { window.__keys = []; window.__inputs = []; window.__submitted = false; };
    for (const type of ['keydown', 'keyup', 'keypress'])
        document.addEventListener(type, (e) => window.__keys.push({
            type: e.type, key: e.key, code: e.code, keyCode: e.keyCode, location: e.location,
            repeat: e.repeat, at: performance.now(), target: e.target.id,
            alt: e.altKey, ctrl: e.ctrlKey, shift: e.shiftKey, meta: e.metaKey}), true);
    document.addEventListener('input', (e) => window.__inputs.push({
        data: e.data ?? null, inputType: e.inputType || '', at: performance.now()}), true);
    document.getElementById('form').addEventListener('submit', (e) => {
        e.preventDefault(); window.__submitted = true; });
}'''

TEST_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="red"/></svg>'

# The image is served by a route the test holds open, so the DOM of this page
# is ready long before the page has finished loading, see Server.stall
STALL_TIMEOUT = 120  # seconds before a held open stall.svg request gives up, so a broken test cannot wedge the server thread forever
STALL_PAGE = '''<!DOCTYPE html><html><head><title>Stall</title></head><body>
<h1 id="parsed">parsed</h1>
<img id="stalled" src="stall.svg">
</body></html>'''

# How fast the browser shared by the tests types, in words per minute. Well
# above what a hand manages, but far enough below the floor a keystroke gap is
# clamped to, MIN_KEY_INTERVAL, that the gaps are still visibly uneven. What
# the default speed produces is checked by the tests of human_typing_plan(),
# which need no browser.
TEST_TYPING_WPM = 240.0
# The longest a cursor movement made by the shared browser may take, in
# seconds. Same idea: shorter than a hand takes, but long enough that the
# movement is still a path of its own rather than a jump.
TEST_MAX_MOVE_TIME = 0.3
# Which chord selects everything in a field depends on the machine the browser
# runs on, see camoucat.SELECT_ALL_CHORD, and so both the key events a page
# sees when one is pressed and, since ctrl+a moves the caret to the start of
# the line on macOS instead of selecting, what pressing it actually does
SELECT_ALL_MODIFIERS, SELECT_ALL_KEY = camoucat.parse_chord(camoucat.SELECT_ALL_CHORD)
# The property of a key event that says that chord's modifier is held down
SELECT_ALL_FLAG = {'Control': 'ctrl', 'Meta': 'meta'}[SELECT_ALL_MODIFIERS[-1]]


def installed_camoucat() -> Install | None:
    """The camoucat install, but only if it is already present, so that running
    the test suite never downloads hundreds of megabytes."""
    try:
        if system_camoucat() is not None:
            return camoucat_install()
        metadata_path = camoucat_installer.metadata_path
        with open(metadata_path, 'rb') as f:
            version = json.loads(f.read())['version']
        if not camoucat_installer.is_installed(version):
            return None
        binary = camoucat_installer.payload_path(camoucat_installer.version_dir(version))
    except Exception:
        return None
    return Install(binary, version)


def install_lock_is_free(version_dir: str) -> bool:
    """Whether nothing holds a VersionLock on the camoucat install in
    version_dir. Unlike remove_version_if_unused() does not delete anything."""
    import fcntl

    with open(version_dir + VERSION_LOCK_SUFFIX, 'rb') as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def browser_worker_main(install_data: list[str]) -> None:
    """Run a browser in a worker process until killed, for test_browser_exits_with_worker()."""
    import sys

    async def main() -> None:
        browser = camoucat.Browser(headless=True, install=Install(*install_data))
        await browser.launch()
        if browser.process is None:
            raise RuntimeError('The browser was launched without a process')
        print('BROWSER_PID', browser.process.pid, flush=True)
        await asyncio.get_running_loop().run_in_executor(None, sys.stdin.read)
        await browser.close()

    asyncio.run(main())


class TestCamoucatConfig(unittest.TestCase):
    """Tests for generating the browser fingerprint. These never touch the network."""

    def test_cast_to_properties(self) -> None:
        config: dict = {}
        camoucat.cast_to_properties(
            config,
            camoucat.BROWSERFORGE_MAP,
            {
                'navigator': {
                    'userAgent': 'Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0',
                    'hardwareConcurrency': 8,
                    'vendor': 'ignored, not in the map',
                    'extraProperties': {'globalPrivacyControl': True, 'ignored': 1},
                },
                'screen': {'width': 1920, 'availLeft': -20, 'outerWidth': 1280, 'height': 0},
                'battery': {'charging': True},
                'unknownSection': {'x': 1},
            },
            '152',
        )
        self.assertEqual(config['navigator.hardwareConcurrency'], 8)
        self.assertEqual(config['navigator.globalPrivacyControl'], True)
        self.assertEqual(config['battery:charging'], True)
        self.assertEqual(config['screen.width'], 1920)
        self.assertEqual(config['window.outerWidth'], 1280)
        # Negative screen coordinates are impossible, they get clamped
        self.assertEqual(config['screen.availLeft'], 0)
        # Falsey values mean "not generated" and are skipped entirely
        self.assertNotIn('screen.height', config)
        # The browserforge Firefox version is replaced with the one we run
        self.assertEqual(config['navigator.userAgent'], 'Mozilla/5.0 (X11; Linux x86_64; rv:152.0) Gecko/20100101 Firefox/152.0')

    def test_screen_y(self) -> None:
        config: dict = {}
        camoucat.set_screen_y(config, {'screenX': 0})
        self.assertEqual((config['window.screenX'], config['window.screenY']), (0, 0))
        config = {}
        camoucat.set_screen_y(config, {'screenX': 25})
        self.assertEqual(config['window.screenY'], 25)
        config = {}
        camoucat.set_screen_y(config, {'screenX': 500, 'availHeight': 1000, 'outerHeight': 900})
        self.assertIn(config['window.screenY'], range(100))
        config = {'window.screenY': 7}
        camoucat.set_screen_y(config, {'screenX': 500})
        self.assertEqual(config['window.screenY'], 7)  # an explicit value is left alone

    def test_clamp_window_dimensions(self) -> None:
        config = {
            'screen.availWidth': 1000,
            'screen.availHeight': 800,
            'window.outerWidth': 1600,
            'window.outerHeight': 400,
            'window.innerWidth': 1600,
            'window.innerHeight': 900,
        }
        camoucat.clamp_window_dimensions(config)
        self.assertEqual(config['window.outerWidth'], 1000)  # cannot be wider than the screen
        self.assertEqual(config['window.outerHeight'], 400)  # already fits
        self.assertEqual(config['window.innerWidth'], 1000)  # cannot be wider than the window
        self.assertEqual(config['window.innerHeight'], 400)

    def test_fix_navigator_arch(self) -> None:
        for target_os, platform in (('windows', 'Win32'), ('macos', 'MacIntel'), ('linux', 'Linux x86_64')):
            config: dict = {}
            camoucat.fix_navigator_arch(config, target_os)
            self.assertEqual(config['navigator.platform'], platform)
            self.assertTrue(config['navigator.oscpu'])
        config = {'navigator.platform': 'custom'}
        camoucat.fix_navigator_arch(config, 'windows')
        self.assertEqual(config['navigator.platform'], 'custom')

    def test_config_environment(self) -> None:
        env = camoucat.config_environment({'navigator.userAgent': 'x'})
        self.assertEqual(json.loads(env['CAMOU_CONFIG_1']), {'navigator.userAgent': 'x'})
        chunk_size = 2047 if iswindows else 32767
        big = camoucat.config_environment({'fonts': ['a' * 100] * 2000})
        self.assertGreater(len(big), 1)
        joined = ''.join(big[f'CAMOU_CONFIG_{i + 1}'] for i in range(len(big)))
        self.assertEqual(len(json.loads(joined)['fonts']), 2000)
        for i in range(len(big) - 1):  # every chunk but the last is full
            self.assertEqual(len(big[f'CAMOU_CONFIG_{i + 1}']), chunk_size)

    def test_value_has_type(self) -> None:
        for value, expected, ok in (
            ('x', 'str', True),
            (1, 'str', False),
            (True, 'bool', True),
            (1, 'bool', False),
            (5, 'int', True),
            (-5, 'int', True),
            (True, 'int', False),
            (5.0, 'int', True),
            (5.5, 'int', False),
            (5, 'uint', True),
            (-5, 'uint', False),
            (5.5, 'double', True),
            (5, 'double', True),
            (True, 'double', False),
            ([], 'array', True),
            ({}, 'array', False),
            ({}, 'dict', True),
            ([], 'dict', False),
            ('x', 'nonesuch', False),
        ):
            self.assertIs(camoucat.value_has_type(value, expected), ok, f'{value!r} as {expected}')

    def test_random_font_subset(self) -> None:
        essential = ('DejaVu Sans', 'Liberation Serif', 'Noto Sans CJK JP')
        families = ('Arimo', 'Cousine', 'Tinos', 'Twemoji Mozilla') + essential + tuple(f'Noto Sans {i}' for i in range(50))
        for _ in range(10):
            subset = camoucat.random_font_subset(families, 'linux')
            self.assertEqual(subset, sorted(subset))
            self.assertEqual(len(set(subset)), len(subset), 'the subset contains duplicates')
            for font in camoucat.MARKER_FONTS['linux']:
                self.assertIn(font, subset, 'an OS marker font is missing')
            for font in essential:
                self.assertIn(font, subset, 'an essential font is missing')
            self.assertLess(len(subset), len(families), 'the subset is not actually a subset')
        # A marker font that the browser cannot render must never be claimed
        subset = camoucat.random_font_subset(('Arimo',), 'linux')
        self.assertEqual(subset, ['Arimo'])

    def test_check_valid_os(self) -> None:
        self.assertEqual(camoucat.check_valid_os('linux'), 'linux')
        self.assertRaises(ValueError, camoucat.check_valid_os, 'plan9')


class TestCamoucatTransport(unittest.TestCase):
    """Tests for the plumbing used to talk to the browser process."""

    @unittest.skipIf(iswindows, 'file descriptors are not renumbered on Windows')
    def test_reserve_high_fd(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            read_fd = camoucat.reserve_high_fd(read_fd, minimum=32)
            self.assertGreaterEqual(read_fd, 32)
            os.write(write_fd, b'hello')
            self.assertEqual(os.read(read_fd, 5), b'hello')
        finally:
            camoucat.close_fd(read_fd)
            camoucat.close_fd(write_fd)

    @unittest.skipIf(iswindows, 'on Windows the browser is in a job object that kills it along with us')
    def test_spawn_inherits_fd(self) -> None:
        """A lock given to the browser stays held until it exits, even if we
        release ours, or crash, first."""
        tdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tdir)
        version_dir = os.path.join(tdir, 'version')
        lock = VersionLock(version_dir)
        # Echoes the command pipe to the response pipe, to check that passing
        # the extra descriptor does not disturb them, then lingers. A calibre
        # worker rather than /bin/sh and cat, whose behavior with inherited
        # descriptors differs between platforms, the echo failing on macOS.
        from calibre.utils.ipc.launch import Worker

        w = Worker({})
        exe = w.executable
        cmd = [exe] if isinstance(exe, str) else list(exe)
        code = 'import os, time; os.fstat(5); os.write(4, os.read(3, 4)); time.sleep(60)'
        log_path = os.path.join(tdir, 'log')
        process = camoucat.spawn_posix(cmd + ['--pipe-worker', code], w.env, log_path, lock.fileno())
        try:
            os.write(process.write_fd, b'ping')
            camoucat.close_fd(process.write_fd)
            if (echoed := os.read(process.read_fd, 4)) != b'ping':
                with open(log_path, errors='replace') as f:
                    self.fail(f'The child did not echo the command pipe, got {echoed!r}. Its output:\n{f.read()}')
            lock.release()
            self.assertFalse(install_lock_is_free(version_dir))
            process.kill()
            self.assertIsNotNone(process.returncode)
            self.assertTrue(install_lock_is_free(version_dir))
        finally:
            process.kill()
            camoucat.close_fd(process.read_fd)

    def test_write_user_js(self) -> None:
        """Startup preferences are written to user.js in the format Firefox expects."""
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        camoucat.write_user_js(base, {'a.bool': True, 'a.int': 3, 'a.str': 'x"y'})
        with open(os.path.join(base, 'user.js'), encoding='utf-8') as f:
            self.assertEqual(f.read(), 'user_pref("a.bool", true);\nuser_pref("a.int", 3);\nuser_pref("a.str", "x\\"y");\n')
        self.assertIs(camoucat.STARTUP_USER_PREFS['browser.privacySegmentation.createdShortcut'], True)

    def test_remove_profile_dir(self) -> None:
        """The profile directory is deleted even if it is briefly undeletable."""
        base = tempfile.mkdtemp()
        self.addCleanup(camoucat.remove_profile_dir, base)

        def make_profile(name: str) -> str:
            path = os.path.join(base, name)
            os.makedirs(os.path.join(path, 'sub'))
            with open(os.path.join(path, 'sub', 'file.txt'), 'w') as f:
                f.write('some profile data')
            return path

        path = make_profile('plain')
        camoucat.remove_profile_dir(path)
        self.assertFalse(os.path.exists(path))
        # Deleting one that is already gone is not an error
        camoucat.remove_profile_dir(path)

        # A file held open by something else, which is routine on Windows,
        # only delays the deletion, it does not prevent it
        path = make_profile('locked')
        real_rmtree, attempts = camoucat.shutil.rmtree, []

        def rmtree_that_is_busy_at_first(target: str) -> None:
            attempts.append(target)
            if len(attempts) < 3:
                raise PermissionError(f'{target} is in use by another process')
            real_rmtree(target)

        with patch.object(camoucat.shutil, 'rmtree', rmtree_that_is_busy_at_first):
            camoucat.remove_profile_dir(path)
        self.assertEqual(len(attempts), 3)
        self.assertFalse(os.path.exists(path))

        # One that never becomes deletable is handed to the atexit worker
        # instead of raising or blocking forever
        path = make_profile('wedged')
        deferred: list[str] = []

        def always_busy(target: str) -> None:
            raise PermissionError(f'{target} is in use by another process')

        with (
            patch.object(camoucat.shutil, 'rmtree', always_busy),
            patch.object(camoucat, 'remove_folder_atexit', deferred.append),
            patch.object(camoucat, 'debug', lambda *a: None),
        ):
            camoucat.remove_profile_dir(path, timeout=0)
        self.assertEqual(deferred, [path])
        self.assertTrue(os.path.exists(path))

    def test_startup_failure_message(self) -> None:
        binary = os.path.join('dbin', 'camoucat', '1.0', 'camoucat.exe')
        closed = camoucat.BrowserClosedError('The browser process exited')
        msg = camoucat.startup_failure_message(closed, '\n', binary, windows=True)
        self.assertIn('anti-virus', msg)
        self.assertIn(os.path.dirname(binary), msg)
        # No hint when the browser wrote something, timed out or is not on Windows
        self.assertNotIn('anti-virus', camoucat.startup_failure_message(closed, 'some error\n', binary, windows=True))
        self.assertNotIn('anti-virus', camoucat.startup_failure_message(camoucat.TimeoutExceeded('timed out'), '', binary, windows=True))
        self.assertNotIn('anti-virus', camoucat.startup_failure_message(closed, '', binary, windows=False))

    def test_crt_handle_block(self) -> None:
        """The layout of the inherited file descriptor block handed to Windows.

        The browser finds its pipes with _get_osfhandle(3)/(4), so getting this
        wrong means it never sees them. Checked on every platform because the
        layout is fixed and the Windows code path cannot be exercised elsewhere.
        """
        handles = (-1, 0x10, 0x14, 0x120, 0x124)
        flags = (0, camoucat.FOPEN | camoucat.FDEV, camoucat.FOPEN | camoucat.FDEV, camoucat.FOPEN | camoucat.FPIPE, camoucat.FOPEN | camoucat.FPIPE)
        for handle_size in (4, 8):
            block = camoucat.crt_handle_block(handles, flags, handle_size)
            self.assertEqual(len(block), 4 + len(handles) * (1 + handle_size))
            self.assertEqual(struct.unpack_from('<I', block)[0], 5, 'the descriptor count is wrong')
            self.assertEqual(tuple(block[4 : 4 + 5]), (0, 0x41, 0x41, 0x09, 0x09), 'the flags bytes are wrong')
            fmt = '<Q' if handle_size == 8 else '<I'
            got = struct.unpack_from(f'<{len(handles)}{fmt[1]}', block, 9)
            # An unused descriptor is INVALID_HANDLE_VALUE, all bits set
            self.assertEqual(got, (2 ** (8 * handle_size) - 1, 0x10, 0x14, 0x120, 0x124))
        self.assertRaises(ValueError, camoucat.crt_handle_block, (1, 2), (0,))

    def test_message_framing(self) -> None:
        """The browser sends NUL delimited JSON, which can be split across reads."""
        received: list[bytes] = []
        to_browser_read, to_browser_write = os.pipe()
        from_browser_read, from_browser_write = os.pipe()

        async def run() -> None:
            all_received, closed = asyncio.Event(), asyncio.Event()

            def on_message(message: bytes) -> None:
                received.append(message)
                if len(received) == 3:
                    all_received.set()

            transport = camoucat.Transport(from_browser_read, to_browser_write, asyncio.get_running_loop(), on_message, closed.set)
            try:
                # One message split over two writes, then two messages in one write
                os.write(from_browser_write, b'{"id":1,"resu')
                os.write(from_browser_write, b'lt":{}}\0{"id":2}\0{"id":3}\0')
                transport.send({'method': 'Browser.enable'})
                self.assertEqual(os.read(to_browser_read, 4096), b'{"method":"Browser.enable"}\0')
                async with asyncio.timeout(30):
                    await all_received.wait()
                    # Closing the browser end must be reported as a lost connection
                    os.close(from_browser_write)
                    await closed.wait()
            finally:
                transport.close()
                camoucat.close_fd(from_browser_read)

        try:
            asyncio.run(run())
        finally:
            camoucat.close_fd(to_browser_read)
        self.assertEqual([json.loads(x) for x in received], [{'id': 1, 'result': {}}, {'id': 2}, {'id': 3}])

    def test_connection_dispatch(self) -> None:
        connection = camoucat.Connection()
        root_events: list[tuple[str, dict]] = []
        session_events: list[tuple[str, dict]] = []
        connection.root_handler = lambda method, params: root_events.append((method, params))
        connection.event_handlers['s1'] = lambda method, params: session_events.append((method, params))

        async def run() -> None:
            future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
            connection.replies[7] = future
            connection.message_received(b'{"id": 7, "result": {"targetId": "t1"}}')
            self.assertEqual((await future)['result'], {'targetId': 't1'})
            connection.message_received(b'{"method": "Browser.attachedToTarget", "params": {"a": 1}}')
            connection.message_received(b'{"method": "Page.ready", "params": {}, "sessionId": "s1"}')
            connection.message_received(b'{"method": "Page.ready", "params": {}, "sessionId": "unknown"}')
            connection.message_received(b'not json at all')  # must not raise
            connection.message_received(b'{"id": 999, "result": {}}')  # a reply nobody is waiting for

        asyncio.run(run())
        self.assertEqual(root_events, [('Browser.attachedToTarget', {'a': 1})])
        self.assertEqual(session_events, [('Page.ready', {})])

    def test_event_waiter(self) -> None:
        waiter = camoucat.EventWaiter()

        async def run() -> None:
            future = waiter.expect(lambda method, params: method == 'Page.ready')
            waiter.dispatch('Page.crashed', {})
            self.assertFalse(future.done())
            waiter.dispatch('Page.ready', {'x': 1})
            event = await future
            self.assertEqual((event.method, event.params), ('Page.ready', {'x': 1}))
            self.assertFalse(waiter.waiters, 'a matched waiter was not removed')
            # A predicate that raises must not stop other waiters from matching
            waiter.expect(lambda method, params: params['missing'] == 1)
            other = waiter.expect(lambda method, params: True)
            waiter.dispatch('Page.ready', {})
            await other
            aborted = waiter.expect(lambda method, params: False)
            waiter.abort(camoucat.BrowserClosedError('closed'))
            with self.assertRaises(camoucat.BrowserClosedError):
                await aborted

        asyncio.run(run())


class TestCamoucatFonts(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(installed_download_deps())

    def test_sfnt_name_table(self) -> None:
        self.assertIsNone(camoucat.sfnt_name_table(b'too short'))
        self.assertIsNone(camoucat.sfnt_name_table(b'\x00\x01\x00\x00' + b'\x00\x00' * 4))

    @unittest.skipIf(installed_camoucat() is None, 'the camoucat browser is not installed')
    def test_bundled_font_families(self) -> None:
        install = installed_camoucat()
        assert install is not None
        resource_dir = camoucat_resource_dir(install[0])
        families = camoucat.font_families(resource_dir, install[1], 'linux')
        self.assertGreater(len(families), 100)
        for font in camoucat.MARKER_FONTS['linux']:
            self.assertIn(font, families, 'a Linux OS marker font is missing from the bundled fonts')
        # The second call must come from the on disk cache and agree
        self.assertEqual(families, camoucat.font_families(resource_dir, install[1], 'linux'))
        # Newer macOS and Windows bundles have the fonts of every OS in one
        # directory, of which only those for the target OS must be reported
        self.assertNotIn('Segoe UI', families, 'a Windows font is reported for Linux')

    def test_embedded_font_data(self) -> None:
        for target_os in camoucat.OS_NAMES:
            reportable = frozenset(camoucat.FALLBACK_REPORTABLE_FONTS[target_os])
            self.assertGreater(len(reportable), 100)
            for font in camoucat.MARKER_FONTS[target_os]:
                self.assertIn(font, reportable, f'the {target_os} OS marker font {font} is missing from the fallback fonts')
            missing = set(camoucat.ESSENTIAL_FONTS[target_os]) - reportable
            self.assertFalse(missing, f'some essential {target_os} fonts are missing from the fallback fonts')

    def test_reportable_font_families(self) -> None:
        from calibre.utils.resources import get_path

        def font(name: str) -> str:
            return get_path(f'fonts/liberation/Liberation{name}-Regular.ttf', allow_user_override=False)

        upstream = {'win': ['Liberation Sans', 'Not Bundled'], 'lin': ['Liberation Sans', 'Liberation Serif']}
        calls: list[str] = []

        def font_lists(version: str) -> dict[str, list[str]]:
            calls.append(version)
            return upstream

        def failing_font_lists(version: str) -> dict[str, list[str]]:
            raise OSError('no network')

        with tempfile.TemporaryDirectory(prefix='camoucat-test-') as tdir:
            fonts = os.path.join(tdir, 'fonts')
            os.makedirs(fonts)
            version = 'test-' + os.path.basename(tdir)
            # Newer macOS and Windows bundles, all fonts directly in the fonts dir
            for name in ('Sans', 'Serif', 'Mono'):
                shutil.copy(font(name), fonts)
            with patch.object(download_deps, 'camoucat_font_lists', font_lists):
                self.assertEqual(camoucat.reportable_font_families(tdir, version, 'windows'), (('Liberation Sans',), True))
                self.assertEqual(calls, [version])
            # If the upstream lists are not available, use the fallback lists, without caching the result
            cache_path = os.path.join(cache_dir(), f'camoufox-reportable-fonts-{camoucat.install_cache_key(tdir, version)}.json')
            self.addCleanup(lambda: os.path.exists(cache_path) and os.remove(cache_path))
            fallback = {'windows': ('Liberation Mono', 'Liberation Serif', 'Also Not Bundled')}
            with (
                patch.object(download_deps, 'camoucat_font_lists', failing_font_lists),
                patch.object(camoucat, 'FALLBACK_REPORTABLE_FONTS', fallback),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(camoucat.reportable_font_families(tdir, version, 'windows'), (('Liberation Mono', 'Liberation Serif'), False))
                self.assertEqual(camoucat.font_families(tdir, version, 'windows'), ('Liberation Mono', 'Liberation Serif'))
            self.assertFalse(os.path.exists(cache_path), 'a non-definitive list of fonts was cached')
            with patch.object(download_deps, 'camoucat_font_lists', font_lists):
                self.assertEqual(camoucat.font_families(tdir, version, 'linux'), ('Liberation Sans', 'Liberation Serif'))
            self.assertTrue(os.path.exists(cache_path), 'a definitive list of fonts was not cached')
            # Newer Linux bundles, fonts in directories shared between OSes
            for x in os.listdir(fonts):
                os.remove(os.path.join(fonts, x))
            for group, name in (('L', 'Sans'), ('W', 'Serif'), ('LW', 'Mono')):
                os.mkdir(os.path.join(fonts, group))
                shutil.copy(font(name), os.path.join(fonts, group))
            with open(os.path.join(fonts, 'groups.json'), 'w') as f:
                json.dump({'readBy': {'lin': ['L', 'LW'], 'win': ['LW', 'W']}}, f)
            with patch.object(download_deps, 'camoucat_font_lists', font_lists):
                self.assertEqual(camoucat.reportable_font_families(tdir, version, 'linux'), (('Liberation Sans',), True))
            # Older bundles, a directory per OS, need no upstream lists
            os.mkdir(os.path.join(fonts, 'linux'))
            shutil.copy(font('Serif'), os.path.join(fonts, 'linux'))
            shutil.rmtree(os.path.join(fonts, 'L'))
            shutil.rmtree(os.path.join(fonts, 'LW'))
            os.remove(os.path.join(fonts, 'groups.json'))
            with patch.object(download_deps, 'camoucat_font_lists', failing_font_lists):
                self.assertEqual(camoucat.reportable_font_families(tdir, version, 'linux'), (('Liberation Serif',), True))

    def test_fontconfig_generation(self) -> None:
        # Only the Linux camoucat bundle ships the fontconfig directories, as
        # it is the only platform on which the browser needs to be told where
        # its bundled fonts are, so use a fake resource dir, which also means
        # this test runs even without the browser installed.
        for dirname in ('fontconfig', 'fontconfigs'):  # renamed in camoufox v150
            with tempfile.TemporaryDirectory(prefix='camoucat-test-') as tdir:
                os.makedirs(os.path.join(tdir, dirname, 'windows'))
                with open(os.path.join(tdir, dirname, 'windows', 'fonts.conf'), 'w') as f:
                    f.write('<fontconfig><dir prefix="cwd">fonts</dir></fontconfig>')
                version = 'test-' + os.path.basename(tdir)
                path = camoucat.fontconfig_path(tdir, version, 'windows')
                self.addCleanup(os.remove, path)
                with open(path) as f:
                    conf = f.read()
                self.assertNotIn('prefix="cwd"', conf, 'the relative font dir was not made absolute')
                self.assertIn(f'<dir>{os.path.join(tdir, "fonts")}</dir>', conf)
                with self.assertRaises(camoucat.Error):  # no fonts.conf for this target OS
                    camoucat.fontconfig_path(tdir, version, 'linux')

    def test_font_dirs(self) -> None:
        with tempfile.TemporaryDirectory(prefix='camoucat-test-') as tdir:
            fonts = os.path.join(tdir, 'fonts')
            os.makedirs(fonts)
            # Newer macOS and Windows bundles, all fonts directly in the fonts dir
            self.assertEqual(camoucat.font_dirs(tdir, 'linux'), [])
            # Older bundles, a directory per OS
            for x in camoucat.OS_DIRS.values():
                os.mkdir(os.path.join(fonts, x))
            self.assertEqual(camoucat.font_dirs(tdir, 'linux'), [os.path.join(fonts, 'linux')])
            # Newer Linux bundles, a directory per set of OSes, which take precedence
            for g in ('L', 'LM', 'LMW', 'LW', 'M', 'MW', 'W'):
                os.mkdir(os.path.join(fonts, g))
            with open(os.path.join(fonts, 'groups.json'), 'w') as f:
                json.dump({'readBy': {'lin': ['L', 'LM', 'LMW', 'LW', 'missing'], 'win': ['LMW', 'LW', 'MW', 'W']}}, f)
            self.assertEqual(camoucat.font_dirs(tdir, 'linux'), [os.path.join(fonts, x) for x in ('L', 'LM', 'LMW', 'LW')])
            self.assertEqual(camoucat.font_dirs(tdir, 'windows'), [os.path.join(fonts, x) for x in ('LMW', 'LW', 'MW', 'W')])
            self.assertRaises(camoucat.Error, camoucat.font_dirs, tdir, 'macos')
            os.makedirs(os.path.join(tdir, 'fontconfig', 'windows'))
            with open(os.path.join(tdir, 'fontconfig', 'windows', 'fonts.conf'), 'w') as f:
                f.write('<fontconfig><dir prefix="cwd">fonts</dir></fontconfig>')
            path = camoucat.fontconfig_path(tdir, 'test-' + os.path.basename(tdir), 'windows')
            self.addCleanup(os.remove, path)
            with open(path) as f:
                conf = f.read()
            self.assertEqual(conf.count('<dir>'), 4)
            for x in ('LMW', 'LW', 'MW', 'W'):
                self.assertIn(f'<dir>{os.path.join(fonts, x)}</dir>', conf)
            for bad in ('not json', '[]', '{"readBy": {"mac": "LM"}}'):
                with open(os.path.join(fonts, 'groups.json'), 'w') as f:
                    f.write(bad)
                self.assertRaises(camoucat.Error, camoucat.font_dirs, tdir, 'macos')

    @unittest.skipIf(
        installed_camoucat() is None or camoucat.current_os() != 'linux',
        'the camoucat browser is not installed, or this is not Linux, and only the Linux bundle has fontconfig files',
    )
    def test_bundled_fontconfig(self) -> None:
        install = installed_camoucat()
        assert install is not None
        resource_dir = camoucat_resource_dir(install[0])
        path = camoucat.fontconfig_path(resource_dir, install[1], 'windows')
        with open(path) as f:
            conf = f.read()
        self.assertNotIn('prefix="cwd"', conf, 'the relative font dir was not made absolute')
        dirs = camoucat.font_dirs(resource_dir, 'windows')
        self.assertTrue(dirs, 'the Linux bundle has no Windows specific font directories')
        for d in dirs:
            self.assertIn(f'<dir>{d}</dir>', conf)
        # fontconfig scans recursively, so the parent dir would expose the fonts of every OS
        self.assertNotIn(f'<dir>{os.path.join(resource_dir, "fonts")}</dir>', conf)


class Server:
    """Serves the test pages over HTTP, so that the browser treats them the way
    it treats a real web page."""

    def __init__(self) -> None:
        self.dir = tempfile.mkdtemp(prefix='camoucat-test-')
        with open(os.path.join(self.dir, 'index.html'), 'w') as f:
            f.write(TEST_PAGE)
        with open(os.path.join(self.dir, 'second.html'), 'w') as f:
            f.write('<!DOCTYPE html><html><head><title>Second</title></head><body><h1>Second</h1></body></html>')
        with open(os.path.join(self.dir, 'click.html'), 'w') as f:
            f.write(CLICK_PAGE)
        with open(os.path.join(self.dir, 'type.html'), 'w') as f:
            f.write(TYPE_PAGE)
        with open(os.path.join(self.dir, 'pic.svg'), 'w') as f:
            f.write(TEST_SVG)
        with open(os.path.join(self.dir, 'stall.html'), 'w') as f:
            f.write(STALL_PAGE)
        # Set while stall.svg is to be served immediately. A test clears it to
        # hold the request open and with it the load event of stall.html.
        self.stall_released = threading.Event()
        self.stall_released.set()
        released = self.stall_released

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def end_headers(self) -> None:
                # The tests share a browser, so without this the pages and
                # images one of them loads are served to the next one out of
                # the cache, which is not the fresh response with headers of
                # its own that they are written against
                self.send_header('Cache-Control', 'no-store')
                super().end_headers()

            def do_GET(self) -> None:
                if self.path.rpartition('/')[2].partition('?')[0] == 'stall.svg':
                    if not released.wait(STALL_TIMEOUT):
                        raise AssertionError(f'stall.svg was not released within {STALL_TIMEOUT} seconds')
                    body = TEST_SVG.encode('utf-8')
                    self.send_response(http.HTTPStatus.OK)
                    self.send_header('Content-Type', 'image/svg+xml')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                super().do_GET()

        # Threading, so that a request being held open by stall.svg does not
        # also hold up the rest of the pages the browser asks for
        self.httpd = socketserver.ThreadingTCPServer(('127.0.0.1', 0), functools.partial(Handler, directory=self.dir))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name='CamoucatTestServer', daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.httpd.server_address[1]}/'

    @contextlib.contextmanager
    def stall(self) -> Iterator[None]:
        """Hold requests for stall.svg open for the duration of the block, so
        that the load event of stall.html cannot fire."""
        self.stall_released.clear()
        try:
            yield
        finally:
            self.stall_released.set()

    def close(self) -> None:
        import shutil

        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        shutil.rmtree(self.dir, ignore_errors=True)


async def navigate_after(page: camoucat.Page, delay: float, url: str) -> None:
    """Navigate page to url after delay, to run alongside a wait that the
    navigation is expected not to disturb. The navigation is given the default
    timeout, which is long enough to ride out the times a heavily loaded CI
    machine starves the whole browser of CPU, see Page.send_input()."""
    await asyncio.sleep(delay)
    await page.open(url)


class TestCamoucatMouse(unittest.TestCase):
    """Tests for generating human like cursor paths. These never touch the browser."""

    def test_trajectory_shape(self) -> None:
        start, end = (0.0, 0.0), (400.0, 300.0)
        distance = math.hypot(*end)
        curved = 0
        for seed in range(24):
            path = camoucat.human_trajectory(start, end, rng=random.Random(seed))
            self.assertTrue(path)
            self.assertLessEqual(len(path), camoucat.MAX_MOVE_STEPS)
            # It must arrive exactly where it was asked to
            self.assertEqual(path[-1][:2], end)
            for x, y, t in path:
                self.assertTrue(math.isfinite(x) and math.isfinite(y) and math.isfinite(t))
            # Time must run forwards, from after the movement starts to the end of it
            times = [t for _, _, t in path]
            self.assertEqual(times, sorted(times))
            self.assertGreater(times[0], 0)
            self.assertGreaterEqual(times[-1], camoucat.MIN_MOVE_TIME)
            self.assertLessEqual(times[-1], camoucat.MAX_MOVE_TIME)
            # The path must bow away from the straight line rather than being a ruler edge
            deviation = max(abs((end[0] * y - end[1] * x) / distance) for x, y, _ in path)
            self.assertLess(deviation, distance, 'the path wandered absurdly far off course')
            if deviation > 1:
                curved += 1
        self.assertEqual(curved, 24, 'some paths were straight lines')

    def test_trajectory_timing(self) -> None:
        # A movement that lands on the pixel the cursor is already on is not worth making
        self.assertEqual(camoucat.human_trajectory((10.0, 10.0), (10.4, 9.7)), [])
        for seed in range(8):
            rng = random.Random(seed)
            # Distant targets take longer to reach than close ones, but not proportionally
            near = camoucat.human_trajectory((0.0, 0.0), (30.0, 0.0), rng=random.Random(seed))
            far = camoucat.human_trajectory((0.0, 0.0), (1200.0, 0.0), rng=random.Random(seed))
            self.assertLess(near[-1][2], far[-1][2])
            self.assertLess(far[-1][2], 12 * near[-1][2])
            # An explicit budget is honoured
            capped = camoucat.human_trajectory((0.0, 0.0), (1200.0, 800.0), max_time=0.2, rng=rng)
            self.assertLessEqual(capped[-1][2], 0.2)
        # The same seed must give the same path, so that failures are reproducible
        self.assertEqual(
            camoucat.human_trajectory((0.0, 0.0), (100.0, 50.0), rng=random.Random(3)),
            camoucat.human_trajectory((0.0, 0.0), (100.0, 50.0), rng=random.Random(3)),
        )

    def test_trajectory_overshoot(self) -> None:
        def overshoots(end: tuple[float, float], seed: int) -> bool:
            distance = math.hypot(*end)
            path = camoucat.human_trajectory((0.0, 0.0), end, rng=random.Random(seed))
            return max((x * end[0] + y * end[1]) / distance for x, y, _ in path) > distance + 1

        # A hand shoots past a distant target sometimes and a close one never
        self.assertTrue(any(overshoots((700.0, 500.0), seed) for seed in range(20)))
        self.assertFalse(any(overshoots((60.0, 40.0), seed) for seed in range(20)))

    def test_ease(self) -> None:
        self.assertEqual(camoucat.ease(0.0), 0.0)
        self.assertEqual(camoucat.ease(1.0), 1.0)
        values = [camoucat.ease(i / 20) for i in range(21)]
        self.assertEqual(values, sorted(values))
        # Biased so that the cursor speeds up faster than it slows down
        self.assertGreater(camoucat.ease(0.5), 0.5)

    def test_quads(self) -> None:
        square = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        self.assertEqual(camoucat.quad_area(square), 100)
        self.assertEqual(camoucat.quad_area([(0.0, 0.0)] * 4), 0)
        self.assertTrue(camoucat.quad_contains(square, (5.0, 5.0)))
        self.assertFalse(camoucat.quad_contains(square, (11.0, 5.0)))
        self.assertEqual(camoucat.point_to_aim_at(square), (5.0, 5.0))
        # Whole pixels are preferred, since hit testing between them is unreliable
        self.assertEqual(camoucat.point_to_aim_at([(0.0, 0.0), (9.4, 0.0), (9.4, 9.4), (0.0, 9.4)]), (5.0, 5.0))
        quad = {'p1': {'x': -5, 'y': -5}, 'p2': {'x': 50, 'y': -5}, 'p3': {'x': 50, 'y': 50}, 'p4': {'x': -5, 'y': 50}}
        self.assertEqual(camoucat.clamp_quad(quad, 20, 30), [(0.0, 0.0), (20.0, 0.0), (20.0, 30.0), (0.0, 30.0)])

    def test_clamp_to_viewport(self) -> None:
        self.assertEqual(camoucat.VIEWPORT_MARGIN, 1.0)
        # A position outside the viewport is brought to the nearest usable pixel inside it
        self.assertEqual(camoucat.clamp_to_viewport(-3.0, 4.4, 100.0, 50.0), (1.0, 4.0))
        self.assertEqual(camoucat.clamp_to_viewport(120.0, 60.0, 100.0, 50.0), (98.0, 48.0))
        # The edge of the viewport is left alone, an event there is never acknowledged
        self.assertEqual(camoucat.clamp_to_viewport(0.0, 0.0, 100.0, 50.0), (1.0, 1.0))
        self.assertEqual(camoucat.clamp_to_viewport(99.0, 49.0, 100.0, 50.0), (98.0, 48.0))
        # One already inside is only snapped onto a whole pixel
        self.assertEqual(camoucat.clamp_to_viewport(10.5, 20.4, 100.0, 50.0), (11.0, 20.0))
        # A viewport too small to have an inside does not produce a position outside it
        self.assertEqual(camoucat.clamp_to_viewport(5.0, 5.0, 0.0, 0.0), (0.0, 0.0))
        self.assertEqual(camoucat.clamp_to_viewport(5.0, 5.0, 2.0, 2.0), (0.0, 0.0))

    def test_buttons_and_modifiers(self) -> None:
        self.assertEqual(camoucat.mouse_button('right'), (2, 2))
        self.assertEqual(camoucat.modifier_mask(()), 0)
        self.assertEqual(camoucat.modifier_mask(('alt', 'shift')), 5)
        for bad in (lambda: camoucat.mouse_button('sideways'), lambda: camoucat.modifier_mask(('hyper',))):
            with self.assertRaises(ValueError):
                bad()

    def test_gestures_do_not_interleave(self) -> None:
        # The browser brings the window of a page to the front for every mouse
        # event, so the gestures of pages sharing a browser must take turns
        # rather than switch windows on every event
        browser = camoucat.Browser()
        sent: list[tuple[str, str]] = []

        class RecordingPage(camoucat.Page):
            async def send(self, method: str, params: Mapping[str, Any] | None = None, timeout: float = camoucat.DEFAULT_TIMEOUT) -> dict[str, Any]:  # ruff: ignore[async-function-with-timeout]
                sent.append((self.target_id, str((params or {}).get('type'))))
                await asyncio.sleep(0)  # give the other page the chance to get in between
                return {}

        def make_page(target_id: str) -> camoucat.Page:
            page = RecordingPage(browser, target_id, target_id)
            page.viewport_size = (800.0, 600.0)
            return page

        async def run() -> None:
            a, b = make_page('a'), make_page('b')
            await asyncio.gather(a.mouse.click(400, 300, max_time=0.05), b.mouse.click(300, 200, max_time=0.05), a.mouse.move(100, 100, max_time=0.05))
            self.assertIsNone(browser.mouse_lock_holder)
            self.assertFalse(browser.mouse_lock.locked())

        asyncio.run(run())
        turns = [target for target, _ in itertools.groupby(sent, key=lambda x: x[0])]
        self.assertEqual(turns, ['a', 'b', 'a'], f'the gestures were interleaved: {sent}')
        self.assertEqual([kind for target, kind in sent if target == 'b'][-2:], ['mousedown', 'mouseup'])

    def test_input_waits_out_a_busy_browser(self) -> None:
        # A whole browser starved of CPU answers nothing for a while, its
        # JavaScript included, and then answers the input event as well, so
        # the event is given up on only once the browser answers everything
        # but it
        browser = camoucat.Browser()
        probes: list[str] = []

        class BusyPage(camoucat.Page):
            busy_until = 0.0  # until when the browser answers nothing at all
            answers_input = True

            async def answer(self, timeout: float, is_input: bool) -> None:  # ruff: ignore[async-function-with-timeout]
                try:
                    async with asyncio.timeout(timeout):
                        await asyncio.sleep(max(self.busy_until - time.monotonic(), 0))
                        if is_input and not self.answers_input:
                            await asyncio.Event().wait()
                except TimeoutError:
                    raise camoucat.TimeoutExceeded('not answered')

            async def send(self, method: str, params: Mapping[str, Any] | None = None, timeout: float = camoucat.DEFAULT_TIMEOUT) -> dict[str, Any]:  # ruff: ignore[async-function-with-timeout]
                await self.answer(timeout, is_input=True)
                return {}

            async def evaluate(self, expression: str, *, by_value: bool = True, timeout: float = camoucat.DEFAULT_TIMEOUT) -> int:  # ruff: ignore[async-function-with-timeout]
                probes.append(expression)
                await self.answer(timeout, is_input=False)
                return 1

        def send(busy_for: float, answers_input: bool = True) -> float:
            page = BusyPage(browser, 't', 't')
            page.busy_until, page.answers_input = time.monotonic() + busy_for, answers_input
            del probes[:]
            started = time.monotonic()
            asyncio.run(page.send_input('Page.dispatchMouseEvent', {}))
            return time.monotonic() - started

        # The timings asserted on are wall clock ones, so they leave a wide
        # margin for a slow, heavily loaded CI machine
        with patch.object(camoucat, 'INPUT_TIMEOUT', 0.05), patch.object(camoucat, 'DEFAULT_TIMEOUT', 2.0):
            # An event answered promptly is never followed up on. Checked by
            # what was asked of the browser rather than by how long it took, as
            # the time taken is at the mercy of the machine.
            send(0)
            self.assertEqual(probes, [])
            # busy for several times as long as an event is waited on
            self.assertGreaterEqual(send(0.3), 0.3)
            self.assertEqual(probes, ['1'])
            # An event that is not answered once the browser answers everything
            # else is given up on, busy or not
            for busy_for in (0, 0.3):
                started = time.monotonic()
                with self.assertRaises(camoucat.TimeoutExceeded):
                    send(busy_for, answers_input=False)
                # well short of DEFAULT_TIMEOUT, so not waited out as a stall
                self.assertLess(time.monotonic() - started, 1.5)
            # as is one in a browser that is busy for longer than any command is waited on
            with self.assertRaises(camoucat.TimeoutExceeded):
                send(5)


class TestCamoucatKeyboard(unittest.TestCase):
    """Tests for the keyboard layout and for planning human like typing. These
    never touch the browser."""

    def test_key_lookup(self) -> None:
        self.assertEqual(camoucat.key_info('a'), camoucat.KeyInfo('a', 'KeyA', 65))
        # a and A are the same physical key, one of them with shift held down
        self.assertEqual(camoucat.key_info('A'), camoucat.KeyInfo('A', 'KeyA', 65, shifted=True))
        self.assertEqual(camoucat.key_info('!'), camoucat.KeyInfo('!', 'Digit1', 49, shifted=True))
        self.assertEqual(camoucat.key_info(' ').code, 'Space')
        # The keys that are not characters are named, without regard to case,
        # and with the names people actually write for them
        self.assertEqual(camoucat.key_info('Enter'), camoucat.key_info('return'))
        self.assertEqual(camoucat.key_info('ESC').key, 'Escape')
        self.assertEqual(camoucat.key_info('ctrl'), camoucat.key_info('Control'))
        self.assertEqual(camoucat.key_info('cmd').key, 'Meta')
        self.assertEqual(camoucat.key_info('F7'), camoucat.KeyInfo('F7', 'F7', 118))
        # A modifier is reported as its left hand copy, the one a hand reaches for
        self.assertEqual(camoucat.key_info('shift'), camoucat.KeyInfo('Shift', 'ShiftLeft', 16, 1))
        # Tab and newlines are the keys that produce them, so text containing them can be typed
        self.assertEqual(camoucat.key_info('\n').key, 'Enter')
        self.assertEqual(camoucat.key_info('\t').key, 'Tab')
        for bad in ('', 'sideways', 'Hyper', 'ab'):
            with self.assertRaises(ValueError):
                camoucat.key_info(bad)

    def test_key_for_character(self) -> None:
        # An accented Latin character is typed as the key for the letter it
        # decomposes to, which is the one that produces it on a US
        # International layout, carrying the accented character as its value
        for ch, code in (('\u00e9', 'KeyE'), ('\u00fc', 'KeyU'), ('\u00f1', 'KeyN'), ('\u00e7', 'KeyC')):
            info = camoucat.key_for_character(ch)
            assert info is not None
            self.assertEqual((info.key, info.code, info.shifted), (ch, code, False))
        capital = camoucat.key_for_character('\u00c9')
        assert capital is not None
        self.assertEqual((capital.key, capital.code, capital.shifted), ('\u00c9', 'KeyE', True))
        self.assertEqual(camoucat.key_for_character('\u00e9'), camoucat.key_info('\u00e9'))
        # Anything else has no key that produces it and has to be inserted as text
        for ch in ('\u0444', '\u5b57', '\u00f8', '\u0142', '\u20ac', '\U0001f600'):
            self.assertIsNone(camoucat.key_for_character(ch), f'{ch} was claimed to be on the layout')

    def test_parse_chord(self) -> None:
        self.assertEqual(camoucat.parse_chord('a'), ((), 'a'))
        self.assertEqual(camoucat.parse_chord('Enter'), ((), 'Enter'))
        self.assertEqual(camoucat.parse_chord('ctrl+shift+a'), (('Control', 'Shift'), 'a'))
        self.assertEqual(camoucat.parse_chord('control+a'), (('Control',), 'a'))
        # The plus key is a key like any other, even at the end of a chord
        self.assertEqual(camoucat.parse_chord('+'), ((), '+'))
        self.assertEqual(camoucat.parse_chord('shift++'), (('Shift',), '+'))
        self.assertEqual(camoucat.parse_chord('ctrl+'), (('Control',), '+'))
        for bad in ('', 'a+b', 'ctrl+nosuchkey', 'ctrl++a'):
            with self.assertRaises(ValueError):
                camoucat.parse_chord(bad)

    def test_graphemes(self) -> None:
        # A combining mark belongs to the character before it rather than being
        # typed on its own, and the text is given back exactly as it came in
        for text in ('ab', 'e\u0301x', 'a\u0301\u0301b', '\U0001f44d\ufe0f', 'a\u200db', ''):
            self.assertEqual(''.join(camoucat.graphemes(text)), text)
        self.assertEqual(camoucat.graphemes('e\u0301x'), ['e\u0301', 'x'])
        self.assertEqual(camoucat.graphemes('ab'), ['a', 'b'])
        self.assertEqual(camoucat.graphemes('\U0001f44d\ufe0f!'), ['\U0001f44d\ufe0f', '!'])

    def test_typing_plan(self) -> None:
        self.assertEqual(camoucat.human_typing_plan(''), [])
        text = 'Hello, World! 42 times.'
        for seed in range(16):
            plan = camoucat.human_typing_plan(text, rng=random.Random(seed))
            # Every character of the text is typed, in order and only once
            self.assertEqual(''.join(k.text for k in plan), text)
            self.assertEqual(len(plan), len(text))
            for keystroke in plan:
                # A key must be one the browser can be told about
                self.assertTrue(keystroke.key, f'{keystroke.text!r} was not typed as a key press')
                camoucat.key_info(keystroke.key)
                self.assertTrue(math.isfinite(keystroke.delay) and math.isfinite(keystroke.dwell))
                self.assertGreaterEqual(keystroke.delay, camoucat.MIN_KEY_INTERVAL)
                self.assertLessEqual(keystroke.delay, camoucat.MAX_KEY_INTERVAL)
                # A key held down for longer than the gap to the next one would
                # still be down when that one is pressed
                self.assertGreater(keystroke.delay, keystroke.dwell)
                self.assertGreater(keystroke.dwell, 0)
            # Shift is needed for exactly the capitals and the shifted symbols
            self.assertEqual(''.join(k.key for k in plan if camoucat.key_info(k.key).shifted), 'HW!')
        # The same seed must give the same typing, so that failures are reproducible
        self.assertEqual(camoucat.human_typing_plan(text, rng=random.Random(3)), camoucat.human_typing_plan(text, rng=random.Random(3)))

    def test_typing_rhythm(self) -> None:
        text = 'the quick brown fox jumps over the lazy dog'
        for seed in range(8):
            fast = camoucat.human_typing_plan(text, wpm=200, rng=random.Random(seed))
            slow = camoucat.human_typing_plan(text, wpm=30, rng=random.Random(seed))
            self.assertLess(sum(k.delay for k in fast), sum(k.delay for k in slow))
            # The gaps between keystrokes must vary rather than being a metronome
            self.assertGreater(len({round(k.delay, 4) for k in slow}), len(text) // 2)
        # A speed in words per minute means what it says, once the pauses a
        # hand takes between words are averaged in
        median = 60.0 / (60.0 * camoucat.CHARS_PER_WORD)
        total = sum(sum(k.delay for k in camoucat.human_typing_plan(text, wpm=60, rng=random.Random(seed))) for seed in range(20))
        self.assertAlmostEqual(total / (20 * len(text)), median, delta=median * 0.5)
        for bad in (0, -5):
            with self.assertRaises(ValueError):
                camoucat.human_typing_plan(text, wpm=bad)
        with self.assertRaises(ValueError):
            camoucat.human_typing_plan(text, mistakes=1.5)

    def test_typing_text_that_is_not_on_the_layout(self) -> None:
        plan = camoucat.human_typing_plan('a\u0444\u00e9\u5b57', rng=random.Random(0))
        # An accented Latin character is a key press, anything the layout knows
        # nothing about is inserted as text instead
        self.assertEqual([(k.key, k.text) for k in plan], [('a', 'a'), ('', '\u0444'), ('\u00e9', '\u00e9'), ('', '\u5b57')])
        for text in ('\u043f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440', '\u4f60\u597d', '\u00e1'):
            plan = camoucat.human_typing_plan(text, rng=random.Random(0))
            self.assertEqual(''.join(k.text for k in plan), text)

    def test_typing_mistakes(self) -> None:
        text = 'the quick brown fox'
        seen_mistakes = 0
        for seed in range(16):
            plan = camoucat.human_typing_plan(text, mistakes=1.0, rng=random.Random(seed))
            # A mistake is a neighbouring key, so it is a key press like any other
            typed: list[str] = []
            for keystroke in plan:
                camoucat.key_info(keystroke.key)
                if keystroke.key == 'Backspace':
                    self.assertTrue(typed, 'backspace was pressed with nothing typed yet')
                    typed.pop()
                    seen_mistakes += 1
                else:
                    typed.append(keystroke.text)
            # Every mistake is taken back out again, so the text still ends up right
            self.assertEqual(''.join(typed), text)
        self.assertGreater(seen_mistakes, 16 * len(text) // 2, 'mistakes were asked for and not made')
        # and none are made unless they are asked for
        for seed in range(8):
            plan = camoucat.human_typing_plan(text, rng=random.Random(seed))
            self.assertFalse([k for k in plan if k.key == 'Backspace'])

    def test_repeated_keys(self) -> None:
        # A key the browser auto repeated, or one with a repeat of it dropped
        self.assertTrue(camoucat.has_repeated_keys('edited', 'edddddited'))
        self.assertTrue(camoucat.has_repeated_keys('hello', 'helo'))
        self.assertTrue(camoucat.has_repeated_keys('a\nb', 'a\n\nb'))
        # but not text that came out right, or that the page changed
        self.assertFalse(camoucat.has_repeated_keys('edited', 'edited'))
        self.assertFalse(camoucat.has_repeated_keys('', ''))
        self.assertFalse(camoucat.has_repeated_keys('edited', 'EDITED'))
        self.assertFalse(camoucat.has_repeated_keys('5551234', '555-1234'))
        # A backspace correcting a mistake that repeated, deleting the
        # character in front of the mistake too, or that was dropped, leaving
        # the mistake behind
        self.assertTrue(camoucat.has_repeated_keys('corrected', 'correced', (7,)))
        self.assertTrue(camoucat.has_repeated_keys('corrected', 'corred', (7,)))
        self.assertTrue(camoucat.has_repeated_keys('corrected', 'correctwed', (7,)))
        # but only where a mistake was corrected
        self.assertFalse(camoucat.has_repeated_keys('corrected', 'correced'))
        self.assertFalse(camoucat.has_repeated_keys('corrected', 'correced', (3,)))
        self.assertFalse(camoucat.has_repeated_keys('corrected', 'correctwed', (3,)))
        self.assertFalse(camoucat.has_repeated_keys('555-1234', '5551234', (5,)))
        K = camoucat.Keystroke
        plan = [K(key, '' if key == 'Backspace' else key, 0, 0) for key in ('a', 'x', 'Backspace', 'b', 'é', 'w', 'Backspace', 'c')]
        self.assertEqual(camoucat.corrected_offsets(plan), (1, 3))

    def test_hands_and_neighbours(self) -> None:
        self.assertEqual(camoucat.key_hand('f'), 'left')
        self.assertEqual(camoucat.key_hand('j'), 'right')
        self.assertEqual(camoucat.key_hand('F'), 'left')
        self.assertEqual(camoucat.key_hand('\u00e9'), 'left')  # the hand that types the letter it decomposes to
        self.assertEqual(camoucat.key_hand(' '), '')  # whichever thumb is idle
        self.assertEqual(camoucat.key_hand('\u5b57'), '')  # no key, so no hand
        self.assertEqual(camoucat.KEY_NEIGHBOURS['f'], ('d', 'g'))
        self.assertEqual(camoucat.KEY_NEIGHBOURS['F'], ('D', 'G'))
        self.assertEqual(camoucat.KEY_NEIGHBOURS['q'], ('w',))  # nothing to the left of it
        # The shifted twin of a key is on the same key
        for ch, twin in camoucat.SHIFTED_KEYS.items():
            self.assertEqual(camoucat.key_info(ch).code, camoucat.key_info(twin).code)
            self.assertTrue(camoucat.key_info(twin).shifted)
            self.assertFalse(camoucat.key_info(ch).shifted)


class TestCamoucatInstall(unittest.TestCase):
    """How a browser gets the install it launches, which needs no browser."""

    def test_launch_uses_live_download_deps(self) -> None:
        live = types.ModuleType(download_deps.__name__)
        calls: list[tuple[str, object]] = []

        class Installed(Exception):
            pass

        def use_camoucat(allow_prerelease: bool = False) -> tuple[Install, None]:
            calls.append(('use_camoucat', allow_prerelease))
            raise Installed()

        def lock_camoucat_install(install: Install) -> None:
            calls.append(('lock_camoucat_install', install))
            raise Installed()

        live.use_camoucat = use_camoucat  # type: ignore[attr-defined]
        live.lock_camoucat_install = lock_camoucat_install  # type: ignore[attr-defined]
        given = Install('/given/camoucat-bin', '156.0.1-beta.36')
        with patch.object(download_deps, 'live', live):
            with self.assertRaises(Installed):
                asyncio.run(camoucat.Browser(allow_prerelease=True).launch())
            with self.assertRaises(Installed):
                asyncio.run(camoucat.Browser(install=given).launch())
        self.assertEqual(calls, [('use_camoucat', True), ('lock_camoucat_install', given)])


@unittest.skipIf(installed_camoucat() is None, 'the camoucat browser is not installed')
class TestCamoucatBrowser(unittest.TestCase):
    """Tests that drive the real browser. Skipped unless it is already installed."""

    server: Server
    loop: asyncio.AbstractEventLoop
    browser: camoucat.Browser | None
    install: Install

    # These tests each drive a real browser, which is slow to start and heavy
    # to run, so the parallel test runner keeps them to a few of its worker
    # processes, where they can share one, rather than starting a browser in
    # every one of them. Measured on a sixteen core machine, one per worker
    # made the whole test suite take about a fifth longer than this does.
    max_parallel_workers = 6

    @classmethod
    def setUpClass(cls) -> None:
        install = installed_camoucat()
        if install is None:
            raise unittest.SkipTest('the camoucat browser is not installed')
        cls.enterClassContext(installed_download_deps())
        # Every browser is given the existing install, as otherwise launching
        # one would apply any pending update to it, downloading hundreds of
        # megabytes while holding a lock every other browser test waits on
        cls.install = install
        cls.server = Server()
        # Starting a browser and cleaning up after it costs well over a second,
        # which is longer than most of these tests take, so the ones that need
        # nothing particular of it share a single instance, started on first
        # use. It has to live on an event loop of its own, since the connection
        # to the browser is bound to the loop it was opened on and asyncio.run()
        # closes the loop it makes.
        cls.loop = asyncio.new_event_loop()
        cls.browser = None

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            if (browser := cls.browser) is not None:
                cls.browser = None
                profile_dir = browser.profile_dir
                cls.loop.run_until_complete(browser.close())
                if os.path.exists(profile_dir):
                    raise AssertionError('the shared browser profile directory was not cleaned up')
        finally:
            cls.loop.close()
            cls.server.close()

    def run_browser(self, coro: Callable[[camoucat.Browser], Awaitable[object]], **kw: object) -> object:
        """Run coro against a browser of its own, for a test that needs one
        started with particular options."""

        async def main() -> object:
            async with camoucat.Browser(headless=True, install=self.install, **kw) as browser:  # type: ignore[arg-type]
                self.profile_dir = browser.profile_dir
                return await coro(browser)

        ans = asyncio.run(main())
        self.assertFalse(os.path.exists(self.profile_dir), 'the browser profile directory was not cleaned up')
        return ans

    def run_shared(self, coro: Callable[[camoucat.Browser], Awaitable[object]]) -> object:
        """Run coro against the browser shared with the other tests, in a tab
        of its own."""
        cls = type(self)

        async def main() -> object:
            # A browser whose process died takes every later test down with it,
            # so it is replaced rather than handed on
            if cls.browser is not None and cls.browser.closed:
                cls.browser = None
            if cls.browser is None:
                # Typing and cursor movement are deliberately slow, so the
                # shared browser does both faster than a hand would, to keep
                # the test suite quick. Their timing is scaled rather than
                # removed, so what a page sees is still the uneven rhythm of a
                # hand, see typing_interval() and human_trajectory().
                browser = camoucat.Browser(headless=True, typing_wpm=TEST_TYPING_WPM, humanize=TEST_MAX_MOVE_TIME, install=cls.install)
                await browser.launch()
                cls.browser = browser
            browser = cls.browser
            # A tab of its own, with the ones any earlier test left behind
            # closed, so that the test sees the single blank page and empty
            # cookie jar that a freshly launched browser has
            page = await browser.new_page()
            for other in browser.open_pages:
                if other is not page:
                    await other.close()
            await browser.clear_cookies()
            return await coro(browser)

        return cls.loop.run_until_complete(main())

    def test_fingerprint_is_applied(self) -> None:
        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            config = browser.config
            self.assertEqual(await page.evaluate('navigator.userAgent'), config['navigator.userAgent'])
            self.assertEqual(await page.evaluate('navigator.platform'), config['navigator.platform'])
            self.assertEqual(await page.evaluate('screen.width'), config['screen.width'])
            self.assertEqual(await page.evaluate('window.outerWidth'), 1280)
            # the window is no taller than the screen, which is randomly chosen
            height = min(800, config['screen.availHeight'])
            self.assertEqual(await page.evaluate('window.outerHeight'), height)
            self.assertLess(await page.evaluate('window.innerHeight'), height)
            self.assertEqual(await page.evaluate('navigator.language'), 'en-US')
            # The whole point of camoucat: the automation must not be visible
            self.assertIs(await page.evaluate('navigator.webdriver'), False)
            for font in camoucat.MARKER_FONTS['windows']:
                self.assertIs(await page.evaluate(f'document.fonts.check("12px \'{font}\'")'), True, f'the font {font} is not available')

        self.run_browser(check, target_os='windows', locale='en-US', window=(1280, 800))

    def test_browser_holds_install_lock(self) -> None:
        async def check(browser: camoucat.Browser) -> None:
            if (lock := browser.install_lock) is None:
                raise unittest.SkipTest('a system camoucat is never removed and so not locked')
            # The browser is given a copy of the lock, see test_spawn_inherits_fd().
            # spawn() ignores it on Windows, where the browser is in a job object
            # that kills it along with us, so it cannot outlive our lock.
            self.assertEqual(spawn.call_args.args[3], lock.fileno())

        with patch.object(camoucat, 'spawn', wraps=camoucat.spawn) as spawn:
            self.run_browser(check)

    @unittest.skipIf(iswindows, 'on Windows the browser is in a job object that kills it along with us')
    def test_browser_exits_with_worker(self) -> None:
        import signal

        from calibre.utils.ipc.simple_worker import start_pipe_worker

        p = start_pipe_worker(f'from calibre.web.automate.test_camoucat import browser_worker_main; browser_worker_main({list(self.install)!r})')
        browser_pid = 0
        try:
            for line in p.stdout:
                if line.startswith(b'BROWSER_PID '):
                    browser_pid = int(line.split()[1])
                    break
            self.assertGreater(browser_pid, 0, 'the worker did not start the browser')
            p.kill()
            p.wait(10)

            def browser_running() -> bool:
                try:
                    os.killpg(browser_pid, 0)
                except ProcessLookupError:
                    return False
                except PermissionError:
                    # macOS fails with EPERM rather than ESRCH when every
                    # process left in the group is a zombie, the group is
                    # ours so this cannot mean someone else's live process
                    if ismacos:
                        return False
                    raise
                return True

            deadline = time.monotonic() + 30
            while browser_running() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(browser_running(), 'the browser outlived the worker that started it')
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(10)
            if browser_pid:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(browser_pid, signal.SIGKILL)
            p.stdin.close()
            p.stdout.close()

    def test_navigation_and_html(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            self.assertEqual(await page.title(), 'Test Page')
            self.assertTrue(page.url.endswith('index.html'))
            self.assertIn('<h1 id="title">Hello</h1>', await page.html())
            await page.open(base + 'second.html')
            self.assertEqual(await page.title(), 'Second')
            self.assertIs(await page.go_back(), True)
            self.assertEqual(await page.title(), 'Test Page')
            self.assertIs(await page.go_forward(), True)
            self.assertEqual(await page.title(), 'Second')
            await page.reload()
            self.assertEqual(await page.title(), 'Second')
            await page.open(base + 'index.html', wait='domcontentloaded')
            self.assertEqual(await page.title(), 'Test Page')
            # Firefox refuses to connect to some low port numbers without
            # even trying, so use a high one that is merely closed
            with self.assertRaises(camoucat.Error):
                await page.open('http://127.0.0.1:47913/nothing-is-listening-here', timeout=30)

        self.run_shared(check)

    def test_waiting_for_elements(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            # #late is added by a script 300ms after the page loads
            element = await page.wait_for_selector('#late', timeout=30)
            self.assertEqual(await element.text(), 'appeared')
            self.assertEqual(await (await page.wait_for_selector('#title')).text(), 'Hello')
            with self.assertRaises(camoucat.TimeoutExceeded):
                await page.wait_for_selector('#does-not-exist', timeout=1)
            await page.wait_for_load('domcontentloaded')
            # wait_for_element is the same wait, for an element that need only exist
            self.assertEqual(await (await page.wait_for_element('#title')).text(), 'Hello')
            self.assertEqual(await (await page.wait_for_element('#late', timeout=30)).text(), 'appeared')
            with self.assertRaises(camoucat.TimeoutExceeded):
                await page.wait_for_element('#does-not-exist', timeout=1)

        self.run_shared(check)

    def test_waiting_across_navigation(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            # A navigation destroys the world the search runs in. The wait must
            # carry on in the new document rather than fail with the protocol
            # error that destroying the world produces.
            navigate = asyncio.create_task(navigate_after(page, 0.5, base + 'type.html'))
            try:
                start = time.monotonic()
                with self.assertRaises(camoucat.TimeoutExceeded):
                    await page.wait_for_element('#does-not-exist', timeout=4)
                self.assertGreater(time.monotonic() - start, 3, 'the wait gave up when the page navigated instead of using its full timeout')
            finally:
                await navigate
            # An element that only exists in the document navigated to must be found
            navigate = asyncio.create_task(navigate_after(page, 0.5, base + 'index.html'))
            try:
                element = await page.wait_for_element('#title', timeout=30)
                self.assertEqual(await element.text(), 'Hello')
            finally:
                await navigate

        self.run_shared(check)

    def test_context_not_found(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            real = page.execution_context
            # Just after a navigation the browser can fail to find the context
            # the events about the new document say is current, see
            # Page.context_to_retry_in(), until it finds it again
            page.contexts[page.main_frame] = 'id-no-such-context'
            asyncio.get_running_loop().call_later(0.3, page.contexts.__setitem__, page.main_frame, real)
            # The default timeouts are used, rather than shorter ones, as the
            # whole browser can stop answering anything for tens of seconds on
            # a heavily loaded CI machine, see Page.send_input()
            self.assertEqual(await page.evaluate('1 + 1'), 2)
            self.assertEqual(await page.call('(a, b) => a + b', 2, 3), 5)
            # Or a navigation replaces it
            page.contexts[page.main_frame] = 'id-no-such-context'
            navigate = asyncio.create_task(navigate_after(page, 0.3, base + 'type.html'))
            try:
                self.assertTrue((await page.evaluate('location.href')).endswith('type.html'))
            finally:
                await navigate
            # A context that is never found is an error once the time is up
            page.contexts[page.main_frame] = 'id-no-such-context'
            with self.assertRaises(camoucat.Error):
                await page.evaluate('1 + 1', timeout=1)

        self.run_shared(check)

    def test_waiting_for_load_states(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            with self.server.stall():
                # The DOM is parsed while the image the page asks for is still
                # being held open by the server, so the load event cannot fire
                await page.open(base + 'stall.html', wait='domcontentloaded', timeout=30)
                await page.wait_for_dom_ready(timeout=30)
                self.assertEqual(await (await page.wait_for_element('#parsed')).text(), 'parsed')
                with self.assertRaises(camoucat.TimeoutExceeded):
                    await page.wait_for_page_loaded(timeout=3)
            # Releasing the image lets the load event fire
            await page.wait_for_page_loaded(timeout=30)
            # Both states are already recorded for this document, so asking
            # again must return at once rather than wait for another event
            await page.wait_for_dom_ready(timeout=30)
            await page.wait_for_page_loaded(timeout=30)
            self.assertIs(await page.evaluate('document.readyState === "complete"'), True)
            # A tab that has only just been created is ready without having
            # been navigated anywhere
            fresh = await browser.new_page()
            try:
                await fresh.wait_for_dom_ready(timeout=10)
                await fresh.wait_for_page_loaded(timeout=10)
            finally:
                await fresh.close()
            with self.assertRaises(ValueError):
                await page.wait_for_load('networkidle')

        self.run_shared(check)

    def test_dom_modification(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            self.assertEqual(await page.remove('.para'), 2)
            self.assertEqual(await page.evaluate('document.querySelectorAll(".para").length'), 0)
            self.assertEqual(await page.remove('.para'), 0)
            self.assertEqual(await page.set_attribute('#title', 'data-x', 'yes'), 1)
            self.assertEqual(await page.evaluate('document.querySelector("#title").getAttribute("data-x")'), 'yes')
            self.assertEqual(await page.delete_attribute('#pic', 'alt'), 1)
            self.assertIs(await page.evaluate('document.querySelector("#pic").hasAttribute("alt")'), False)
            self.assertEqual(await page.append_child('#container', 'span', {'class': 'added'}, 'child text'), 1)
            self.assertEqual(await page.evaluate('document.querySelector("#container .added").textContent'), 'child text')
            self.assertEqual(await page.insert_html('#container', '<b class="bold">bee</b>'), 1)
            self.assertEqual(await page.evaluate('document.querySelector("#container .bold").textContent'), 'bee')
            self.assertEqual(await page.set_text('#title', 'Changed'), 1)
            with self.assertRaises(ValueError):
                await page.insert_html('#container', 'x', 'nowhere')
            html = await page.html()
            self.assertIn('Changed', html)
            self.assertNotIn('class="para"', html)
            self.assertIn('<span class="added">child text</span>', html)

        self.run_shared(check)

    def test_element_handles(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            self.assertIsNone(await page.find('#does-not-exist'))
            image = await page.find('#pic')
            assert image is not None
            self.assertEqual(await image.attribute('id'), 'pic')
            self.assertEqual((await image.attributes())['alt'], 'a picture')
            await image.set_attribute('data-y', '7')
            self.assertEqual(await image.attribute('data-y'), '7')
            await image.delete_attribute('data-y')
            self.assertIsNone(await image.attribute('data-y'))
            self.assertTrue((await image.html()).startswith('<img'))
            container = await page.find('#container')
            assert container is not None
            self.assertEqual(await (await container.find('.para')).text(), 'one')
            await container.append_child('i', {'id': 'ital'}, 'italic')
            self.assertEqual(await (await page.find('#ital')).text(), 'italic')
            await container.insert_html('<u id="under">u</u>')
            self.assertIsNotNone(await page.find('#under'))
            self.assertEqual(len(await page.find_all('.para')), 2)
            await image.remove()
            self.assertIsNone(await page.find('#pic'))
            with self.assertRaises(camoucat.Error):
                await image.attribute('id')  # the handle was disposed by remove()

        self.run_shared(check)

    def test_resources(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'index.html')
            self.assertEqual(page.resource_urls(r'\.svg$'), (base + 'pic.svg',))
            resource = await page.get_resource(base + 'pic.svg')
            self.assertEqual(resource.data.decode('utf-8'), TEST_SVG)
            self.assertIn('svg', resource.content_type)
            # A URL the page never requested has to be fetched from the page
            resource = await page.get_resource(base + 'second.html')
            self.assertIn('Second', resource.data.decode('utf-8'))
            with self.assertRaises(camoucat.Error):
                await page.get_resource(base + 'does-not-exist.png')
            self.assertTrue((await page.screenshot()).startswith(b'\x89PNG\r\n\x1a\n'))

        self.run_shared(check)

    def test_tabs(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            first = browser.page
            await first.open(base + 'second.html')
            second = await browser.new_page(base + 'index.html')
            self.assertEqual(len(browser.open_pages), 2)
            self.assertEqual(await second.title(), 'Test Page')
            # The tabs must be independent of each other
            self.assertEqual(await first.title(), 'Second')
            await second.close()
            self.assertEqual(len(browser.open_pages), 1)
            with self.assertRaises(camoucat.BrowserClosedError):
                await second.title()

        self.run_shared(check)

    def test_new_page_not_answered(self) -> None:
        "A Browser.newPage that is not answered in time is asked again, and whichever of the tabs created is not used is closed"

        async def check(browser: camoucat.Browser) -> None:
            connection = browser.connection
            real_request = connection.request
            replies: list[asyncio.Future[dict[str, Any]]] = []
            held_back: list[asyncio.Future[dict[str, Any]]] = []

            def request(method: str, params: Mapping[str, Any] | None = None, session_id: str = '') -> tuple[int, asyncio.Future[dict[str, Any]]]:
                message_id, reply = real_request(method, params, session_id)
                if method != 'Browser.newPage':
                    return message_id, reply
                replies.append(reply)
                if held_back:
                    return message_id, reply
                # The browser does create the first tab, but its answer only
                # arrives after the wait for it has been given up on. Only
                # this first attempt is given the short timeout, retries wait
                # long enough for the real browser to answer, even on slow CI
                # machines, where newPage can take longer than the short
                # timeout, making every retry time out as well.
                camoucat.NEW_PAGE_ATTEMPT_TIMEOUT = 30
                loop = asyncio.get_running_loop()
                late: asyncio.Future[dict[str, Any]] = loop.create_future()
                reply.add_done_callback(lambda f: loop.call_later(1, late.set_result, f.result()))
                held_back.append(late)
                return message_id, late

            before = set(browser.open_pages)
            with patch.object(camoucat, 'NEW_PAGE_ATTEMPT_TIMEOUT', 0.5), patch.object(connection, 'request', request):
                page = await browser.new_page(timeout=30)
            self.assertGreaterEqual(len(replies), 2)
            # Every attempt that was given up on is answered eventually, after
            # which the tabs they created are closed
            await asyncio.wait_for(asyncio.gather(*replies, *held_back), 30)
            # The browser reports a tab as attached before it answers the
            # request that created it, so closing it has begun by now
            self.assertFalse(browser.abandoned_targets)
            await asyncio.wait_for(asyncio.gather(*browser.closing_abandoned), 30)
            self.assertEqual(set(browser.open_pages) - before, {page})
            self.assertEqual(await browser.popup_pages(), ())
            self.assertEqual(await page.evaluate('1 + 1'), 2)

        self.run_shared(check)

    def test_new_page_never_ready(self) -> None:
        "A new tab that never becomes ready is closed and another one asked for"

        async def check(browser: camoucat.Browser) -> None:
            handle_event = camoucat.Page.handle_event
            wait_until_ready = camoucat.Page.wait_until_ready
            before = set(browser.open_pages)
            dropped: list[camoucat.Page] = []

            def is_dropped(page: camoucat.Page) -> bool:
                # The first new tab, which is either sent Page.ready or waited
                # on first, depending on whether Page.ready arrives before
                # Browser.newPage is answered
                if not dropped and page not in before:
                    dropped.append(page)
                return bool(dropped) and dropped[0] is page

            def drop_first_ready(page: camoucat.Page, method: str, params: dict[str, Any]) -> None:
                if method == 'Page.ready' and is_dropped(page):
                    return
                handle_event(page, method, params)

            def wait_briefly_for_first(page: camoucat.Page, timeout: float = camoucat.DEFAULT_TIMEOUT) -> Awaitable[None]:
                # Only the wait for the tab that never becomes ready is short,
                # asking for tabs and waiting for the others to attach and
                # become ready is given long enough even on slow CI machines,
                # where these can take longer than a short timeout, making
                # every attempt time out.
                return wait_until_ready(page, min(timeout, 0.5) if is_dropped(page) else timeout)

            with (
                patch.object(camoucat, 'NEW_PAGE_ATTEMPT_TIMEOUT', 30),
                patch.object(camoucat.Page, 'handle_event', drop_first_ready),
                patch.object(camoucat.Page, 'wait_until_ready', wait_briefly_for_first),
            ):
                page = await browser.new_page(timeout=60)
            self.assertEqual(len(dropped), 1)
            self.assertIsNot(dropped[0], page)
            await asyncio.wait_for(asyncio.gather(*browser.closing_abandoned), 30)
            self.assertTrue(dropped[0].closed)
            self.assertEqual(set(browser.open_pages) - before, {page})
            self.assertEqual(await browser.popup_pages(), ())
            self.assertEqual(await page.evaluate('1 + 1'), 2)
            await page.close()

        self.run_shared(check)

    def test_new_page_slow_to_be_ready(self) -> None:
        "A new tab slower to become ready than an attempt allows is still used, rather than given up on"

        async def check(browser: camoucat.Browser) -> None:
            handle_event = camoucat.Page.handle_event
            loop = asyncio.get_running_loop()
            before = set(browser.open_pages)
            connection = browser.connection
            real_request = connection.request
            replies: list[asyncio.Future[dict[str, Any]]] = []
            held: list[tuple[camoucat.Page, str, dict[str, Any]]] = []

            def first_target() -> str:
                # The first tab becomes ready only once another has been
                # asked for, and no later one ever does, so the new tab can
                # only be had by waiting on the first beyond the time an
                # attempt allows. This depends on the order of events rather
                # than on how fast the machine is.
                if len(replies) < 2 or not replies[0].done() or replies[0].cancelled() or replies[0].exception() is not None:
                    return ''
                return str((replies[0].result().get('result') or {}).get('targetId') or '')

            def release() -> None:
                if target := first_target():
                    for item in [h for h in held if h[0].target_id == target]:
                        held.remove(item)
                        loop.call_soon(handle_event, *item)

            def delay_ready(page: camoucat.Page, method: str, params: dict[str, Any]) -> None:
                if method == 'Page.ready':
                    held.append((page, method, params))
                    release()
                    return
                handle_event(page, method, params)

            def request(method: str, params: Mapping[str, Any] | None = None, session_id: str = '') -> tuple[int, asyncio.Future[dict[str, Any]]]:
                message_id, reply = real_request(method, params, session_id)
                if method == 'Browser.newPage':
                    replies.append(reply)
                    reply.add_done_callback(lambda _: release())
                    release()
                return message_id, reply

            with (
                patch.object(camoucat, 'NEW_PAGE_ATTEMPT_TIMEOUT', 0.2),
                patch.object(camoucat.Page, 'handle_event', delay_ready),
                patch.object(connection, 'request', request),
            ):
                page = await browser.new_page(timeout=30)
            self.assertFalse(page.closed)
            self.assertGreaterEqual(len(replies), 2)
            self.assertEqual(page.target_id, first_target())
            # Any other tab asked for is closed, one whose request was still
            # unanswered only once the answer arrives
            await asyncio.wait_for(asyncio.gather(*replies), 30)

            async def abandoned_tabs_closed() -> None:
                # A tab answered for late is only closed once the browser has
                # attached to it, which can be after its answer has arrived
                while browser.abandoned_targets or browser.closing_abandoned:
                    await asyncio.gather(asyncio.sleep(0.01), *browser.closing_abandoned)

            await asyncio.wait_for(abandoned_tabs_closed(), 30)
            self.assertEqual(set(browser.open_pages) - before, {page})
            self.assertEqual(await browser.popup_pages(), ())
            self.assertEqual(await page.evaluate('1 + 1'), 2)
            await page.close()

        self.run_shared(check)

    def test_javascript_errors(self) -> None:
        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            with self.assertRaises(camoucat.JavaScriptError):
                await page.evaluate('throw new Error("boom")')
            with self.assertRaises(camoucat.JavaScriptError):
                await page.call('() => { undefined.x; }')
            # The page must still be usable afterwards
            self.assertEqual(await page.evaluate('1 + 1'), 2)
            self.assertEqual(await page.call('(a, b) => a + b', 2, 3), 5)

        self.run_shared(check)

    def test_cookies(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            await browser.page.open(base + 'index.html')
            await browser.set_cookies([{'name': 'cal', 'value': 'ibre', 'url': base}])
            self.assertEqual([c['value'] for c in await browser.cookies() if c['name'] == 'cal'], ['ibre'])
            self.assertIn('cal=ibre', await browser.page.evaluate('document.cookie'))
            await browser.clear_cookies()
            self.assertEqual(await browser.cookies(), [])

        self.run_shared(check)

    def test_mouse_clicking(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'click.html')
            await page.call(RECORDER_JS)
            rect = await page.call(RECT_JS, 'btn')
            # Start from the far corner so that the path to the button is a long one
            width, height = await page.evaluate('[window.innerWidth, window.innerHeight]')
            await page.mouse.move(width - 20, height - 20, human=False)
            await page.evaluate('window.__reset()')
            await page.click('#btn')
            moves = await page.evaluate('window.__moves')
            events = await page.evaluate('window.__events')
            # The cursor must travel along a path rather than teleporting
            self.assertGreater(len(moves), 5)
            self.assertGreater(len({(round(x), round(y)) for x, y in moves}), 5)
            # and that path must bow away from the straight line between the ends
            (x0, y0), (x1, y1) = moves[0], moves[-1]
            length = math.hypot(x1 - x0, y1 - y0)
            deviation = max(abs(((x1 - x0) * (y - y0) - (y1 - y0) * (x - x0)) / length) for x, y in moves)
            self.assertGreater(deviation, 1, 'the cursor moved in a straight line')
            # It must end up on the button, and the page must agree it was clicked
            self.assertEqual([e['type'] for e in events], ['mousedown', 'mouseup', 'click'])
            self.assertEqual({e['target'] for e in events}, {'btn'})
            self.assertAlmostEqual(page.mouse.position[0], events[-1]['x'], delta=1)
            self.assertAlmostEqual(page.mouse.position[1], events[-1]['y'], delta=1)
            self.assertTrue(rect['left'] <= events[-1]['x'] <= rect['right'])
            self.assertTrue(rect['top'] <= events[-1]['y'] <= rect['bottom'])
            # The button must be pressed for a human like length of time
            self.assertGreater(events[1]['at'] - events[0]['at'], 30)
            self.assertEqual((events[0]['button'], events[0]['buttons']), (0, 1))
            self.assertEqual((events[1]['button'], events[1]['buttons']), (0, 0))
            self.assertEqual(events[0]['detail'], 1)

            # Buttons, modifiers and repeated clicks
            await page.evaluate('window.__reset()')
            await page.click('#btn', button='right')
            events = await page.evaluate('window.__events')
            # The order of the contextmenu event is different on different
            # platforms (in windows its last, on Linux its in the middle)
            self.assertEqual({e['type'] for e in events}, {'mousedown', 'mouseup', 'contextmenu'})
            self.assertEqual(events[0]['button'], 2)
            # On Windows the two clicks are only a double click if they happen
            # within the double click time, 500ms by default, which a stall on
            # a loaded CI machine can exceed, so try again if that happens
            expected = ['mousedown', 'mouseup', 'click', 'mousedown', 'mouseup', 'click', 'dblclick']
            for attempt in range(4):
                if attempt:
                    # Do not let this attempt continue the clicks of the last one
                    await asyncio.sleep(1.5)
                await page.evaluate('window.__reset()')
                await page.click('#btn', click_count=2, modifiers=('shift', 'alt'))
                events = await page.evaluate('window.__events')
                if [e['type'] for e in events] == expected:
                    break
            self.assertEqual([e['type'] for e in events], expected)
            self.assertEqual([e['detail'] for e in events], [1, 1, 1, 2, 2, 2, 2])
            self.assertTrue(all(e['shift'] and e['alt'] and not e['ctrl'] for e in events))

            # An element below the fold is scrolled to before being clicked
            await page.evaluate('window.__reset()')
            self.assertEqual(await page.evaluate('window.scrollY'), 0)
            await page.click('#far')
            self.assertGreater(await page.evaluate('window.scrollY'), 100)
            events = await page.evaluate('window.__events')
            self.assertEqual([e['target'] for e in events], ['far', 'far', 'far'])

            # Moving without humanizing goes straight there
            await page.evaluate('window.__reset()')
            await page.mouse.move(3, 4, human=False)
            self.assertEqual([[round(x), round(y)] for x, y in await page.evaluate('window.__moves')], [[3, 4]])
            self.assertEqual(page.mouse.position, (3, 4))

            # Hovering moves onto the element without pressing anything
            await page.evaluate('window.__reset()')
            await page.hover('#btn')
            self.assertEqual(await page.evaluate('window.__events'), [])
            self.assertEqual(await page.evaluate('document.querySelectorAll("#btn:hover").length'), 1)

        self.run_shared(check)

    def test_mouse_errors(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'click.html')
            await page.call(RECORDER_JS)
            hidden = await page.find('#hidden')
            assert hidden is not None
            # An element with no visible area cannot be clicked
            with self.assertRaises(camoucat.Error):
                await hidden.click()
            with self.assertRaises(camoucat.TimeoutExceeded):
                await page.click('#hidden', timeout=1)
            with self.assertRaises(ValueError):
                await page.click('#btn', button='sideways')
            with self.assertRaises(ValueError):
                await page.click('#btn', modifiers=('hyper',))
            # A button left pressed is remembered and reported to the page
            await page.mouse.move(50, 50)
            await page.mouse.down()
            self.assertEqual(page.mouse.buttons, 1)
            await page.mouse.move(80, 70)
            # Within a pixel, the last step of a path is skipped when it lands
            # on the pixel the cursor is already on
            last = await page.evaluate('window.__moves.at(-1)')
            self.assertAlmostEqual(last[0], 80, delta=1)
            self.assertAlmostEqual(last[1], 70, delta=1)
            await page.mouse.up()
            self.assertEqual(page.mouse.buttons, 0)

            # Every position on a path stays clear of the edges of the
            # viewport, even when the path bows or overshoots past one on its
            # way to a corner. A movement onto an edge is never acknowledged
            # and takes every later one down with it, so this hangs the page
            # rather than merely putting the cursor in the wrong place.
            width, height = await page.viewport()
            await page.evaluate('window.__reset()')
            await page.mouse.move(width - 1, height - 1)
            moves = await page.evaluate('window.__moves')
            self.assertTrue(moves)
            margin = camoucat.VIEWPORT_MARGIN
            for x, y in moves:
                inside = margin <= x < width - margin and margin <= y < height - margin
                self.assertTrue(inside, f'the cursor reached ({x}, {y}), too close to the edge of the {width}x{height} viewport')
            self.assertEqual(page.mouse.position, camoucat.clamp_to_viewport(width - 1, height - 1, width, height))

        self.run_shared(check)

    @contextlib.contextmanager
    def answers_lost(self, page: camoucat.Page, *methods: str) -> Iterator[None]:
        """Have the browser's answer to the next command sent with each of
        methods, in order, never arrive, while the command itself still
        reaches the browser. Waiting for input events is cut short, so that
        an event is given up on almost at once."""
        lost = list(methods)
        send = page.send

        async def send_losing_answer(method: str, params: Mapping[str, Any] | None = None, timeout: float = camoucat.DEFAULT_TIMEOUT) -> dict[str, Any]:  # ruff: ignore[async-function-with-timeout]
            if lost and lost[0] == method:
                del lost[0]
                await send(method, params, timeout)
                await asyncio.sleep(timeout)
                raise camoucat.TimeoutExceeded(f'{method} did not complete in {timeout} seconds')
            return await send(method, params, timeout)

        with patch.object(page, 'send', send_losing_answer), patch.object(camoucat, 'INPUT_TIMEOUT', 0.000001):
            yield
        self.assertFalse(lost, f'never sent: {lost}')

    def test_input_that_is_not_acknowledged(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'click.html')
            await page.mouse.move(60, 60)
            # An event the page never sees is never answered, so waiting for
            # one is given up on quickly and the page written off, since
            # nothing sent to it after that is dispatched either
            with self.answers_lost(page, 'Page.dispatchMouseEvent'), self.assertRaises(camoucat.InputWedged) as ctx:
                await page.mouse.move(200, 200, human=False)
            # The failure says which half of the browser stopped answering
            self.assertIn('still runs JavaScript', str(ctx.exception))
            self.assertTrue(page.input_wedged)
            # Further input fails at once instead of waiting for another reply
            # that is not coming, without sending the browser anything at all
            sent = page.connection.message_id
            started = time.monotonic()
            with self.assertRaises(camoucat.InputWedged):
                await page.mouse.click(10, 10)
            self.assertEqual(page.connection.message_id, sent)
            self.assertLess(time.monotonic() - started, camoucat.INPUT_TIMEOUT)
            for typing in (page.keyboard.press('a'), page.keyboard.type('abc'), page.keyboard.insert_text('abc')):
                with self.assertRaises(camoucat.InputWedged):
                    await typing
            self.assertEqual(page.connection.message_id, sent)
            # while the page is still usable for everything else
            self.assertEqual(await page.evaluate('1 + 1'), 2)

        self.run_shared(check)

    def test_key_that_is_not_acknowledged(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'type.html')
            await page.fill('#text', '')
            # Key events do not wait behind the mouse events of the browser, so
            # one that is answered late, as on a heavily loaded machine, is
            # given up on without writing the page off
            with self.answers_lost(page, 'Page.dispatchKeyEvent', 'Page.insertText'):
                with self.assertRaises(camoucat.InputLost) as ctx:
                    await page.keyboard.press('x')
                with self.assertRaises(camoucat.InputLost):
                    await page.keyboard.insert_text('y')
            self.assertNotIsInstance(ctx.exception, camoucat.InputWedged)
            self.assertIn('still runs JavaScript', str(ctx.exception))
            self.assertFalse(page.input_wedged)
            self.assertFalse(page.keyboard.pressed, 'a key the page may never have seen released is still held down')
            # The keys given up on still reached the browser and may be
            # dispatched to the page at any time from now on, so wait for them
            # to land before replacing the text, lest they arrive after it has
            # been cleared and end up in front of the new text
            deadline = time.monotonic() + 30
            for _ in itertools.count():
                value = await page.evaluate('document.getElementById("text").value')
                if value == 'xy' or time.monotonic() > deadline:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(value, 'xy', 'the keys whose answers were lost never reached the page')
            # so typing again, into what is there now, works. What the page
            # sees is recorded, since replacing the text has been seen to leave
            # the keys given up on in front of the new text on a slow CI machine,
            # even though they had already landed, for reasons not yet known.
            await page.evaluate('''(() => {
                window.__seen = [];
                const field = document.getElementById("text");
                const note = (e) => window.__seen.push([
                    e.type, e.key ?? e.inputType ?? '', e.ctrlKey ?? '', field.value, field.selectionStart, field.selectionEnd,
                    document.activeElement?.id ?? '', document.hasFocus()]);
                for (const type of ['keydown', 'keyup', 'keypress', 'input', 'mousedown', 'mouseup', 'focus', 'blur', 'select'])
                    window.addEventListener(type, note, true);
            })()''')
            await page.fill('#text', 'typed again')
            value = await page.evaluate('document.getElementById("text").value')
            if value != 'typed again':
                seen = '\n'.join(map(repr, await page.evaluate('window.__seen')))
                self.fail(f'Typing again produced {value!r} instead of {"typed again"!r}. The page saw:\n{seen}')

        self.run_shared(check)

    def test_clicking_with_humanize(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            # The browser is never asked to generate cursor paths itself, the
            # option only says how long one of ours may take
            self.assertEqual(browser.max_move_time, TEST_MAX_MOVE_TIME)
            self.assertNotIn('humanize', browser.config)
            await page.open(base + 'click.html')
            await page.call(RECORDER_JS)
            # Every position along a path is a separate event the browser has
            # to acknowledge, and on a loaded machine those round trips, not
            # the budget, are what the wall clock is mostly made of, so measure
            # one here rather than assuming it is quick. A CI machine can also
            # stall for seconds at any moment, which no measurement made
            # beforehand can foresee, so a click that overruns is tried again
            # and only one that overruns every time is a failure: a stall is
            # rare, a movement that ignores the budget does so on every try.
            attempts: list[tuple[float, float]] = []
            for attempt in range(4):
                if attempt:
                    # A click that follows the previous attempt's within the
                    # double click time is the second click of a double click
                    # on Windows, adding a dblclick event, so wait that out.
                    # The Windows default is 500ms.
                    await asyncio.sleep(1.5)
                probe = time.monotonic()
                for i in range(6):
                    await page.mouse.move(20 + 10 * i, 20, human=False)
                per_event = (time.monotonic() - probe) / 6
                # Back into the corner the cursor started in, so that the click
                # below is the same journey it would have been without measuring
                await page.mouse.move(1, 1, human=False)
                await page.evaluate('window.__reset()')
                start = time.monotonic()
                await page.click('#btn')
                elapsed = time.monotonic() - start
                self.assertGreater(len(await page.evaluate('window.__moves')), 5)
                self.assertEqual([e['type'] for e in await page.evaluate('window.__events')], ['mousedown', 'mouseup', 'click'])
                # The movement kept to the budget, with the click itself, the
                # round trips it took and the pauses of a human hand on top of it
                allowed = TEST_MAX_MOVE_TIME + (camoucat.MAX_MOVE_STEPS + 8) * per_event + 4
                attempts.append((elapsed, allowed))
                if elapsed < allowed:
                    break
            else:
                self.fail(f'Every click took longer than allowed, (seconds taken, seconds allowed): {attempts}')

        self.run_shared(check)

    def test_typing(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'type.html')
            await page.call(KEY_RECORDER_JS)

            # Filling a field replaces what was in it, by typing rather than by
            # assigning to it, so the page sees every keystroke
            await page.fill('#text', 'Hello World')
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'Hello World')
            downs = [e for e in await page.evaluate('window.__keys') if e['type'] == 'keydown']
            # the a of the select all chord is not typing
            typed = [e for e in downs if len(e['key']) == 1 and not e[SELECT_ALL_FLAG]]
            self.assertEqual(''.join(e['key'] for e in typed), 'Hello World')
            self.assertEqual([e['code'] for e in typed[:5]], ['KeyH', 'KeyE', 'KeyL', 'KeyL', 'KeyO'])
            self.assertEqual([e['keyCode'] for e in typed[:2]], [72, 69])
            # Shift is held down for the capitals and for nothing else
            self.assertEqual(''.join(e['key'] for e in typed if e['shift']), 'HW')
            # and it arrives as a key of its own, the way a keyboard sends it
            self.assertIn('Shift', [e['key'] for e in downs])
            # The page sees the text arrive as well as the keys
            self.assertEqual(''.join(e['data'] or '' for e in await page.evaluate('window.__inputs')), 'Hello World')
            # The keystrokes must have the uneven rhythm of a hand, not of a clock
            gaps = [b['at'] - a['at'] for a, b in itertools.pairwise(typed)]
            self.assertTrue(all(gap > 0 for gap in gaps))
            self.assertGreater(max(gaps) - min(gaps), 10, 'the typing was perfectly regular')

            # Typing appends at the caret instead of replacing
            await page.type('#text', '!')
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'Hello World!')

            # A chord, and a key pressed more than once
            await page.evaluate('window.__reset()')
            await page.press('#text', camoucat.SELECT_ALL_CHORD)
            pressed = [e for e in await page.evaluate('window.__keys') if e['type'] == 'keydown']
            self.assertEqual([e['key'] for e in pressed], [*SELECT_ALL_MODIFIERS, SELECT_ALL_KEY])
            self.assertTrue(pressed[-1][SELECT_ALL_FLAG])
            self.assertEqual(page.keyboard.modifiers, (), 'a modifier was left held down')
            await page.press('#text', 'Backspace')
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), '')
            await page.type('#text', 'abcd')
            await page.press('#text', 'Backspace', count=2)
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'ab')
            # shift makes a key produce its shifted character
            await page.press('#text', 'shift+c')
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'abC')

            # Newlines are typed as the key that produces them
            await page.fill('#area', 'one\ntwo')
            self.assertEqual(await page.evaluate('document.getElementById("area").value'), 'one\ntwo')
            # and enter in a form submits it
            await page.evaluate('window.__reset()')
            await page.press('#text', 'Enter')
            self.assertIs(await page.evaluate('window.__submitted'), True)

            # An element can be typed into without the mouse, and something
            # that is not a form field can be typed into too
            await page.fill('#rich', 'edited', click=False)
            self.assertEqual(await page.evaluate('document.getElementById("rich").textContent'), 'edited')

            # A key the browser auto repeats, as it has been seen to on a
            # heavily loaded machine, is noticed and the text typed again
            keyboard = page.keyboard
            down = keyboard.down
            repeated: list[str] = []

            async def down_repeating(key: str, *, repeat: bool = False) -> None:
                await down(key, repeat=repeat)
                if key == 'd' and not repeated:
                    repeated.append(key)
                    for _ in range(4):
                        await down(key, repeat=True)

            with patch.object(keyboard, 'down', down_repeating):
                await page.fill('#rich', 'edited', click=False)
            self.assertEqual(repeated, ['d'])
            self.assertEqual(await page.evaluate('document.getElementById("rich").textContent'), 'edited')

            # and one that repeats every time fails rather than leaving the
            # wrong text behind
            async def down_always_repeating(key: str, *, repeat: bool = False) -> None:
                await down(key, repeat=repeat)
                if key == 'd':
                    await down(key, repeat=True)

            with patch.object(keyboard, 'down', down_always_repeating):
                with self.assertRaisesRegex(camoucat.Error, 'with keys repeated every time'):
                    await page.fill('#rich', 'edited', click=False)

            # Mistakes are corrected as they are made, so the text still ends
            # up right. Noticing a mistake and going back over it are pauses of
            # a fixed length rather than ones that scale with the typing speed,
            # so they are shortened here: what this checks is that the
            # correction happens, not how long a hand takes to make it.
            with patch.object(camoucat, 'MISTAKE_NOTICE', (0.01, 0.02)), patch.object(camoucat, 'MISTAKE_REPAIR', (0.01, 0.02)):
                await page.fill('#text', 'corrected', mistakes=1.0)
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'corrected')

            # and a backspace correcting a mistake that the browser auto
            # repeats, deleting the character in front of the mistake as well,
            # is noticed and the text typed again
            backspaces: list[str] = []

            async def down_repeating_backspace(key: str, *, repeat: bool = False) -> None:
                await down(key, repeat=repeat)
                if key == 'Backspace':
                    backspaces.append(key)
                    if len(backspaces) == 3:
                        await down(key, repeat=True)

            with (
                patch.object(camoucat, 'MISTAKE_NOTICE', (0.01, 0.02)),
                patch.object(camoucat, 'MISTAKE_REPAIR', (0.01, 0.02)),
                patch.object(keyboard, 'down', down_repeating_backspace),
            ):
                await page.fill('#text', 'corrected', mistakes=1.0)
            self.assertGreater(len(backspaces), 2 * len('corrected'), 'the text was not typed again')
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'corrected')

            # A modifier the browser lets go of before the key it modifies
            # turns select all into a plain key that is typed, which is noticed
            # and select all pressed again, so the text is still replaced
            keyboard = page.keyboard
            press = keyboard.press
            dropped: list[str] = []

            async def press_dropping_modifier(key: str, *, delay: float | None = None, count: int = 1) -> None:
                if key == camoucat.SELECT_ALL_CHORD and not dropped:
                    dropped.append(key)
                    key = SELECT_ALL_KEY
                await press(key, delay=delay, count=count)

            with patch.object(keyboard, 'press', press_dropping_modifier):
                await page.fill('#text', 'replaced')
            self.assertEqual(dropped, [camoucat.SELECT_ALL_CHORD])
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), 'replaced')

            # and one that never selects anything fails rather than leaving the
            # old text in front of the new
            async def press_always_dropping_modifier(key: str, *, delay: float | None = None, count: int = 1) -> None:
                await press(SELECT_ALL_KEY if key == camoucat.SELECT_ALL_CHORD else key, delay=delay, count=count)

            with patch.object(keyboard, 'press', press_always_dropping_modifier):
                with self.assertRaisesRegex(camoucat.Error, 'did not select everything'):
                    await page.fill('#text', 'never')

        # How long keys and mouse buttons are held down and the pauses around
        # shift are fixed lengths, rather than ones that scale with the typing
        # speed, and they make up most of the time this test takes, so they are
        # shortened here. What is checked is which keys a page sees and in what
        # order, and the gaps between keystrokes, which come from the typing
        # speed instead.
        with (
            patch.object(camoucat, 'CLICK_DWELL', (0.005, 0.015)),
            patch.object(camoucat, 'KEY_DWELL', (0.005, 0.015)),
            patch.object(camoucat, 'KEY_REPEAT_INTERVAL', (0.01, 0.02)),
            patch.object(camoucat, 'SHIFT_LEAD', (0.005, 0.015)),
            patch.object(camoucat, 'SHIFT_TRAIL', (0.005, 0.01)),
        ):
            self.run_shared(check)

    def test_typing_text_that_is_not_on_the_keyboard(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            await page.open(base + 'type.html')
            await page.call(KEY_RECORDER_JS)
            # An accented Latin character is a real key press, with the key of
            # the letter it decomposes to, which is how a US International
            # layout produces it. A character from another script has no key at
            # all, so it is inserted as text instead and the page sees no key
            # events for it, only the text arriving.
            text = 'café привет'
            await page.fill('#text', text)
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), text)
            downs = [e for e in await page.evaluate('window.__keys') if e['type'] == 'keydown']
            # On a heavily loaded machine fill can see a key come out repeated
            # and clear the field and type everything again, so only look at
            # what was typed after the Backspace that cleared it the last time
            last_clear = max(i for i, e in enumerate(downs) if e['key'] == 'Backspace')
            downs = [e for e in downs[last_clear + 1 :] if not e['repeat']]
            accented = [e for e in downs if e['key'] == 'é']
            self.assertEqual(len(accented), 1)
            self.assertEqual((accented[0]['code'], accented[0]['keyCode']), ('KeyE', 69))
            self.assertFalse([e for e in downs if len(e['key']) == 1 and e['key'] in 'привет'])
            self.assertIn('п', ''.join(e['data'] or '' for e in await page.evaluate('window.__inputs')))

            # Text can only be inserted into something that can hold it, and
            # inserting it into anything else silently does nothing, so it fails
            await page.evaluate('document.activeElement.blur()')
            with self.assertRaises(camoucat.Error):
                await page.keyboard.insert_text('你好')
            # Keystrokes are thrown away by a page with nothing editable
            # focused too, so typing into one is reported rather than lost
            with self.assertRaises(camoucat.Error):
                await page.keyboard.type('abc')
            readonly = await page.find('#ro')
            assert readonly is not None
            await readonly.focus()
            with self.assertRaises(camoucat.Error):
                await page.keyboard.insert_text('你好')
            with self.assertRaises(camoucat.Error):
                await page.type('#ro', '你好', click=False)
            # while a field that can hold it takes it without any key events
            await page.evaluate('window.__reset()')
            await page.fill('#area', '')
            await page.keyboard.insert_text('你好')
            self.assertEqual(await page.evaluate('document.getElementById("area").value'), '你好')

        self.run_shared(check)

    def test_typing_speed(self) -> None:
        base = self.server.base

        async def check(browser: camoucat.Browser) -> None:
            page = browser.page
            self.assertEqual(browser.typing_wpm, TEST_TYPING_WPM)
            await page.open(base + 'type.html')
            await page.call(KEY_RECORDER_JS)
            # Every keystroke is two events the browser has to acknowledge, and
            # on a loaded machine those round trips, not the requested speed,
            # are what the wall clock is mostly made of, so measure one here
            # rather than assuming it is quick
            text = 'the quick brown fox'
            probe = time.monotonic()
            await page.fill('#text', text, delay=0)
            per_key = (time.monotonic() - probe) / len(text)
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), text)
            # A fixed delay means no rhythm at all, which is quicker than a hand
            started = time.monotonic()
            await page.fill('#text', text, wpm=TEST_TYPING_WPM)
            self.assertEqual(await page.evaluate('document.getElementById("text").value'), text)
            expected = 60.0 * len(text) / (TEST_TYPING_WPM * camoucat.CHARS_PER_WORD)
            self.assertLess(time.monotonic() - started, expected + len(text) * per_key + 8)

        self.run_shared(check)


def find_tests() -> unittest.TestSuite:
    ans = unittest.TestSuite()
    for cls in (
        TestCamoucatConfig,
        TestCamoucatTransport,
        TestCamoucatFonts,
        TestCamoucatMouse,
        TestCamoucatKeyboard,
        TestCamoucatInstall,
        TestCamoucatBrowser,
    ):
        ans.addTest(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
    return ans


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=2).run(find_tests())
