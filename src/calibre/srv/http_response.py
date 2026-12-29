#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import hashlib
import http.client
import os
import reprlib
import struct
import time
import uuid
from compression import zlib
from functools import wraps
from io import DEFAULT_BUFFER_SIZE, BytesIO
from itertools import chain, repeat, zip_longest
from operator import itemgetter
from typing import IO, TYPE_CHECKING, NamedTuple, cast

from calibre import force_unicode, guess_type
from calibre.constants import __version__
from calibre.srv.errors import HTTPSimpleResponse
from calibre.srv.http_request import DiscardedBody, HTTPRequest, read_headers
from calibre.srv.loop import WRITE
from calibre.srv.utils import (
    HTTP1,
    HTTP11,
    Cookie,
    MultiDict,
    get_translator_for_lang,
    header_as_str,
    http_date,
    parse_q_values,
    socket_errors_socket_closed,
    sort_q_values,
)
from calibre.utils.monotonic import monotonic
from calibre.utils.speedups import ReadOnlyFileBuffer
from polyglot.builtins import error_message, reraise

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from types import TracebackType

    from calibre.srv.http_request import InHeaders, OutputBuffer
    from calibre.srv.loop import ConnectionEvent, ConnectionFactory
    from calibre.srv.opts import Options
    from calibre.srv.utils import TranslatorCache
    from calibre.srv.web_socket import WebSocketHandler
    from calibre_extensions.translator import Translator

    # The (range, multipart header) pairs for a multipart/byteranges response,
    # the last pair has no range and is the closing multipart boundary
    type RangeParts = Iterator[tuple[Range | None, bytes]]

MULTIPART_SEPARATOR = uuid.uuid4().hex
if isinstance(MULTIPART_SEPARATOR, bytes):
    MULTIPART_SEPARATOR = MULTIPART_SEPARATOR.decode('ascii')
COMPRESSIBLE_TYPES = {'application/json', 'application/javascript', 'application/xml', 'application/oebps-package+xml'}


class Range(NamedTuple):
    start: int
    stop: int
    size: int


def file_metadata(fileobj: object) -> os.stat_result | None:
    try:
        fd = fileobj.fileno()  # ty: ignore[missing-attribute]
        return os.fstat(fd)
    except Exception:
        pass


def header_list_to_file(buf: list[str]) -> ReadOnlyFileBuffer:  # {{{
    buf.append('')
    return ReadOnlyFileBuffer(b''.join((x + '\r\n').encode('ascii') for x in buf))


# }}}


def parse_multipart_byterange(buf: IO[bytes], content_type: str) -> list[tuple[int, bytes]]:  # {{{
    sep = (content_type.rsplit('=', 1)[-1]).encode('utf-8')
    ans: list[tuple[int, bytes]] = []

    def parse_part() -> tuple[int, bytes] | None:
        line = buf.readline()
        if not line:
            raise ValueError('Premature end of message')
        if not line.startswith(b'--' + sep):
            raise ValueError(f'Malformed start of multipart message: {reprlib.repr(line)}')
        if line.endswith(b'--'):
            return None
        headers = read_headers(buf.readline)
        cr = header_as_str(headers.get('Content-Range', ''))
        if not cr:
            raise ValueError('Missing Content-Range header in sub-part')
        if not cr.startswith('bytes '):
            raise ValueError('Malformed Content-Range header in sub-part, no prefix')
        try:
            start, stop = (int(x.strip()) for x in cr.partition(' ')[-1].partition('/')[0].partition('-')[::2])
        except Exception:
            raise ValueError('Malformed Content-Range header in sub-part, failed to parse byte range')
        content_length = stop - start + 1
        ret = buf.read(content_length)
        if len(ret) != content_length:
            raise ValueError('Malformed sub-part, length of body not equal to length specified in Content-Range')
        buf.readline()
        return start, ret

    while True:
        data = parse_part()
        if data is None:
            break
        ans.append(data)
    return ans


# }}}


def parse_if_none_match(val: str) -> set[str]:  # {{{
    # RFC 9110 requires weak comparison, so W/"x" matches "x"
    return {x.strip().removeprefix('W/') for x in val.split(',')}


# }}}


def is_compressible_type(content_type: str) -> bool:  # {{{
    ct = content_type.partition(';')[0]
    return not ct or ct.startswith(('text/', 'image/svg')) or ct in COMPRESSIBLE_TYPES


# }}}


def acceptable_encoding(val: str | None, allowed: frozenset[str] = frozenset({'gzip'})) -> str | None:  # {{{
    items = tuple((x.lower(), q) for x, q in parse_q_values(val))
    # A wildcard stands for the encodings that are not listed explicitly
    unlisted = allowed.difference(x for x, q in items)
    for x, q in items:
        if q > 0:
            if x in allowed:
                return x
            if x == '*' and unlisted:
                return min(unlisted)


# }}}


def preferred_lang(val: str | None, get_translator_for_lang: Callable[[str], tuple[bool, str, Translator]]) -> str:  # {{{
    for x in sort_q_values(val):
        x = x.lower()
        found, lang, translator = get_translator_for_lang(x)
        if found:
            return x
    return 'en'


# }}}


MAX_RANGES = 64


def parse_range_int(x: str, content_length: int) -> int | None:
    # RFC 9110 only allows 1*DIGIT, int() is too lenient (signs, underscores,
    # non-ASCII digits)
    if not x or not x.isascii() or not x.isdigit():
        return None
    # Values with more digits than content_length are necessarily beyond the
    # end of the content, so avoid converting them, as int() is slow for long
    # strings and raises ValueError beyond sys.get_int_max_str_digits()
    digits = x.lstrip('0') or '0'
    if len(digits) > len(str(content_length)):
        return content_length
    return int(digits)


def get_ranges(headervalue: str | None, content_length: int) -> list[Range] | None:  # {{{
    """Return a list of ranges from the Range header. If this function returns
    an empty list, it indicates no valid range was found. If it returns None the
    Range header should be ignored and the full content sent."""
    if not headervalue:
        return None

    result = []
    try:
        bytesunit, byteranges = headervalue.split('=', 1)
    except Exception:
        return None
    if bytesunit.strip() != 'bytes':
        return None

    branges = byteranges.split(',')
    if len(branges) > MAX_RANGES:
        # RFC 9110 allows ignoring a Range header with an excessive number of
        # ranges, do so to prevent amplification attacks
        return None

    for brange in branges:
        try:
            start, stop = (x.strip() for x in brange.split('-', 1))
        except ValueError:
            continue
        if start:
            istart = parse_range_int(start, content_length)
            istop = parse_range_int(stop, content_length) if stop else content_length - 1
            if istart is None or istop is None:
                continue
            if istart >= content_length:
                continue
            if istop < istart:
                continue
            istop = min(istop, content_length - 1)
            result.append(Range(istart, istop, istop - istart + 1))
        elif stop:
            # Negative subscript (last N bytes)
            suffix_length = parse_range_int(stop, content_length)
            if not suffix_length or content_length < 1:
                continue
            if suffix_length > content_length:
                result.append(Range(0, content_length - 1, content_length))
            else:
                result.append(Range(content_length - suffix_length, content_length - 1, suffix_length))

    if len(result) > 1:
        # Coalesce overlapping ranges, as allowed by RFC 9110, so that the
        # response cannot be larger than the content plus the multipart
        # overhead.
        ordered = sorted(result, key=itemgetter(0))
        merged = [ordered[0]]
        for r in ordered[1:]:
            prev = merged[-1]
            if r.start <= prev.stop:
                stop = max(prev.stop, r.stop)
                merged[-1] = Range(prev.start, stop, stop - prev.start + 1)
            else:
                merged.append(r)
        if len(merged) < len(result):
            result = merged
    return result


# }}}

# gzip transfer encoding {{{


def gzip_prefix() -> bytes:
    # See http://www.gzip.org/zlib/rfc-gzip.html
    return b''.join((
        b'\x1f\x8b',  # ID1 and ID2: gzip marker
        b'\x08',  # CM: compression method
        b'\x00',  # FLG: none set
        # MTIME: 4 bytes, set to zero so as not to leak timezone information
        b'\0\0\0\0',
        b'\x02',  # XFL: max compression, slowest algo
        b'\xff',  # OS: unknown
    ))


def compress_readable_output(src_file: OutputBuffer, compress_level: int = 6) -> Iterator[bytes]:
    crc = zlib.crc32(b'')
    size = 0
    zobj = zlib.compressobj(compress_level, zlib.DEFLATED, -zlib.MAX_WBITS, zlib.DEF_MEM_LEVEL, zlib.Z_DEFAULT_STRATEGY)
    prefix_written = False
    while True:
        data = src_file.read(DEFAULT_BUFFER_SIZE)
        if not data:
            break
        size += len(data)
        crc = zlib.crc32(data, crc)
        data = zobj.compress(data)
        if not prefix_written:
            prefix_written = True
            data = gzip_prefix() + data
        yield data
    yield zobj.flush() + struct.pack(b'<L', crc & 0xFFFFFFFF) + struct.pack(b'<L', size)


# }}}


def get_range_parts(ranges: Iterable[Range], content_type: str | None, content_length: int) -> list[bytes]:  # {{{

    def part(r: Range) -> bytes:
        ans = [f'--{MULTIPART_SEPARATOR}', f'Content-Range: bytes {int(r.start)}-{int(r.stop)}/{content_length}']
        if content_type:
            ans.append(f'Content-Type: {content_type}')
        ans.append('')
        return ('\r\n'.join(ans)).encode('ascii')

    return list(map(part, ranges)) + [(f'--{MULTIPART_SEPARATOR}--').encode('ascii')]


# }}}


class ETaggedFile:  # {{{
    def __init__(self, output: IO[bytes], etag: str) -> None:
        self.output, self.etag = output, etag

    def fileno(self) -> int:
        return self.output.fileno()


# }}}


class RequestData:  # {{{
    # Set by Router.read_cookies()
    cookies: dict[str, str] = {}
    # Set by AuthController for authenticated requests
    username: str | None = None
    needs_db_write: bool = False
    # True if the request had a body that was not stored, see Router.accepts_body()
    body_discarded: bool = False

    method: str
    # The URL path, split into unquoted components
    path: tuple[str, ...]
    query: MultiDict[str]
    inheaders: InHeaders
    request_body_file: IO[bytes]
    outheaders: MultiDict[str]
    response_protocol: str
    static_cache: dict[str, StaticOutput]
    translator_cache: TranslatorCache

    def __init__(
        self,
        method: str,
        path: tuple[str, ...],
        query: MultiDict[str],
        inheaders: InHeaders,
        request_body_file: IO[bytes],
        outheaders: MultiDict[str],
        response_protocol: str,
        static_cache: dict[str, StaticOutput],
        opts: Options,
        remote_addr: str | None,
        remote_port: int | None,
        is_trusted_ip: bool,
        translator_cache: TranslatorCache,
        tdir: str,
        forwarded_for: str | bytes | None,
        request_original_uri: bytes | None = None,
    ) -> None:

        (
            self.method,
            self.path,
            self.query,
            self.inheaders,
            self.request_body_file,
            self.outheaders,
            self.response_protocol,
            self.static_cache,
            self.translator_cache,
        ) = (
            method,
            path,
            query,
            inheaders,
            request_body_file,
            outheaders,
            response_protocol,
            static_cache,
            translator_cache,
        )

        self.remote_addr, self.remote_port, self.is_trusted_ip = remote_addr, remote_port, is_trusted_ip
        self.forwarded_for = forwarded_for
        self.request_original_uri = request_original_uri
        self.opts = opts
        self.status_code = http.client.OK
        self.outcookie = Cookie()
        self.lang_code: str | None = None
        self.gettext_func: Callable[[str], str] = lambda text: text
        self.ngettext_func: Callable[[str, str, int], str] = lambda s, p, n: s if n == 1 else p
        self.set_translator(self.get_preferred_language())
        self.tdir = tdir

    def generate_static_output(self, name: str, generator: Callable[[], str | bytes], content_type: str = 'text/html; charset=UTF-8') -> StaticOutput:
        ans = self.static_cache.get(name)
        if ans is None:
            ans = self.static_cache[name] = StaticOutput(generator())
        ct = self.outheaders.get('Content-Type')
        if not ct:
            self.outheaders.set('Content-Type', content_type, replace_all=True)
        return ans

    def filesystem_file_with_custom_etag(self, output: IO[bytes], *etag_parts: object) -> ETaggedFile:
        etag = hashlib.sha1()
        for i in etag_parts:
            etag.update(str(i).encode('utf-8'))
        return ETaggedFile(output, etag.hexdigest())

    def filesystem_file_with_constant_etag(self, output: IO[bytes], etag_as_hexencoded_string: str) -> ETaggedFile:
        return ETaggedFile(output, etag_as_hexencoded_string)

    def etagged_dynamic_response(self, etag: str, func: Callable[[], str | bytes], content_type: str = 'text/html; charset=UTF-8') -> ETaggedDynamicOutput:
        "A response that is generated only if the etag does not match"
        ct = self.outheaders.get('Content-Type')
        if not ct:
            self.outheaders.set('Content-Type', content_type, replace_all=True)
        if not etag.endswith('"'):
            etag = f'"{etag}"'
        return ETaggedDynamicOutput(func, etag)

    def read(self, size: int = -1) -> bytes:
        return self.request_body_file.read(size)

    def peek(self, size: int = -1) -> bytes:
        pos = self.request_body_file.tell()
        try:
            return self.read(size)
        finally:
            self.request_body_file.seek(pos)

    def get_translator(self, bcp_47_code: str) -> tuple[bool, str, Translator]:
        return get_translator_for_lang(self.translator_cache, bcp_47_code)

    def get_preferred_language(self) -> str:
        return preferred_lang(header_as_str(self.inheaders.get('Accept-Language', '')), self.get_translator)

    def _(self, text: str) -> str:
        return self.gettext_func(text)

    def ngettext(self, singular: str, plural: str, n: int) -> str:
        return self.ngettext_func(singular, plural, n)

    def set_translator(self, lang_code: str) -> None:
        if lang_code != self.lang_code:
            found, lang, t = self.get_translator(lang_code)
            self.lang_code = lang
            self.gettext_func = t.gettext
            self.ngettext_func = t.ngettext


# }}}


class ReadableOutput:
    name: str | bytes | int | None = None
    ranges: Range | RangeParts | None = None

    def __init__(self, output: OutputBuffer, etag: str | None = None, content_length: int | None = None) -> None:
        self.src_file = output
        if content_length is None:
            self.src_file.seek(0, os.SEEK_END)
            self.content_length = self.src_file.tell()
        else:
            self.content_length = content_length
        self.etag = etag
        self.accept_ranges = True
        self.use_sendfile = False
        self.src_file.seek(0)


def filesystem_file_output(output: IO[bytes] | ETaggedFile, outheaders: MultiDict[str], stat_result: os.stat_result) -> ReadableOutput:
    etag = getattr(output, 'etag', None)
    if etag is None:
        oname = output.name or ''  # ty: ignore[missing-union-attribute]
        if not isinstance(oname, (str, bytes)):
            oname = str(oname)
        etag = hashlib.sha1((str(stat_result.st_mtime) + force_unicode(oname)).encode('utf-8')).hexdigest()
    else:
        output = output.output  # ty: ignore[missing-union-attribute]
    etag = f'"{etag}"'
    self = ReadableOutput(output, etag=etag, content_length=stat_result.st_size)  # ty: ignore[invalid-argument-type]
    self.name = output.name  # ty: ignore[missing-union-attribute]
    self.use_sendfile = True
    return self


def dynamic_output(output: str | bytes, outheaders: MultiDict[str], etag: str | None = None) -> ReadableOutput:
    if isinstance(output, bytes):
        data = output
    else:
        data = output.encode('utf-8')
        ct = outheaders.get('Content-Type')
        if not ct:
            outheaders.set('Content-Type', 'text/plain; charset=UTF-8', replace_all=True)
    ans = ReadableOutput(ReadOnlyFileBuffer(data), etag=etag)
    ans.accept_ranges = False
    return ans


class ETaggedDynamicOutput:
    def __init__(self, func: Callable[[], str | bytes], etag: str) -> None:
        self.func, self.etag = func, etag

    def __call__(self) -> str | bytes:
        return self.func()


class GeneratedOutput:
    ranges: Range | RangeParts | None = None

    def __init__(self, output: Iterable[str | bytes], etag: str | None = None) -> None:
        self.output = output
        self.content_length: int | None = None
        self.etag = etag
        self.accept_ranges = False


class StaticOutput:
    def __init__(self, data: str | bytes) -> None:
        if isinstance(data, str):
            data = data.encode('utf-8')
        self.data = data
        self.etag = f'"{hashlib.sha1(data).hexdigest()}"'
        self.content_length = len(data)


class HTTPConnection(HTTPRequest):
    use_sendfile = False
    # Decides, from the headers alone, whether the body of a request is to be stored
    body_filter: Callable[[RequestData], bool] | None = None

    def write(self, buf: OutputBuffer, end: int | None = None) -> bool:
        pos = buf.tell()
        if end is None:
            buf.seek(0, os.SEEK_END)
            end = buf.tell()
            buf.seek(pos)
        limit = end - pos
        if limit <= 0:
            return True
        if self.use_sendfile and not isinstance(buf, (BytesIO, ReadOnlyFileBuffer)):
            limit = min(limit, 2**30)
            try:
                sent = os.sendfile(self.socket.fileno(), buf.fileno(), pos, limit)
            except OSError as e:
                if e.errno in socket_errors_socket_closed:
                    self.ready = self.use_sendfile = False
                    return False
                if e.errno in (errno.EAGAIN, errno.EINTR):
                    return False
                raise
            finally:
                self.last_activity = monotonic()
            if sent == 0:
                # Something bad happened, was the file modified on disk by
                # another process?
                self.use_sendfile = self.ready = False
                raise OSError('sendfile() failed to write any bytes to the socket')
        else:
            data = buf.read(min(limit, self.send_bufsize))
            sent = self.send(data)
        buf.seek(pos + sent)
        return buf.tell() >= end

    def simple_response(self, status_code: int, msg: str = '', close_after_response: bool = True, extra_headers: dict[str, str] | None = None) -> None:
        if self.response_protocol is HTTP1:
            # HTTP/1.0 has no 413/414/303 codes
            status_code = {
                http.client.REQUEST_ENTITY_TOO_LARGE: http.client.BAD_REQUEST,
                http.client.REQUEST_URI_TOO_LONG: http.client.BAD_REQUEST,
                http.client.SEE_OTHER: http.client.FOUND,
            }.get(status_code, status_code)

        self.close_after_response = close_after_response
        body = msg.encode('utf-8')
        ct = 'http' if self.method == 'TRACE' else 'plain'
        buf = [
            f'{self.response_protocol} {status_code} {http.client.responses[status_code]}',
            f'Content-Length: {len(body)}',
            f'Content-Type: text/{ct}; charset=UTF-8',
            'Date: ' + http_date(),
        ]
        if self.close_after_response and self.response_protocol is HTTP11:
            buf.append('Connection: close')
        if extra_headers is not None:
            for h, v in extra_headers.items():
                buf.append(f'{h}: {v}')
        buf.append('')
        buf = [(x + '\r\n').encode('ascii') for x in buf]
        if self.method != 'HEAD':
            buf.append(body)
        response_data = b''.join(buf)
        self.log_access(status_code=status_code, response_size=len(response_data))
        self.response_ready(ReadOnlyFileBuffer(response_data))

    def prepare_response(self, inheaders: InHeaders, request_body_file: IO[bytes]) -> None:
        if self.method == 'TRACE':
            msg = cast('str', force_unicode(self.request_line, 'utf-8')) + '\n' + inheaders.pretty()
            return self.simple_response(http.client.OK, msg, close_after_response=False)
        body_discarded = isinstance(request_body_file, DiscardedBody)
        if body_discarded:
            request_body_file = BytesIO()
        request_body_file.seek(0)
        data = self.create_request_data(inheaders, request_body_file)
        data.body_discarded = body_discarded
        self.queue_job(self.run_request_handler, data)

    def create_request_data(self, inheaders: InHeaders, request_body_file: IO[bytes]) -> RequestData:
        outheaders: MultiDict[str] = MultiDict()
        # These are set by parse_request_line() and create_http_handler()
        return RequestData(
            cast('str', self.method),
            cast('tuple[str, ...]', self.path),
            cast('MultiDict[str]', self.query),
            inheaders,
            request_body_file,
            outheaders,
            self.response_protocol,
            cast('dict[str, StaticOutput]', self.static_cache),
            self.opts,
            self.remote_addr,
            self.remote_port,
            self.is_trusted_ip,
            cast('TranslatorCache', self.translator_cache),
            self.tdir,
            self.forwarded_for,
            self.request_original_uri,
        )

    def should_store_body(self, inheaders: InHeaders) -> bool:
        if self.body_filter is None:
            return True
        try:
            return self.body_filter(self.create_request_data(inheaders, BytesIO()))
        except Exception:
            self.log.exception('Failed to check if the request body should be stored')
            return False

    def run_request_handler(self, data: RequestData) -> tuple[RequestData, object]:
        assert self.request_handler is not None
        result = self.request_handler(data)
        return data, result

    def send_range_not_satisfiable(self, content_length: int) -> None:
        buf = [
            f'{self.response_protocol} {http.client.REQUESTED_RANGE_NOT_SATISFIABLE} {http.client.responses[http.client.REQUESTED_RANGE_NOT_SATISFIABLE]}',
            'Date: ' + http_date(),
            'Content-Length: 0',
            f'Content-Range: bytes */{content_length}',
        ]
        response_data = header_list_to_file(buf)
        self.log_access(status_code=http.client.REQUESTED_RANGE_NOT_SATISFIABLE, response_size=response_data.sz)
        self.response_ready(response_data)

    def send_not_modified(self, outheaders: MultiDict[str], etag: str | None = None) -> None:
        buf = [
            f'{self.response_protocol} {http.client.NOT_MODIFIED} {http.client.responses[http.client.NOT_MODIFIED]}',
            'Content-Length: 0',
            'Date: ' + http_date(),
        ]
        if etag is not None:
            buf.append('ETag: ' + etag)
        # RFC 9110 requires the headers that affect caching to be the same as for a 200
        for header in ('Cache-Control', 'Content-Location', 'Expires', 'Vary'):
            buf.extend(f'{header}: {value}' for value in outheaders.get(header, all=True))
        response_data = header_list_to_file(buf)
        self.log_access(status_code=http.client.NOT_MODIFIED, response_size=response_data.sz)
        self.response_ready(response_data)

    def report_busy(self) -> None:
        self.simple_response(http.client.SERVICE_UNAVAILABLE)

    def job_done(self, ok: bool, result: object) -> None:
        if not ok:
            etype, e, tb = cast('tuple[type[BaseException], BaseException, TracebackType]', result)
            if isinstance(e, HTTPSimpleResponse):
                eh = {}
                if e.location:
                    eh['Location'] = e.location
                if e.authenticate:
                    eh['WWW-Authenticate'] = e.authenticate
                if e.log:
                    self.log.warn(e.log)
                return self.simple_response(e.http_code, msg=error_message(e) or '', close_after_response=e.close_connection, extra_headers=eh)
            reraise(etype, e, tb)

        data, output = cast('tuple[RequestData, object]', result)
        output = self.finalize_output(output, data, self.response_protocol is HTTP1)
        if output is None:
            return
        outheaders = data.outheaders

        outheaders.set('Date', http_date(), replace_all=True)
        outheaders.set('Server', f'calibre {__version__}', replace_all=True)
        keep_alive = not self.close_after_response and self.opts.timeout > 0
        if keep_alive:
            outheaders.set('Keep-Alive', f'timeout={int(self.opts.timeout)}')
        if 'Connection' not in outheaders:
            if self.response_protocol is HTTP11:
                if self.close_after_response:
                    outheaders.set('Connection', 'close')
            elif not self.close_after_response:
                outheaders.set('Connection', 'Keep-Alive')

        ct = outheaders.get('Content-Type', '')
        if ct.startswith('text/') and 'charset=' not in ct:
            outheaders.set('Content-Type', ct + '; charset=UTF-8', replace_all=True)

        buf = [HTTP11 + f' {data.status_code} ' + http.client.responses[data.status_code]]
        for header, value in sorted(outheaders.items(), key=itemgetter(0)):
            buf.append(f'{header}: {value}')
        for morsel in data.outcookie.values():
            morsel['version'] = '1'
            x = morsel.output()
            if isinstance(x, bytes):
                x = x.decode('ascii')
            buf.append(x)
        buf.append('')
        response_data = ReadOnlyFileBuffer(b''.join((x + '\r\n').encode('ascii') for x in buf))
        if self.access_log is not None:
            sz = outheaders.get('Content-Length')
            if sz is not None:
                sz = int(sz) + response_data.sz
            self.log_access(status_code=data.status_code, response_size=sz, username=data.username)
        self.response_ready(response_data, output=output)

    def log_access(self, status_code: int, response_size: int | None = None, username: str | None = None) -> None:
        if self.access_log is None:
            return
        if not self.opts.log_not_found and status_code == http.client.NOT_FOUND:
            return
        ff = self.forwarded_for
        if ff:
            ff = f'[{ff}] '
        try:
            ts = time.strftime('%d/%b/%Y:%H:%M:%S %z')
        except Exception:
            ts = 'strftime() failed'
        line = '{} port-{} {}{} {} "{}" {} {}'.format(
            self.remote_addr,
            self.remote_port,
            ff or '',
            username or '-',
            ts,
            force_unicode(self.request_line or '', 'utf-8'),
            status_code,
            ('-' if response_size is None else response_size),
        )
        self.access_log(line)

    def response_ready(self, header_file: ReadOnlyFileBuffer, output: ReadableOutput | GeneratedOutput | None = None) -> None:
        self.response_started = True
        self.optimize_for_sending_packet()
        self.use_sendfile = False
        self.set_state(WRITE, self.write_response_headers, header_file, output)

    def write_response_headers(self, buf: ReadOnlyFileBuffer, output: ReadableOutput | GeneratedOutput | None, event: ConnectionEvent) -> None:
        if self.write(buf):
            self.write_response_body(output)

    def write_response_body(self, output: ReadableOutput | GeneratedOutput | None) -> None:
        if output is None or self.method == 'HEAD':
            self.reset_state()
            return
        if isinstance(output, ReadableOutput):
            self.use_sendfile = output.use_sendfile and self.opts.use_sendfile and hasattr(os, 'sendfile') and self.ssl_context is None
            # sendfile() does not work with SSL sockets since encryption has to
            # be done in userspace
            if output.ranges is not None:
                if isinstance(output.ranges, Range):
                    r = output.ranges
                    output.src_file.seek(r.start)
                    self.set_state(WRITE, self.write_buf, output.src_file, end=r.stop + 1)
                else:
                    self.set_state(WRITE, self.write_ranges, output.src_file, output.ranges, first=True)
            else:
                self.set_state(WRITE, self.write_buf, output.src_file)
        elif isinstance(output, GeneratedOutput):
            self.set_state(WRITE, self.write_iter, chain(output.output, repeat(None, 1)))
        else:
            raise TypeError(f'Unknown output type: {output!r}')

    def write_buf(self, buf: OutputBuffer, event: ConnectionEvent, end: int | None = None) -> None:
        if self.write(buf, end=end):
            self.reset_state()

    def write_ranges(self, buf: OutputBuffer, ranges: RangeParts, event: ConnectionEvent, first: bool = False) -> None:
        r, range_part = next(ranges)
        if r is None:
            # EOF range part
            self.set_state(WRITE, self.write_buf, ReadOnlyFileBuffer(b'\r\n' + range_part))
        else:
            buf.seek(r.start)
            self.set_state(
                WRITE,
                self.write_range_part,
                ReadOnlyFileBuffer((b'' if first else b'\r\n') + range_part + b'\r\n'),
                buf,
                r.stop + 1,
                ranges,
            )

    def write_range_part(self, part_buf: ReadOnlyFileBuffer, buf: OutputBuffer, end: int, ranges: RangeParts, event: ConnectionEvent) -> None:
        if self.write(part_buf):
            self.set_state(WRITE, self.write_range, buf, end, ranges)

    def write_range(self, buf: OutputBuffer, end: int, ranges: RangeParts, event: ConnectionEvent) -> None:
        if self.write(buf, end=end):
            self.set_state(WRITE, self.write_ranges, buf, ranges)

    def write_iter(self, output: Iterator[str | bytes | None], event: ConnectionEvent) -> None:
        chunk = next(output)
        if chunk is None:
            self.set_state(WRITE, self.write_chunk, ReadOnlyFileBuffer(b'0\r\n\r\n'), output, last=True)
        elif chunk:
            if not isinstance(chunk, bytes):
                chunk = chunk.encode('utf-8')
            chunk = (f'{len(chunk):X}\r\n').encode('ascii') + chunk + b'\r\n'
            self.set_state(WRITE, self.write_chunk, ReadOnlyFileBuffer(chunk), output)
        else:
            # Empty chunk, ignore it
            self.write_iter(output, event)

    def write_chunk(self, buf: ReadOnlyFileBuffer, output: Iterator[str | bytes | None], event: ConnectionEvent, last: bool = False) -> None:
        if self.write(buf):
            if last:
                self.reset_state()
            else:
                self.set_state(WRITE, self.write_iter, output)

    def reset_state(self) -> None:
        ready = not self.close_after_response
        self.end_send_optimization()
        self.connection_ready()
        self.ready = ready

    def report_unhandled_exception(self, e: BaseException, formatted_traceback: str) -> None:
        self.simple_response(http.client.INTERNAL_SERVER_ERROR)

    def finalize_output(self, output: object, request: RequestData, is_http1: bool) -> ReadableOutput | GeneratedOutput | None:
        none_match = parse_if_none_match(header_as_str(request.inheaders.get('If-None-Match', '')))
        if isinstance(output, ETaggedDynamicOutput):
            matched = '*' in none_match or (output.etag and output.etag in none_match)
            if matched:
                if self.method in ('GET', 'HEAD'):
                    # Whether the response would be compressed is not known
                    # without generating it, so use the form of the ETag the client has
                    etag = output.etag
                    if f'W/{etag}' in header_as_str(request.inheaders.get('If-None-Match', '')):
                        etag = f'W/{etag}'
                    # For the same reason, send Vary even though the response
                    # may be too small to be compressed, which is harmless
                    if self.opts.compress_min_size > -1 and is_compressible_type(request.outheaders.get('Content-Type', '')):
                        request.outheaders['Vary'] = 'Accept-Encoding'
                    self.send_not_modified(request.outheaders, etag)
                else:
                    self.simple_response(http.client.PRECONDITION_FAILED)
                return

        opts = self.opts
        outheaders = request.outheaders
        stat_result = file_metadata(output)
        if stat_result is not None:
            output = filesystem_file_output(output, outheaders, stat_result)  # ty: ignore[invalid-argument-type]
            if 'Content-Type' not in outheaders:
                output_name = output.name
                if not isinstance(output_name, (str, bytes)):
                    output_name = str(output_name)
                mt = guess_type(output_name)[0]
                if mt:
                    if mt in {'text/plain', 'text/html', 'application/javascript', 'text/css'}:
                        mt += '; charset=UTF-8'
                    outheaders['Content-Type'] = mt
                else:
                    outheaders['Content-Type'] = 'application/octet-stream'
        elif isinstance(output, (str, bytes)):
            output = dynamic_output(output, outheaders)
        elif hasattr(output, 'read'):
            output = ReadableOutput(output)  # ty: ignore[invalid-argument-type]
        elif isinstance(output, StaticOutput):
            output = ReadableOutput(ReadOnlyFileBuffer(output.data), etag=output.etag, content_length=output.content_length)
        elif isinstance(output, ETaggedDynamicOutput):
            output = dynamic_output(output(), outheaders, etag=output.etag)
        else:
            output = GeneratedOutput(output)  # ty: ignore[invalid-argument-type]
        # Whether the response is compressed for clients that accept it
        negotiable = (
            is_compressible_type(outheaders.get('Content-Type', ''))
            and request.status_code == http.client.OK
            # Only output of known length is compressed, generated output is sent as is
            and (opts.compress_min_size > -1 and output.content_length is not None and output.content_length >= opts.compress_min_size)
        )
        if negotiable:
            # Caches must not use one form of the response for all clients
            outheaders['Vary'] = 'Accept-Encoding'
        compressible = negotiable and acceptable_encoding(header_as_str(request.inheaders.get('Accept-Encoding', ''))) and not is_http1
        accept_ranges = not compressible and output.accept_ranges and request.status_code == http.client.OK and not is_http1
        # output.accept_ranges is True only for ReadableOutput, which always has a content_length
        content_length = output.content_length
        range_header = request.inheaders.get('Range')
        ranges = (
            # A Range header that is not valid UTF-8 is ignored
            get_ranges(range_header if isinstance(range_header, str) else None, content_length)
            if output.accept_ranges and content_length is not None and self.method in ('GET', 'HEAD')
            else None
        )
        if_range = (request.inheaders.get('If-Range') or '').strip()
        if if_range and if_range != output.etag:
            ranges = None
        if ranges is not None and not ranges:
            assert content_length is not None  # ranges are only computed when it is not None
            return self.send_range_not_satisfiable(content_length)
        if ranges:
            compressible = False  # ranges are of the uncompressed data

        # The compressed and uncompressed forms of a response differ byte for
        # byte, so they cannot share a strong ETag
        response_etag = f'W/{output.etag}' if output.etag and compressible else output.etag

        for header in ('Accept-Ranges', 'Content-Encoding', 'Transfer-Encoding', 'ETag', 'Content-Length'):
            outheaders.pop(header, all=True)

        matched = '*' in none_match or (output.etag and output.etag in none_match)
        if matched:
            if self.method in ('GET', 'HEAD'):
                self.send_not_modified(request.outheaders, response_etag)
            else:
                self.simple_response(http.client.PRECONDITION_FAILED)
            return

        output.ranges = None

        if response_etag and self.method in ('GET', 'HEAD'):
            outheaders.set('ETag', response_etag, replace_all=True)
        if accept_ranges:
            outheaders.set('Accept-Ranges', 'bytes', replace_all=True)
        if compressible:
            outheaders.set('Content-Encoding', 'gzip', replace_all=True)
            if getattr(output, 'content_length', None):
                outheaders.set('Calibre-Uncompressed-Length', f'{output.content_length}')
            assert isinstance(output, ReadableOutput)
            output = GeneratedOutput(compress_readable_output(output.src_file), etag=output.etag)
        if output.content_length is not None and not compressible and not ranges:
            outheaders.set('Content-Length', f'{output.content_length}', replace_all=True)

        if compressible or output.content_length is None:
            outheaders.set('Transfer-Encoding', 'chunked', replace_all=True)

        if ranges:
            assert content_length is not None  # ranges are only computed when it is not None
            if len(ranges) == 1:
                r = ranges[0]
                outheaders.set('Content-Length', f'{r.size}', replace_all=True)
                outheaders.set('Content-Range', f'bytes {int(r.start)}-{int(r.stop)}/{output.content_length}', replace_all=True)
                output.ranges = r
            else:
                range_parts = get_range_parts(ranges, outheaders.get('Content-Type'), content_length)
                size = sum(map(len, range_parts)) + sum(r.size + 4 for r in ranges)
                outheaders.set('Content-Length', f'{size}', replace_all=True)
                outheaders.set('Content-Type', 'multipart/byteranges; boundary=' + MULTIPART_SEPARATOR, replace_all=True)
                output.ranges = zip_longest(ranges, range_parts)
            request.status_code = http.client.PARTIAL_CONTENT
        return output


def create_http_handler(
    handler: Callable[[RequestData], object] | None = None,
    websocket_handler: WebSocketHandler | None = None,
    body_filter: Callable[[RequestData], bool] | None = None,
) -> ConnectionFactory:
    from calibre.srv.web_socket import WebSocketConnection

    static_cache: dict[str, StaticOutput] = {}
    translator_cache: TranslatorCache = {}
    if handler is None:

        def dummy_http_handler(data: RequestData) -> str:
            return 'Hello'

        handler = dummy_http_handler

    @wraps(handler)
    def wrapper(*args: object, **kwargs: object) -> WebSocketConnection:
        ans = WebSocketConnection(*args, **kwargs)
        ans.request_handler = handler
        ans.body_filter = body_filter
        ans.websocket_handler = websocket_handler
        ans.static_cache = static_cache
        ans.translator_cache = translator_cache
        return ans

    return wrapper
