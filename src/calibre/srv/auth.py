#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
import ipaddress
import os
import random
import struct
from base64 import standard_b64decode
from collections import OrderedDict
from hashlib import md5, sha256
from itertools import permutations
from threading import Lock
from typing import TYPE_CHECKING, Protocol

from calibre.srv.errors import HTTPAuthRequired, HTTPForbidden, HTTPSimpleResponse
from calibre.srv.http_request import normalize_header_name, parse_uri
from calibre.srv.loop import is_ip_trusted, parse_trusted_ips
from calibre.srv.opts import DEFAULT_TRUSTED_PROXIES
from calibre.srv.users import normalize_password
from calibre.srv.utils import encode_path, header_as_str, parse_http_dict
from calibre.utils.monotonic import monotonic
from polyglot.binary import as_hex_unicode, from_base64_unicode, from_hex_bytes, from_hex_unicode

if TYPE_CHECKING:
    from calibre.srv.http_response import RequestData
    from calibre.srv.routes import RouteFunction
    from calibre.utils.logging import Log


class UserCredentials(Protocol):
    def get(self, username: str, /) -> str | None:
        "Return the password for the specified user or None if no such user exists"
        ...


MAX_AGE_SECONDS = 3600
REMOTE_USER_HEADER = 'Remote-User'
nonce_counter, nonce_counter_lock = 0, Lock()


class BanList:
    def __init__(self, ban_time_in_minutes: float = 0, max_failures_before_ban: int = 5) -> None:
        self.interval = max(0, ban_time_in_minutes) * 60
        self.max_failures_before_ban = max(0, max_failures_before_ban)
        self._active = bool(self.interval and self.max_failures_before_ban)
        if self._active:
            self.items: OrderedDict[str | None, tuple[float, int]] = OrderedDict()
            self.lock = Lock()

    def is_banned(self, key: str | None) -> bool:
        if not self._active:
            return False
        with self.lock:
            x = self.items.get(key)
        if x is None:
            return False
        previous_fail, fail_count = x
        if fail_count < self.max_failures_before_ban:
            return False
        return monotonic() - previous_fail < self.interval

    def failed(self, key: str | None) -> None:
        if not self._active:
            return
        with self.lock:
            x = self.items.pop(key, None)
            fail_count = 0 if x is None else x[1]
            now = monotonic()
            self.items[key] = now, fail_count + 1
            remove: list[str | None] = []
            for old in reversed(self.items):
                previous_fail = self.items[old][0]
                if now - previous_fail > self.interval:
                    remove.append(old)
                else:
                    break
            for r in remove:
                self.items.pop(r, None)


def as_bytestring(x: str | bytes) -> bytes:
    if not isinstance(x, bytes):
        x = x.encode('utf-8')
    return x


def as_unicodestring(x: str | bytes) -> str:
    if isinstance(x, bytes):
        x = x.decode('utf-8')
    return x


def md5_hex(s: str | bytes) -> str:
    return as_unicodestring(md5(as_bytestring(s)).hexdigest())


def sha256_hex(s: str | bytes) -> str:
    return as_unicodestring(sha256(as_bytestring(s)).hexdigest())


def base64_decode(s: str | bytes) -> str:
    return from_base64_unicode(s)


def decode_basic_credentials(s: str) -> str:
    """Decode the base64 encoded credentials from a Basic Authorization
    header. We ask clients to use UTF-8 (RFC 7617), which all modern browsers
    do, but some HTTP client libraries, such as those used by Android apps,
    encode credentials as ISO-8859-1, so fall back to that rather than
    rejecting the request outright. Raises ValueError if s is not valid
    base64."""
    raw = standard_b64decode(s.encode('ascii'))  # raises ValueError for non-ASCII s
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('iso-8859-1')


def synthesize_nonce(key_order: str, realm: str, secret: str, timestamp: str | None = None) -> str:
    """
    Create a nonce. Can be used for either digest or cookie based auth.
    The nonce is of the form timestamp:hash with hash being a hash of the
    timestamp, server secret and realm. This allows the timestamp to be
    validated and stale nonce's to be rejected.
    """
    if timestamp is None:
        global nonce_counter
        with nonce_counter_lock:
            nonce_counter = (nonce_counter + 1) % 65535
            # The resolution of monotonic() on windows is very low (10s of
            # milliseconds) so to ensure nonce values are not re-used, we have a
            # global counter
            timestamp = as_hex_unicode(struct.pack(b'!dH', float(monotonic()), nonce_counter))
    h = sha256_hex(key_order.format(timestamp, realm, secret))
    nonce = f'{timestamp}:{h}'
    return nonce


def validate_nonce(key_order: str, nonce: str, realm: str, secret: str) -> bool:
    timestamp, hashpart = nonce.partition(':')[::2]
    s_nonce = synthesize_nonce(key_order, realm, secret, timestamp)
    return s_nonce == nonce


def is_nonce_stale(nonce: str, max_age_seconds: float = MAX_AGE_SECONDS) -> bool:
    try:
        timestamp = struct.unpack(b'!dH', from_hex_bytes(as_bytestring(nonce.partition(':')[0])))[0]
        return timestamp + max_age_seconds < monotonic()
    except Exception:
        pass
    return True


class DigestAuth:  # {{{
    valid_algorithms = {'MD5', 'MD5-SESS'}
    # auth-int is not supported as credentials are checked before the body is received
    valid_qops = {'auth'}

    def __init__(self, header_val: str) -> None:
        data = parse_http_dict(header_val)
        # These fields are required, and their presence is validated below
        self.realm = data.get('realm', '')
        self.username = data.get('username', '')
        self.nonce = data.get('nonce', '')
        self.uri = data.get('uri', '')
        self.method = data.get('method')
        self.response = data.get('response', '')
        self.algorithm = data.get('algorithm', 'MD5').upper()
        self.cnonce = data.get('cnonce')
        self.opaque = data.get('opaque')
        self.qop = data.get('qop', '').lower()
        self.nonce_count = data.get('nc')

        if self.algorithm not in self.valid_algorithms:
            raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'Unsupported digest algorithm')

        if not (self.username and self.realm and self.nonce and self.uri and self.response):
            raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'Digest algorithm required fields missing')

        if self.qop:
            if self.qop not in self.valid_qops:
                raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'Unsupported digest qop')
            if not (self.cnonce and self.nonce_count):
                raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'qop present, but cnonce and nonce_count absent')
        elif self.cnonce or self.nonce_count:
            raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'qop missing')

    def H(self, val: str | bytes) -> str:
        return md5_hex(val)

    def H_A2(self, data: RequestData) -> str:
        """Returns the H(A2) string. See :rfc:`2617` section 3.2.2.3."""
        # RFC 2617 3.2.2.3
        # If the "qop" directive's value is "auth" or is unspecified,
        # then A2 is:
        #    A2 = method ":" digest-uri-value
        return self.H(f'{data.method}:{self.uri}')

    def request_digest(self, pw: str, data: RequestData) -> str:
        ha1 = self.H(f'{self.username}:{self.realm}:{pw}')
        ha2 = self.H_A2(data)
        # Request-Digest -- RFC 2617 3.2.2.1
        if self.qop:
            req = f'{self.nonce}:{self.nonce_count}:{self.cnonce}:{self.qop}:{ha2}'
        else:
            req = f'{self.nonce}:{ha2}'

        # RFC 2617 3.2.2.2
        #
        # If the "algorithm" directive's value is "MD5" or is unspecified,
        # then A1 is:
        #    A1 = unq(username-value) ":" unq(realm-value) ":" passwd
        #
        # If the "algorithm" directive's value is "MD5-sess", then A1 is
        # calculated only once - on the first request by the client following
        # receipt of a WWW-Authenticate challenge from the server.
        # A1 = H( unq(username-value) ":" unq(realm-value) ":" passwd )
        #         ":" unq(nonce-value) ":" unq(cnonce-value)
        if self.algorithm == 'MD5-SESS':
            ha1 = self.H(f'{ha1}:{self.nonce}:{self.cnonce}')

        return self.H(f'{ha1}:{req}')

    def validate_request(self, pw: str, data: RequestData, log: Log | None = None) -> bool:
        # We should also be checking for replay attacks by using nonce_count,
        # however, various HTTP clients, most prominently Firefox don't
        # implement nonce-counts correctly, so we cannot do the check.
        # https://bugzil.la/114451
        path = parse_uri(self.uri.encode('utf-8'))[1]
        if path != data.path:
            if log is not None:
                log.warn(f'Authorization URI mismatch: {data.path} != {path} from client: {data.remote_addr}')
            raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'The uri in the Request Line and the Authorization header do not match')
        return self.response is not None and data.path == path and self.request_digest(pw, data) == self.response


# }}}


class AuthController:
    """
    Implement Basic/Digest authentication for the Content server. Android browsers
    cannot handle HTTP AUTH when downloading files, as the download is handed
    off to a separate process. So we use a cookie based authentication scheme
    for some endpoints (/get) to allow downloads to work on android. Apparently,
    cookies are passed to the download process. The cookie expires after
    MAX_AGE_SECONDS.

    The android browser appears to send a GET request to the server and only if
    that request succeeds is the download handed off to the download process.
    We could reduce MAX_AGE_SECONDS, but we leave it high as the download
    process might have downloads queued and therefore not start the download
    immediately.

    Note that this makes the server vulnerable to session-hijacking (i.e. some
    one can sniff the traffic and create their own requests to /get with the
    appropriate cookie, for an hour). The fix is to use https, but since this
    is usually run as a private server, that cannot be done. If you care about
    this vulnerability, run the server behind a reverse proxy that uses HTTPS.

    Also, note that digest auth is itself vulnerable to partial session
    hijacking, since we have to ignore repeated nc values, because Firefox does
    not implement the digest auth spec properly (it sends out of order nc
    values).
    """

    ANDROID_COOKIE = 'android_workaround'

    def __init__(
        self,
        user_credentials: UserCredentials | None = None,
        prefer_basic_auth: bool = False,
        remote_user_auth: bool = False,
        trusted_proxies: str | None = None,
        realm: str = 'calibre',
        max_age_seconds: float = MAX_AGE_SECONDS,
        log: Log | None = None,
        ban_time_in_minutes: float = 0,
        ban_after: int = 5,
    ) -> None:
        self.user_credentials, self.prefer_basic_auth = user_credentials, prefer_basic_auth
        self.remote_user_auth = remote_user_auth
        self.trusted_proxies = tuple(parse_trusted_ips(trusted_proxies or DEFAULT_TRUSTED_PROXIES)) if remote_user_auth else ()
        self.ban_list = BanList(ban_time_in_minutes=ban_time_in_minutes, max_failures_before_ban=ban_after)
        self.log = log
        self.secret = as_hex_unicode(os.urandom(random.randint(20, 30)))
        self.max_age_seconds = max_age_seconds
        self.key_order = '{%d}:{%d}:{%d}' % random.choice(tuple(permutations((0, 1, 2))))  # ruff: ignore[printf-string-formatting]
        self.realm = realm
        if '"' in realm:
            raise ValueError('Double-quotes are not allowed in the authentication realm')

    def check(self, un: str, pw: str) -> str | bool:
        uc = self.user_credentials
        assert uc is not None
        return pw and uc.get(un) == normalize_password(pw)

    def is_trusted_proxy(self, address: str | None) -> bool:
        if not self.trusted_proxies:
            return False
        try:
            parsed = ipaddress.ip_address(address or '')
        except ValueError:
            return False
        return is_ip_trusted(parsed, self.trusted_proxies)

    def ban_key(self, data: RequestData) -> str | None:
        # The address of the client. X-Forwarded-For can be set to anything by
        # clients, so only the entries added by trusted proxies are used. Each
        # proxy appends the address it got the request from, so the client is the
        # first untrusted address, reading from the right.
        ans = data.remote_addr
        if not self.is_trusted_proxy(ans):
            return ans
        forwarded_for = ','.join(map(header_as_str, data.inheaders.get('X-Forwarded-For', all=True)))
        for entry in reversed(forwarded_for.split(',')):
            entry = entry.strip()
            try:
                ipaddress.ip_address(entry)
            except ValueError:
                break
            ans = entry
            if not self.is_trusted_proxy(entry):
                break
        return ans

    def check_ban(self, data: RequestData) -> None:
        ban_key = self.ban_key(data)
        if self.ban_list.is_banned(ban_key):
            raise HTTPForbidden('Too many login attempts', log=f'Too many login attempts from: {ban_key}')

    def remote_user(self, data: RequestData) -> str | None:
        """
        Return the username supplied by the reverse proxy, if any. Raises
        HTTPForbidden if a username is supplied that does not exist in the user
        database.
        """
        # Start by checking the ban list, acting as a guard against an improperly
        # configured reverse proxy or directly exposed calibre server being probed with
        # username guesses.
        self.check_ban(data)

        remote_user = data.inheaders.get(normalize_header_name(REMOTE_USER_HEADER))
        if remote_user is None:
            return None
        username = header_as_str(remote_user).strip()
        if not username:
            return None
        if not self.is_trusted_proxy(data.remote_addr):
            if self.log is not None:
                self.log.warn(f'Ignoring the {REMOTE_USER_HEADER} header from {data.remote_addr} as it is not a trusted proxy')
            return None

        if self.user_credentials is not None and self.user_credentials.get(username) is not None:
            # We have Remote-User set, calibre has users in the database, and the user
            # exists in the database.
            return username
        else:
            # At this point, there is a remote user set but it's not recognized in the
            # user database. Or we do not have any user_credentials store. We do not
            # increment the ban counter here because it could be a valid client retrying
            # in the background or it could be someone mistyping their password.
            raise HTTPForbidden(
                f'No user named {username!r} exists',
                log=f'Remote user {username!r} from {data.remote_addr} does not exist in the user database',
            )

    def __call__(self, data: RequestData, endpoint: RouteFunction) -> None:
        if self.remote_user_auth:
            remote_user = self.remote_user(data)
            # Early return if we have Remote-User because:
            # - The Android cookie isn't needed, the username now comes from the reverse
            # proxy,
            # - We don't need to send or check any HTTP auth headers, the reverse proxy
            # handles auth.
            # - Authorization checks are done by the endpoint, we just get the username.
            # The ban list is still checked in remote_user() so Remote-User cannot bypass
            # an existing ban.
            if remote_user is not None:
                data.username = remote_user
                return
        path = encode_path(*data.path)
        if endpoint.android_workaround:
            username = self.validate_android_cookie(path, data.cookies.get(self.ANDROID_COOKIE))
            if username is not None:
                # Authorization checks done by the endpoint are applied for this user
                data.username = username
                return
        self.do_http_auth(data, endpoint)
        if endpoint.android_workaround and data.username:
            data.outcookie[self.ANDROID_COOKIE] = self.android_cookie_for(path, data.username)
            data.outcookie[self.ANDROID_COOKIE]['path'] = path

    def android_cookie_realm(self, path: str, username: str) -> str | None:
        """
        The realm used for the android cookie nonce binds it to the path, the
        user and the user's current password, so that the cookie is
        invalidated when the user is removed or their password is changed.
        Returns None if the user does not exist.
        """
        uc = self.user_credentials
        pw = None if uc is None else uc.get(username)
        if pw is None:
            return None
        return f'{path}\0{username}\0{sha256_hex(pw)}'

    def android_cookie_for(self, path: str, username: str) -> str:
        realm = self.android_cookie_realm(path, username)
        if realm is None:
            raise ValueError(f'No user named {username!r} exists')
        return f'{synthesize_nonce(self.key_order, realm, self.secret)}:{as_hex_unicode(username)}'

    def validate_android_cookie(self, path: str, cookie: str | None) -> str | None:
        "Return the username the cookie was issued to if it is valid for path, otherwise None"
        if not cookie:
            return None
        nonce, sep, hex_username = cookie.rpartition(':')
        if not sep:
            return None
        try:
            username = from_hex_unicode(hex_username)
        except ValueError:  # covers binascii.Error and UnicodeDecodeError
            return None
        realm = self.android_cookie_realm(path, username)
        if realm is None or not validate_nonce(self.key_order, nonce, realm, self.secret) or is_nonce_stale(nonce, self.max_age_seconds):
            return None
        return username

    def check_authorization(self, data: RequestData, auth: str) -> tuple[str | None, bool]:
        """
        Check the value of the Authorization header. Returns the username if it
        is valid, otherwise None, and whether the digest nonce has expired.
        """
        scheme, rest = auth.partition(' ')[::2]
        scheme = scheme.lower()
        if scheme == 'digest':
            da = DigestAuth(rest.strip())
            if validate_nonce(self.key_order, da.nonce, self.realm, self.secret):
                uc = self.user_credentials
                assert uc is not None
                pw = uc.get(da.username)
                if pw and da.validate_request(pw, data, self.log):
                    if is_nonce_stale(da.nonce, self.max_age_seconds):
                        return None, True
                    return da.username, False
        elif self.prefer_basic_auth and scheme == 'basic':
            try:
                un, pw = decode_basic_credentials(rest.strip()).partition(':')[::2]
            except ValueError:
                raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'The Basic authorization credentials were not valid base64')
            if not un or not pw:
                raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'The username or password was empty')
            if self.check(un, pw):
                return un, False
        else:
            raise HTTPSimpleResponse(http.client.BAD_REQUEST, 'Unsupported authentication method')
        return None, False

    def has_valid_credentials(self, data: RequestData, endpoint: RouteFunction) -> bool:
        """
        Whether authentication of this request will succeed. Unlike calling this
        object, it does not count failed logins.
        """
        if self.remote_user_auth and self.remote_user(data) is not None:
            return True
        if endpoint.android_workaround and self.validate_android_cookie(encode_path(*data.path), data.cookies.get(self.ANDROID_COOKIE)) is not None:
            return True
        auth = header_as_str(data.inheaders.get('Authorization', ''))
        if not auth or self.ban_list.is_banned(self.ban_key(data)):
            return False
        return self.check_authorization(data, auth)[0] is not None

    def do_http_auth(self, data: RequestData, endpoint: RouteFunction) -> None:
        self.check_ban(data)
        auth = header_as_str(data.inheaders.get('Authorization', ''))
        nonce_is_stale = False
        log_msg = None
        data.username = None

        if auth:
            data.username, nonce_is_stale = self.check_authorization(data, auth)
            if data.username is not None:
                return
            # Browsers keep sending an expired nonce until they get a new one,
            # so the right password with it is not a failed login
            if not nonce_is_stale:
                log_msg = f'Failed login attempt from: {data.remote_addr}'
                self.ban_list.failed(self.ban_key(data))

        if self.prefer_basic_auth:
            raise HTTPAuthRequired(f'Basic realm="{self.realm}", charset="UTF-8"', log=log_msg)

        s = f'Digest realm="{self.realm}", nonce="{synthesize_nonce(self.key_order, self.realm, self.secret)}", algorithm="MD5", qop="auth"'
        if nonce_is_stale:
            s += ', stale="true"'
        raise HTTPAuthRequired(s, log=log_msg)
