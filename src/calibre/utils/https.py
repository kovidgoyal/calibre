#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
import os
import ssl
import sys
import traceback
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload
from urllib.parse import urlsplit

from calibre import get_proxies
from calibre.constants import iswindows
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    from collections.abc import Mapping


class HTTPError(ValueError):
    def __init__(self, url: str, code: int) -> None:
        msg = f'{url} returned an unsupported http response code: {code} ({http.client.responses.get(code, None)})'
        ValueError.__init__(self, msg)
        self.code = code
        self.url = url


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


class HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # ruff: ignore[any-type]
        cafile = kwargs.pop('cert_file', None)
        capath = kwargs.pop('cadir', None)
        if cafile is None and capath is None:
            kwargs['context'] = ssl._create_unverified_context()  # ruff: ignore[suspicious-unverified-context-usage]
        elif capath:  # prefer capath as it performs better
            kwargs['context'] = ssl.create_default_context(capath=capath)
        else:
            kwargs['context'] = ssl.create_default_context(cafile=cafile)
        if kwargs.pop('disable_x509_strict_checking', False):
            # python 3.13 forces VERIFY_X509_STRICT which breaks with the
            # private certificate used for downloads from code.calibre-ebook.com
            kwargs['context'].verify_flags &= ~ssl.VERIFY_X509_STRICT
        else:
            kwargs['context'].verify_flags |= ssl.VERIFY_X509_STRICT
        http.client.HTTPSConnection.__init__(self, *args, **kwargs)


@overload
def get_https_resource_securely(
    url: str,
    cacerts: str | None = ...,
    timeout: float = ...,
    max_redirects: int = ...,
    ssl_version: int | None = ...,
    headers: Mapping[str, str] | None = ...,
    get_response: Literal[False] = ...,
    cadir: str = ...,
) -> bytes: ...


@overload
def get_https_resource_securely(
    url: str,
    cacerts: str | None = ...,
    timeout: float = ...,
    max_redirects: int = ...,
    ssl_version: int | None = ...,
    headers: Mapping[str, str] | None = ...,
    *,
    get_response: Literal[True],
    cadir: str = ...,
) -> http.client.HTTPResponse: ...


@overload
def get_https_resource_securely(
    url: str,
    cacerts: str | None = ...,
    timeout: float = ...,
    max_redirects: int = ...,
    ssl_version: int | None = ...,
    headers: Mapping[str, str] | None = ...,
    get_response: bool = ...,
    cadir: str = ...,
) -> bytes | http.client.HTTPResponse: ...


def get_https_resource_securely(
    url: str,
    cacerts: str | None = 'calibre-ebook-root-CA.crt',
    timeout: float = 60,
    max_redirects: int = 5,
    ssl_version: int | None = None,
    headers: Mapping[str, str] | None = None,
    get_response: bool = False,
    cadir: str = '',
) -> bytes | http.client.HTTPResponse:
    """
    Download the resource pointed to by url using https securely (verify server
    certificate).  Ensures that redirects, if any, are also downloaded
    securely. Needs a CA certificates bundle (in PEM format) to verify the
    server's certificates.

    You can pass cacerts=None to verify the server certificate against the public
    certificate authorities instead of the private calibre one.
    """
    disable_x509_strict_checking = cacerts == 'calibre-ebook-root-CA.crt'
    cert_file = None
    if cacerts is not None:
        cert_file = P(cacerts, allow_user_override=False)
    p = urlsplit(url)
    if p.scheme != 'https':
        raise ValueError(f'URL {url} scheme must be https, not {p.scheme!r}')

    hostname, port = p.hostname, p.port
    proxies = get_proxies()
    has_proxy = False
    for q in ('https', 'http'):
        if q in proxies:
            try:
                h, po = proxies[q].rpartition(':')[::2]
                po = int(po)
                if h:
                    hostname, port, has_proxy = h, po, True
                    break
            except Exception:
                # Invalid proxy, ignore
                pass

    c = HTTPSConnection(
        hostname,
        port,
        cert_file=cert_file,
        timeout=timeout,
        disable_x509_strict_checking=disable_x509_strict_checking,
        cadir=cadir,
    )
    if has_proxy:
        c.set_tunnel(p.hostname, p.port)  # ty: ignore[invalid-argument-type]

    with closing(c):
        c.connect()  # This is needed for proxy connections
        path = p.path or '/'
        if p.query:
            path += '?' + p.query
        c.request('GET', path, headers=headers or {})
        response = c.getresponse()
        if response.status in (http.client.MOVED_PERMANENTLY, http.client.FOUND, http.client.SEE_OTHER):
            if max_redirects <= 0:
                raise ValueError('Too many redirects, giving up')
            newurl = response.getheader('Location', None)
            if newurl is None:
                raise ValueError(f'{url} returned a redirect response with no Location header')
            return get_https_resource_securely(newurl, cacerts=cacerts, timeout=timeout, max_redirects=max_redirects - 1, get_response=get_response)
        if response.status != http.client.OK:
            raise HTTPError(url, response.status)
        if get_response:
            return response
        return response.read()


if __name__ == '__main__':
    print(get_https_resource_securely('https://code.calibre-ebook.com/latest'))
