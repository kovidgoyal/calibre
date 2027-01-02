#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Download and install the binary dependencies needed for browser automation, namely,
the Camoucat browser (formerly known as Camoufox) and the data files used by
browserforge to generate fingerprints.

Both are installed into sub directories of :func:`calibre.constants.bin_install_dir`.
An existing install is re-used, with a check for updates performed in a background
thread at most once a day. Any update that is found is installed the next time the
relevant function is called. All of this is safe to do simultaneously from multiple
threads and multiple processes.

Superseded versions are removed only once no process is using them, since a
running browser can open files from its install at any time. Processes mark a
version as in use by holding a shared lock on it, see :class:`VersionLock`.

A failed install is recorded, along with an explanation of what went wrong, and
not tried again for a while, see :class:`InstallFailed`, since installing
camoucat means downloading hundreds of megabytes.

This module is updated live from the calibre website, so that changes to where
the dependencies are downloaded from can reach users without needing a new
calibre release. Everything outside this module that uses it should do so
through the live version of it, see :func:`live_module`.
"""

# These two are read by calibre.live, see live_module()
module_version = 4
minimum_calibre_version = (9, 20, 0)

import errno
import hashlib
import io
import json
import os
import platform
import re
import shutil
import ssl
import stat
import sys
import time
import traceback
import zipfile
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from typing import IO, TYPE_CHECKING, Any, NamedTuple, Self
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, OpenerDirector, ProxyHandler, Request, build_opener

from calibre import get_proxies, human_readable
from calibre.constants import __version__, bin_install_dir, ismacos, iswindows
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.lock import ExclusiveFile, unix_open
from calibre.utils.safe_atexit import remove_dir

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

if iswindows:
    import msvcrt

    from calibre_extensions import winutil
else:
    import fcntl

UPDATE_CHECK_INTERVAL = 24 * 3600  # seconds
INSTALL_LOCK_TIMEOUT = 3600  # seconds, installing camoucat means downloading hundreds of megabytes
METADATA_LOCK_TIMEOUT = 120  # seconds
NETWORK_TIMEOUT = 120  # seconds
FONT_LISTS_TIMEOUT = 20  # seconds
# A failed install is not tried again for this long, see InstallFailed
INSTALL_RETRY_INTERVAL = 3600  # seconds

METADATA_FILE_NAME = 'metadata.json'
# The key in the metadata recording the last failed install
INSTALL_FAILURE_KEY = 'install_failed'
VERSION_LOCK_SUFFIX = '.lock'
VERSION_PAT = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*')

# The browser was called camoufox, with its repository at daijro/camoufox,
# before being renamed to camoucat
CAMOUCAT_REPO = 'daijro/camoucat'
# Repositories with backups of the camoucat releases, used, in order, when the
# camoucat repository is not found, as happened when GitHub removed it
CAMOUCAT_BACKUP_REPOS = ('jo-inc/camofox-browser',)
# The python packages that bundle the font lists, and the paths of the font
# lists in them, in the order they are tried, see camoucat_font_lists(). The
# camoufox package stopped bundling them when the browser was renamed.
FONT_LISTS_PYPI_PACKAGES = (('camoucore', 'camoucore/camoucat/fonts.json'), ('camoufox', 'camoufox/fonts.json'))


def github_api_headers() -> dict[str, str]:
    """The headers to use for requests to the GitHub REST API.

    Unauthenticated requests are rate limited to sixty an hour per source IP address
    and CI runners share their addresses with the rest of the world, so the limit is
    routinely exhausted by unrelated jobs, causing 403 errors. Authenticating with the
    token GitHub Actions provides raises the limit to a thousand an hour per repository.
    This is restricted to CI so that calibre never sends a user's credentials anywhere.

    These headers must not be used for release asset downloads, as those redirect to a
    CDN which both would be sent the Authorization header and rejects requests carrying
    one.
    """
    ans = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
    if os.environ.get('CI', '').lower() == 'true' and (token := os.environ.get('GITHUB_TOKEN')):
        ans['Authorization'] = f'Bearer {token}'
    return ans


BROWSERFORGE_DATA_PACKAGE = 'apify_fingerprint_datapoints'
# Maps the name of the function used to get a data file in the
# apify_fingerprint_datapoints package to the name of the data file itself
BROWSERFORGE_DATA_FILES = {
    'get_browser_helper_file': 'browser-helper-file.json',
    'get_header_network': 'header-network-definition.zip',
    'get_headers_order': 'headers-order.json',
    'get_input_network': 'input-network-definition.zip',
    'get_fingerprint_network': 'fingerprint-network-definition.zip',
}
# browserforge 2 and newer bundle their data files, in a different format, in the
# browserforge package itself, so the data files are taken from that package's wheel
BROWSERFORGE_PACKAGE = 'browserforge'
BROWSERFORGE2_DATA_FILES = ('fingerprint.json.gz', 'headers.json.gz', 'headers-order.json', 'manifest.json')


def debug(*a: object) -> None:
    print(*a, file=sys.stderr, flush=True)


# Networking {{{


@lru_cache(maxsize=2)
def ca_certs_in(cadir: str) -> str:
    """All the PEM encoded certificates in the directory cadir."""
    return '\n'.join(x.read_text(encoding='ascii') for x in sorted(Path(cadir).iterdir()))


def create_ssl_context() -> ssl.SSLContext:
    """A context that verifies servers using the default certificate authorities.

    On Windows, python loads the certificates from the system store into memory,
    while calibre's bundled ones are specified via SSL_CERT_DIR. OpenSSL only
    looks in that directory when there is no certificate with the needed name in
    memory, so an expired certificate in the system store hides the valid
    bundled one, causing verification to fail. When both are in memory, OpenSSL
    uses the valid one, so load the bundled certificates into memory as well.

    This is a copy of the function in calibre.utils.https, as this module is
    also used, via live updates, by calibre versions that do not have that one.
    """
    ans = ssl.create_default_context()
    # SSL_CERT_DIR is not set when CALIBRE_USE_SYSTEM_CERTIFICATES is used
    if iswindows and (cadir := os.environ.get('SSL_CERT_DIR')):
        try:
            ans.load_verify_locations(cadata=ca_certs_in(cadir))
        except OSError, ValueError:
            # The context is still usable, just without the workaround
            print(f'Failed to load the CA certificates in {cadir} with error:', file=sys.stderr)
            traceback.print_exc()
    return ans


def opener(user_agent: str = f'calibre {__version__}') -> OpenerDirector:
    context = create_ssl_context()
    context.set_alpn_protocols(['http/1.1'])  # as is done by the default HTTPSHandler
    ans = build_opener(ProxyHandler(get_proxies(debug=False)), HTTPSHandler(context=context))
    ans.addheaders = [('User-agent', user_agent)]
    return ans


def download_data(url: str, headers: dict[str, str] | None = None, timeout: float = NETWORK_TIMEOUT) -> bytes:
    with opener().open(Request(url, headers=headers or {}), timeout=timeout) as response:
        return response.read()


def download_json(url: str, headers: dict[str, str] | None = None, timeout: float = NETWORK_TIMEOUT) -> Any:  # ruff: ignore[any-type]
    return json.loads(download_data(url, headers, timeout))


def download_file(url: str, dest: str, expected_sha256: str = '', progress: Callable[[int, int], None] | None = None) -> None:
    """Download url to the file dest, verifying its checksum, if known.

    progress, if given, is called with the number of bytes downloaded so far
    and the total number of bytes, which is zero if not known.
    """
    h = hashlib.sha256()
    with opener().open(url, timeout=NETWORK_TIMEOUT) as response, open(dest, 'wb') as output:
        try:
            total = int(response.headers.get('Content-Length') or 0)
        except ValueError:
            total = 0
        done = 0
        while data := response.read(1024 * 1024):
            h.update(data)
            output.write(data)
            if progress is not None:
                done += len(data)
                progress(done, total)
    if expected_sha256 and h.hexdigest() != expected_sha256:
        raise ValueError(f'The data downloaded from {url} does not match its expected SHA-256 checksum')


# }}}

# Unpacking {{{


def safe_extract_path(base: str, name: str) -> str:
    """Return the path to extract the archive member name to, ensuring it is inside base."""
    parts = [x for x in name.replace('\\', '/').split('/') if x and x != '.']
    if not parts or '..' in parts or os.path.isabs(name) or (len(name) > 1 and name[1] == ':'):
        raise ValueError(f'The archive contains a member with the unsafe path: {name}')
    return os.path.join(base, *parts)


def extract_zip(path: str, dest: str) -> None:
    """Extract the zip file at path into the directory dest, preserving UNIX file permissions."""
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            target = safe_extract_path(dest, info.filename)
            # Only zip files created on UNIX systems have meaningful permissions
            mode = (info.external_attr >> 16) if info.create_system == 3 else 0
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if stat.S_ISLNK(mode):
                link_dest = zf.read(info).decode('utf-8')
                resolved = os.path.normpath(os.path.join(os.path.dirname(target), link_dest))
                if resolved != dest and not resolved.startswith(dest + os.sep):
                    raise ValueError(f'The archive contains the symlink {info.filename} pointing outside it: {link_dest}')
                if iswindows:
                    raise ValueError(f'The archive contains the symlink {info.filename} which cannot be extracted on Windows')
                os.symlink(link_dest, target)
                continue
            with zf.open(info) as src, open(target, 'wb') as output:
                shutil.copyfileobj(src, output)
            if mode and not iswindows:
                os.chmod(target, stat.S_IMODE(mode))


def make_executable(path: str) -> None:
    if not iswindows and not os.access(path, os.X_OK):
        os.chmod(path, 0o755)


# }}}


def wheel_in(version: str, files: list[dict[str, Any]]) -> Release | None:
    for f in files:
        if f.get('packagetype') == 'bdist_wheel' and not f.get('yanked'):
            return Release(version, f['url'], (f.get('digests') or {}).get('sha256', ''))
    return None


def latest_pypi_wheel(package: str, timeout: float = NETWORK_TIMEOUT, series: str = '') -> Release:
    """The wheel of the latest release of package on PyPI. If series is specified,
    for example 2.0, the latest non pre-release in that series is used instead."""
    data = download_json(f'https://pypi.org/pypi/{package}/json', timeout=timeout)
    if not series:
        version = data['info']['version']
        if (ans := wheel_in(version, data.get('urls', ()))) is not None:
            return ans
        raise ValueError(f'No wheel found for {package} {version} on PyPI')
    candidates = [v for v in (data.get('releases') or {}) if re.fullmatch(r'\d+(\.\d+)*', v) and (v == series or v.startswith(series + '.'))]
    for version in sorted(candidates, key=version_sort_key, reverse=True):
        if (ans := wheel_in(version, data['releases'][version])) is not None:
            return ans
    raise ValueError(f'No wheel found for {package} {series}.x on PyPI')


# Version numbers {{{


def version_sort_key(version: str) -> tuple[int, ...]:
    """Sort key for version numbers such as 152.0.4-beta.29 and 0.15.0.

    Non-numeric components are ordered alphabetically, so that, for example,
    alpha builds sort before beta builds.
    """
    ans = []
    for part in re.split(r'[.-]', version):
        ans.append(int(part) if part.isdigit() else ord(part[:1].lower() or ' ') - 1024)
    return tuple(ans)


def is_newer(candidate: str, than: str) -> bool:
    return version_sort_key(candidate) > version_sort_key(than)


# }}}


class Release(NamedTuple):
    version: str
    url: str
    sha256: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {'version': self.version, 'url': self.url, 'sha256': self.sha256}


class Install(NamedTuple):
    path: str
    version: str


class InstallProgress(NamedTuple):
    stage: str  # downloading or unpacking
    done: int = 0  # bytes downloaded so far
    total: int = 0  # bytes to download, zero if not known


class InstallFailed(Exception):
    """Installing a dependency failed, either just now or recently enough that
    it is not tried again until retry_at.

    message explains what went wrong and, when possible, how to fix it. details
    is the traceback of the original failure.
    """

    def __init__(self, message: str, details: str = '', retry_at: float = 0) -> None:
        super().__init__(message)
        self.message, self.details, self.retry_at = message, details, retry_at


# Windows error codes, as found in OSError.winerror
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_HANDLE_DISK_FULL = 39
ERROR_DISK_FULL = 112
ERROR_FILENAME_EXCED_RANGE = 206


def free_disk_space(path: str) -> int | None:
    """The free space on the drive containing path, which need not exist yet."""
    while path:
        try:
            return shutil.disk_usage(path).free
        except OSError:
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
    return None


def install_failure_advice(err: BaseException, install_dir: str, space_needed: int = 0) -> str:
    """How to fix the problem that caused err, or the empty string if not known."""
    winerror: int | None = getattr(err, 'winerror', None)
    err_no: int | None = getattr(err, 'errno', None)
    if err_no == errno.ENOSPC or winerror in (ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL):
        ans = f'There is not enough free space on the drive containing {install_dir}.'
        if space_needed:
            ans += f' About {human_readable(space_needed)} of free space is needed'
            if (free := free_disk_space(install_dir)) is not None:
                ans += f', there is {human_readable(free)} free now'
            ans += '.'
        return ans
    if err_no == errno.ENAMETOOLONG or winerror == ERROR_FILENAME_EXCED_RANGE:
        return f'The path of the folder {install_dir} is too long, move calibre, or its data if it is a portable install, to a folder with a shorter path.'
    if isinstance(err, PermissionError) or winerror in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
        if iswindows:
            return (
                'Access to a file was denied. This is usually caused by antivirus software scanning or locking the newly downloaded'
                f' files. Try adding an exception for the folder {install_dir} to your antivirus software.'
            )
        return f'Access to a file was denied. Check that you are allowed to create files in the folder {install_dir}.'
    if isinstance(err, (URLError, TimeoutError, ConnectionError)):
        return 'Check your internet connection and, if you use one, your proxy settings.'
    return ''


def explain_install_failure(display_name: str, err: BaseException, install_dir: str, space_needed: int = 0) -> str:
    """A description of the failure to install display_name with the error err,
    including how to fix it, when that is known."""
    ans = f'Failed to install {display_name} with error: {err}'
    if advice := install_failure_advice(err, install_dir, space_needed):
        ans += f'. {advice}'
    return ans


def retry_note(retry_at: float) -> str:
    return f' Installing will be tried again after {time.strftime("%H:%M", time.localtime(retry_at))}.'


def install_root() -> str:
    """The directory in which all downloaded dependencies are installed. Overridden in tests."""
    return bin_install_dir()


def open_shared_lock(path: str) -> IO[bytes]:
    """Open path, creating it if needed, holding a lock on it that any number of
    processes can hold at once, but that stops :func:`remove_version_if_unused`
    from removing the version it belongs to."""
    if iswindows:
        # Not sharing delete access means the file cannot be deleted while
        # this handle is open, which is what remove_version_if_unused() checks
        h = winutil.create_file(path, winutil.GENERIC_READ, winutil.FILE_SHARE_READ, winutil.OPEN_ALWAYS, winutil.FILE_ATTRIBUTE_NORMAL)
        fd = msvcrt.open_osfhandle(int(h), os.O_RDONLY)
        ans = os.fdopen(fd, 'rb')
        h.detach()
        return ans
    ans = unix_open(path)
    try:
        # Never blocks as exclusive locks are only taken, briefly, by
        # remove_version_if_unused() which, like the callers of this function,
        # runs with the metadata file locked
        fcntl.flock(ans.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        ans.close()
        raise
    return ans


def remove_version_if_unused(version_dir: str) -> bool:
    """Remove version_dir and its lock file unless some process holds a
    :class:`VersionLock` on it. Returns False if it is in use. Must only be
    called with the metadata file locked."""
    lock_path = version_dir + VERSION_LOCK_SUFFIX
    if iswindows:
        try:
            os.remove(lock_path)
        except FileNotFoundError:
            pass
        except PermissionError:
            return False  # held open by a process using this version
        remove_dir(version_dir)
        return True
    try:
        f = open(lock_path, 'rb')  # ruff: ignore[open-file-without-context-manager]
    except FileNotFoundError:
        remove_dir(version_dir)
        return True
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        remove_dir(version_dir)
        os.remove(lock_path)
    return True


class VersionLock:
    """Stops an installed version being removed by updates, for as long as it
    is held. Hold one for as long as anything uses the files of the install,
    a running browser, for instance, since it can open them at any time.

    Released by :meth:`release`, using this object as a context manager, or
    the process exiting.
    """

    def __init__(self, version_dir: str) -> None:
        self.file: IO[bytes] | None = open_shared_lock(version_dir + VERSION_LOCK_SUFFIX)

    def fileno(self) -> int:
        """The descriptor of the open lock file. On POSIX a child process given
        a copy of it keeps the lock held until both it and we release it."""
        if self.file is None:
            raise ValueError('This lock has been released')
        return self.file.fileno()

    def release(self) -> None:
        f, self.file = self.file, None
        if f is not None:
            f.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


def read_metadata(f: IO[bytes]) -> dict[str, Any]:
    f.seek(0)
    raw = f.read()
    if not raw:
        return {}
    try:
        ans = json.loads(raw)
    except ValueError:  # corrupted metadata, treat as if nothing is installed
        return {}
    return ans if isinstance(ans, dict) else {}


def write_metadata(f: IO[bytes], metadata: dict[str, Any]) -> None:
    f.seek(0)
    f.truncate()
    f.write(json.dumps(metadata, indent=2).encode('utf-8'))
    f.flush()


class Installer:
    """Manages the download and installation of a single dependency.

    The install lives in ``<install_root()>/<dir_name>/<version>`` with the state of
    the install recorded in ``<install_root()>/<dir_name>/metadata.json``. That file
    doubles as the lock file used to make installs safe against simultaneous
    access from multiple processes. Each version also has a
    ``<version>.lock`` file used to mark it as in use, see :class:`VersionLock`.
    """

    # Used in messages to the user
    display_name = ''
    # The approximate amount of disk space installing needs, zero if not known
    space_needed = 0

    def __init__(self, name: str, dir_name: str = '') -> None:
        self.name = name
        self.dir_name = dir_name or name
        self.display_name = self.display_name or name
        # Serializes calls in this process, cross process serialization is done
        # via a lock on the metadata file
        self.thread_lock = Lock()
        self.update_check_lock = Lock()
        self.update_check_running = False
        # How far along an install being done by this process is, None if this
        # process is not installing anything. Read from other threads.
        self.install_progress: InstallProgress | None = None

    # Implemented by subclasses {{{

    def latest_release(self, **kw: Any) -> Release:  # ruff: ignore[any-type]
        raise NotImplementedError('Must be implemented by subclass')

    def unpack(self, downloaded_file: str, dest: str) -> None:
        raise NotImplementedError('Must be implemented by subclass')

    def payload_path(self, version_dir: str) -> str:
        """The path returned to the caller for an install in version_dir."""
        raise NotImplementedError('Must be implemented by subclass')

    def is_complete(self, version_dir: str) -> bool:
        """Whether the install in version_dir contains everything it should."""
        raise NotImplementedError('Must be implemented by subclass')

    def finalize(self, version_dir: str) -> None:
        """Called after unpacking, before the install is made live."""

    # }}}

    # Filesystem layout {{{

    @property
    def install_dir(self) -> str:
        """The directory containing all installed versions, which may not exist."""
        return os.path.join(install_root(), self.dir_name)

    @property
    def base(self) -> str:
        ans = self.install_dir
        os.makedirs(ans, exist_ok=True)
        return ans

    def version_dir(self, version: str) -> str:
        if VERSION_PAT.fullmatch(version) is None:
            raise ValueError(f'The version {version!r} of {self.name} is not a valid version number')
        return os.path.join(self.base, version)

    def is_installed(self, version: str) -> bool:
        if not version:
            return False
        try:
            version_dir = self.version_dir(version)
        except ValueError:
            return False
        return os.path.isdir(version_dir) and self.is_complete(version_dir)

    def is_present(self) -> bool:
        """Whether some version is installed, so that using this dependency
        does not need anything to be downloaded. Does not lock anything or
        create any files, so it is cheap enough to call from the GUI thread,
        but the answer can be out of date by the time it is acted upon."""
        try:
            with open(os.path.join(self.install_dir, METADATA_FILE_NAME), 'rb') as f:
                metadata = read_metadata(f)
        except FileNotFoundError:
            return False
        except OSError:
            # On Windows the metadata file cannot be read while another process
            # has it locked, so look for a complete install directly
            try:
                names = os.listdir(self.install_dir)
            except OSError:
                return False
            return any(self.is_installed(x) for x in names)
        return self.is_installed(metadata.get('version', ''))

    def remove_unused_versions(self, keep: str) -> None:
        """Remove all versions other than keep that are not in use. Those that
        are in use are tried again on the next call."""
        base = self.base
        names = os.listdir(base)
        candidates = {x for x in names if x != keep and os.path.isdir(os.path.join(base, x))}
        # Lock files whose version directory is already gone
        candidates.update(x[: -len(VERSION_LOCK_SUFFIX)] for x in names if x.endswith(VERSION_LOCK_SUFFIX))
        candidates.discard(keep)
        for x in candidates:
            try:
                remove_version_if_unused(os.path.join(base, x))
            except OSError:
                debug(f'Failed to remove the unused {self.name} install {x} with error:')
                traceback.print_exc()

    # }}}

    def install_files(self, release: Release) -> None:
        """Download and unpack release, making it live only once it is complete."""
        dest = self.version_dir(release.version)
        base = self.base
        # A left over from an earlier install of this version that is not
        # referred to by the metadata, re-use it if it is still in use
        if not remove_version_if_unused(dest) and self.is_complete(dest):
            return

        def progress(done: int, total: int) -> None:
            self.install_progress = InstallProgress('downloading', done, total)

        self.install_progress = InstallProgress('downloading')
        try:
            with TemporaryDirectory('-install', self.name, dir=base) as tdir:
                downloaded = os.path.join(tdir, 'download')
                download_file(release.url, downloaded, release.sha256, progress=progress)
                self.install_progress = InstallProgress('unpacking')
                unpacked = os.path.join(tdir, 'unpacked')
                os.mkdir(unpacked)
                self.unpack(downloaded, unpacked)
                os.remove(downloaded)
                if not self.is_complete(unpacked):
                    raise ValueError(f'The {self.name} package downloaded from {release.url} is missing needed files')
                self.finalize(unpacked)
                if os.path.exists(dest):
                    # Not fully removed above, no running process is using it
                    os.rename(dest, os.path.join(tdir, 'previous'))
                os.rename(unpacked, dest)
        finally:
            self.install_progress = None

    def install(self, f: IO[bytes], release: Release, metadata: dict[str, Any]) -> dict[str, Any]:
        self.install_files(release)
        metadata = dict(metadata)
        metadata.update(release.as_dict())
        metadata['installed_at'] = metadata['last_update_check'] = time.time()
        metadata.pop('update_available', None)
        metadata.pop(INSTALL_FAILURE_KEY, None)
        write_metadata(f, metadata)
        return metadata

    # Failed installs {{{

    def raise_if_failed_recently(self, metadata: dict[str, Any]) -> None:
        """Raise InstallFailed if installing failed too recently to try again."""
        failure = metadata.get(INSTALL_FAILURE_KEY)
        if not isinstance(failure, dict):
            return
        failed_at = failure.get('failed_at')
        if not isinstance(failed_at, (int, float)) or not 0 <= time.time() - failed_at < INSTALL_RETRY_INTERVAL:
            return
        retry_at = failed_at + INSTALL_RETRY_INTERVAL
        message = str(failure.get('message') or f'Failed to install {self.display_name}')
        raise InstallFailed(message + retry_note(retry_at), str(failure.get('details') or ''), retry_at)

    def install_or_record_failure(self, f: IO[bytes], release: Release, metadata: dict[str, Any]) -> dict[str, Any]:
        """Install release, recording any failure in the metadata, so that it is
        not tried again until INSTALL_RETRY_INTERVAL has passed and raising
        InstallFailed with an explanation of what went wrong."""
        try:
            return self.install(f, release, metadata)
        except Exception as err:
            details = traceback.format_exc()
            message = explain_install_failure(self.display_name, err, self.install_dir, self.space_needed)
            failed_at = time.time()
            metadata = dict(metadata)
            metadata[INSTALL_FAILURE_KEY] = {'failed_at': failed_at, 'version': release.version, 'message': message, 'details': details}
            try:
                write_metadata(f, metadata)
            except OSError:
                # For example, when the disk is full, which is likely what
                # the original failure was about
                debug(f'Failed to record the failure to install {self.name} with error:')
                traceback.print_exc()
            retry_at = failed_at + INSTALL_RETRY_INTERVAL
            raise InstallFailed(message + retry_note(retry_at), details, retry_at) from err

    def forget_install_failure(self) -> None:
        """Have the next call try installing again, even if the last attempt failed recently."""
        with self.thread_lock, ExclusiveFile(self.metadata_path, timeout=INSTALL_LOCK_TIMEOUT) as f:
            metadata = read_metadata(f)
            if metadata.pop(INSTALL_FAILURE_KEY, None) is not None:
                write_metadata(f, metadata)

    # }}}

    def apply_pending_update(self, f: IO[bytes], metadata: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.install(f, Release(update['version'], update['url'], update.get('sha256', '')), metadata)
        except Exception:
            # The existing install is still usable, so report the failure and
            # dont try again for a day
            debug(f'Failed to update {self.name} to {update["version"]} with error:')
            traceback.print_exc()
            metadata = dict(metadata)
            update = dict(update)
            update['failed_at'] = time.time()
            metadata['update_available'] = update
            write_metadata(f, metadata)
            return metadata

    def pending_update(self, metadata: dict[str, Any]) -> dict[str, Any] | None:
        update = metadata.get('update_available')
        if not isinstance(update, dict) or not update.get('version') or not update.get('url'):
            return None
        if update['version'] == metadata.get('version'):
            return None
        failed_at = update.get('failed_at') or 0
        if time.time() - failed_at < UPDATE_CHECK_INTERVAL:
            return None
        return update

    def ensure_installed(self, f: IO[bytes], kw: dict[str, Any]) -> tuple[str, bool]:
        """Install or update as needed, returning the version to use and whether
        an update check is due. Must be called with the metadata file locked."""
        needs_update_check = False
        metadata = read_metadata(f)
        if not self.is_installed(metadata.get('version', '')):
            self.raise_if_failed_recently(metadata)
            metadata = self.install_or_record_failure(f, self.latest_release(**kw), metadata)
        else:
            if (update := self.pending_update(metadata)) is not None:
                metadata = self.apply_pending_update(f, metadata, update)
            needs_update_check = self.pending_update(metadata) is None and time.time() - (metadata.get('last_update_check') or 0) > UPDATE_CHECK_INTERVAL
        version = metadata['version']
        self.remove_unused_versions(version)
        return version, needs_update_check

    def __call__(self, **kw: Any) -> Install:  # ruff: ignore[any-type]
        """Return the installed dependency, installing or updating it as needed.

        The returned install can be removed by an update at any time, use
        :meth:`use` when it is going to be used for any length of time.
        """
        with self.thread_lock, ExclusiveFile(self.metadata_path, timeout=INSTALL_LOCK_TIMEOUT) as f:
            version, needs_update_check = self.ensure_installed(f, kw)
        if needs_update_check:
            self.start_update_check(kw)
        return Install(self.payload_path(self.version_dir(version)), version)

    def use(self, **kw: Any) -> tuple[Install, VersionLock]:  # ruff: ignore[any-type]
        """Like calling this object, except that the returned install is not
        removed by updates until the returned lock is released."""
        with self.thread_lock, ExclusiveFile(self.metadata_path, timeout=INSTALL_LOCK_TIMEOUT) as f:
            version, needs_update_check = self.ensure_installed(f, kw)
            version_dir = self.version_dir(version)
            lock = VersionLock(version_dir)
        if needs_update_check:
            self.start_update_check(kw)
        return Install(self.payload_path(version_dir), version), lock

    def lock_install(self, install: Install) -> VersionLock | None:
        """Stop an install obtained earlier, possibly by another process, from
        being removed by updates. Returns None if install was not made by this
        installer or has already been removed."""
        if VERSION_PAT.fullmatch(install.version) is None:
            return None
        version_dir = os.path.join(self.install_dir, install.version)
        if not os.path.isdir(version_dir) or os.path.normcase(os.path.abspath(install.path)) != os.path.normcase(
            os.path.abspath(self.payload_path(version_dir))
        ):
            return None
        with self.thread_lock, ExclusiveFile(self.metadata_path, timeout=INSTALL_LOCK_TIMEOUT):
            # Checked again now that it cannot be removed while being locked
            if not self.is_installed(install.version):
                return None
            return VersionLock(version_dir)

    @property
    def metadata_path(self) -> str:
        return os.path.join(self.base, METADATA_FILE_NAME)

    # Checking for updates in the background {{{

    def start_update_check(self, kw: dict[str, Any]) -> None:
        with self.update_check_lock:
            if self.update_check_running:
                return
            self.update_check_running = True
        Thread(target=self.run_update_check, args=(kw,), name=f'Check{self.name.capitalize()}', daemon=True).start()

    def run_update_check(self, kw: dict[str, Any]) -> None:
        try:
            self.check_for_update(kw)
        except Exception:
            debug(f'Checking for an update to {self.name} failed with error:')
            traceback.print_exc()
        finally:
            with self.update_check_lock:
                self.update_check_running = False

    def check_for_update(self, kw: dict[str, Any]) -> None:
        # Record the time of the check before querying the network so that a
        # persistent network failure does not cause a check on every call
        with ExclusiveFile(self.metadata_path, timeout=METADATA_LOCK_TIMEOUT) as f:
            metadata = read_metadata(f)
            if time.time() - (metadata.get('last_update_check') or 0) <= UPDATE_CHECK_INTERVAL:
                return  # another process checked while we were waiting for the lock
            metadata['last_update_check'] = time.time()
            write_metadata(f, metadata)
        release = self.latest_release(**kw)
        with ExclusiveFile(self.metadata_path, timeout=METADATA_LOCK_TIMEOUT) as f:
            metadata = read_metadata(f)
            # Never go backwards, the installed version can be newer than the
            # latest available one, for example, when a pre-release is installed
            if is_newer(release.version, metadata.get('version') or ''):
                metadata['update_available'] = release.as_dict()
            else:
                metadata.pop('update_available', None)
            write_metadata(f, metadata)

    # }}}


# Camoucat {{{


def camoucat_os() -> str:
    return 'win' if iswindows else ('mac' if ismacos else 'lin')


ARCH_MAP = {
    'amd64': 'x86_64',
    'x86_64': 'x86_64',
    'x86': 'x86_64',
    'i686': 'i686',
    'i386': 'i686',
    'arm64': 'arm64',
    'aarch64': 'arm64',
}


def is_32bit_userspace() -> bool:
    # platform.machine() reports the kernel architecture, which can be 64-bit
    # even when userspace is 32-bit, for example, on Raspberry Pi OS
    return sys.maxsize <= 2**32


def camoucat_arch() -> str:
    machine = platform.machine().lower()
    if camoucat_os() == 'lin' and (is_32bit_userspace() or machine in ('i386', 'i686', 'x86') or machine.startswith('armv')):
        raise ValueError(
            'The camoucat browser is not available for 32-bit Linux systems, it needs a 64-bit (x86_64 or arm64) operating system.'
            f' This system is {machine}, with a {"32" if is_32bit_userspace() else "64"}-bit userspace.'
        )
    ans = ARCH_MAP.get(machine)
    if ans is None:
        raise ValueError(f'The CPU architecture {machine} is not supported by camoucat')
    return ans


# Architectures to fall back to when there is no camoucat build for the native
# architecture. Windows on ARM can run x86_64 binaries via emulation and
# camoucat does not provide win.arm64 builds.
CAMOUCAT_EMULATED_ARCHS: dict[tuple[str, str], tuple[str, ...]] = {
    ('win', 'arm64'): ('x86_64',),
}


def camoucat_archs() -> tuple[str, ...]:
    """The architectures whose camoucat builds can be used, in order of preference."""
    native = camoucat_arch()
    return (native,) + CAMOUCAT_EMULATED_ARCHS.get((camoucat_os(), native), ())


def launch_path(name: str) -> tuple[str, ...]:
    """The path of the executable of the browser called name relative to the install directory."""
    return (f'{name}.exe',) if iswindows else ((f'{name.capitalize()}.app', 'Contents', 'MacOS', name) if ismacos else (f'{name}-bin',))


# The paths of the browser executable relative to the install directory, in
# order of preference. Releases from before the rename use the old name.
LAUNCH_PATHS = launch_path('camoucat'), launch_path('camoufox')


@lru_cache(maxsize=2)
def camoucat_asset_pattern(os_name: str, archs: tuple[str, ...]) -> re.Pattern[str]:
    arch = '|'.join(map(re.escape, archs))
    # Releases from before the rename are named camoufox-*
    return re.compile(rf'camou(?:cat|fox)-(?P<version>[^-]+)-(?P<build>[^-]+)-{re.escape(os_name)}\.(?P<arch>{arch})\.zip')


def camoucat_releases() -> tuple[str, list[dict[str, Any]]]:
    """The GitHub releases of camoucat and the repository they came from,
    falling back to the backups of them if the camoucat repository is not found."""
    repo, backups = CAMOUCAT_REPO, list(CAMOUCAT_BACKUP_REPOS)
    while True:
        try:
            return repo, download_json(f'https://api.github.com/repos/{repo}/releases?per_page=50', github_api_headers())
        except HTTPError as e:
            if e.code != 404 or not backups:
                raise
            debug(f'The camoucat releases in {repo} were not found, using the backups in {backups[0]} instead')
            repo = backups.pop(0)


class Camoucat(Installer):
    display_name = 'the Camoucat browser'
    # The download is about 1.8 GB, unpacking to about 3.3 GB, both of
    # which are present at the same time
    space_needed = 5 * 1024**3

    def __init__(self) -> None:
        # Installed in the directory used from before the rename, so that
        # existing installs continue to be used
        super().__init__('camoucat', dir_name='camoufox')

    def latest_release(self, allow_prerelease: bool = False, **kw: Any) -> Release:  # ruff: ignore[any-type]
        os_name, archs = camoucat_os(), camoucat_archs()
        pat = camoucat_asset_pattern(os_name, archs)
        repo, releases = camoucat_releases()
        ans: Release | None = None
        ans_key: tuple[tuple[int, ...], int] = ((), 0)
        for release in releases:
            if release.get('draft'):
                continue
            for asset in release.get('assets', ()):
                m = pat.fullmatch(asset.get('name') or '')
                if m is None:
                    continue
                build = m.group('build')
                if not allow_prerelease and (release.get('prerelease') or build.split('.')[0].lower() == 'alpha'):
                    continue
                version = m.group('version') + '-' + build
                # Prefer the newest version and for the same version, the native architecture
                key = version_sort_key(version), -archs.index(m.group('arch'))
                if ans is None or key > ans_key:
                    # GitHub reports asset checksums as: sha256:hexdigest
                    sha256 = (asset.get('digest') or '').partition('sha256:')[2]
                    ans, ans_key = Release(version, asset['browser_download_url'], sha256), key
        if ans is None:
            raise ValueError(f'No camoucat release for {" or ".join(f"{os_name}.{a}" for a in archs)} found in {repo}')
        return ans

    def unpack(self, downloaded_file: str, dest: str) -> None:
        extract_zip(downloaded_file, dest)

    def payload_path(self, version_dir: str) -> str:
        for path in LAUNCH_PATHS:
            if os.path.exists(ans := os.path.join(version_dir, *path)):
                return ans
        return os.path.join(version_dir, *LAUNCH_PATHS[0])

    def is_complete(self, version_dir: str) -> bool:
        return os.path.exists(self.payload_path(version_dir))

    def finalize(self, version_dir: str) -> None:
        if iswindows:
            return
        if not os.access(self.payload_path(version_dir), os.X_OK):
            # The zip file was created without UNIX file permissions. camoucat
            # needs both its various executables and its shared libraries to be
            # marked executable, so mark everything executable.
            for dirpath, dirnames, filenames in os.walk(version_dir):
                for x in dirnames + filenames:
                    make_executable(os.path.join(dirpath, x))


camoucat_installer = Camoucat()


# Linux distro maintainers can have calibre use a distro provided camoucat
# instead of downloading it, with: setup.py resources --system-camoucat, which
# records the paths in the file below, though that is not a good idea, since
# camoucat needs to be kept up to date to defeat evolving bot detection. The
# file written by calibre from before the rename is also used.
SYSTEM_CAMOUCAT_RESOURCE = 'system-camoucat.json'
SYSTEM_CAMOUFOX_RESOURCE = 'system-camoufox.json'


class SystemCamoucat(NamedTuple):
    binary: str
    resource_dir: str


def system_camoucat_config_path() -> str:
    """The path to the file specifying a system camoucat, which may not exist. Overridden in tests."""
    from calibre.utils.resources import get_path

    ans = get_path(SYSTEM_CAMOUCAT_RESOURCE, allow_user_override=False)
    if not os.path.exists(ans) and os.path.exists(legacy := get_path(SYSTEM_CAMOUFOX_RESOURCE, allow_user_override=False)):
        return legacy
    return ans


def system_camoucat() -> SystemCamoucat | None:
    """The system camoucat calibre was built to use, or None if it should download its own."""
    path = system_camoucat_config_path()
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f'The system camoucat specification in {path} is not a JSON object')  # ruff: ignore[type-check-without-type-error]
    binary, resource_dir = data.get('binary'), data.get('resource_dir')
    if not isinstance(binary, str) or not binary or not isinstance(resource_dir, str) or not resource_dir:
        raise ValueError(f'The system camoucat specification in {path} does not specify both binary and resource_dir')
    return SystemCamoucat(binary, resource_dir)


def system_camoucat_version(sc: SystemCamoucat) -> str:
    """Read the version of the system camoucat from the application.ini file that is part of every Firefox install."""
    from configparser import ConfigParser

    for d in (sc.resource_dir, os.path.dirname(sc.binary), os.path.dirname(os.path.realpath(sc.binary))):
        path = os.path.join(d, 'application.ini')
        try:
            with open(path, encoding='utf-8') as f:
                raw = f.read()
        except FileNotFoundError:
            continue
        cp = ConfigParser(interpolation=None, strict=False)
        cp.read_string(raw, source=path)
        version = cp.get('App', 'Version', fallback='').strip()
        if VERSION_PAT.fullmatch(version) is None:
            raise ValueError(f'The camoucat application.ini file {path} does not contain a valid version: {version!r}')
        return version
    raise ValueError(f'Could not find the application.ini file for the system camoucat at {sc.binary} in {sc.resource_dir}')


def camoucat_install(allow_prerelease: bool = False) -> Install:
    """Return the camoucat install to use, downloading it if needed.

    By default only stable camoucat releases are used, set allow_prerelease to
    use the newest release, even if it is a pre-release. If calibre was built to
    use a system camoucat, that is used instead and nothing is downloaded.
    """
    if (sc := system_camoucat()) is not None:
        return Install(sc.binary, system_camoucat_version(sc))
    return camoucat_installer(allow_prerelease=allow_prerelease)


def use_camoucat(allow_prerelease: bool = False) -> tuple[Install, VersionLock | None]:
    """Like :func:`camoucat_install` except that the install is not removed by
    updates until the returned lock is released. The lock is None for a system
    camoucat, which calibre never removes."""
    if (sc := system_camoucat()) is not None:
        return Install(sc.binary, system_camoucat_version(sc)), None
    return camoucat_installer.use(allow_prerelease=allow_prerelease)


def camoucat_download_needed() -> bool:
    """Whether using camoucat means first downloading it, as calibre was not
    built to use a system camoucat and none has been downloaded yet. Downloads
    nothing itself, see :meth:`Installer.is_present`."""
    try:
        sc = system_camoucat()
    except OSError, ValueError:
        # A broken system camoucat specification causes camoucat_install()
        # to fail, rather than to download anything
        return False
    return sc is None and not camoucat_installer.is_present()


live: ModuleType | None = None


def live_module() -> ModuleType:
    """The live version of this module, which is either this one or a newer one
    downloaded from the calibre website. Any newer version is checked for in
    the background, for use from the next time calibre is run."""
    global live
    if live is None:
        from calibre.live import Strategy, load_module, start_worker

        start_worker()
        live = load_module(__name__, strategy=Strategy.fast)
    return live


def lock_camoucat_install(install: Install) -> VersionLock | None:
    """Stop install, as returned by :func:`camoucat_install`, possibly in another
    process, from being removed by updates. Returns None if install is not one
    downloaded by calibre or has already been removed."""
    return camoucat_installer.lock_install(install)


def camoucat_binary(allow_prerelease: bool = False) -> str:
    """Return the full path to the camoucat browser executable, downloading it if needed.

    See :func:`camoucat_install` for the meaning of allow_prerelease.
    """
    return camoucat_install(allow_prerelease=allow_prerelease).path


def camoucat_resource_dir(binary_path: str) -> str:
    """The directory containing the resources (fonts, fontconfig, properties.json)
    that go with the camoucat executable at binary_path."""
    if (sc := system_camoucat()) is not None and sc.binary == binary_path:
        return sc.resource_dir
    ans = os.path.dirname(binary_path)
    if ismacos:  # binary_path is inside Camoucat.app/Contents/MacOS
        ans = os.path.join(os.path.dirname(ans), 'Resources')
    return ans


def camoucat_font_lists(version: str) -> dict[str, list[str]]:
    """The font families upstream camoucat reports for each OS, keyed by win,
    mac and lin, for the specified camoucat version. Downloaded from the
    camoucat source repository, as newer camoucat bundles do not record which
    fonts belong to which OS, except on Linux. Newer versions of the source
    repository no longer have the font lists, for those, and if the source
    repository is not found, the font lists are taken from a python package on
    PyPI instead."""
    if VERSION_PAT.fullmatch(version) is None:
        raise ValueError(f'The version {version!r} of camoucat is not a valid version number')
    # The source layout from before the rename, versions after it are not found
    url = f'https://raw.githubusercontent.com/{CAMOUCAT_REPO}/v{version}/pythonlib/camoufox/fonts.json'
    try:
        # A short timeout as this is done when launching the browser
        data = download_json(url, timeout=FONT_LISTS_TIMEOUT)
    except HTTPError as e:
        if e.code != 404:
            raise
        debug(f'The camoucat font lists at {url} were not found, using the ones from PyPI instead')
        url, data = camoucat_font_lists_from_pypi()
    if not isinstance(data, dict) or not all(isinstance(families, list) and all(isinstance(f, str) for f in families) for families in data.values()):
        raise ValueError(f'The camoucat font lists downloaded from {url} are not a mapping of OS names to lists of font families')
    return data


def camoucat_font_lists_from_pypi() -> tuple[str, Any]:
    """The URL of and the font lists in the latest release of the first of
    FONT_LISTS_PYPI_PACKAGES that has them. The packages are not released in
    step with the browser, but the font lists rarely change and any fonts in
    them that a browser does not bundle are ignored anyway, see
    :func:`calibre.web.automate.camoucat.reportable_font_families`."""
    for package, path in FONT_LISTS_PYPI_PACKAGES:
        try:
            release = latest_pypi_wheel(package, timeout=FONT_LISTS_TIMEOUT)
        except HTTPError as e:
            if e.code != 404:
                raise
            debug(f'The {package} package was not found on PyPI')
            continue
        wheel = download_data(release.url, timeout=FONT_LISTS_TIMEOUT)
        if release.sha256 and hashlib.sha256(wheel).hexdigest() != release.sha256:
            raise ValueError(f'The checksum of {release.url} does not match the one PyPI reports for it')
        with zipfile.ZipFile(io.BytesIO(wheel)) as zf:
            try:
                raw = zf.read(path)
            except KeyError:
                debug(f'The {package} package on PyPI does not have the camoucat font lists at {path}')
                continue
        return release.url, json.loads(raw)
    raise ValueError(f'None of the python packages: {", ".join(p for p, _ in FONT_LISTS_PYPI_PACKAGES)} on PyPI have the camoucat font lists')


# Names from before the browser was renamed from camoufox to camoucat, used by
# older calibre versions, which also use the live version of this module
CAMOUFOX_REPO = CAMOUCAT_REPO
CAMOUFOX_BACKUP_REPOS = CAMOUCAT_BACKUP_REPOS
Camoufox = Camoucat
camoufox_installer = camoucat_installer
camoufox_install = camoucat_install
use_camoufox = use_camoucat
camoufox_download_needed = camoucat_download_needed
lock_camoufox_install = lock_camoucat_install
camoufox_binary = camoucat_binary
camoufox_resource_dir = camoucat_resource_dir
camoufox_font_lists = camoucat_font_lists
SystemCamoufox = SystemCamoucat
system_camoufox = system_camoucat
system_camoufox_version = system_camoucat_version


# }}}

# browserforge data {{{


def browserforge_bundles_data() -> bool:
    """True if the installed browserforge is version 2 or newer, which bundles its
    data files rather than getting them from apify_fingerprint_datapoints. Older
    calibre builds bundle browserforge 1, which this live module must continue to support."""
    try:
        import browserforge
    except ImportError:
        return True
    # browserforge 1 is a namespace package, with no __init__.py
    return hasattr(browserforge, 'Dataset')


def installed_browserforge_series() -> str:
    """The major and minor version of the installed browserforge 2 or newer, for
    example, 2.0 or the empty string if not known."""
    try:
        import browserforge
    except ImportError:
        return ''
    version = getattr(browserforge, '__version__', '')
    if not isinstance(version, str) or not (m := re.match(r'(\d+\.\d+)(?:\.|$)', version)):
        return ''
    return m.group(1)


class BrowserforgeData(Installer):
    display_name = 'the browserforge data files'

    def __init__(self, bundled: bool | None = None) -> None:
        # Whether the data files are the ones for browserforge 2 and newer
        self.bundled = browserforge_bundles_data() if bundled is None else bundled
        # The two kinds of data files are not interchangeable, so keep them
        # separate, as both kinds of browserforge could be in use at once by
        # different calibre installs
        super().__init__('browserforge', 'browserforge2' if self.bundled else 'browserforge')

    @property
    def data_files(self) -> tuple[str, ...]:
        return BROWSERFORGE2_DATA_FILES if self.bundled else tuple(BROWSERFORGE_DATA_FILES.values())

    def latest_release(self, **kw: Any) -> Release:  # ruff: ignore[any-type]
        if not self.bundled:
            # The data files are distributed as the apify_fingerprint_datapoints package
            return latest_pypi_wheel(BROWSERFORGE_DATA_PACKAGE.replace('_', '-'))
        # The format of the data files changes between minor releases of
        # browserforge, for example, 2.1 cannot be read by 2.0, so stick to the
        # series of the installed browserforge
        return latest_pypi_wheel(BROWSERFORGE_PACKAGE, series=installed_browserforge_series())

    def unpack(self, downloaded_file: str, dest: str) -> None:
        prefix = (BROWSERFORGE_PACKAGE if self.bundled else BROWSERFORGE_DATA_PACKAGE) + '/data/'
        wanted = frozenset(self.data_files)
        with zipfile.ZipFile(downloaded_file) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.startswith(prefix):
                    continue
                name = info.filename[len(prefix) :]
                if name in wanted:
                    with zf.open(info) as src, open(safe_extract_path(dest, name), 'wb') as output:
                        shutil.copyfileobj(src, output)

    def payload_path(self, version_dir: str) -> str:
        return version_dir

    def is_complete(self, version_dir: str) -> bool:
        return all(os.path.exists(os.path.join(version_dir, x)) for x in self.data_files)


browserforge_installer = BrowserforgeData()
_patch_lock = Lock()
_patched_data_dir = ''
# browserforge can read the data files at any time once patched to use them, so
# every version handed out is kept in use for the lifetime of the process
_browserforge_data_locks: dict[str, VersionLock] = {}


def browserforge2_data_tag(data_dir: str) -> str:
    """The tag (release date as YYYY.MM.DD) of the browserforge 2 data files in
    data_dir or '0' if it cannot be read."""
    try:
        with open(os.path.join(data_dir, 'manifest.json'), 'rb') as f:
            tag = json.loads(f.read()).get('tag')
    except OSError, ValueError, AttributeError:
        return '0'
    return tag if isinstance(tag, str) and tag else '0'


def packaged_browserforge_data_version() -> str:
    if browserforge_installer.bundled:
        return browserforge2_data_tag(packaged_browserforge_data_dir())
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(BROWSERFORGE_DATA_PACKAGE)
    except PackageNotFoundError:
        return '0'


def packaged_browserforge_data_dir() -> str:
    if browserforge_installer.bundled:
        import browserforge

        # Frozen calibre builds have the data files outside the browserforge
        # package and use this variable to tell browserforge where they are
        return os.environ.get('BROWSERFORGE_DATA') or os.path.join(os.path.dirname(os.path.abspath(browserforge.__file__)), 'data')
    import apify_fingerprint_datapoints  # ty: ignore[import-not-found]

    return os.path.dirname(os.path.abspath(apify_fingerprint_datapoints.get_fingerprint_network()))


def constant_path(path: Path) -> Callable[[], Path]:
    def getter() -> Path:
        return path

    return getter


def patch_browserforge1_data_files(data_dir: str) -> None:
    """Make browserforge 1 use the data files in data_dir instead of the ones from
    the apify_fingerprint_datapoints package.

    Does nothing if that package is not installed, since then there is nothing
    to patch.
    """
    try:
        import apify_fingerprint_datapoints  # ty: ignore[import-not-found]
    except ImportError:
        debug(f'Not patching the browserforge data files as the {BROWSERFORGE_DATA_PACKAGE} package is not installed')
        return
    paths = {getter: Path(os.path.join(data_dir, name)) for getter, name in BROWSERFORGE_DATA_FILES.items()}
    for getter, path in paths.items():
        setattr(apify_fingerprint_datapoints, getter, constant_path(path))
    # browserforge imports these functions by value and uses them to build
    # its Bayesian networks as class attributes at import time, so patch any
    # already imported browserforge modules as well.
    headers = sys.modules.get('browserforge.headers.generator')
    fingerprints = sys.modules.get('browserforge.fingerprints.generator')
    if headers is not None or fingerprints is not None:
        from browserforge.bayesian_network import BayesianNetwork

        if headers is not None:
            for getter in ('get_browser_helper_file', 'get_header_network', 'get_headers_order', 'get_input_network'):
                setattr(headers, getter, getattr(apify_fingerprint_datapoints, getter))
            header_generator = headers.HeaderGenerator
            header_generator.input_generator_network = BayesianNetwork(paths['get_input_network'])
            header_generator.header_generator_network = BayesianNetwork(paths['get_header_network'])
        if fingerprints is not None:
            setattr(fingerprints, 'get_fingerprint_network', apify_fingerprint_datapoints.get_fingerprint_network)
            fingerprint_generator = fingerprints.FingerprintGenerator
            fingerprint_generator.fingerprint_generator_network = BayesianNetwork(paths['get_fingerprint_network'])


def patch_browserforge2_data_files(data_dir: str) -> None:
    """Make the FingerprintGenerator and HeaderGenerator classes of browserforge 2
    use the data files in data_dir instead of the ones bundled with it."""
    from browserforge import Dataset, Generator
    from browserforge.core import generator

    # Load the data now so that data files this browserforge cannot read, such
    # as ones in a newer format, raise an error here rather than when used
    gen = Generator(Dataset.load(data_dir))
    # These classes draw from a generator shared between them, created on first
    # use, there is no public API to choose the data files it uses other than
    # the BROWSERFORGE_DATA environment variable, which is inherited by child
    # processes and only read on first use
    if not hasattr(generator, '_SHARED') or not hasattr(generator, '_SHARED_LOCK'):
        raise RuntimeError('This version of browserforge does not have a shared generator to patch')
    with generator._SHARED_LOCK:
        generator._SHARED = gen


def patch_browserforge_data_files(data_dir: str) -> None:
    """Make browserforge use the data files in data_dir instead of the ones it
    would use by default."""
    global _patched_data_dir
    with _patch_lock:
        if _patched_data_dir == data_dir:
            return
        if browserforge_installer.bundled:
            patch_browserforge2_data_files(data_dir)
        else:
            patch_browserforge1_data_files(data_dir)
        _patched_data_dir = data_dir


def browserforge_data(patch_browserforge: bool = True) -> str:
    """Return the full path to the directory containing the browserforge data files,
    downloading them if needed.

    If patch_browserforge is True and the downloaded data files are newer than the
    ones bundled with browserforge (or with the apify_fingerprint_datapoints package
    for browserforge 1), browserforge is made to use the downloaded ones. For
    browserforge 1 this should be done before browserforge is imported, however,
    already imported browserforge modules are patched as well, on a best effort basis.
    """
    try:
        install, lock = browserforge_installer.use()
    except Exception:
        # The data files bundled with browserforge (or
        # apify_fingerprint_datapoints) are a perfectly usable fallback
        debug('Failed to download the browserforge data files with error:')
        traceback.print_exc()
        return packaged_browserforge_data_dir()
    if _browserforge_data_locks.setdefault(install.version, lock) is not lock:
        lock.release()
    downloaded_version = browserforge2_data_tag(install.path) if browserforge_installer.bundled else install.version
    if patch_browserforge and is_newer(downloaded_version, packaged_browserforge_data_version()):
        try:
            patch_browserforge_data_files(install.path)
        except Exception:
            # Patching is best effort, the downloaded data files are returned
            # to the caller regardless
            debug('Failed to make browserforge use the downloaded data files with error:')
            traceback.print_exc()
    return install.path


# }}}


def main(args: list[str] = sys.argv) -> None:
    which = args[1] if len(args) > 1 else 'all'
    # Being run by hand is the way to try again right away after fixing
    # whatever made an install fail
    if which in ('all', 'camoucat', 'camoufox'):
        camoucat_installer.forget_install_failure()
        print('camoucat:', camoucat_binary(allow_prerelease='--allow-prerelease' in args))
    if which in ('all', 'browserforge'):
        browserforge_installer.forget_install_failure()
        print('browserforge data:', browserforge_data(patch_browserforge=False))


if __name__ == '__main__':
    main()
