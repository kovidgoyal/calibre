#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
import re
import unicodedata
from functools import lru_cache
from threading import RLock
from typing import TYPE_CHECKING, cast

import apsw

from calibre import as_unicode
from calibre.constants import config_dir
from calibre.utils.config import from_json, to_json
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import TypedDict

    class Restriction(TypedDict, total=False):
        allowed_library_names: frozenset[str] | list[str]
        blocked_library_names: frozenset[str] | list[str]
        # Maps lowercased library names to search restrictions
        library_restrictions: dict[str, str]

    class UserData(TypedDict):
        pw: str
        restriction: Restriction
        readonly: bool
        allow_change_password_via_http: bool


def as_json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, default=to_json)


def load_json(raw: str | bytes) -> object:
    try:
        return json.loads(raw, object_hook=from_json)
    except Exception:
        return {}


@lru_cache(maxsize=1024)
def parse_restriction(raw: str) -> Restriction:
    r = load_json(raw)
    if not isinstance(r, dict):
        r = {}
    lr = r.get('library_restrictions', {})
    if not isinstance(lr, dict):
        lr = {}
    r['allowed_library_names'] = frozenset(x.lower() for x in r.get('allowed_library_names', ()))
    r['blocked_library_names'] = frozenset(x.lower() for x in r.get('blocked_library_names', ()))
    r['library_restrictions'] = {k.lower(): v or '' for k, v in lr.items()}
    return cast('Restriction', r)


def serialize_restriction(r: Restriction) -> str:
    ans: dict[str, object] = {}
    for x in 'allowed_library_names blocked_library_names'.split():
        v = r.get(x)
        if v:
            ans[x] = list(v)
    ans['library_restrictions'] = {l.lower(): v or '' for l, v in r.get('library_restrictions', {}).items()}
    return json.dumps(ans)


def validate_username(username: str) -> str | None:
    if re.sub(r'[-a-zA-Z_0-9 ]', '', username):
        return _('For maximum compatibility you should use only the letters A-Z, the numbers 0-9, spaces, underscores and hyphens in the username')


# Control characters, invisible formatting characters, lone surrogates and
# line/paragraph separators. These cannot be reliably typed into a login
# prompt and some cannot be encoded as UTF-8 at all.
DISALLOWED_PASSWORD_CHARACTER_CATEGORIES = frozenset(('Cc', 'Cf', 'Cs', 'Zl', 'Zp'))


def normalize_password(pw: str) -> str:
    """Normalize the password to NFC, so that characters such as å match
    regardless of whether they are entered as a single precomposed character
    or as a base letter followed by a combining mark. NFC is the form produced
    by keyboard input methods. ASCII passwords are unchanged."""
    return unicodedata.normalize('NFC', pw)


def validate_password(pw: str) -> str | None:
    if not pw:
        return _('Empty passwords are not allowed')
    if any(unicodedata.category(ch) in DISALLOWED_PASSWORD_CHARACTER_CATEGORIES for ch in pw):
        return _('The password must not contain control characters, line breaks or invisible formatting characters')


def create_user_data(pw: str, readonly: bool = False, restriction: str | None = None, misc_data: str = '{}') -> UserData:
    misc_data = json.loads(misc_data)
    return {
        'pw': pw,
        'restriction': parse_restriction(restriction or '{}').copy(),
        'readonly': readonly,
        'allow_change_password_via_http': bool(misc_data.get('allow_change_password_via_http', True)),
    }


def connect(path: str, exc_class: type[BaseException] = ValueError) -> apsw.Connection:
    try:
        return apsw.Connection(path)
    except apsw.CantOpenError as e:
        pdir = os.path.dirname(path)
        if os.path.isdir(pdir):
            raise exc_class(f'Failed to open userdb database at {path} with error: {as_unicode(e)}')
        try:
            os.makedirs(pdir)
        except OSError as e:
            raise exc_class(f'Failed to make directory for userdb database at {pdir} with error: {as_unicode(e)}')
        try:
            return apsw.Connection(path)
        except apsw.CantOpenError as e:
            raise exc_class(f'Failed to open userdb database at {path} with error: {as_unicode(e)}')


class UserManager:
    lock = RLock()
    # The maximum number of documents for which KOReader reading positions are kept per user
    kosync_max_documents = 10000
    # The maximum number of checksums of downloaded files remembered for KOReader syncing
    kosync_max_checksums = 50000

    @property
    def conn(self) -> apsw.Connection:
        with self.lock:
            if self._conn is None:
                self._conn = connect(self.path)
                # Has no effect inside a transaction, so must be set here
                self._conn.cursor().execute('PRAGMA foreign_keys=ON')
                with self._conn:
                    c = self._conn.cursor()
                    uv = next(c.execute('PRAGMA user_version'))[0]
                    if uv == 0:
                        # We have to store the unhashed password, since the digest
                        # auth scheme requires it. (Technically, one can store
                        # a MD5 hash of the username+realm+password, but it has to be
                        # without salt so it is trivially brute-forceable, anyway)
                        # timestamp stores the ISO 8601 creation timestamp in UTC.
                        c.execute('''
                        CREATE TABLE users (
                            id INTEGER PRIMARY KEY,
                            name TEXT NOT NULL,
                            pw TEXT NOT NULL,
                            timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
                            session_data TEXT NOT NULL DEFAULT "{}",
                            restriction TEXT NOT NULL DEFAULT "{}",
                            readonly TEXT NOT NULL DEFAULT "n",
                            misc_data TEXT NOT NULL DEFAULT "{}",
                            UNIQUE(name)
                        );

                        PRAGMA user_version=1;
                        ''')
                        uv = 1
                    if uv == 1:
                        # Reading positions synced by KOReader devices, see
                        # kosync.py. Positions of users are keyed by their id
                        # so that they cannot be confused with positions
                        # stored when authentication is disabled, which are
                        # keyed by whatever username KOReader sends and so are
                        # stored separately. The trigger removes the positions
                        # of deleted users even when foreign keys are not
                        # enabled, as by older versions of calibre.
                        c.execute('''
                        CREATE TABLE kosync_progress (
                            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            document TEXT NOT NULL,
                            progress TEXT NOT NULL,
                            percentage REAL NOT NULL,
                            device TEXT NOT NULL,
                            device_id TEXT,
                            timestamp INTEGER NOT NULL,
                            PRIMARY KEY (user_id, document)
                        );

                        CREATE TRIGGER kosync_progress_delete_user AFTER DELETE ON users
                        BEGIN
                            DELETE FROM kosync_progress WHERE user_id=OLD.id;
                        END;

                        CREATE TABLE kosync_anonymous_progress (
                            user TEXT NOT NULL,
                            document TEXT NOT NULL,
                            progress TEXT NOT NULL,
                            percentage REAL NOT NULL,
                            device TEXT NOT NULL,
                            device_id TEXT,
                            timestamp INTEGER NOT NULL,
                            PRIMARY KEY (user, document)
                        );

                        PRAGMA user_version=2;
                        ''')
                        uv = 2
                    if uv == 2:
                        # Maps the KOReader checksums of files downloaded from
                        # the server to the book and format they came from, see
                        # register_kosync_documents(). The indices are used when
                        # moving positions between checksums and book keys.
                        c.execute('''
                        CREATE TABLE kosync_documents (
                            document TEXT NOT NULL,
                            book TEXT NOT NULL,
                            PRIMARY KEY (document, book)
                        );
                        CREATE INDEX kosync_progress_document ON kosync_progress(document);
                        CREATE INDEX kosync_anonymous_progress_document ON kosync_anonymous_progress(document);
                        PRAGMA user_version=3;
                        ''')
                    c.close()
        return self._conn

    def __init__(self, path: str | None = None) -> None:
        self.path = os.path.join(config_dir, 'server-users.sqlite') if path is None else path
        self._conn: apsw.Connection | None = None
        self._kosync_in_use: bool | None = None
        # (document, book) pairs known to be in kosync_documents, so that
        # repeated downloads of the same file do not write to the database
        self._kosync_registered: set[tuple[str, str]] = set()

    def get_session_data(self, username: str | None) -> dict:
        with self.lock:
            for (data,) in self.conn.cursor().execute('SELECT session_data FROM users WHERE name=?', (username,)):
                return cast('dict', load_json(data))
        return {}

    def set_session_data(self, username: str | None, data: object) -> None:
        with self.lock:
            conn = self.conn
            c = conn.cursor()
            data = as_json(data)
            if isinstance(data, bytes):
                data = data.decode('utf-8')
            c.execute('UPDATE users SET session_data=? WHERE name=?', (data, username))

    def update_session_data(self, username: str | None, new_data: dict) -> None:
        "Atomically update the stored session data of the user with the specified data"
        with self.lock:
            ud = self.get_session_data(username)
            ud.update(new_data)
            self.set_session_data(username, ud)

    def user_virtual_library(self, username: str | None, library_id: str, name: str) -> tuple[str, str] | None:
        """
        Return the (base virtual library, search expression) pair for the
        virtual library named name defined by the specified user for the
        specified library in the user's session data, or None if the user has
        no such virtual library.
        """
        if not username or not name:
            return None
        with self.lock:
            raw = None
            for (raw,) in self.conn.cursor().execute(
                "SELECT CASE WHEN json_valid(session_data) THEN json_extract(session_data, '$.saved_virtual_libraries') END FROM users WHERE name=?",
                (username,),
            ):
                break
        if not raw:
            return None
        items = load_json(raw)
        if not isinstance(items, list):
            return None
        for item in items:
            if isinstance(item, dict) and item.get('library_id') == library_id and item.get('name') == name:
                base_vl, search = item.get('vl') or '', item.get('search') or ''
                if isinstance(base_vl, str) and isinstance(search, str):
                    return base_vl.strip(), search.strip()
        return None

    def get(self, username: str | None) -> str | None:
        "Get password for user, or None if user does not exist"
        with self.lock:
            for (pw,) in self.conn.cursor().execute('SELECT pw FROM users WHERE name=?', (username,)):
                return pw

    def has_user(self, username: str | None) -> bool:
        return self.get(username) is not None

    def validate_username(self, username: str) -> str | None:
        if self.has_user(username):
            return _('The username %s already exists') % username
        return validate_username(username)

    def validate_password(self, pw: str) -> str | None:
        return validate_password(pw)

    def add_user(
        self, username: str, pw: str, restriction: Restriction | None = None, readonly: bool = False, allow_change_password_via_http: bool = True
    ) -> None:
        with self.lock:
            msg = self.validate_username(username) or self.validate_password(pw)
            if msg is not None:
                raise ValueError(msg)
            restriction = restriction or {}
            misc_data = {'allow_change_password_via_http': allow_change_password_via_http}
            self.conn.cursor().execute(
                'INSERT INTO users (name, pw, restriction, readonly, misc_data) VALUES (?, ?, ?, ?, ?)',
                (username, normalize_password(pw), serialize_restriction(restriction), ('y' if readonly else 'n'), json.dumps(misc_data)),
            )

    def remove_user(self, username: str) -> bool:
        with self.lock:
            self.conn.cursor().execute('DELETE FROM users WHERE name=?', (username,))
            return self.conn.changes() > 0

    @property
    def all_user_names(self) -> set[str]:
        with self.lock:
            return {x for (x,) in self.conn.cursor().execute('SELECT name FROM users')}

    @property
    def user_data(self) -> dict[str, UserData]:
        with self.lock:
            ans: dict[str, UserData] = {}
            for name, pw, restriction, readonly, misc_data in self.conn.cursor().execute('SELECT name,pw,restriction,readonly,misc_data FROM users'):
                ans[name] = create_user_data(pw, readonly.lower() == 'y', restriction, misc_data)
        return ans

    @user_data.setter
    def user_data(self, users: Mapping[str, UserData]) -> None:
        with self.lock, self.conn:
            c = self.conn.cursor()
            remove = self.all_user_names - set(users)
            if remove:
                c.executemany('DELETE FROM users WHERE name=?', [(n,) for n in remove])
            for name, data in users.items():
                res = serialize_restriction(data['restriction'])
                pw = normalize_password(data['pw'])
                misc_data = json.dumps({'allow_change_password_via_http': bool(data.get('allow_change_password_via_http', True))})
                r = 'y' if data['readonly'] else 'n'
                c.execute(
                    'INSERT INTO USERS (name, pw, restriction, readonly, misc_data) VALUES (?, ?, ?, ?, ?) '
                    'ON CONFLICT DO UPDATE SET pw=?, restriction=?, readonly=?, misc_data=?',
                    (name, pw, res, r, misc_data, pw, res, r, misc_data),
                )
            self.refresh()

    def refresh(self) -> None:
        pass  # legacy compat

    def is_readonly(self, username: str | None) -> bool:
        with self.lock:
            for (readonly,) in self.conn.cursor().execute('SELECT readonly FROM users WHERE name=?', (username,)):
                return readonly == 'y'
            return False

    def set_readonly(self, username: str, value: bool) -> None:
        with self.lock:
            self.conn.cursor().execute('UPDATE users SET readonly=? WHERE name=?', ('y' if value else 'n', username))

    def change_password(self, username: str, pw: str) -> None:
        with self.lock:
            msg = self.validate_password(pw)
            if msg is not None:
                raise ValueError(msg)
            self.conn.cursor().execute('UPDATE users SET pw=? WHERE name=?', (normalize_password(pw), username))

    def restrictions(self, username: str | None) -> Restriction | None:
        with self.lock:
            for (restriction,) in self.conn.cursor().execute('SELECT restriction FROM users WHERE name=?', (username,)):
                return parse_restriction(restriction).copy()

    def allowed_library_names(self, username: str | None, all_library_names: Iterable[str]) -> set[str]:
        "Get allowed library names for specified user from set of all library names"
        r = self.restrictions(username)
        if r is None:
            return set()
        inc = r['allowed_library_names']
        exc = r['blocked_library_names']

        def check(n: str) -> bool:
            n = n.lower()
            return (not inc or n in inc) and n not in exc

        return {n for n in all_library_names if check(n)}

    def update_user_restrictions(self, username: str, restrictions: Restriction) -> None:
        if not isinstance(restrictions, dict):
            raise TypeError('restrictions must be a dict')
        with self.lock:
            self.conn.cursor().execute('UPDATE users SET restriction=? WHERE name=?', (serialize_restriction(restrictions), username))

    def library_restriction(self, username: str | None, library_path: str) -> str:
        r = self.restrictions(username)
        if r is None:
            return ''
        library_name = os.path.basename(library_path).lower()
        return r['library_restrictions'].get(library_name) or ''

    def misc_data(self, username: str) -> dict[str, object]:
        with self.lock:
            for (misc_data,) in self.conn.cursor().execute('SELECT misc_data FROM users WHERE name=?', (username,)):
                return json.loads(misc_data)
        return {}

    def is_allowed_to_change_password_via_http(self, username: str) -> bool:
        return bool(self.misc_data(username).get('allow_change_password_via_http', True))

    def set_allowed_to_change_password_via_http(self, username: str, allow: bool = True) -> None:
        with self.lock:
            md = self.misc_data(username)
            md['allow_change_password_via_http'] = allow
            self.conn.cursor().execute('UPDATE users SET misc_data=? WHERE name=?', (json.dumps(md), username))

    @property
    def kosync_in_use(self) -> bool:
        """
        True once KOReader progress sync has been used with this server. Until then the checksums of
        downloaded files are not recorded, so that servers not used for syncing do not pay for it.
        """
        with self.lock:
            if self._kosync_in_use is None:
                c = self.conn.cursor()
                self._kosync_in_use = any(
                    next(c.execute(f'SELECT EXISTS (SELECT 1 FROM {table})'))[0]
                    for table in ('kosync_progress', 'kosync_anonymous_progress', 'kosync_documents')
                )
            return self._kosync_in_use

    def mark_kosync_in_use(self) -> None:
        with self.lock:
            self._kosync_in_use = True

    def _kosync_document(self, document: str) -> str:
        # The caller holds self.lock. Identical files can belong to different books;
        # do not guess which book a client means when a checksum is ambiguous.
        books = tuple(self.conn.cursor().execute('SELECT book FROM kosync_documents WHERE document=? LIMIT 2', (document,)))
        return books[0][0] if len(books) == 1 else document

    def _copy_kosync_progress(self, c: apsw.Cursor, src: str, dest: str, move: bool) -> None:
        # The caller holds self.lock in a transaction. Copy the positions of all users from the
        # src key to the dest key, keeping the newer position when both exist.
        for table, user in (('kosync_progress', 'user_id'), ('kosync_anonymous_progress', 'user')):
            c.execute(
                f'INSERT INTO {table} ({user}, document, progress, percentage, device, device_id, timestamp)'
                f' SELECT {user}, ?, progress, percentage, device, device_id, timestamp FROM {table} WHERE document=?'
                f' ON CONFLICT ({user}, document) DO UPDATE SET'
                ' progress=excluded.progress, percentage=excluded.percentage, device=excluded.device,'
                ' device_id=excluded.device_id, timestamp=excluded.timestamp'
                f' WHERE excluded.timestamp > {table}.timestamp',
                (dest, src),
            )
            if move:
                c.execute(f'DELETE FROM {table} WHERE document=?', (src,))

    def register_kosync_documents(self, book: str, *documents: str) -> None:
        """
        Remember checksums of library files and their exported copies, including old versions, so
        that KOReader positions synced via any of them are shared by the book.
        """
        with self.lock:
            pending = tuple(d for d in dict.fromkeys(documents) if (d, book) not in self._kosync_registered)
            if not pending:
                return
            with self.conn:
                c = self.conn.cursor()
                inserted = False
                for document in pending:
                    c.execute('INSERT OR IGNORE INTO kosync_documents (document, book) VALUES (?, ?)', (document, book))
                    if not self.conn.changes():
                        continue
                    inserted = True
                    books = tuple(b for (b,) in c.execute('SELECT book FROM kosync_documents WHERE document=? LIMIT 3', (document,)))
                    if len(books) == 1:
                        # Adopt progress saved before this checksum was known
                        self._copy_kosync_progress(c, document, book, move=True)
                    elif len(books) == 2:
                        # The checksum has just become ambiguous, so it no longer resolves to the
                        # book it belonged to. Keep the positions of that book reachable via it.
                        other = books[0] if books[1] == book else books[1]
                        self._copy_kosync_progress(c, other, document, move=False)
                pruned = False
                if inserted:
                    (count,) = next(c.execute('SELECT count(*) FROM kosync_documents'))
                    if count > self.kosync_max_checksums:
                        # Forget the oldest checksums. All mappings of a checksum are removed
                        # together, so that pruning cannot make an ambiguous checksum resolve
                        # to a book while its positions are stored under the checksum.
                        c.execute(
                            'DELETE FROM kosync_documents WHERE document IN (SELECT document FROM kosync_documents ORDER BY rowid LIMIT ?)',
                            (count - self.kosync_max_checksums,),
                        )
                        pruned = True
            if pruned:
                self._kosync_registered.clear()
            else:
                self._kosync_registered.update((d, book) for d in pending)

    def kosync_progress(self, username: str, document: str, anonymous: bool = False) -> dict | None:
        """
        Return the reading position synced by KOReader for the specified document or None. Positions
        stored with anonymous=True, when authentication is disabled, are separate from those of users.
        """
        if anonymous:
            sql = 'SELECT progress,percentage,device,device_id,timestamp FROM kosync_anonymous_progress WHERE user=? AND document=?'
        else:
            sql = (
                'SELECT p.progress,p.percentage,p.device,p.device_id,p.timestamp FROM kosync_progress p'
                ' JOIN users u ON p.user_id=u.id WHERE u.name=? AND p.document=?'
            )
        with self.lock:
            for progress, percentage, device, device_id, timestamp in self.conn.cursor().execute(sql, (username, self._kosync_document(document))):
                ans = {'document': document, 'progress': progress, 'percentage': percentage, 'device': device, 'timestamp': timestamp}
                if device_id is not None:
                    ans['device_id'] = device_id
                return ans
        return None

    def set_kosync_progress(
        self,
        username: str,
        document: str,
        progress: str,
        percentage: float,
        device: str,
        device_id: str | None,
        timestamp: int,
        anonymous: bool = False,
    ) -> bool:
        """
        Store the reading position synced by KOReader for the specified document. Returns False if
        the user does not exist. Only the kosync_max_documents most recently synced documents are
        kept per user and in total for anonymous=True.
        """
        with self.lock, self.conn:
            self._kosync_in_use = True
            values = (self._kosync_document(document), progress, percentage, device, device_id, timestamp)
            c = self.conn.cursor()
            if anonymous:
                table, where, key = 'kosync_anonymous_progress', '', ()
                c.execute(
                    'INSERT OR REPLACE INTO kosync_anonymous_progress (user, document, progress, percentage, device, device_id, timestamp)'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (username,) + values,
                )
            else:
                for (user_id,) in c.execute('SELECT id FROM users WHERE name=?', (username,)):
                    break
                else:
                    return False
                table, where, key = 'kosync_progress', ' WHERE user_id=?', (user_id,)
                c.execute(
                    'INSERT OR REPLACE INTO kosync_progress (user_id, document, progress, percentage, device, device_id, timestamp)'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                    key + values,
                )
            (count,) = next(c.execute(f'SELECT count(*) FROM {table}{where}', key))
            if count > self.kosync_max_documents:
                # Discard the least recently synced documents, replaced rows get a new rowid
                c.execute(
                    f'DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table}{where} ORDER BY timestamp, rowid LIMIT ?)',
                    key + (count - self.kosync_max_documents,),
                )
        return True
