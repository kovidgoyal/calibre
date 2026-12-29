#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
import os
import shutil
import subprocess
import time
from collections import namedtuple
from hashlib import md5
from http.cookiejar import CookieJar
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPBasicAuthHandler, HTTPCookieProcessor, HTTPDigestAuthHandler, build_opener

from calibre.constants import ismacos
from calibre.ptempfile import SpooledTemporaryFile, TemporaryDirectory
from calibre.srv.auth import REMOTE_USER_HEADER
from calibre.srv.errors import HTTPForbidden
from calibre.srv.routes import Router, endpoint
from calibre.srv.tests.base import BaseTest, LibraryBaseTest, TestServer
from polyglot.binary import as_base64_bytes, as_hex_unicode

if TYPE_CHECKING:
    from collections.abc import Callable

    from calibre.srv.auth import DigestAuth
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData

REALM = 'calibre-test'
# Stored passwords are NFC normalized
UNICODE_PW = 'Example-Server-2026\xe5 \u66f8\xe9'
LATIN_PW = 'p\xe4ssw\xf6rd'
is_ci = os.environ.get('CI', '').lower() == 'true'


@endpoint('/open', auth_required=False)
def noauth(ctx: Context, data: RequestData) -> str:
    return 'open'


@endpoint('/closed', auth_required=True)
def auth(ctx: Context, data: RequestData) -> str:
    return 'closed'


@endpoint('/android', auth_required=True, android_workaround=True)
def android(ctx: Context, data: RequestData) -> str:
    return 'android'


@endpoint('/android2', auth_required=True, android_workaround=True)
def android2(ctx: Context, data: RequestData) -> str:
    return 'android2'


@endpoint('/android-user', auth_required=True, android_workaround=True)
def android_user(ctx: Context, data: RequestData) -> str:
    return f'user:{data.username}'


def router(
    prefer_basic_auth: bool = False, ban_for: float = 0, ban_after: int = 5, remote_user_auth: bool = False, trusted_proxies: str | None = None
) -> Router:
    from calibre.srv.auth import AuthController

    return Router(
        globals().values(),
        auth_controller=AuthController(
            {'testuser': 'testpw', '!@#$%^&*()-=_+': '!@#$%^&*()-=_+', 'unicode': UNICODE_PW, 'latin': LATIN_PW},
            ban_time_in_minutes=ban_for,
            ban_after=ban_after,
            prefer_basic_auth=prefer_basic_auth,
            remote_user_auth=remote_user_auth,
            trusted_proxies=trusted_proxies,
            realm=REALM,
            max_age_seconds=1,
        ),
    )


def urlopen(server: TestServer, path: str = '/closed', un: str = 'testuser', pw: str = 'testpw', method: str = 'digest') -> http.client.HTTPResponse:
    auth_handler = HTTPBasicAuthHandler() if method == 'basic' else HTTPDigestAuthHandler()
    url = f'http://localhost:{server.address[1]}{path}'
    auth_handler.add_password(realm=REALM, uri=url, user=un, passwd=pw)
    return build_opener(auth_handler).open(url)


def digest(
    un: str,
    pw: str,
    nonce: str | None = None,
    uri: str | None = None,
    method: str = 'GET',
    nc: int = 1,
    qop: str = 'auth',
    realm: str = REALM,
    cnonce: str | None = None,
    algorithm: str = 'MD5',
    body: bytes = b'',
    modify: Callable[[DigestAuth], object] = lambda x: None,
) -> bytes:
    "Create the payload for a digest based Authorization header"
    from calibre.srv.auth import DigestAuth

    templ = (
        'username="{un}", realm="{realm}", qop={qop}, method="{method}",'
        ' nonce="{nonce}", uri="{uri}", nc={nc}, algorithm="{algorithm}", cnonce="{cnonce}", response="{response}"'
    )
    h = templ.format(
        un=un,
        realm=realm,
        qop=qop,
        uri=uri,
        method=method,
        nonce=nonce,
        nc=nc,
        cnonce=cnonce,
        algorithm=algorithm,
        response=None,
    )
    da = DigestAuth(h)
    modify(da)
    pw = getattr(da, 'pw', pw)

    class Data:
        def __init__(self) -> None:
            self.method = method

        def peek(self) -> bytes:
            return body

    response = da.request_digest(pw, Data())
    return (
        'Digest '
        + templ.format(
            un=un,
            realm=realm,
            qop=qop,
            uri=uri,
            method=method,
            nonce=nonce,
            nc=nc,
            cnonce=cnonce,
            algorithm=algorithm,
            response=response,
        )
    ).encode('ascii')


class TestAuth(BaseTest):
    def test_basic_auth(self) -> None:  # {{{
        "Test HTTP Basic auth"
        r = router(prefer_basic_auth=True)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()
            conn.request('GET', '/open')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'open')

            conn.request('GET', '/closed')
            r = conn.getresponse()
            self.ae(r.status, http.client.UNAUTHORIZED)
            self.ae(r.getheader('WWW-Authenticate'), f'Basic realm="{REALM}", charset="UTF-8"')
            self.assertFalse(r.read())
            conn.request('GET', '/closed', headers={'Authorization': b'Basic ' + as_base64_bytes(b'testuser:testpw')})
            r = conn.getresponse()
            self.ae(r.read(), b'closed')
            self.ae(r.status, http.client.OK)
            self.ae(b'closed', urlopen(server, method='basic').read())
            self.ae(b'closed', urlopen(server, un='!@#$%^&*()-=_+', pw='!@#$%^&*()-=_+', method='basic').read())

            def request(un: str = 'testuser', pw: str = 'testpw') -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers={'Authorization': b'Basic ' + as_base64_bytes(f'{un}:{pw}')})
                r = conn.getresponse()
                return r.status, r.read()

            warnings = []
            server.loop.log.warn = lambda *args, **kwargs: warnings.append(' '.join(args))
            self.ae((http.client.OK, b'closed'), request())
            self.ae((http.client.UNAUTHORIZED, b''), request('x', 'y'))
            self.ae((http.client.BAD_REQUEST, b'The username or password was empty'), request('', ''))
            self.ae(1, len(warnings))
            self.ae((http.client.UNAUTHORIZED, b''), request('testuser', 'y'))
            self.ae((http.client.BAD_REQUEST, b'The username or password was empty'), request('testuser', ''))
            self.ae((http.client.BAD_REQUEST, b'The username or password was empty'), request(''))
            self.ae((http.client.UNAUTHORIZED, b''), request('asf', 'testpw'))

    # }}}

    def test_remote_user_auth(self) -> None:  # {{{
        "Test authentication using the remote user header from a reverse proxy"
        r = router(prefer_basic_auth=True, remote_user_auth=True)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            def request(headers: dict[str, str | bytes]) -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers=headers)
                res = conn.getresponse()
                return res.status, res.read()

            self.ae((http.client.OK, b'closed'), request({REMOTE_USER_HEADER: 'testuser'}))
            self.ae(http.client.FORBIDDEN, request({REMOTE_USER_HEADER: 'nosuchuser'})[0])
            # An unknown remote user is not allowed to fall back to password auth
            self.ae(
                http.client.FORBIDDEN,
                request({
                    REMOTE_USER_HEADER: 'nosuchuser',
                    'Authorization': b'Basic ' + as_base64_bytes('testuser:testpw'),
                })[0],
            )
            # Without the header, normal authentication is still required
            self.ae(http.client.UNAUTHORIZED, request({})[0])
            self.ae((http.client.OK, b'closed'), request({'Authorization': b'Basic ' + as_base64_bytes('testuser:testpw')}))
            # The remote user takes precedence over a password
            self.ae(
                (http.client.OK, b'closed'),
                request({
                    REMOTE_USER_HEADER: 'testuser',
                    'Authorization': b'Basic ' + as_base64_bytes('testuser:wrong'),
                }),
            )

    # }}}

    def test_unknown_remote_user_does_not_cause_bans(self) -> None:  # {{{
        "Test that unknown remote users do not lock out valid users of the same reverse proxy"
        r = router(prefer_basic_auth=True, remote_user_auth=True, ban_for=10, ban_after=2)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            def request(username: str) -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers={REMOTE_USER_HEADER: username})
                res = conn.getresponse()
                return res.status, res.read()

            for _ in range(3):
                self.ae((http.client.FORBIDDEN, b"No user named 'nosuchuser' exists"), request('nosuchuser'))
            self.ae((http.client.OK, b'closed'), request('testuser'))

    # }}}

    def test_ban_using_forwarded_for(self) -> None:  # {{{
        "Test that X-Forwarded-For is only used for bans when behind a reverse proxy"
        for remote_user_auth in (False, True):
            r = router(prefer_basic_auth=True, remote_user_auth=remote_user_auth, ban_for=10, ban_after=2)
            with TestServer(r.dispatch) as server:
                r.auth_controller.log = server.log
                conn = server.connect()

                def request(forwarded_for: str | bytes, pw: str = 'wrong', conn: http.client.HTTPConnection = conn) -> int:
                    headers = {'Authorization': b'Basic ' + as_base64_bytes(f'testuser:{pw}'), 'X-Forwarded-For': forwarded_for}
                    conn.request('GET', '/closed', headers=headers)
                    res = conn.getresponse()
                    res.read()
                    return res.status

                # The client controls all but the last entry, which is added by the proxy
                for i in range(2):
                    self.ae(http.client.UNAUTHORIZED, request(f'10.0.0.{i}, 198.51.100.1' if remote_user_auth else f'10.0.0.{i}'))
                self.ae(http.client.FORBIDDEN, request('10.0.0.9, 198.51.100.1' if remote_user_auth else '10.0.0.9', pw='testpw'))
                # A value that is not valid UTF-8 does not cause an internal error
                self.ae(http.client.OK if remote_user_auth else http.client.FORBIDDEN, request(b'\xff', pw='testpw'))

    # }}}

    def test_untrusted_proxy(self) -> None:  # {{{
        "Test that the headers set by a reverse proxy are ignored from other addresses"
        r = router(prefer_basic_auth=True, remote_user_auth=True, trusted_proxies='192.0.2.1', ban_for=10, ban_after=2)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            def request(headers: dict[str, str | bytes]) -> int:
                conn.request('GET', '/closed', headers=headers)
                res = conn.getresponse()
                res.read()
                return res.status

            def password(pw: str) -> dict[str, str | bytes]:
                return {'Authorization': b'Basic ' + as_base64_bytes(f'testuser:{pw}')}

            self.ae(http.client.UNAUTHORIZED, request({REMOTE_USER_HEADER: 'testuser'}))
            self.ae(http.client.OK, request({REMOTE_USER_HEADER: 'testuser'} | password('testpw')))
            for i in range(2):
                self.ae(http.client.UNAUTHORIZED, request(password('wrong') | {'X-Forwarded-For': f'10.0.0.{i}'}))
            self.ae(http.client.FORBIDDEN, request(password('testpw') | {'X-Forwarded-For': '10.0.0.9'}))

    # }}}

    def test_client_address_behind_proxies(self) -> None:  # {{{
        "Test finding the address of the client from the X-Forwarded-For header"
        from calibre.srv.auth import AuthController
        from calibre.srv.utils import MultiDict

        ac = AuthController(remote_user_auth=True, trusted_proxies='127.0.0.1,10.0.0.0/8')

        def client(remote_addr: str | None, *forwarded_for: str) -> str | None:
            inheaders: MultiDict[str] = MultiDict()
            for value in forwarded_for:
                inheaders['X-Forwarded-For'] = value
            return ac.ban_key(SimpleNamespace(remote_addr=remote_addr, inheaders=inheaders))

        self.ae(client('127.0.0.1'), '127.0.0.1')
        self.ae(client('::ffff:127.0.0.1', '198.51.100.1'), '198.51.100.1')
        # Entries to the left of the first untrusted address are set by the client
        self.ae(client('127.0.0.1', '192.0.2.9, 198.51.100.1, 10.0.0.1'), '198.51.100.1')
        # A proxy can add a new header instead of appending to the existing one
        self.ae(client('127.0.0.1', '192.0.2.9', '198.51.100.1', '10.0.0.1'), '198.51.100.1')
        self.ae(client('127.0.0.1', '10.0.0.2, 10.0.0.1'), '10.0.0.2')
        self.ae(client('127.0.0.1', '198.51.100.1, junk, 10.0.0.1'), '10.0.0.1')
        self.ae(client('192.0.2.1', '198.51.100.1'), '192.0.2.1')
        self.assertIsNone(client(None, '198.51.100.1'))

    # }}}

    def test_ban_valid_user_does_not_lock_out_other_users(self) -> None:  # {{{
        "Test that banning a client after failed logins for a valid user does not lock out others"
        r = router(prefer_basic_auth=True, remote_user_auth=True, ban_for=10, ban_after=2)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            bad_client = '198.51.100.1'
            good_client = '198.51.100.2'

            def request(headers: dict[str, str | bytes]) -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers=headers)
                res = conn.getresponse()
                return res.status, res.read()

            bad_headers = {
                'Authorization': b'Basic ' + as_base64_bytes('testuser:wrong'),
                'X-Forwarded-For': bad_client,
            }
            for _ in range(2):
                self.ae((http.client.UNAUTHORIZED, b''), request(bad_headers))
            self.ae((http.client.FORBIDDEN, b'Too many login attempts'), request(bad_headers))
            # The valid user from the banned address is blocked
            self.ae(
                (http.client.FORBIDDEN, b'Too many login attempts'),
                request({REMOTE_USER_HEADER: 'testuser', 'X-Forwarded-For': bad_client}),
            )
            # Other users from a different forwarded address are not affected
            self.ae((http.client.OK, b'closed'), request({REMOTE_USER_HEADER: 'unicode', 'X-Forwarded-For': good_client}))

    # }}}

    def test_non_ascii_passwords(self) -> None:  # {{{
        "Test logging in with passwords containing non-ASCII characters"
        import unicodedata
        from hashlib import md5

        from calibre.srv.utils import parse_http_dict

        def basic(raw: bytes) -> dict[str, bytes]:
            return {'Authorization': b'Basic ' + as_base64_bytes(raw)}

        r = router(prefer_basic_auth=True)
        with TestServer(r.dispatch) as server:
            conn = server.connect()

            def request(headers: dict[str, bytes]) -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers=headers)
                r = conn.getresponse()
                return r.status, r.read()

            ok = (http.client.OK, b'closed')
            self.ae(ok, request(basic(f'unicode:{UNICODE_PW}'.encode())))
            self.ae(b'closed', urlopen(server, un='unicode', pw=UNICODE_PW, method='basic').read())
            # Decomposed input matches the precomposed stored password
            nfd = unicodedata.normalize('NFD', UNICODE_PW)
            self.assertNotEqual(nfd, UNICODE_PW)
            self.ae(ok, request(basic(f'unicode:{nfd}'.encode())))
            # Clients that use ISO-8859-1 for Basic auth
            self.ae(ok, request(basic(f'latin:{LATIN_PW}'.encode('iso-8859-1'))))
            self.ae(ok, request(basic(f'latin:{LATIN_PW}'.encode())))
            self.ae(http.client.UNAUTHORIZED, request(basic(f'unicode:{UNICODE_PW}'.encode('utf-16')))[0])
            self.ae(http.client.UNAUTHORIZED, request(basic(b'unicode:' + UNICODE_PW[:-1].encode()))[0])
            st, body = request({'Authorization': b'Basic not-base64!'})
            self.ae((http.client.BAD_REQUEST, b'The Basic authorization credentials were not valid base64'), (st, body))
            st, body = request({'Authorization': 'Basic \xe5'.encode()})
            self.ae(http.client.BAD_REQUEST, st)

        r = router()
        with TestServer(r.dispatch) as server:
            conn = server.connect()

            def digest_request(un: str, pw: str) -> int:
                # Compute the response independently of the server code, the
                # way browsers do, using UTF-8
                conn.request('GET', '/closed')
                r = conn.getresponse()
                r.read()
                chal = parse_http_dict(r.getheader('WWW-Authenticate').partition(' ')[2])
                nonce, cnonce, nc = chal['nonce'], 'abcdef', '00000001'

                def h(x: str) -> str:
                    return md5(x.encode('utf-8')).hexdigest()

                response = h(f"{h(f'{un}:{REALM}:{pw}')}:{nonce}:{nc}:{cnonce}:auth:{h('GET:/closed')}")
                auth = (
                    f'Digest username="{un}", realm="{REALM}", nonce="{nonce}", uri="/closed", algorithm=MD5,'
                    f' response="{response}", qop=auth, nc={nc}, cnonce="{cnonce}"'
                )
                conn.request('GET', '/closed', headers={'Authorization': auth.encode('ascii')})
                r = conn.getresponse()
                r.read()
                return r.status

            self.ae(http.client.OK, digest_request('unicode', UNICODE_PW))
            self.ae(http.client.OK, digest_request('latin', LATIN_PW))
            self.ae(http.client.UNAUTHORIZED, digest_request('unicode', UNICODE_PW[:-1]))

    # }}}

    def test_password_validation(self) -> None:  # {{{
        "Test validation and normalization of stored passwords"
        import unicodedata

        from calibre.srv.users import UserManager, validate_password

        for pw in ('testpw', UNICODE_PW, LATIN_PW, 'a b', 'emoji \U0001f600', '\u0627\u0644\u0639\u0631\u0628\u064a\u0629'):
            self.assertIsNone(validate_password(pw), repr(pw))
        for pw in ('', 'a\nb', 'a\tb', 'a\x00b', 'a\x7fb', 'a\u200bb', 'a\u2028b', 'a\ud800b'):
            self.assertIsNotNone(validate_password(pw), repr(pw))

        nfd = unicodedata.normalize('NFD', UNICODE_PW)
        with TemporaryDirectory() as tdir:
            m = UserManager(os.path.join(tdir, 'users.sqlite'))
            m.add_user('a', nfd)
            self.ae(m.get('a'), UNICODE_PW)
            m.change_password('a', 'x' + nfd)
            self.ae(m.get('a'), 'x' + UNICODE_PW)
            self.assertRaises(ValueError, m.change_password, 'a', 'a\nb')
            ud = m.user_data
            ud['a']['pw'] = 'y' + nfd
            m.user_data = ud
            self.ae(m.get('a'), 'y' + UNICODE_PW)
            m.conn.close()

    # }}}

    def test_library_restrictions(self) -> None:  # {{{
        from calibre.db.legacy import create_backend
        from calibre.srv.handler import Handler
        from calibre.srv.opts import Options

        opts = Options(userdb=':memory:')
        Data = namedtuple('Data', 'username')  # ruff: ignore[collections-named-tuple]
        with TemporaryDirectory() as base:
            l1, l2, l3 = (os.path.join(base, 'l' + x) for x in '123')
            for l in (l1, l2, l3):
                create_backend(l).close()
            ctx = Handler((l1, l2, l3), opts).router.ctx
            um = ctx.user_manager

            def get_library(username: str | None = None, library_id: str | None = None) -> str:
                ans = ctx.get_library(Data(username), library_id=library_id)
                return os.path.basename(ans.backend.library_path)

            def library_info(username: str | None = None) -> tuple[dict[str, str], str]:
                lmap, defaultlib = ctx.library_info(Data(username))
                lmap = {k: os.path.basename(v) for k, v in lmap.items()}
                return lmap, defaultlib

            self.assertEqual(get_library(), 'l1')
            self.assertEqual(library_info()[0], {f'l{i}': f'l{i}' for i in range(1, 4)})
            self.assertEqual(library_info()[1], 'l1')
            self.assertRaises(HTTPForbidden, get_library, 'xxx')
            um.add_user('a', 'a')
            self.assertEqual(library_info('a')[0], {f'l{i}': f'l{i}' for i in range(1, 4)})
            um.update_user_restrictions('a', {'blocked_library_names': ['L2']})
            self.assertEqual(library_info('a')[0], {f'l{i}': f'l{i}' for i in range(1, 4) if i != 2})
            um.update_user_restrictions('a', {'allowed_library_names': ['l3']})
            self.assertEqual(library_info('a')[0], {f'l{i}': f'l{i}' for i in range(1, 4) if i == 3})
            self.assertEqual(library_info('a')[1], 'l3')
            self.assertRaises(HTTPForbidden, get_library, 'a', 'l1')
            self.assertRaises(HTTPForbidden, get_library, 'xxx')

    # }}}

    def test_digest_auth(self) -> None:  # {{{
        "Test HTTP Digest auth"
        from calibre.srv.http_request import normalize_header_name
        from calibre.srv.utils import parse_http_dict

        r = router()
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log

            def test(
                conn: http.client.HTTPConnection,
                path: str,
                headers: dict[str, str | bytes] | None = None,
                status: int = http.client.OK,
                body: bytes = b'',
                request_body: bytes = b'',
            ) -> dict[str, str]:
                if headers is None:
                    headers = {}
                conn.request('GET', path, request_body, headers)
                r = conn.getresponse()
                self.ae(r.status, status)
                self.ae(r.read(), body)
                return {normalize_header_name(k): v for k, v in r.getheaders()}

            conn = server.connect()
            test(conn, '/open', body=b'open')
            auth = parse_http_dict(test(conn, '/closed', status=http.client.UNAUTHORIZED)['WWW-Authenticate'].partition(' ')[2])
            nonce = auth['nonce']
            auth = parse_http_dict(test(conn, '/closed', status=http.client.UNAUTHORIZED)['WWW-Authenticate'].partition(' ')[2])
            self.assertNotEqual(nonce, auth['nonce'], 'nonce was re-used')
            self.ae(auth['realm'], REALM)
            self.ae(auth['algorithm'], 'MD5')
            self.ae(auth['qop'], 'auth')
            self.assertNotIn('stale', auth)
            args = auth.copy()
            args['un'], args['pw'], args['uri'] = 'testuser', 'testpw', '/closed'

            def ok_test(conn: http.client.HTTPConnection, dh: bytes, **args: object) -> dict[str, str]:
                args['body'] = args.get('body', b'closed')
                return test(conn, '/closed', headers={'Authorization': dh}, **args)

            ok_test(conn, digest(**args))
            # Check that server ignores repeated nc values
            ok_test(conn, digest(**args))

            warnings = []
            server.loop.log.warn = lambda *args, **kwargs: warnings.append(' '.join(args))
            # Check stale nonces
            orig, r.auth_controller.max_age_seconds = r.auth_controller.max_age_seconds, -1
            auth = parse_http_dict(
                test(conn, '/closed', headers={'Authorization': digest(**args)}, status=http.client.UNAUTHORIZED)['WWW-Authenticate'].partition(' ')[2]
            )
            self.assertIn('stale', auth)
            r.auth_controller.max_age_seconds = orig
            ok_test(conn, digest(**args))

            def fail_test(conn: http.client.HTTPConnection, modify: Callable[[DigestAuth], object], **kw: object) -> dict[str, str]:
                kw['body'] = kw.get('body', b'')
                kw['status'] = kw.get('status', http.client.UNAUTHORIZED)
                args['modify'] = modify
                return test(conn, '/closed', headers={'Authorization': digest(**args)}, **kw)

            # Check modified nonce fails
            fail_test(conn, lambda da: setattr(da, 'nonce', 'xyz'))
            fail_test(conn, lambda da: setattr(da, 'nonce', 'x' + da.nonce))

            # Check mismatched uri fails
            fail_test(conn, lambda da: setattr(da, 'uri', '/'))
            fail_test(conn, lambda da: setattr(da, 'uri', '/closed2'))
            fail_test(conn, lambda da: setattr(da, 'uri', '/closed/2'))

            # Check that incorrect user/password fails
            fail_test(conn, lambda da: setattr(da, 'pw', '/'))
            fail_test(conn, lambda da: setattr(da, 'username', '/'))
            fail_test(conn, lambda da: setattr(da, 'username', ''))
            fail_test(conn, lambda da: setattr(da, 'pw', ''))
            fail_test(conn, lambda da: (setattr(da, 'pw', ''), setattr(da, 'username', '')))

            # Check against python's stdlib
            self.ae(urlopen(server).read(), b'closed')

            # Check using curl
            curl = shutil.which('curl')
            if curl and not (is_ci and ismacos):  # curl mysteriously returns b'' in CI with no errors

                def docurl(data: bytes, *args: str) -> None:
                    cmd = [curl, '--silent'] + list(args) + [f'http://localhost:{server.address[1]}/closed']
                    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    stdout, stderr = p.communicate()
                    p.wait()
                    self.ae(stdout, data, f'stderr:\n{stderr.decode(errors="replace")}')

                docurl(b'')
                docurl(b'', '--digest', '--user', 'xxxx:testpw')
                docurl(b'', '--digest', '--user', 'testuser:xtestpw')
                docurl(b'closed', '--digest', '--user', 'testuser:testpw')

    # }}}

    def test_stale_digest_nonce(self) -> None:  # {{{
        "Expired digest nonces with the right password are not failed logins"
        from unittest.mock import patch

        from calibre.srv.utils import parse_http_dict
        from calibre.utils.monotonic import monotonic

        r = router(ban_for=10, ban_after=2)
        with TestServer(r.dispatch) as server, patch('calibre.srv.auth.monotonic', return_value=monotonic()) as clock:
            r.auth_controller.log = server.log
            warnings = []
            server.loop.log.warn = lambda *args, **kwargs: warnings.append(' '.join(args))
            conn = server.connect()

            def request(authorization: bytes = b'', status: int = http.client.UNAUTHORIZED) -> dict[str, str]:
                conn.request('GET', '/closed', headers={'Authorization': authorization} if authorization else {})
                resp = conn.getresponse()
                resp.read()
                self.ae(resp.status, status)
                if status != http.client.UNAUTHORIZED:
                    return {}
                scheme, challenge = resp.getheader('WWW-Authenticate').partition(' ')[::2]
                self.ae(scheme, 'Digest')
                challenge = parse_http_dict(challenge)
                self.assertTrue(challenge.get('nonce'))
                return challenge

            args = request() | {'un': 'testuser', 'pw': 'testpw', 'uri': '/closed'}
            request(digest(**args), http.client.OK)
            clock.return_value += 2
            for _ in range(3):
                auth = request(digest(**args))
                self.ae(auth['stale'], 'true')
            self.ae(warnings, [])
            request(digest(**(args | {'nonce': auth['nonce']})), http.client.OK)

            # The wrong password with a stale nonce is a failed login
            wrong_pw = digest(**(args | {'pw': '/'}))
            for i in range(2):
                self.assertNotIn('stale', request(wrong_pw))
                self.ae(sum('Failed login attempt' in w for w in warnings), i + 1)
            request(wrong_pw, http.client.FORBIDDEN)

    # }}}

    def test_fail_ban(self) -> None:  # {{{
        ban_for = 0.5 / 60.0
        r = router(prefer_basic_auth=True, ban_for=ban_for, ban_after=2)
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            def request(un: str = 'testuser', pw: str = 'testpw') -> tuple[int, bytes]:
                conn.request('GET', '/closed', headers={'Authorization': b'Basic ' + as_base64_bytes(f'{un}:{pw}')})
                r = conn.getresponse()
                return r.status, r.read()

            warnings = []
            server.loop.log.warn = lambda *args, **kwargs: warnings.append(' '.join(args))
            self.ae((http.client.OK, b'closed'), request())
            self.ae((http.client.UNAUTHORIZED, b''), request('x', 'y'))
            self.ae((http.client.UNAUTHORIZED, b''), request('x', 'y'))
            self.ae(http.client.FORBIDDEN, request('x', 'y')[0])
            self.ae(http.client.FORBIDDEN, request()[0])
            time.sleep(ban_for * 60 + 0.01)
            self.ae((http.client.OK, b'closed'), request())

    # }}}

    def test_android_auth_workaround(self) -> None:  # {{{
        "Test authentication workaround for Android"
        r = router()
        with TestServer(r.dispatch) as server:
            r.auth_controller.log = server.log
            conn = server.connect()

            # First check that unauth access fails
            conn.request('GET', '/android')
            r = conn.getresponse()
            self.ae(r.status, http.client.UNAUTHORIZED)

            auth_handler = HTTPDigestAuthHandler()
            url = f'http://localhost:{server.address[1]}/android'
            auth_handler.add_password(realm=REALM, uri=url, user='testuser', passwd='testpw')
            cj = CookieJar()
            cookie_handler = HTTPCookieProcessor(cj)
            r = build_opener(auth_handler, cookie_handler).open(url)
            self.ae(r.getcode(), http.client.OK)
            cookies = tuple(cj)
            self.ae(len(cookies), 1)
            cookie = cookies[0]
            self.assertIn(':', cookie.value)
            self.ae(cookie.path, '/android')
            r = build_opener(cookie_handler).open(url)
            self.ae(r.getcode(), http.client.OK)
            self.ae(r.read(), b'android')
            # Test that a replay attack against a different URL does not work
            try:
                build_opener(cookie_handler).open(url + '2')
                assert True, 'Replay attack succeeded'
            except HTTPError as e:
                self.ae(e.code, http.client.UNAUTHORIZED)

    def test_android_cookie_is_bound_to_user(self) -> None:
        "Test that the android workaround cookie authenticates as the user it was issued to"
        r = router()
        ac = r.auth_controller
        assert ac is not None
        creds = ac.user_credentials
        assert isinstance(creds, dict)
        with TestServer(r.dispatch) as server:
            ac.log = server.log
            ac.max_age_seconds = 3600
            url = f'http://localhost:{server.address[1]}/android-user'
            auth_handler = HTTPDigestAuthHandler()
            auth_handler.add_password(realm=REALM, uri=url, user='testuser', passwd='testpw')
            cj = CookieJar()
            cookie_handler = HTTPCookieProcessor(cj)
            self.ae(build_opener(auth_handler, cookie_handler).open(url).read(), b'user:testuser')
            cookie = tuple(cj)[0]
            original_value = cookie.value
            assert original_value is not None

            def open_with_cookie(value: str) -> tuple[int, bytes]:
                conn = server.connect()
                conn.request('GET', '/android-user', headers={'Cookie': f'{ac.ANDROID_COOKIE}={value}'})
                res = conn.getresponse()
                return res.status, res.read()

            # The cookie authenticates as the user it was issued to
            self.ae(open_with_cookie(original_value), (http.client.OK, b'user:testuser'))
            # Changing the username in the cookie invalidates it
            nonce = original_value.rpartition(':')[0]
            other_user = '!@#$%^&*()-=_+'
            self.ae(open_with_cookie(f'{nonce}:{as_hex_unicode(other_user)}')[0], http.client.UNAUTHORIZED)
            # Old style cookies without a username and garbage are rejected
            self.ae(open_with_cookie(nonce)[0], http.client.UNAUTHORIZED)
            self.ae(open_with_cookie(f'{nonce}:zz')[0], http.client.UNAUTHORIZED)
            self.ae(open_with_cookie('')[0], http.client.UNAUTHORIZED)
            # Changing the password of the user invalidates the cookie
            creds['testuser'] = 'changed'
            self.ae(open_with_cookie(original_value)[0], http.client.UNAUTHORIZED)
            creds['testuser'] = 'testpw'
            self.ae(open_with_cookie(original_value)[0], http.client.OK)
            # Removing the user invalidates the cookie
            del creds['testuser']
            self.ae(open_with_cookie(original_value)[0], http.client.UNAUTHORIZED)
            creds['testuser'] = 'testpw'

    # }}}


class TestAuthWithLibrary(LibraryBaseTest):
    def test_bodies_of_unauthenticated_requests_are_not_stored(self) -> None:  # {{{
        "Test that the server stores request bodies only for clients that are logged in"
        body = b'[]' + b' ' * 100000
        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            conn = server.connect()
            good = {'Authorization': 'Basic ' + as_base64_bytes('12:test').decode()}
            bad = {'Authorization': 'Basic ' + as_base64_bytes('12:wrong').decode()}
            kosync_key = {'X-Auth-User': '12', 'X-Auth-Key': md5(b'test').hexdigest()}
            with patch('calibre.srv.http_request.SpooledTemporaryFile', wraps=SpooledTemporaryFile) as store:

                def request(method: str, path: str, headers: dict[str, str], status: int, stored: bool, chunked: bool = False) -> None:
                    store.reset_mock()
                    headers = {'Content-Type': 'application/json', **headers}
                    conn.request(method, path, body=iter((body,)) if chunked else body, headers=headers, encode_chunked=chunked)
                    r = conn.getresponse()
                    r.read()
                    self.ae(r.status, status, path)
                    self.ae(store.called, stored, path)

                for chunked in (False, True):
                    request('POST', '/cdb/cmd/list/0', {}, http.client.UNAUTHORIZED, False, chunked=chunked)
                    request('POST', '/cdb/cmd/list/0', bad, http.client.UNAUTHORIZED, False, chunked=chunked)
                    request('GET', '/favicon.png', {}, http.client.OK, False, chunked=chunked)
                request('POST', '/no-such-page', {}, http.client.NOT_FOUND, False)
                request('POST', '/favicon.png', {}, http.client.METHOD_NOT_ALLOWED, False)
                request('POST', '/kosync/users/create', {}, http.client.PAYMENT_REQUIRED, False)
                request('PUT', '/kosync/syncs/progress', {}, http.client.UNAUTHORIZED, False)
                # Stored and then rejected as an invalid progress report
                request('PUT', '/kosync/syncs/progress', kosync_key, http.client.FORBIDDEN, True)
                request('POST', '/cdb/cmd/list/0', good, http.client.OK, True)
                request('POST', '/cdb/cmd/list/0', good, http.client.OK, True, chunked=True)

    # }}}
