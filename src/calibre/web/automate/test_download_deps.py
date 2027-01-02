#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import hashlib
import io
import json
import os
import shutil
import ssl
import stat
import sys
import tempfile
import time
import types
import unittest
import unittest.mock
import zipfile
from contextlib import contextmanager, redirect_stderr
from threading import Event, Thread
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError

from calibre.constants import iswindows
from calibre.web.automate import download_deps as dd

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@contextmanager
def installed_download_deps() -> Iterator[None]:
    """Have live_module() return the installed download_deps, so that the tests
    neither run code from the calibre website nor check it for updates. Also in
    any worker processes started meanwhile, such as the one recipes use."""
    from calibre.live import NO_LIVE_MODULES_ENV_VAR

    with unittest.mock.patch.object(dd, 'live', dd), unittest.mock.patch.dict(os.environ, {NO_LIVE_MODULES_ENV_VAR: '1'}):
        yield


class FakeInstaller(dd.Installer):
    def __init__(self) -> None:
        super().__init__('fake')
        self.available = dd.Release('1.0', 'fake://1.0', '')
        self.num_of_release_queries = 0
        self.num_of_installs = 0
        self.fail_downloads_of: dict[str, Exception] = {}
        self.progress_seen: list[dd.InstallProgress | None] = []

    def latest_release(self, **kw: Any) -> dd.Release:  # ruff: ignore[any-type]
        self.num_of_release_queries += 1
        return self.available

    def unpack(self, downloaded_file: str, dest: str) -> None:
        self.num_of_installs += 1
        with open(downloaded_file) as src, open(os.path.join(dest, 'payload'), 'w') as f:
            f.write(src.read())

    def payload_path(self, version_dir: str) -> str:
        return os.path.join(version_dir, 'payload')

    def is_complete(self, version_dir: str) -> bool:
        return os.path.exists(self.payload_path(version_dir))

    def download_file(self, url: str, dest: str, expected_sha256: str = '', progress: Callable[[int, int], None] | None = None) -> None:
        version = url.rpartition('://')[2]
        self.progress_seen.append(self.install_progress)
        if progress is not None:
            progress(len(version), len(version))
            self.progress_seen.append(self.install_progress)
        if (err := self.fail_downloads_of.get(version)) is not None:
            raise err
        with open(dest, 'w') as f:
            f.write(version)


class TestDownloadDeps(unittest.TestCase):
    def setUp(self) -> None:
        self.tdir = tempfile.mkdtemp()
        self.original_install_root = dd.install_root
        self.original_download_file = dd.download_file
        self.original_system_camoucat_config_path = dd.system_camoucat_config_path
        dd.install_root = lambda: self.tdir
        dd.system_camoucat_config_path = lambda: os.path.join(self.tdir, dd.SYSTEM_CAMOUCAT_RESOURCE)
        self.installer = FakeInstaller()
        dd.download_file = self.installer.download_file

    def tearDown(self) -> None:
        dd.install_root = self.original_install_root
        dd.download_file = self.original_download_file
        dd.system_camoucat_config_path = self.original_system_camoucat_config_path
        shutil.rmtree(self.tdir, ignore_errors=True)

    # Utilities {{{

    def read_metadata(self) -> dict[str, Any]:
        # On Windows ExclusiveFile opens with share mode 0, so a concurrent lock
        # holder causes PermissionError — treat that as "not yet written".
        try:
            with open(self.installer.metadata_path) as f:
                raw = f.read()
        except PermissionError:
            return {}
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}

    def write_metadata(self, metadata: dict[str, Any]) -> None:
        with open(self.installer.metadata_path, 'w') as f:
            json.dump(metadata, f)

    def make_update_check_due(self) -> None:
        metadata = self.read_metadata()
        metadata['last_update_check'] = time.time() - 2 * dd.UPDATE_CHECK_INTERVAL
        self.write_metadata(metadata)

    def wait_for_update_check(self) -> dict[str, Any]:
        limit = time.monotonic() + 30
        while time.monotonic() < limit:
            metadata = self.read_metadata()
            if metadata.get('update_available'):
                return metadata
            time.sleep(0.01)
        self.fail('Timed out waiting for the background update check to complete')

    def installed_versions(self) -> set[str]:
        return {x for x in os.listdir(self.installer.base) if os.path.isdir(os.path.join(self.installer.base, x))}

    # }}}

    def test_download_deps_install(self) -> None:
        i = self.installer
        self.assertFalse(i.is_present())
        self.assertFalse(os.path.exists(i.install_dir))  # checking must not create anything
        install = i()
        self.assertEqual(install.version, '1.0')
        with open(install.path) as f:
            self.assertEqual(f.read(), '1.0')
        self.assertEqual(i.num_of_installs, 1)
        metadata = self.read_metadata()
        self.assertEqual(metadata['version'], '1.0')
        self.assertGreater(metadata['installed_at'], 0)

        # An existing install must be re-used, without any network access
        self.assertEqual(i().path, install.path)
        self.assertEqual(i.num_of_installs, 1)
        self.assertEqual(i.num_of_release_queries, 1)

        # A removed install must be re-installed
        shutil.rmtree(i.version_dir('1.0'))
        self.assertFalse(i.is_present())
        self.assertEqual(i().version, '1.0')
        self.assertEqual(i.num_of_installs, 2)
        self.assertTrue(i.is_present())

        # Corrupted metadata must not be fatal
        with open(i.metadata_path, 'wb') as f:
            f.write(b'{not json')
        self.assertEqual(i().version, '1.0')
        self.assertEqual(self.read_metadata()['version'], '1.0')

    def test_download_deps_update(self) -> None:
        i = self.installer
        i()
        i.available = dd.Release('2.0', 'fake://2.0', '')

        # No update check should happen more than once a day
        i()
        self.assertEqual(self.read_metadata().get('update_available'), None)
        self.assertEqual(i.num_of_release_queries, 1)

        # A day later an update check runs in the background and the update is
        # only applied on the next call
        self.make_update_check_due()
        self.assertEqual(i().version, '1.0')
        metadata = self.wait_for_update_check()
        self.assertEqual(metadata['update_available']['version'], '2.0')
        self.assertEqual(metadata['version'], '1.0')

        install = i()
        self.assertEqual(install.version, '2.0')
        with open(install.path) as f:
            self.assertEqual(f.read(), '2.0')
        self.assertEqual(self.read_metadata().get('update_available'), None)
        # The superseded version must be removed
        self.assertEqual(self.installed_versions(), {'2.0'})

        # A release older than the installed one must never be applied
        i.available = dd.Release('1.5', 'fake://1.5', '')
        self.make_update_check_due()
        i.check_for_update({})
        self.assertEqual(self.read_metadata().get('update_available'), None)
        self.assertEqual(i().version, '2.0')

        # No check must be done if one was done recently, even by another process
        i.available = dd.Release('3.0', 'fake://3.0', '')
        i.check_for_update({})
        self.assertEqual(self.read_metadata().get('update_available'), None)
        self.make_update_check_due()
        i.check_for_update({})
        self.assertEqual(self.read_metadata()['update_available']['version'], '3.0')

    def test_download_deps_versions_in_use(self) -> None:
        i = self.installer
        install, lock = i.use()
        self.assertEqual(install.version, '1.0')
        # Any number of users can hold a version at the same time
        install2, lock2 = i.use()
        self.assertEqual(install2, install)

        # A version in use must survive an update, since a running browser can
        # open files from it at any time
        i.available = dd.Release('2.0', 'fake://2.0', '')
        self.make_update_check_due()
        i()
        self.wait_for_update_check()
        self.assertEqual(i().version, '2.0')
        self.assertEqual(self.installed_versions(), {'1.0', '2.0'})
        with open(install.path) as f:
            self.assertEqual(f.read(), '1.0')

        # and must be removed only once all its users are done with it
        lock.release()
        i()
        self.assertEqual(self.installed_versions(), {'1.0', '2.0'})
        with lock2:
            pass
        lock.release()  # releasing twice must be harmless
        i()
        self.assertEqual(self.installed_versions(), {'2.0'})
        self.assertFalse(os.path.exists(i.version_dir('1.0') + dd.VERSION_LOCK_SUFFIX))

        # An install obtained earlier, as by another process, can be locked
        install = i()
        lock3 = i.lock_install(install)
        self.assertIsNotNone(lock3)
        self.assertIsNone(i.lock_install(dd.Install(os.path.join(self.tdir, 'elsewhere'), '2.0')))
        self.assertIsNone(i.lock_install(dd.Install(i.payload_path(os.path.join(i.install_dir, '1.0')), '1.0')))
        i.available = dd.Release('3.0', 'fake://3.0', '')
        self.make_update_check_due()
        i()
        self.wait_for_update_check()
        self.assertEqual(i().version, '3.0')
        self.assertEqual(self.installed_versions(), {'2.0', '3.0'})
        if lock3 is not None:
            lock3.release()
        i()
        self.assertEqual(self.installed_versions(), {'3.0'})

        # A version still in use that the metadata no longer refers to must be
        # re-used rather than replaced from under its users
        install, lock = i.use()
        self.write_metadata({})
        num_of_installs = i.num_of_installs
        self.assertEqual(i().path, install.path)
        self.assertEqual(i.num_of_installs, num_of_installs)
        lock.release()

    def test_download_deps_failed_update(self) -> None:
        i = self.installer
        i()
        i.available = dd.Release('2.0', 'fake://2.0', '')
        i.fail_downloads_of['2.0'] = ValueError('Failed to download 2.0 as required by the test')
        self.make_update_check_due()
        i()
        self.wait_for_update_check()

        # A failed update must leave the existing install usable
        with redirect_stderr(io.StringIO()) as stderr:
            install = i()
        self.assertIn('Failed to update fake to 2.0', stderr.getvalue())
        self.assertEqual(install.version, '1.0')
        with open(install.path) as f:
            self.assertEqual(f.read(), '1.0')
        # and must not be retried until a day has passed
        self.assertGreater(self.read_metadata()['update_available']['failed_at'], 0)
        self.assertEqual(i().version, '1.0')

        i.fail_downloads_of.clear()
        metadata = self.read_metadata()
        metadata['update_available']['failed_at'] = time.time() - 2 * dd.UPDATE_CHECK_INTERVAL
        self.write_metadata(metadata)
        self.assertEqual(i().version, '2.0')

    def test_download_deps_failed_install(self) -> None:
        i = self.installer
        i.fail_downloads_of['1.0'] = OSError(errno.ENOSPC, 'No space left on device')
        with self.assertRaises(dd.InstallFailed) as cm:
            i()
        err = cm.exception
        self.assertIn('Failed to install fake with error:', err.message)
        self.assertIn('No space left on device', err.message)
        self.assertIn('not enough free space', err.message)
        self.assertIn('tried again after', err.message)
        self.assertIn('OSError', err.details)
        self.assertAlmostEqual(err.retry_at, time.time() + dd.INSTALL_RETRY_INTERVAL, delta=60)
        self.assertIsInstance(err.__cause__, OSError)
        failure = self.read_metadata()[dd.INSTALL_FAILURE_KEY]
        self.assertEqual(failure['version'], '1.0')
        # Progress is reported while installing, and only then
        self.assertEqual(i.progress_seen, [dd.InstallProgress('downloading'), dd.InstallProgress('downloading', 3, 3)])
        self.assertIsNone(i.install_progress)

        # Not tried again, not even the check for the latest release, but
        # reported the same way
        del i.fail_downloads_of['1.0']
        with self.assertRaises(dd.InstallFailed) as cm:
            i.use()
        self.assertIn('not enough free space', cm.exception.message)
        self.assertEqual(cm.exception.details, err.details)
        self.assertEqual(i.num_of_release_queries, 1)
        self.assertFalse(self.installed_versions())

        # Tried again once enough time has passed, and a success forgets
        # about the failure
        metadata = self.read_metadata()
        metadata[dd.INSTALL_FAILURE_KEY]['failed_at'] = time.time() - 2 * dd.INSTALL_RETRY_INTERVAL
        self.write_metadata(metadata)
        self.assertEqual(i().version, '1.0')
        self.assertNotIn(dd.INSTALL_FAILURE_KEY, self.read_metadata())

        # Failures can be forgotten on demand
        shutil.rmtree(i.version_dir('1.0'))
        i.fail_downloads_of['1.0'] = ValueError('broken')
        self.assertRaises(dd.InstallFailed, i)
        self.assertRaises(dd.InstallFailed, i)
        self.assertEqual(i.num_of_release_queries, 3)
        i.forget_install_failure()
        self.assertNotIn(dd.INSTALL_FAILURE_KEY, self.read_metadata())
        del i.fail_downloads_of['1.0']
        self.assertEqual(i().version, '1.0')

        # A failure to find the latest release is not recorded, as it is cheap
        # to try again
        shutil.rmtree(i.version_dir('1.0'))
        with unittest.mock.patch.object(i, 'latest_release', side_effect=OSError('offline')):
            self.assertRaisesRegex(OSError, 'offline', i)
        self.assertNotIn(dd.INSTALL_FAILURE_KEY, self.read_metadata())

    def test_download_deps_install_failure_advice(self) -> None:
        d = self.tdir
        self.assertIn('not enough free space', dd.install_failure_advice(OSError(errno.ENOSPC, 'full'), d))
        self.assertIn('needed, there is', dd.install_failure_advice(OSError(errno.ENOSPC, 'full'), os.path.join(d, 'not', 'yet'), 1024))
        self.assertIn('too long', dd.install_failure_advice(OSError(errno.ENAMETOOLONG, 'long'), d))
        self.assertIn('denied', dd.install_failure_advice(PermissionError(errno.EACCES, 'no'), d))
        self.assertIn('internet connection', dd.install_failure_advice(URLError('no network'), d))
        self.assertIn('internet connection', dd.install_failure_advice(TimeoutError(), d))
        self.assertEqual(dd.install_failure_advice(ValueError('checksum mismatch'), d), '')
        if iswindows:
            winerr = OSError(None, 'Access is denied', None, dd.ERROR_ACCESS_DENIED)
            self.assertIn('antivirus', dd.install_failure_advice(winerr, d))
            winerr = OSError(None, 'Disk full', None, dd.ERROR_DISK_FULL)
            self.assertIn('not enough free space', dd.install_failure_advice(winerr, d))
        self.assertEqual(dd.explain_install_failure('X', ValueError('bad'), d), 'Failed to install X with error: bad')

    def test_download_deps_simultaneous_use(self) -> None:
        i, num = self.installer, 8
        start, results = Event(), []

        def worker() -> None:
            start.wait()
            results.append(i())

        threads = [Thread(target=worker, daemon=True) for x in range(num)]
        for t in threads:
            t.start()
        start.set()
        for t in threads:
            t.join(60)
            self.assertFalse(t.is_alive())
        self.assertEqual(len(results), num)
        self.assertEqual({x.path for x in results}, {i.payload_path(i.version_dir('1.0'))})
        # Only one of the threads must have actually done the install
        self.assertEqual(i.num_of_installs, 1)

    def test_download_deps_zip_extraction(self) -> None:
        src = os.path.join(self.tdir, 'test.zip')
        with zipfile.ZipFile(src, 'w') as zf:
            zf.writestr(zipfile.ZipInfo('sub/data.txt'), 'data')
            info = zipfile.ZipInfo('sub/prog')
            info.create_system = 3
            info.external_attr = (0o100755) << 16
            zf.writestr(info, 'prog')
        dest = os.path.join(self.tdir, 'x')
        dd.extract_zip(src, dest)
        with open(os.path.join(dest, 'sub', 'data.txt')) as f:
            self.assertEqual(f.read(), 'data')
        prog = os.path.join(dest, 'sub', 'prog')
        with open(prog) as f:
            self.assertEqual(f.read(), 'prog')
        if not iswindows:
            self.assertEqual(stat.S_IMODE(os.stat(prog).st_mode), 0o755)
            self.assertFalse(os.stat(os.path.join(dest, 'sub', 'data.txt')).st_mode & 0o111)
            os.chmod(prog, 0o644)
            dd.make_executable(prog)
            self.assertTrue(os.access(prog, os.X_OK))

        # On Windows os.path.isabs('/evil') is False (no drive letter), so the
        # production code safely extracts it to dest/evil rather than raising.
        unsafe_paths = ['../evil', 'sub/../../evil']
        if not iswindows:
            unsafe_paths.append('/evil')
        for unsafe in unsafe_paths:
            with zipfile.ZipFile(src, 'w') as zf:
                zf.writestr(unsafe, 'evil')
            with self.assertRaises(ValueError):
                dd.extract_zip(src, os.path.join(self.tdir, 'y'))

    def test_download_deps_versions(self) -> None:
        for a, b in (
            ('152.0.4-beta.29', '152.0.4-beta.28'),
            ('152.0.4-beta.30', '152.0.4-beta.29'),
            ('152.0.4-beta.1', '152.0.4-alpha.99'),
            ('152.0.5-beta.1', '152.0.4-beta.30'),
            ('0.15.0', '0.9.0'),
        ):
            self.assertTrue(dd.is_newer(a, b), f'{a} is not newer than {b}')
            self.assertFalse(dd.is_newer(b, a), f'{b} is newer than {a}')
        self.assertFalse(dd.is_newer('0.15.0', '0.15.0'))
        self.assertTrue(dd.is_newer('0.15.0', '0'))

    def test_download_deps_camoucat_release_selection(self) -> None:
        def asset(build: str, os_name: str = '', arch: str = '', prefix: str = 'camoucat') -> dict[str, Any]:
            os_name = os_name or dd.camoucat_os()
            arch = arch or dd.camoucat_arch()
            name = f'{prefix}-152.0.4-{build}-{os_name}.{arch}.zip'
            return {
                'name': name,
                'browser_download_url': f'https://example.com/{name}',
                'digest': f'sha256:{build}-digest',
            }

        other_arch = 'i686' if dd.camoucat_arch() != 'i686' else 'arm64'
        other_os = 'win' if dd.camoucat_os() != 'win' else 'lin'
        releases = [
            {'prerelease': False, 'draft': True, 'assets': [asset('beta.31')]},
            {'prerelease': True, 'assets': [asset('beta.30')]},
            {'prerelease': False, 'assets': [asset('alpha.40')]},
            {
                'prerelease': False,
                'assets': [asset('beta.29'), asset('beta.99', arch=other_arch), asset('beta.98', os_name=other_os), {'name': 'sha256sums.txt'}],
            },
            {'prerelease': False, 'assets': [asset('beta.28')]},
        ]
        original = dd.download_json
        try:
            dd.download_json = lambda *a, **kw: releases
            release = dd.camoucat_installer.latest_release()
            self.assertEqual(release.version, '152.0.4-beta.29')
            self.assertEqual(release.sha256, 'beta.29-digest')
            self.assertEqual(release.url, f'https://example.com/camoucat-152.0.4-beta.29-{dd.camoucat_os()}.{dd.camoucat_arch()}.zip')
            self.assertEqual(dd.camoucat_installer.latest_release(allow_prerelease=True).version, '152.0.4-beta.30')
            dd.download_json = lambda *a, **kw: [{'prerelease': False, 'assets': [asset('beta.29', arch=other_arch)]}]
            with self.assertRaises(ValueError):
                dd.camoucat_installer.latest_release()
            # Releases from before the browser was renamed from camoufox
            dd.download_json = lambda *a, **kw: [{'prerelease': False, 'assets': [asset('beta.27', prefix='camoufox'), asset('beta.26')]}]
            self.assertEqual(dd.camoucat_installer.latest_release().version, '152.0.4-beta.27')
        finally:
            dd.download_json = original

    def test_download_deps_camoucat_backup_repos(self) -> None:
        name = f'camoucat-152.0.4-beta.29-{dd.camoucat_os()}.{dd.camoucat_arch()}.zip'
        backup_releases = [{'prerelease': False, 'assets': [{'name': name, 'browser_download_url': f'https://example.com/{name}'}]}]
        requested: list[str] = []
        missing = {dd.CAMOUCAT_REPO}

        def download_json(url: str, *a: object, **kw: object) -> list[dict[str, Any]]:
            requested.append(url)
            for repo in missing:
                if f'/repos/{repo}/' in url:
                    raise HTTPError(url, 404, 'Not Found', None, None)  # type: ignore[arg-type]
            return backup_releases

        with unittest.mock.patch.object(dd, 'download_json', download_json), redirect_stderr(io.StringIO()):
            # Falls back to the backups when the camoucat repository is not found
            self.assertEqual(dd.camoucat_installer.latest_release().version, '152.0.4-beta.29')
            self.assertEqual(len(requested), 2)
            self.assertIn(f'/repos/{dd.CAMOUCAT_BACKUP_REPOS[0]}/', requested[1])
            self.assertEqual(dd.camoucat_releases()[0], dd.CAMOUCAT_BACKUP_REPOS[0])
            # The camoucat repository itself is used when it is available
            missing.clear()
            requested.clear()
            self.assertEqual(dd.camoucat_releases()[0], dd.CAMOUCAT_REPO)
            self.assertEqual(len(requested), 1)
            # The error is reported when the backups are not found either
            missing.update((dd.CAMOUCAT_REPO,) + dd.CAMOUCAT_BACKUP_REPOS)
            with self.assertRaises(HTTPError):
                dd.camoucat_installer.latest_release()

        def unavailable(url: str, *a: object, **kw: object) -> list[dict[str, Any]]:
            raise HTTPError(url, 503, 'Service Unavailable', None, None)  # type: ignore[arg-type]

        # Other errors are not a reason to use the backups
        with unittest.mock.patch.object(dd, 'download_json', unavailable), self.assertRaises(HTTPError) as cm:
            dd.camoucat_releases()
        self.assertEqual(cm.exception.code, 503)

    def test_download_deps_camoucat_emulated_arch(self) -> None:
        def asset(build: str, arch: str) -> dict[str, Any]:
            name = f'camoucat-152.0.4-{build}-win.{arch}.zip'
            return {'name': name, 'browser_download_url': f'https://example.com/{name}'}

        orig_json, orig_os, orig_arch = dd.download_json, dd.camoucat_os, dd.camoucat_arch
        try:
            # Windows on ARM falls back to x86_64 builds, preferring native builds of the same version
            dd.camoucat_os, dd.camoucat_arch = (lambda: 'win'), (lambda: 'arm64')
            self.assertEqual(dd.camoucat_archs(), ('arm64', 'x86_64'))
            dd.download_json = lambda *a, **kw: [{'prerelease': False, 'assets': [asset('beta.29', 'x86_64'), asset('beta.29', 'i686')]}]
            self.assertEqual(dd.camoucat_installer.latest_release().url, 'https://example.com/camoucat-152.0.4-beta.29-win.x86_64.zip')
            dd.download_json = lambda *a, **kw: [
                {'prerelease': False, 'assets': [asset('beta.30', 'x86_64'), asset('beta.29', 'arm64'), asset('beta.29', 'x86_64')]},
            ]
            self.assertEqual(dd.camoucat_installer.latest_release().version, '152.0.4-beta.30')
            dd.download_json = lambda *a, **kw: [{'prerelease': False, 'assets': [asset('beta.29', 'x86_64'), asset('beta.29', 'arm64')]}]
            self.assertEqual(dd.camoucat_installer.latest_release().url, 'https://example.com/camoucat-152.0.4-beta.29-win.arm64.zip')
            # Other platforms have native builds and no fallbacks
            for os_name, arch in (('lin', 'arm64'), ('mac', 'arm64'), ('mac', 'x86_64'), ('win', 'x86_64')):
                dd.camoucat_os, dd.camoucat_arch = (lambda: os_name), (lambda: arch)  # ruff: ignore[function-uses-loop-variable]
                self.assertEqual(dd.camoucat_archs(), (arch,))
        finally:
            dd.download_json, dd.camoucat_os, dd.camoucat_arch = orig_json, orig_os, orig_arch

    def test_download_deps_camoucat_32bit_linux(self) -> None:
        orig_os, orig_machine, orig_32bit = dd.camoucat_os, dd.platform.machine, dd.is_32bit_userspace
        try:
            dd.camoucat_os = lambda: 'lin'
            for machine, is_32bit, expected in (
                ('x86_64', False, 'x86_64'),
                ('aarch64', False, 'arm64'),
                ('i686', True, ''),
                ('i386', True, ''),
                ('armv7l', True, ''),
                ('armv6l', True, ''),
                # 32-bit userspace on a 64-bit kernel
                ('aarch64', True, ''),
                ('x86_64', True, ''),
            ):
                dd.platform.machine, dd.is_32bit_userspace = (lambda: machine), (lambda: is_32bit)  # ruff: ignore[function-uses-loop-variable]
                if expected:
                    self.assertEqual(dd.camoucat_arch(), expected)
                else:
                    with self.assertRaisesRegex(ValueError, '32-bit Linux'):
                        dd.camoucat_arch()
        finally:
            dd.camoucat_os, dd.platform.machine, dd.is_32bit_userspace = orig_os, orig_machine, orig_32bit

    @unittest.skipIf(iswindows, 'UNIX file permissions are not used on Windows')
    def test_download_deps_camoucat_permissions(self) -> None:
        # Simulate a zip file created without any UNIX file permissions
        version_dir = os.path.join(self.tdir, '152.0.4-beta.29')
        binary = dd.camoucat_installer.payload_path(version_dir)
        lib = os.path.join(version_dir, 'libxul.so')
        os.makedirs(os.path.dirname(binary))
        for path in (binary, lib):
            with open(path, 'w') as f:
                f.write('x')
            os.chmod(path, 0o644)
        dd.camoucat_installer.finalize(version_dir)
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertTrue(os.access(lib, os.X_OK))

    def test_download_deps_camoucat_paths(self) -> None:
        i = dd.camoucat_installer
        version_dir = os.path.join(self.tdir, '152.0.4-beta.29')
        binary = i.payload_path(version_dir)
        self.assertTrue(os.path.basename(binary).startswith('camoucat'))
        self.assertEqual(os.path.basename(dd.camoucat_resource_dir(binary)), 'Resources' if dd.ismacos else '152.0.4-beta.29')
        # Installs from before the browser was renamed from camoufox are still used
        self.assertEqual(os.path.basename(i.install_dir), 'camoufox')
        self.assertFalse(i.is_complete(version_dir))
        legacy = os.path.join(version_dir, *dd.launch_path('camoufox'))
        os.makedirs(os.path.dirname(legacy))
        open(legacy, 'w').close()
        self.assertEqual(i.payload_path(version_dir), legacy)
        self.assertTrue(i.is_complete(version_dir))
        # On macOS the resources are inside the app bundle, which has the old name
        expected = os.path.join(version_dir, 'Camoufox.app', 'Contents', 'Resources') if dd.ismacos else dd.camoucat_resource_dir(binary)
        self.assertEqual(dd.camoucat_resource_dir(legacy), expected)
        os.makedirs(os.path.dirname(binary), exist_ok=True)
        open(binary, 'w').close()
        self.assertEqual(i.payload_path(version_dir), binary)

    def test_download_deps_legacy_names(self) -> None:
        # Names used by calibre from before the browser was renamed from
        # camoufox, which also uses the live version of download_deps
        for old, new in (
            ('camoufox_installer', 'camoucat_installer'),
            ('camoufox_install', 'camoucat_install'),
            ('use_camoufox', 'use_camoucat'),
            ('camoufox_download_needed', 'camoucat_download_needed'),
            ('lock_camoufox_install', 'lock_camoucat_install'),
            ('camoufox_binary', 'camoucat_binary'),
            ('camoufox_resource_dir', 'camoucat_resource_dir'),
            ('camoufox_font_lists', 'camoucat_font_lists'),
            ('system_camoufox', 'system_camoucat'),
            ('Camoufox', 'Camoucat'),
            ('CAMOUFOX_BACKUP_REPOS', 'CAMOUCAT_BACKUP_REPOS'),
        ):
            self.assertIs(getattr(dd, old), getattr(dd, new), old)

    def test_download_deps_system_camoucat(self) -> None:
        self.assertIsNone(dd.system_camoucat())
        self.assertTrue(dd.camoucat_download_needed())
        cdir = os.path.join(self.tdir, 'system', 'camoucat')
        os.makedirs(cdir)
        binary, resource_dir = os.path.join(cdir, 'camoucat-bin'), os.path.join(self.tdir, 'system', 'share')
        os.makedirs(resource_dir)
        spec_path = dd.system_camoucat_config_path()

        def write_spec(spec: object) -> None:
            with open(spec_path, 'w') as f:
                json.dump(spec, f)

        for bad in ([], {'binary': binary}, {'binary': binary, 'resource_dir': 1}):
            write_spec(bad)
            self.assertRaises(ValueError, dd.system_camoucat)
            self.assertFalse(dd.camoucat_download_needed())  # camoucat_install() fails without downloading
        write_spec({'binary': binary, 'resource_dir': resource_dir})
        sc = dd.system_camoucat()
        self.assertEqual(sc, dd.SystemCamoucat(binary, resource_dir))
        self.assertFalse(dd.camoucat_download_needed())
        self.assertRaises(ValueError, dd.camoucat_install)  # no application.ini
        with open(os.path.join(cdir, 'application.ini'), 'w') as f:
            f.write('; A comment\n[App]\nVendor=Camoucat\nVersion=152.0.4-beta.31\n\n[Gecko]\nMinVersion=152.0.4\n')
        self.assertEqual(dd.camoucat_install(), dd.Install(binary, '152.0.4-beta.31'))
        self.assertEqual(dd.camoucat_binary(allow_prerelease=True), binary)
        self.assertEqual(dd.camoucat_resource_dir(binary), resource_dir)
        # An application.ini in the resource dir takes precedence
        with open(os.path.join(resource_dir, 'application.ini'), 'w') as f:
            f.write('[App]\nVersion=../bad\n')
        self.assertRaises(ValueError, dd.camoucat_install)
        with open(os.path.join(resource_dir, 'application.ini'), 'w') as f:
            f.write('[App]\nVersion=153.0-beta.1\n')
        self.assertEqual(dd.camoucat_install().version, '153.0-beta.1')
        # Nothing must have been downloaded
        self.assertFalse(os.path.exists(dd.camoucat_installer.install_dir))

    def test_download_deps_system_camoucat_legacy_config(self) -> None:
        def get_path(name: str, allow_user_override: bool = True) -> str:
            return os.path.join(self.tdir, name)

        with unittest.mock.patch('calibre.utils.resources.get_path', get_path):
            config_path = self.original_system_camoucat_config_path
            self.assertEqual(config_path(), os.path.join(self.tdir, dd.SYSTEM_CAMOUCAT_RESOURCE))
            # Written by calibre from before the browser was renamed from camoufox
            open(os.path.join(self.tdir, dd.SYSTEM_CAMOUFOX_RESOURCE), 'w').close()
            self.assertEqual(config_path(), os.path.join(self.tdir, dd.SYSTEM_CAMOUFOX_RESOURCE))
            open(os.path.join(self.tdir, dd.SYSTEM_CAMOUCAT_RESOURCE), 'w').close()
            self.assertEqual(config_path(), os.path.join(self.tdir, dd.SYSTEM_CAMOUCAT_RESOURCE))

    def test_download_deps_camoucat_font_lists(self) -> None:
        urls: list[str] = []
        response: object = {}

        def download_json(url: str, headers: dict[str, str] | None = None, timeout: float = dd.NETWORK_TIMEOUT) -> object:
            urls.append(url)
            return response

        original = dd.download_json
        try:
            dd.download_json = download_json
            response = {'win': ['Segoe UI', 'Tahoma'], 'lin': ['Arimo']}
            self.assertEqual(dd.camoucat_font_lists('156.0.1-beta.34'), response)
            self.assertEqual(urls, ['https://raw.githubusercontent.com/daijro/camoucat/v156.0.1-beta.34/pythonlib/camoufox/fonts.json'])
            for bad in ([], {'win': 'Segoe UI'}, {'win': ['Segoe UI', 1]}):
                response = bad
                self.assertRaises(ValueError, dd.camoucat_font_lists, '156.0.1-beta.34')
            self.assertRaises(ValueError, dd.camoucat_font_lists, '../main')
        finally:
            dd.download_json = original

    def test_download_deps_camoucat_font_lists_from_pypi(self) -> None:
        font_lists = {'win': ['Segoe UI'], 'mac': ['Helvetica'], 'lin': ['Arimo']}
        (first, first_path), (second, second_path) = dd.FONT_LISTS_PYPI_PACKAGES

        def wheel_for(package: str, path: str = '') -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as zf:
                zf.writestr(f'{package}/__init__.py', '')
                if path:
                    zf.writestr(path, json.dumps(font_lists))
            return buf.getvalue()

        wheels = {first: wheel_for(first, first_path), second: wheel_for(second, second_path)}

        def wheel_url(package: str) -> str:
            return f'https://files.example.com/{package}-0.5.9-py3-none-any.whl'

        def pypi_data(package: str) -> dict[str, Any]:
            return {
                'info': {'version': '0.5.9'},
                'urls': [
                    {'packagetype': 'sdist', 'url': f'https://files.example.com/{package}-0.5.9.tar.gz'},
                    {'packagetype': 'bdist_wheel', 'url': wheel_url(package), 'digests': {'sha256': hashlib.sha256(wheels[package]).hexdigest()}},
                ],
            }

        pypi = {package: pypi_data(package) for package in wheels}
        repo_status = 404
        requested: list[str] = []

        def download_json(url: str, headers: dict[str, str] | None = None, timeout: float = dd.NETWORK_TIMEOUT) -> object:
            self.assertLessEqual(timeout, dd.FONT_LISTS_TIMEOUT)
            if url.startswith('https://raw.githubusercontent.com/'):
                raise HTTPError(url, repo_status, 'error', None, None)  # type: ignore[arg-type]
            for package, data in pypi.items():
                if url == f'https://pypi.org/pypi/{package}/json':
                    return data
            if url.startswith('https://pypi.org/pypi/'):
                raise HTTPError(url, 404, 'Not Found', None, None)  # type: ignore[arg-type]
            self.fail(f'Unexpected URL: {url}')

        def download_data(url: str, headers: dict[str, str] | None = None, timeout: float = dd.NETWORK_TIMEOUT) -> bytes:
            self.assertLessEqual(timeout, dd.FONT_LISTS_TIMEOUT)
            requested.append(url)
            for package, wheel in wheels.items():
                if url == wheel_url(package):
                    return wheel
            self.fail(f'Unexpected URL: {url}')

        with (
            unittest.mock.patch.object(dd, 'download_json', download_json),
            unittest.mock.patch.object(dd, 'download_data', download_data),
            redirect_stderr(io.StringIO()),
        ):
            # Falls back to the first package when the source repository is not found
            self.assertEqual(dd.camoucat_font_lists('159.0-beta.48'), font_lists)
            self.assertEqual(requested, [wheel_url(first)])
            # Then to the next package when a package does not have the font lists
            wheels[first] = wheel_for(first)
            pypi[first] = pypi_data(first)
            requested.clear()
            self.assertEqual(dd.camoucat_font_lists('159.0-beta.48'), font_lists)
            self.assertEqual(requested, [wheel_url(first), wheel_url(second)])
            # And when a package is not on PyPI
            wheels[first] = wheel_for(first, first_path)
            del pypi[first]
            requested.clear()
            self.assertEqual(dd.camoucat_font_lists('159.0-beta.48'), font_lists)
            self.assertEqual(requested, [wheel_url(second)])
            wheels[first] = wheel_for(first)
            pypi[first] = pypi_data(first)
            wheels[second] = wheel_for(second)
            pypi[second] = pypi_data(second)
            with self.assertRaisesRegex(ValueError, 'font lists'):
                dd.camoucat_font_lists('159.0-beta.48')
            # The package must match the checksum PyPI reports for it
            wheels[first] = wheel_for(first, first_path)
            pypi[first] = pypi_data(first)
            pypi[first]['urls'][1]['digests'] = {'sha256': '0' * 64}
            with self.assertRaisesRegex(ValueError, 'checksum'):
                dd.camoucat_font_lists('159.0-beta.48')
            # Other errors are not a reason to use the packages
            repo_status = 503
            with self.assertRaises(HTTPError):
                dd.camoucat_font_lists('159.0-beta.48')

    def test_download_deps_live_module(self) -> None:
        live = types.ModuleType(dd.__name__)
        with (
            unittest.mock.patch.object(dd, 'live', None),
            unittest.mock.patch('calibre.live.load_module', return_value=live) as load_module,
            unittest.mock.patch('calibre.live.start_worker') as start_worker,
        ):
            self.assertIs(dd.live_module(), live)
            self.assertIs(dd.live_module(), live)  # loaded only once
            load_module.assert_called_once()
            self.assertEqual(load_module.call_args.args, (dd.__name__,))
            start_worker.assert_called_once()
        # Live loading is set up the way calibre.live needs it
        self.assertIsInstance(dd.module_version, int)
        self.assertEqual(len(dd.minimum_calibre_version), 3)

    def test_download_deps_browserforge_patching(self) -> None:
        data_dir = os.path.join(self.tdir, 'bf-data')
        os.mkdir(data_dir)
        for name in dd.BROWSERFORGE_DATA_FILES.values():
            with open(os.path.join(data_dir, name), 'w') as f:
                f.write(name)

        class FakeBayesianNetwork:
            def __init__(self, path: str | dd.Path) -> None:
                self.path = str(path)

        datapoints = types.ModuleType(dd.BROWSERFORGE_DATA_PACKAGE)
        for getter, name in dd.BROWSERFORGE_DATA_FILES.items():
            setattr(datapoints, getter, dd.constant_path(dd.Path(os.path.join('packaged', name))))
        bayesian = types.ModuleType('browserforge.bayesian_network')
        bayesian.BayesianNetwork = FakeBayesianNetwork  # type: ignore[attr-defined]
        headers = types.ModuleType('browserforge.headers.generator')
        headers.HeaderGenerator = type(
            'HeaderGenerator',
            (),
            {  # type: ignore[attr-defined]
                'input_generator_network': None,
                'header_generator_network': None,
            },
        )
        for getter in ('get_browser_helper_file', 'get_header_network', 'get_headers_order', 'get_input_network'):
            setattr(headers, getter, getattr(datapoints, getter))
        fingerprints = types.ModuleType('browserforge.fingerprints.generator')
        fingerprints.FingerprintGenerator = type('FingerprintGenerator', (), {'fingerprint_generator_network': None})  # type: ignore[attr-defined]
        fingerprints.get_fingerprint_network = datapoints.get_fingerprint_network  # type: ignore[attr-defined]

        original_modules = {}
        for mod in (datapoints, bayesian, headers, fingerprints):
            original_modules[mod.__name__] = sys.modules.get(mod.__name__)
            sys.modules[mod.__name__] = mod
        original_patched = dd._patched_data_dir
        try:
            dd._patched_data_dir = ''
            dd.patch_browserforge1_data_files(data_dir)
            for getter, name in dd.BROWSERFORGE_DATA_FILES.items():
                self.assertEqual(str(getattr(datapoints, getter)()), os.path.join(data_dir, name))
            self.assertEqual(str(headers.get_input_network()), os.path.join(data_dir, 'input-network-definition.zip'))
            self.assertEqual(str(fingerprints.get_fingerprint_network()), os.path.join(data_dir, 'fingerprint-network-definition.zip'))
            self.assertEqual(headers.HeaderGenerator.input_generator_network.path, os.path.join(data_dir, 'input-network-definition.zip'))
            self.assertEqual(headers.HeaderGenerator.header_generator_network.path, os.path.join(data_dir, 'header-network-definition.zip'))
            self.assertEqual(fingerprints.FingerprintGenerator.fingerprint_generator_network.path, os.path.join(data_dir, 'fingerprint-network-definition.zip'))
        finally:
            dd._patched_data_dir = original_patched
            for name, mod in original_modules.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod

    def test_download_deps_latest_pypi_wheel_in_series(self) -> None:
        def files(version: str, yanked: bool = False) -> list[dict[str, Any]]:
            return [
                {'packagetype': 'sdist', 'url': f'sdist-{version}'},
                {'packagetype': 'bdist_wheel', 'url': f'wheel-{version}', 'yanked': yanked, 'digests': {'sha256': 'x'}},
            ]

        releases = {v: files(v) for v in ('1.2.4', '2.0.0', '2.0.1', '2.0.10', '2.1.0', '20.0.1')}
        releases['2.0.11'] = files('2.0.11', yanked=True)
        releases['2.0.12rc1'] = files('2.0.12rc1')
        releases['2.0.13'] = files('2.0.13')[:1]  # no wheel
        data = {'info': {'version': '2.1.0'}, 'urls': releases['2.1.0'], 'releases': releases}
        with unittest.mock.patch.object(dd, 'download_json', return_value=data):
            self.assertEqual(dd.latest_pypi_wheel('browserforge'), dd.Release('2.1.0', 'wheel-2.1.0', 'x'))
            self.assertEqual(dd.latest_pypi_wheel('browserforge', series='2.0'), dd.Release('2.0.10', 'wheel-2.0.10', 'x'))
            self.assertEqual(dd.latest_pypi_wheel('browserforge', series='2').version, '2.1.0')
            self.assertRaises(ValueError, dd.latest_pypi_wheel, 'browserforge', series='3.0')

    def test_download_deps_browserforge2(self) -> None:
        try:
            import browserforge
            from browserforge.core import generator
            from browserforge.fingerprints import FingerprintGenerator
        except ImportError:
            self.skipTest('browserforge 2 is not installed')
        packaged = os.path.join(os.path.dirname(os.path.abspath(browserforge.__file__)), 'data')
        if not os.path.isdir(packaged):
            self.skipTest('browserforge has no bundled data files')
        self.assertRegex(dd.installed_browserforge_series(), r'^\d+\.\d+$')
        installer = dd.BrowserforgeData(bundled=True)
        self.assertNotEqual(installer.dir_name, dd.BrowserforgeData(bundled=False).dir_name)
        wheel = os.path.join(self.tdir, 'browserforge.whl')
        with zipfile.ZipFile(wheel, 'w') as zf:
            zf.writestr('browserforge/__init__.py', '')
            zf.writestr('browserforge/data/unwanted.txt', '')
            for name in dd.BROWSERFORGE2_DATA_FILES:
                zf.write(os.path.join(packaged, name), 'browserforge/data/' + name)
        data_dir = os.path.join(self.tdir, 'bf2-data')
        os.mkdir(data_dir)
        self.assertFalse(installer.is_complete(data_dir))
        installer.unpack(wheel, data_dir)
        self.assertTrue(installer.is_complete(data_dir))
        self.assertEqual(sorted(os.listdir(data_dir)), sorted(dd.BROWSERFORGE2_DATA_FILES))
        tag = dd.browserforge2_data_tag(data_dir)
        self.assertNotEqual(tag, '0')
        self.assertEqual(tag, dd.browserforge2_data_tag(packaged))
        self.assertEqual(dd.browserforge2_data_tag(self.tdir), '0')

        # Frozen builds keep the data files outside the browserforge package
        with unittest.mock.patch.object(dd.browserforge_installer, 'bundled', True), unittest.mock.patch.dict(os.environ, {'BROWSERFORGE_DATA': data_dir}):
            self.assertEqual(dd.packaged_browserforge_data_dir(), data_dir)

        original = generator._SHARED
        try:
            dd.patch_browserforge2_data_files(data_dir)
            self.assertEqual(str(generator._SHARED.dataset.directory), data_dir)
            fp = FingerprintGenerator(browser='firefox', os=('linux',)).generate()
            self.assertIn('Firefox', fp.navigator.userAgent)
            # Data files in a format this browserforge cannot read are rejected
            # without changing the data files in use
            patched = generator._SHARED
            with open(os.path.join(data_dir, 'manifest.json'), 'r+') as f:
                manifest = json.load(f)
                manifest['format'] = 1000
                f.seek(0), f.truncate()
                json.dump(manifest, f)
            with self.assertRaises(browserforge.DataError):
                dd.patch_browserforge2_data_files(data_dir)
            self.assertIs(generator._SHARED, patched)
        finally:
            generator._SHARED = original

    def test_download_deps_expired_system_certificates(self) -> None:
        # An expired CA certificate in the Windows system store must not hide
        # the valid bundled certificate with the same name
        from urllib.request import HTTPSHandler, OpenerDirector

        from calibre.ai.utils import opener as ai_opener
        from calibre.utils import certgen as cg
        from calibre.utils import https
        from calibre.utils.browser import Browser

        cadir = os.path.join(self.tdir, 'ca')
        os.mkdir(cadir)
        cakey, key = cg.create_key_pair(), cg.create_key_pair()
        careq = cg.create_cert_request(cakey, 'Test CA', basic_constraints='critical,CA:TRUE', digital_key_usage='critical,keyCertSign,cRLSign')
        req = cg.create_cert_request(key, 'test.me', alt_names=('DNS:test.me',))
        cacert = cg.create_ca_cert(careq, cakey)
        expired_cacert = cg.serialize_cert(cg.create_ca_cert(careq, cakey, expire=-1, not_before=-10))
        with open(os.path.join(cadir, 'valid.0'), 'w') as f:
            f.write(cg.serialize_cert(cacert))

        def server_context(name: str, expire: int, not_before: int) -> ssl.SSLContext:
            path = os.path.join(self.tdir, name)
            with open(path, 'w') as f:
                f.write(cg.serialize_key(key) + cg.serialize_cert(cg.create_cert(req, cacert, cakey, expire=expire, not_before=not_before)))
            ans = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ans.load_cert_chain(path)
            return ans

        valid_server, expired_server = server_context('valid.pem', 10, 0), server_context('expired.pem', -1, -10)

        def load_system_store(ctx: ssl.SSLContext, purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH) -> None:
            ctx.load_verify_locations(cadata=expired_cacert)

        def context_of(opener: OpenerDirector) -> ssl.SSLContext:
            return next(vars(h)['_context'] for h in vars(opener)['handlers'] if isinstance(h, HTTPSHandler))

        def handshake(create_context: Callable[[], ssl.SSLContext], server_ctx: ssl.SSLContext, iswindows: bool = True) -> None:
            with (
                unittest.mock.patch.object(dd, 'iswindows', iswindows),
                unittest.mock.patch.object(https, 'iswindows', iswindows),
                unittest.mock.patch.object(ssl.SSLContext, 'load_default_certs', load_system_store),
                unittest.mock.patch.dict(os.environ, {'SSL_CERT_DIR': cadir}),
            ):
                ctx = create_context()
            # The test certificates lack some extensions
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
            to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
            client = ctx.wrap_bio(to_client, to_server, server_hostname='test.me')
            server = server_ctx.wrap_bio(to_server, to_client, server_side=True)
            with self.assertRaises(ssl.SSLWantReadError):
                client.do_handshake()
            with self.assertRaises(ssl.SSLWantReadError):
                server.do_handshake()
            client.do_handshake()

        contexts: dict[str, Callable[[], ssl.SSLContext]] = {
            'https': https.create_ssl_context,
            'download_deps': lambda: context_of(dd.opener()),
            'ai': lambda: context_of(ai_opener()),
            'browser': lambda: Browser().https_handler.ssl_context,
        }
        for name, create_context in contexts.items():
            with self.subTest(name=name):
                handshake(create_context, valid_server)
                with self.assertRaisesRegex(ssl.SSLCertVerificationError, 'expired'):
                    handshake(create_context, valid_server, iswindows=False)
                with self.assertRaisesRegex(ssl.SSLCertVerificationError, 'expired'):
                    handshake(create_context, expired_server)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestDownloadDeps)
