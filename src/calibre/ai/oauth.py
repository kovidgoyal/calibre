#!/usr/bin/env python
# License: GPLv3 Copyright: 2027, Kovid Goyal <kovid at kovidgoyal.net>

# Provider independent implementation of signing in to an account using a web
# browser, for native applications, see RFC 8252. Uses the OAuth authorization
# code flow with PKCE and a callback server on the loopback interface. To sign in:
#
#     with SignIn(provider, client_id) as s:
#         safe_open_url(s.url)  # in the GUI thread
#         tokens = s.finish()  # blocks, so use a worker thread. s.cancel() aborts it.
#     store.save(account, tokens)
#
# Thereafter, use store.access_token(account, provider) before every request,
# it takes care of refreshing the access token, when needed.

import json
import os
import secrets
import socket
import time
from base64 import urlsafe_b64encode
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from hmac import compare_digest
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, NamedTuple, Self, cast
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from calibre.ai.rs256 import InvalidToken, signing_keys_from_jwks, verified_claims
from calibre.ai.utils import opener
from calibre.constants import iswindows
from calibre.utils.config_base import commit_data, read_data
from calibre.utils.localization import _
from calibre.utils.lock import ExclusiveFile

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from http.client import HTTPMessage
    from types import TracebackType
    from typing import IO
    from unittest.suite import TestSuite

    from calibre.ai.rs256 import RSAPublicKey

LOOPBACK = '127.0.0.1'
NETWORK_TIMEOUT = 30  # seconds
SIGN_IN_TIMEOUT = 10 * 60  # seconds
CLOCK_SKEW = 60  # seconds
MAX_RESPONSE_SIZE = 1024 * 1024
# Errors that mean the refresh token will never work again. Only the first is
# standard, see RFC 6749 section 5.2, the rest are used by OpenAI.
UNUSABLE_REFRESH_TOKEN_ERRORS = frozenset({
    'invalid_grant',
    'invalid_refresh_token',
    'token_expired',
    'refresh_token_expired',
    'refresh_token_invalidated',
    'refresh_token_reused',
})


class OAuthError(Exception):
    pass


class SignInCancelled(OAuthError):
    pass


class SignInTimedOut(OAuthError):
    pass


class SignInDenied(OAuthError):
    pass


class SignInRequired(OAuthError):
    # There are no usable credentials, the user has to sign in again
    pass


class ServerError(OAuthError):
    def __init__(self, url: str, status: int, code: str = '', description: str = '') -> None:
        self.status, self.code, self.description = status, code, description
        super().__init__(f'Request to {url} failed with HTTP status: {status} {code} {description}'.rstrip())


class OAuthProvider(NamedTuple):
    issuer: str
    authorization_url: str
    token_url: str
    jwks_url: str
    scopes: tuple[str, ...]
    revocation_url: str = ''
    resource: str = ''  # see RFC 8707
    # Only the port is allowed to vary between sign ins
    callback_path: str = '/auth/callback'


@dataclass(frozen=True)
class Tokens:
    client_id: str
    subject: str  # unique identifier for the account, unlike email
    email: str = ''
    scopes: tuple[str, ...] = ()
    expires_at: float = 0  # when the access token expires, zero if unknown
    # Exclude secrets from repr() so that they do not end up in logs
    access_token: str = field(default='', repr=False)
    refresh_token: str = field(default='', repr=False)
    # Kept only for use as a hint when signing in again, can be expired
    id_token: str = field(default='', repr=False)

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> Tokens:
        scopes, expires_at = d.get('scopes'), d.get('expires_at')
        return cls(
            client_id=string_value(d, 'client_id'),
            subject=string_value(d, 'subject'),
            email=string_value(d, 'email'),
            scopes=tuple(map(str, scopes)) if isinstance(scopes, (list, tuple)) else (),
            expires_at=expires_at if isinstance(expires_at, (int, float)) else 0,
            access_token=string_value(d, 'access_token'),
            refresh_token=string_value(d, 'refresh_token'),
            id_token=string_value(d, 'id_token'),
        )

    def is_access_token_valid_for(self, seconds: float) -> bool:
        return bool(self.access_token) and (not self.expires_at or time.time() + seconds < self.expires_at)


def string_value(d: Mapping[str, object], key: str) -> str:
    ans = d.get(key)
    return ans if isinstance(ans, str) else ''


# Network requests {{{


class RefuseRedirects(HTTPRedirectHandler):
    # Credentials must be sent only to, and signing keys read only from, the
    # specified URLs
    handler_order = HTTPRedirectHandler.handler_order - 1  # run before the default handler

    def redirect_request(self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str) -> Request | None:
        raise HTTPError(req.full_url, code, 'Unexpected redirect', headers, fp)


def check_url_is_secure(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != 'https' and not (parts.scheme == 'http' and parts.hostname == LOOPBACK):
        raise ValueError(f'Refusing to use insecure URL for authentication: {url}')


def error_from_response(url: str, status: int, raw: bytes) -> ServerError:
    # The standard format is {"error": code, "error_description": text} but
    # {"error": {"code": code, "message": text}} and {"detail": text} are also seen.
    try:
        d = json.loads(raw)
    except ValueError:
        d = None
    if not isinstance(d, dict):
        return ServerError(url, status)
    e = d.get('error')
    if isinstance(e, dict):
        return ServerError(url, status, string_value(e, 'code'), string_value(e, 'message'))
    return ServerError(url, status, string_value(d, 'error'), string_value(d, 'error_description') or string_value(d, 'detail'))


def make_request(url: str, data: Mapping[str, str] | None = None) -> bytes:
    check_url_is_secure(url)
    rq = Request(url, headers={'Accept': 'application/json'}, data=None if data is None else urlencode(data).encode('ascii'))
    o = opener()
    o.add_handler(RefuseRedirects())
    try:
        with o.open(rq, timeout=NETWORK_TIMEOUT) as response:
            ans = response.read(MAX_RESPONSE_SIZE + 1)
    except HTTPError as e:
        with e:
            raise error_from_response(url, e.code, e.read(MAX_RESPONSE_SIZE)) from None
    if len(ans) > MAX_RESPONSE_SIZE:
        raise OAuthError(f'The response from {url} is too large')
    return ans


def request_json(url: str, data: Mapping[str, str] | None = None) -> dict[str, object]:
    try:
        ans = json.loads(make_request(url, data))
    except ValueError as e:
        # do not include the response in the error as it can contain secrets
        raise OAuthError(f'The response from {url} is not valid JSON') from e
    if not isinstance(ans, dict):
        raise OAuthError(f'The response from {url} is not a JSON object')
    return ans


def request_tokens(provider: OAuthProvider, data: dict[str, str]) -> dict[str, object]:
    if provider.resource:
        data['resource'] = provider.resource
    ans = request_json(provider.token_url, data)
    if not string_value(ans, 'access_token'):
        raise OAuthError(f'No access token in the response from {provider.token_url}')
    if string_value(ans, 'token_type').lower() != 'bearer':
        raise OAuthError(f'Unsupported token type in the response from {provider.token_url}: {ans.get("token_type")!r}')
    return ans


def expiry_time(response: Mapping[str, object]) -> float:
    try:
        return time.time() + float(str(response['expires_in']))
    except KeyError, ValueError:
        return 0


def scopes_in(response: Mapping[str, object], requested: tuple[str, ...]) -> tuple[str, ...]:
    # The scope must be present if it differs from what was requested, see RFC 6749 section 5.1
    return tuple(string_value(response, 'scope').split()) if 'scope' in response else requested


# }}}


def validate_id_token(id_token: str, keys: Iterable[RSAPublicKey], issuer: str, client_id: str, nonce: str) -> dict[str, object]:
    # See OpenID Connect Core section 3.1.3.7
    claims = verified_claims(id_token, keys)
    if claims.get('iss') != issuer:
        raise InvalidToken(f'The ID token is from an unexpected issuer: {claims.get("iss")!r}')
    aud = claims.get('aud')
    audience = aud if isinstance(aud, list) else [aud]
    if client_id not in audience:
        raise InvalidToken('The ID token is meant for some other application')
    if claims.get('azp', None if len(audience) > 1 else client_id) != client_id:
        raise InvalidToken('The ID token was issued to some other application')
    now = time.time()
    exp, nbf = claims.get('exp'), claims.get('nbf', 0)
    if not isinstance(exp, (int, float)) or not isinstance(nbf, (int, float)):
        raise InvalidToken('The ID token has an invalid validity period')
    if now >= exp + CLOCK_SKEW:
        raise InvalidToken('The ID token has expired, check that the clock on your computer is correct')
    if now < nbf - CLOCK_SKEW:
        raise InvalidToken('The ID token is not valid yet, check that the clock on your computer is correct')
    if not compare_digest(string_value(claims, 'nonce').encode(), nonce.encode()):
        raise InvalidToken('The ID token is not for this sign in attempt')
    if not string_value(claims, 'sub'):
        raise InvalidToken('The ID token does not identify an account')
    return claims


# Signing in {{{


def code_challenge_for(verifier: str) -> str:
    # See RFC 7636 section 4.2
    return urlsafe_b64encode(sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')


class CallbackServer(ThreadingHTTPServer):
    # Threaded as browsers can open speculative connections that they send
    # nothing on, which would otherwise block the actual request.
    daemon_threads = True
    block_on_close = False
    # Prevent other programs from taking over the port. On Windows address reuse
    # allows that, and is incompatible with exclusive use, see server_bind().
    allow_reuse_address = not iswindows
    allow_reuse_port = False

    def __init__(self, path: str, state: str, port: int = 0) -> None:
        self.path, self.state = path, state
        self.finished = Event()
        self.lock = Lock()
        self.params: dict[str, str] | None = None
        super().__init__((LOOPBACK, port), CallbackHandler)
        self.url = f'http://{LOOPBACK}:{self.server_address[1]}{path}'
        Thread(name='OAuthCallback', target=self.serve_forever, args=(0.05,), daemon=True).start()

    def server_bind(self) -> None:
        if iswindows:
            self.socket.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_EXCLUSIVEADDRUSE'), 1)
        # HTTPServer.server_bind() does a potentially slow DNS lookup
        TCPServer.server_bind(self)
        self.server_name, self.server_port = LOOPBACK, self.server_address[1]

    def accept(self, query: str) -> dict[str, str] | None:
        # Requests without the correct state are not from the provider, they
        # are ignored rather than causing sign in to fail, so that web pages
        # cannot interfere with signing in.
        params = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items() if len(v) == 1}
        if not compare_digest(params.get('state', '').encode('utf-8', 'replace'), self.state.encode()):
            return None
        with self.lock:
            if self.params is None:
                self.params = params
            return self.params

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class CallbackHandler(BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self) -> None:
        server = cast('CallbackServer', self.server)
        path, _sep, query = self.path.partition('?')
        if path != server.path:
            self.send_page(HTTPStatus.NOT_FOUND, _('Not found'))
            return
        params = server.accept(query)
        if params is None:
            self.send_page(HTTPStatus.BAD_REQUEST, _('This is not a valid response to a sign in request from calibre.'))
            return
        try:
            if 'error' in params:
                self.send_page(HTTPStatus.OK, _('Signing in was not completed. You can close this page and return to calibre.'))
            else:
                self.send_page(HTTPStatus.OK, _('You can close this page and return to calibre, to finish signing in.'))
        finally:
            server.finished.set()

    def send_page(self, status: HTTPStatus, message: str) -> None:
        data = f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>calibre</title></head><body><p>{escape(message)}</p></body></html>'.encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        pass  # the request URL contains secrets


class SignIn:
    """
    A single attempt at signing in. Starts listening for the callback
    immediately, so must be closed, most easily by using it as a context manager.

    When registers_client is True, client_id is only a placeholder used to
    register a new client, whose actual id is returned by the provider in the
    callback, and is available as the client_id of the resulting tokens.

    To sign in again to a known account, specify its tokens as previous. Signing
    in then fails if the user selects some other account.
    """

    def __init__(
        self,
        provider: OAuthProvider,
        client_id: str,
        *,
        registers_client: bool = False,
        previous: Tokens | None = None,
        extra_params: Mapping[str, str] | None = None,
        port: int = 0,
    ) -> None:
        check_url_is_secure(provider.authorization_url)
        self.provider, self.client_id, self.registers_client, self.previous = provider, client_id, registers_client, previous
        self.nonce, self.verifier, state = (secrets.token_urlsafe(48) for _i in range(3))
        self.cancelled = False
        params = dict(extra_params or {})
        if previous is not None and previous.id_token:
            params.setdefault('id_token_hint', previous.id_token)
        if provider.resource:
            params['resource'] = provider.resource
        self.server = CallbackServer(provider.callback_path, state, port)
        params |= {
            'client_id': client_id,
            'response_type': 'code',
            'redirect_uri': self.server.url,
            'scope': ' '.join(provider.scopes),
            'state': state,
            'nonce': self.nonce,
            'code_challenge': code_challenge_for(self.verifier),
            'code_challenge_method': 'S256',
        }
        # Note that this contains secrets, so should not be logged
        self.url = f'{provider.authorization_url}?{urlencode(params)}'

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        self.server.close()

    def cancel(self) -> None:
        # Can be called from any thread
        self.cancelled = True
        self.server.finished.set()

    def finish(self, timeout: float = SIGN_IN_TIMEOUT) -> Tokens:
        # Wait for the user to sign in using the browser
        if not self.server.finished.wait(timeout):
            raise SignInTimedOut(_('Timed out waiting for sign in to be completed in the browser'))
        params = self.server.params
        if self.cancelled or params is None:
            raise SignInCancelled(_('Signing in was cancelled'))
        # Protect against mix-up attacks, see RFC 9207
        if params.get('iss', self.provider.issuer) != self.provider.issuer:
            raise OAuthError(f'Sign in response is from an unexpected issuer: {params["iss"]}')
        if error := params.get('error'):
            if error == 'access_denied':
                raise SignInDenied(_('Permission to use the account was denied'))
            raise OAuthError(f'Signing in failed with error: {error} {params.get("error_description", "")}'.rstrip())
        client_id = params.get('client_id', '')
        if self.registers_client:
            if client_id in ('', self.client_id):
                raise OAuthError('No client id was issued when signing in')
        elif client_id not in ('', self.client_id):
            raise OAuthError('Sign in response is for an unexpected client id')
        client_id = client_id or self.client_id
        if not (code := params.get('code')):
            raise OAuthError('No authorization code in the sign in response')
        return self.exchange_code(client_id, code)

    def exchange_code(self, client_id: str, code: str) -> Tokens:
        response = request_tokens(
            self.provider,
            {
                'grant_type': 'authorization_code',
                'client_id': client_id,
                'code': code,
                'code_verifier': self.verifier,
                'redirect_uri': self.server.url,
            },
        )
        id_token = string_value(response, 'id_token')
        keys = signing_keys_from_jwks(request_json(self.provider.jwks_url))
        claims = validate_id_token(id_token, keys, self.provider.issuer, client_id, self.nonce)
        subject = string_value(claims, 'sub')
        if self.previous is not None and self.previous.subject != subject:
            raise OAuthError(_('Signed in to a different account than the one requested'))
        return Tokens(
            client_id=client_id,
            subject=subject,
            email=string_value(claims, 'email'),
            scopes=scopes_in(response, self.provider.scopes),
            expires_at=expiry_time(response),
            access_token=string_value(response, 'access_token'),
            refresh_token=string_value(response, 'refresh_token'),
            id_token=id_token,
        )


# }}}


def refresh_tokens(provider: OAuthProvider, tokens: Tokens) -> Tokens:
    if not tokens.refresh_token:
        raise SignInRequired(_('You need to sign in again'))
    data = {'grant_type': 'refresh_token', 'client_id': tokens.client_id, 'refresh_token': tokens.refresh_token}
    try:
        response = request_tokens(provider, data)
    except ServerError as e:
        if e.code in UNUSABLE_REFRESH_TOKEN_ERRORS:
            raise SignInRequired(_('You need to sign in again')) from e
        raise
    # Any new ID token is deliberately ignored, as it would have to be
    # validated, and the existing one suffices for use as a hint.
    return replace(
        tokens,
        scopes=scopes_in(response, tokens.scopes),
        expires_at=expiry_time(response),
        access_token=string_value(response, 'access_token'),
        refresh_token=string_value(response, 'refresh_token') or tokens.refresh_token,
    )


def revoke_tokens(provider: OAuthProvider, tokens: Tokens) -> None:
    # See RFC 7009
    if provider.revocation_url and tokens.refresh_token:
        make_request(provider.revocation_url, {'token': tokens.refresh_token, 'token_type_hint': 'refresh_token', 'client_id': tokens.client_id})


class TokenStore:
    """
    Stores the tokens for multiple accounts in a file readable only by the
    user. Refresh tokens are typically usable only once, so refreshing is
    serialized across all threads and processes using the file, such as the
    main calibre program and the viewer.
    """

    def __init__(self, path: str) -> None:
        self.path = path

    def lock(self) -> ExclusiveFile:
        # The data file cannot itself be locked as it is replaced when writing.
        # The timeout has to allow for another process refreshing the tokens.
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        return ExclusiveFile(self.path + '.lock', timeout=2 * NETWORK_TIMEOUT, sleep_time=0.05)

    def read(self) -> dict[str, Tokens]:
        # Does not need the lock since the file is replaced atomically
        try:
            raw = read_data(self.path)
        except FileNotFoundError:
            return {}
        try:
            return {account: Tokens.from_dict(d) for account, d in json.loads(raw)['accounts'].items()}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            # The user can recover from this by signing in again
            print(f'Ignoring corrupted OAuth tokens file {self.path} with error: {type(e).__name__}')
            return {}

    def write(self, accounts: Mapping[str, Tokens]) -> None:
        data = {'version': 1, 'accounts': {k: asdict(v) for k, v in accounts.items()}}
        commit_data(self.path, json.dumps(data, indent=2).encode(), permissions=0o600)

    def load(self, account: str) -> Tokens | None:
        return self.read().get(account)

    def save(self, account: str, tokens: Tokens) -> None:
        with self.lock():
            self.write(self.read() | {account: tokens})

    def access_token(self, account: str, provider: OAuthProvider, rejected: str = '', min_validity: float = 5 * 60) -> str:
        """
        Return an access token valid for at least min_validity seconds,
        refreshing it if needed, which makes a network request. If the server
        rejects a token before it expires, specify it as rejected to get a new one.
        Raises SignInRequired if the user has to sign in again.
        """

        def is_usable(t: Tokens | None) -> bool:
            return t is not None and t.access_token != rejected and t.is_access_token_valid_for(min_validity)

        tokens = self.load(account)
        if tokens is not None and is_usable(tokens):
            return tokens.access_token
        with self.lock():
            accounts = self.read()  # could have been refreshed while waiting for the lock
            tokens = accounts.get(account)
            if tokens is None:
                raise SignInRequired(_('You need to sign in'))
            if not is_usable(tokens):
                try:
                    tokens = refresh_tokens(provider, tokens)
                except SignInRequired:
                    self.write(accounts | {account: replace(tokens, access_token='', refresh_token='', expires_at=0)})
                    raise
                self.write(accounts | {account: tokens})
            return tokens.access_token

    def sign_out(self, account: str, provider: OAuthProvider) -> Exception | None:
        """
        Remove the tokens for the account, keeping its identity, so that
        the same client can be used to sign in again. The tokens are removed
        even if revoking them on the server fails, in which case the error is
        returned, so that the user can be informed.
        """
        with self.lock():
            accounts = self.read()
            if (tokens := accounts.get(account)) is None:
                return None
            error: Exception | None = None
            try:
                revoke_tokens(provider, tokens)
            except (OAuthError, OSError) as e:
                error = e
            self.write(accounts | {account: Tokens(client_id=tokens.client_id, subject=tokens.subject, email=tokens.email)})
            return error


def find_tests() -> TestSuite:  # {{{
    import stat
    import tempfile
    import unittest
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch
    from urllib.request import ProxyHandler, build_opener

    from calibre.ai.rs256 import jwk_for_test, sign_token_for_test

    class FakeProvider(ThreadingHTTPServer):
        daemon_threads = True
        block_on_close = False

        def __init__(self) -> None:
            super().__init__((LOOPBACK, 0), FakeHandler)
            self.base = f'http://{LOOPBACK}:{self.server_address[1]}'
            self.requests: list[tuple[str, dict[str, str]]] = []
            self.responses: dict[str, tuple[int, dict[str, object]]] = {
                '/jwks': (200, {'keys': [jwk_for_test(kid='k')]}),
                '/revoke': (200, {}),
            }
            self.refresh_token = 'r0'
            self.refresh_count = 0
            self.lock = Lock()
            Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

        def respond(self, path: str, data: dict[str, str]) -> tuple[int, dict[str, object]]:
            self.requests.append((path, data))
            if data.get('grant_type') == 'refresh_token' and '/token' not in self.responses:
                with self.lock:
                    if data['refresh_token'] != self.refresh_token:
                        return 400, {'error': 'invalid_grant'}
                    self.refresh_count += 1
                    self.refresh_token = f'r{self.refresh_count}'
                    return 200, {'access_token': f'a{self.refresh_count}', 'refresh_token': self.refresh_token, 'token_type': 'Bearer', 'expires_in': 3600}
            return self.responses[path]

    class FakeHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.do_POST()

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()
            status, d = cast('FakeProvider', self.server).respond(self.path, {k: v[0] for k, v in parse_qs(raw).items()})
            data = json.dumps(d).encode()
            self.send_response(status)
            if status == 302:
                self.send_header('Location', '/jwks')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    class TestOAuth(unittest.TestCase):
        ae = unittest.TestCase.assertEqual

        def setUp(self) -> None:
            p = patch('calibre.ai.utils.get_proxies', return_value={})
            p.start()
            self.addCleanup(p.stop)
            self.server = s = FakeProvider()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
            self.provider = OAuthProvider(
                issuer='https://issuer',
                authorization_url=s.base + '/authorize',
                token_url=s.base + '/token',
                jwks_url=s.base + '/jwks',
                revocation_url=s.base + '/revoke',
                scopes=('openid', 'use'),
                resource='https://api',
            )
            tdir = tempfile.TemporaryDirectory()
            self.addCleanup(tdir.cleanup)
            self.store = TokenStore(os.path.join(tdir.name, 'sub', 'tokens.json'))

        def browse(self, url: str) -> tuple[int, str]:
            try:
                with build_opener(ProxyHandler({})).open(url, timeout=10) as r:
                    return r.status, r.read().decode()
            except HTTPError as e:
                with e:
                    return e.code, e.read().decode()

        def sign_in(
            self,
            callback: dict[str, str] | None = None,
            claims: dict[str, object] | None = None,
            token_response: dict[str, object] | None = None,
            client_id: str = 'cid',
            registers_client: bool = False,
            previous: Tokens | None = None,
        ) -> Tokens:
            with SignIn(self.provider, client_id, registers_client=registers_client, previous=previous, extra_params={'x': 'y', 'state': 'bad'}) as s:
                self.query = q = {k: v[0] for k, v in parse_qs(urlsplit(s.url).query).items()}
                callback = {'code': 'the-code', 'state': q['state']} | (callback or {})
                now = time.time()
                c: dict[str, object] = {'iss': 'https://issuer', 'aud': callback.get('client_id', client_id), 'sub': 'me', 'email': 'me@x.com'}
                c |= {'exp': now + 60, 'nonce': q['nonce']} | (claims or {})
                r = {'access_token': 'a', 'refresh_token': 'r', 'token_type': 'Bearer', 'expires_in': 3600, 'id_token': sign_token_for_test(c, kid='k')}
                self.server.responses['/token'] = 200, r | (token_response or {})
                self.ae(self.browse(f'{q["redirect_uri"]}?{urlencode(callback)}')[0], 200)
                return s.finish(timeout=10)

        def test_ai_oauth_pkce(self) -> None:
            # From RFC 7636 appendix B
            self.ae(code_challenge_for('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'), 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM')

        def test_ai_oauth_sign_in(self) -> None:
            t = self.sign_in()
            self.ae((t.client_id, t.subject, t.email, t.scopes), ('cid', 'me', 'me@x.com', ('openid', 'use')))
            self.ae((t.access_token, t.refresh_token), ('a', 'r'))
            self.assertTrue(t.is_access_token_valid_for(3500))
            self.assertFalse(t.is_access_token_valid_for(3700))
            self.assertNotIn(t.id_token, repr(t))
            q = self.query
            self.ae((q['x'], q['scope'], q['resource'], q['response_type']), ('y', 'openid use', 'https://api', 'code'))
            self.assertNotEqual(q['state'], 'bad')
            path, data = self.server.requests[0]
            self.ae(path, '/token')
            self.ae(code_challenge_for(data.pop('code_verifier')), q['code_challenge'])
            self.ae(
                data,
                {
                    'grant_type': 'authorization_code',
                    'client_id': 'cid',
                    'code': 'the-code',
                    'redirect_uri': q['redirect_uri'],
                    'resource': 'https://api',
                },
            )
            self.ae(self.sign_in(token_response={'scope': 'openid'}).scopes, ('openid',))

            # dynamic registration and signing in again
            t = self.sign_in(callback={'client_id': 'issued'}, client_id='register', registers_client=True)
            self.ae((t.client_id, self.server.requests[-2][1]['client_id']), ('issued', 'issued'))
            self.sign_in(client_id='issued', previous=t)
            self.ae(self.query['id_token_hint'], t.id_token)

        def test_ai_oauth_sign_in_failures(self) -> None:
            self.assertRaises(SignInDenied, self.sign_in, callback={'error': 'access_denied'})
            for callback in ({'error': 'server_error'}, {'iss': 'https://other'}, {'client_id': 'other'}, {'code': ''}):
                with self.subTest(callback=callback), self.assertRaises(OAuthError):
                    self.sign_in(callback=callback)
            with self.assertRaises(OAuthError):
                self.sign_in(client_id='register', registers_client=True)
            self.ae(self.server.requests, [], 'the authorization code must not be used when the callback is invalid')
            bad_claims: tuple[dict[str, object], ...] = (
                {'iss': 'https://other'},
                {'aud': 'other'},
                {'aud': ['cid', 'other']},
                {'azp': 'other'},
                {'exp': time.time() - 2 * CLOCK_SKEW},
                {'exp': None},
                {'nbf': time.time() + 2 * CLOCK_SKEW},
                {'nonce': 'other'},
                {'sub': ''},
            )
            # checked directly rather than by signing in, for speed
            good: dict[str, object] = {'iss': 'https://issuer', 'aud': 'cid', 'sub': 'me', 'exp': time.time() + 60, 'nonce': 'n'}
            with patch('calibre.ai.oauth.verified_claims', side_effect=lambda _token, _keys: claims):
                for claims in (good, good | {'aud': ['cid', 'other'], 'azp': 'cid'}):
                    self.ae(validate_id_token('', (), 'https://issuer', 'cid', 'n'), claims)
                for bad in bad_claims:
                    claims = good | bad
                    with self.subTest(claims=bad), self.assertRaises(InvalidToken):
                        validate_id_token('', (), 'https://issuer', 'cid', 'n')
            self.assertRaises(InvalidToken, self.sign_in, claims={'nonce': 'other'})
            bad_responses: tuple[dict[str, object], ...] = ({'access_token': ''}, {'token_type': 'mac'})
            for response in bad_responses:
                with self.subTest(response=response), self.assertRaises(OAuthError):
                    self.sign_in(token_response=response)
            self.assertRaises(InvalidToken, self.sign_in, token_response={'id_token': ''})
            with self.assertRaises(OAuthError):
                self.sign_in(previous=Tokens(client_id='cid', subject='someone else'))

        def test_ai_oauth_callback_server(self) -> None:
            with SignIn(self.provider, 'cid') as s:
                url = s.server.url
                # requests not from the provider must not affect signing in
                self.ae(self.browse(url.replace('/auth/callback', '/favicon.ico'))[0], 404)
                for q in ('', '?code=x&state=wrong', '?error=access_denied', f'?code=x&state={s.server.state}&state=x', '?state=%FF'):
                    self.ae(self.browse(url + q)[0], 400)
                with self.assertRaises(SignInTimedOut):
                    s.finish(timeout=0)
                # only the first valid response is used and nothing from it is reflected
                self.assertNotIn('first', self.browse(f'{url}?code=first&state={s.server.state}')[1])
                self.browse(f'{url}?code=second&state={s.server.state}')
                assert s.server.params is not None
                self.ae(s.server.params['code'], 'first')
                s.cancel()
                self.assertRaises(SignInCancelled, s.finish)

        def test_ai_oauth_callback_port_is_exclusive(self) -> None:
            # Another program must not be able to receive the callback
            with SignIn(self.provider, 'cid') as s:
                address = s.server.server_address
                for name in ('', 'SO_REUSEADDR', 'SO_REUSEPORT'):
                    if name and not hasattr(socket, name):
                        continue
                    with self.subTest(option=name), socket.socket() as other:
                        if name:
                            other.setsockopt(socket.SOL_SOCKET, getattr(socket, name), 1)
                        self.assertRaises(OSError, other.bind, address)

        def test_ai_oauth_network_security(self) -> None:
            for url in ('http://example.com', 'http://127.0.0.1.example.com/', 'ftp://127.0.0.1', 'file:///etc/passwd'):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    make_request(url)
            self.server.responses['/redirect'] = 302, {}
            with self.assertRaises(ServerError) as cm:
                make_request(self.server.base + '/redirect', {'a': 'b'})
            self.ae(cm.exception.status, 302)
            self.ae([r[0] for r in self.server.requests], ['/redirect'])
            bodies: tuple[tuple[dict[str, object], str, str], ...] = (
                ({'error': 'c', 'error_description': 'd'}, 'c', 'd'),
                ({'error': {'code': 'c', 'message': 'd'}}, 'c', 'd'),
                ({'detail': 'd'}, '', 'd'),
            )
            for body, code, description in bodies:
                e = error_from_response('u', 400, json.dumps(body).encode())
                self.ae((e.code, e.description), (code, description))
            self.ae(error_from_response('u', 502, b'<html>').status, 502)

        def test_ai_oauth_token_store(self) -> None:
            store, provider = self.store, self.provider
            self.assertIsNone(store.load('x'))
            self.assertRaises(SignInRequired, store.access_token, 'x', provider)
            tokens = Tokens('cid', 'me', 'e', ('s',), time.time() + 3600, 'a0', 'r0', 'id')
            store.save('x', tokens)
            store.save('y', replace(tokens, subject='other'))
            self.ae(store.load('x'), tokens)
            if not iswindows:
                self.ae(stat.S_IMODE(os.stat(store.path).st_mode), 0o600)
            self.ae(store.access_token('x', provider), 'a0')
            self.ae(self.server.requests, [])

            # a rejected token is refreshed only once
            self.ae(store.access_token('x', provider, rejected='a0'), 'a1')
            self.ae(store.access_token('x', provider, rejected='a0'), 'a1')
            self.ae(self.server.refresh_count, 1)
            t = store.load('x')
            assert t is not None
            self.ae((t.refresh_token, t.id_token, t.scopes, t.subject), ('r1', 'id', ('s',), 'me'))

            # temporary failures must not lose the tokens
            self.server.responses['/token'] = 503, {'error': 'temporarily_unavailable'}
            self.assertRaises(ServerError, store.access_token, 'x', provider, rejected='a1')
            self.ae(store.load('x'), t)
            del self.server.responses['/token']

            # an unusable refresh token must not be tried repeatedly
            store.save('x', replace(t, refresh_token='stale', expires_at=1))
            for _i in range(2):
                self.assertRaises(SignInRequired, store.access_token, 'x', provider)
            self.ae(len(self.server.requests), 3)
            t = store.load('x')
            assert t is not None
            self.ae((t.client_id, t.id_token, t.access_token, t.refresh_token), ('cid', 'id', '', ''))

            self.assertIsNone(store.sign_out('y', provider))
            self.ae(self.server.requests[-1], ('/revoke', {'token': 'r0', 'token_type_hint': 'refresh_token', 'client_id': 'cid'}))
            self.ae(store.load('y'), Tokens('cid', 'other', 'e'))
            store.save('y', tokens)
            self.server.responses['/revoke'] = 500, {}
            self.assertIsInstance(store.sign_out('y', provider), ServerError)
            self.ae(store.load('y'), Tokens('cid', 'me', 'e'))

            with open(store.path, 'w') as f:
                f.write('{"accounts": [')
            with patch('builtins.print'):
                self.assertIsNone(store.load('x'))

        def test_ai_oauth_concurrent_refresh(self) -> None:
            # Every store opens the lock file separately, which is equivalent
            # to using separate processes
            self.store.save('x', Tokens('cid', 'me', expires_at=1, access_token='a0', refresh_token='r0'))
            with ThreadPoolExecutor(4) as pool:
                ans = list(pool.map(lambda _i: TokenStore(self.store.path).access_token('x', self.provider), range(4)))
            self.ae(ans, ['a1'] * 4)
            self.ae(self.server.refresh_count, 1)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestOAuth)


# }}}
