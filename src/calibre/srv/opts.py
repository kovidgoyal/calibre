#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import numbers
import os
from collections import OrderedDict
from functools import partial
from itertools import zip_longest
from operator import attrgetter
from typing import TYPE_CHECKING, NamedTuple, cast

from calibre.constants import config_dir
from calibre.utils.localization import _
from calibre.utils.lock import ExclusiveFile

# The addresses of a reverse proxy running on the same computer as the server
DEFAULT_TRUSTED_PROXIES = '127.0.0.1,::1'

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from optparse import Option as OptparseOption
    from typing import Self, TypedDict, Unpack

    from calibre.utils.config import OptionParser

    class OptionsKwargs(TypedDict, total=False):
        # Must be kept in sync with the annotations in the Options class
        ssl_certfile: str | None
        ssl_keyfile: str | None
        timeout: float
        ajax_timeout: float
        shutdown_timeout: float
        allow_socket_preallocation: bool
        max_header_line_size: float
        max_request_body_size: float
        compress_min_size: int
        worker_count: int
        max_jobs: int
        max_job_time: int
        port: int
        url_prefix: str | None
        num_per_page: int
        use_bonjour: bool
        max_opds_items: int
        max_opds_ungrouped_items: int
        listen_on: str | None
        fallback_to_detected_interface: bool
        use_sendfile: bool
        max_log_size: int
        log_not_found: bool
        auth: bool
        remote_user_behind_reverse_proxy: bool
        trusted_proxies: str | None
        local_write: bool
        trusted_ips: str | None
        userdb: str | None
        auth_mode: str
        ban_for: int
        ban_after: int
        ignored_fields: str | None
        displayed_fields: str | None
        book_list_mode: str


class Option(NamedTuple):
    name: str
    default: str | int | float | bool | None
    longdoc: str | None
    shortdoc: str
    choices: list[str] | None


class Choices(frozenset):
    default: str

    def __new__(cls, *args: str) -> Self:
        self = super().__new__(cls, args)
        self.default = args[0]
        return self


raw_options = (
    _('Path to the SSL certificate file'),
    'ssl_certfile',
    None,
    None,
    _('Path to the SSL private key file'),
    'ssl_keyfile',
    None,
    None,
    _('Time (in seconds) after which an idle connection is closed'),
    'timeout',
    120.0,
    None,
    _('Time (in seconds) to wait for a response from the server when making queries'),
    'ajax_timeout',
    300.0,
    None,
    _('Total time in seconds to wait for clean shutdown'),
    'shutdown_timeout',
    5.0,
    None,
    _('Socket pre-allocation, for example, with systemd socket activation'),
    'allow_socket_preallocation',
    True,
    None,
    _('Max. size of single HTTP header (in KB)'),
    'max_header_line_size',
    8.0,
    None,
    _('Max. allowed size for files uploaded to the server (in MB)'),
    'max_request_body_size',
    500.0,
    None,
    _('Minimum size for which responses use data compression (in bytes)'),
    'compress_min_size',
    1024,
    None,
    _('Number of worker threads used to process requests'),
    'worker_count',
    10,
    None,
    _('Maximum number of worker processes'),
    'max_jobs',
    0,
    _(
        'Worker processes are launched as needed and used for large jobs such as preparing'
        ' a book for viewing, adding books, converting, etc. Normally, the max.'
        ' number of such processes is based on the number of CPU cores. You can'
        ' control it by this setting.'
    ),
    _('Maximum time for worker processes'),
    'max_job_time',
    60,
    _('Maximum amount of time worker processes are allowed to run (in minutes). Set to zero for no limit.'),
    _('The port on which to listen for connections'),
    'port',
    8080,
    None,
    _('A prefix to prepend to all URLs'),
    'url_prefix',
    None,
    _('Useful if you wish to run this server behind a reverse proxy. For example use, /calibre as the URL prefix.'),
    _('Number of books to show in a single page'),
    'num_per_page',
    50,
    _('The number of books to show in a single page in the browser.'),
    _('Advertise OPDS feeds via BonJour'),
    'use_bonjour',
    True,
    _('Advertise the OPDS feeds via the BonJour service, so that OPDS based reading apps can detect and connect to the server automatically.'),
    _('Maximum number of books in OPDS feeds'),
    'max_opds_items',
    30,
    _(
        'The maximum number of books that the server will return in a single OPDS acquisition feed.'
        ' This also limits the number of entries, such as authors, tags or first letter groups, in a single page of category feeds.'
    ),
    _('Maximum number of ungrouped items in OPDS feeds'),
    'max_opds_ungrouped_items',
    100,
    _('Group items in categories such as author/tags by first letter when there are more than this number of items. Set to zero to disable grouping.'),
    _('The interface on which to listen for connections'),
    'listen_on',
    None,
    _(
        'The default is to listen on all available IPv6 and IPv4 interfaces. You can change this to, for'
        ' example, 127.0.0.1 to only listen for IPv4 connections from the local machine, or'
        ' to 0.0.0.0 to listen to all incoming IPv4 connections. Enter the address without quotes.'
    ),
    _('Fallback to auto-detected interface'),
    'fallback_to_detected_interface',
    False,
    _(
        'If for some reason the server is unable to bind to the interface specified in'
        ' the listen_on option, then it will try to detect an interface that connects'
        ' to the outside world and bind to that. Note that this can expose the server on'
        ' interfaces you did not intend, for example, when you set listen_on to 127.0.0.1'
        ' to restrict access to the local machine. Has no effect when listen_on is not set.'
    ),
    _('Zero copy file transfers for increased performance'),
    'use_sendfile',
    True,
    _(
        'This will use zero-copy in-kernel transfers when sending files over the network,'
        ' increasing performance. However, it can cause corrupted file transfers on some'
        ' broken filesystems. If you experience corrupted file transfers, turn it off.'
    ),
    _('Max. log file size (in MB)'),
    'max_log_size',
    20,
    _(
        'The maximum size of log files, generated by the server. When the log becomes larger'
        ' than this size, it is automatically rotated. Set to zero to disable log rotation.'
    ),
    _('Log HTTP 404 (Not Found) requests'),
    'log_not_found',
    True,
    _(
        'Normally, the server logs all HTTP requests for resources that are not found.'
        ' This can generate a lot of log spam, if your server is targeted by bots.'
        ' Use this option to turn it off.'
    ),
    _('Password based authentication to access the server'),
    'auth',
    False,
    _('Normally, the server is unrestricted, allowing anyone to access it. You can restrict access to predefined users with this option.'),
    _('Accept the remote user header from a reverse proxy'),
    'remote_user_behind_reverse_proxy',
    False,
    _(
        'When enabled, the Content server accepts the username in the Remote-User'
        ' HTTP header as an authenticated user, without requiring a password. The'
        ' username must exist in the user database. The header is only accepted from the'
        ' addresses in the list of trusted reverse proxies, anyone who can connect from'
        ' those addresses can impersonate any user. Only enable this if the reverse proxy'
        ' is properly configured to set this header, strip any client-supplied values and'
        ' set the X-Forwarded-For header, which is used to ban clients. Users'
        ' still need a password in the user database for features such as KOReader sync.'
    ),
    _('IP addresses of trusted reverse proxies'),
    'trusted_proxies',
    DEFAULT_TRUSTED_PROXIES,
    _(
        'The Remote-User and X-Forwarded-For headers are only used for connections from these'
        ' addresses, when accepting the remote user header from a reverse proxy is enabled.'
        ' Must be a comma separated list of address or network specifications. List only'
        ' your reverse proxies, not networks that also contain clients.'
    ),
    _('Allow un-authenticated local connections to make changes'),
    'local_write',
    False,
    _(
        'Normally, if you do not turn on authentication, the server operates in'
        ' read-only mode, so as to not allow anonymous users to make changes to your'
        ' calibre libraries. This option allows anybody connecting from the same'
        ' computer as the server is running on to make changes. This is useful'
        ' if you want to run the server without authentication but still'
        ' use calibredb to make changes to your calibre libraries. Note that'
        ' turning on this option means any program running on the computer'
        ' can make changes to your calibre libraries. In particular, the Firefox web browser'
        ' allows arbitrary websites to do so as well.'
    ),
    _('Allow un-authenticated connections from specific IP addresses to make changes'),
    'trusted_ips',
    None,
    _(
        'Normally, if you do not turn on authentication, the server operates in'
        ' read-only mode, so as to not allow anonymous users to make changes to your'
        ' calibre libraries. This option allows anybody connecting from the specified'
        ' IP addresses to make changes. Must be a comma separated list of address or network specifications.'
        ' This is useful if you want to run the server without authentication but still'
        ' use calibredb to make changes to your calibre libraries. Note that'
        ' turning on this option means anyone connecting from the specified IP addresses'
        ' can make changes to your calibre libraries.'
    ),
    _('Path to user database'),
    'userdb',
    None,
    _('Path to a file in which to store the user and password information. Normally a file in the calibre configuration folder is used.'),
    _('Choose the type of authentication used'),
    'auth_mode',
    Choices('auto', 'basic', 'digest'),
    _(
        'Set the HTTP authentication mode used by the server. Set to "basic" if you are'
        ' putting this server behind an SSL proxy. Otherwise, leave it as "auto", which'
        ' will use "basic" if SSL is configured otherwise it will use "digest".'
    ),
    _('Ban IP addresses that have repeated login failures'),
    'ban_for',
    0,
    _(
        'Temporarily bans access for IP addresses that have repeated login failures for the'
        ' specified number of minutes. Useful to prevent attempts at guessing passwords. If'
        ' set to zero, no banning is done.'
    ),
    _('Number of login failures for ban'),
    'ban_after',
    5,
    _('The number of login failures after which an IP address is banned'),
    _('Ignored user-defined metadata fields'),
    'ignored_fields',
    None,
    _(
        'Comma separated list of user-defined metadata fields that will not be displayed by the Content server in the /opds and /mobile views. For example: {}'
    ).format('#my_rating,#my_tags'),
    _('Restrict displayed user-defined fields'),
    'displayed_fields',
    None,
    _(
        'Comma separated list of user-defined metadata fields that will be displayed'
        ' by the Content server in the /opds and /mobile views. If you specify this'
        ' option, any fields not in this list will not be displayed. For example: {}'
    ).format('#my_rating,#my_tags'),
    _('Choose the default book list mode'),
    'book_list_mode',
    Choices('cover_grid', 'details_list', 'custom_list'),
    _(
        'Set the default book list mode that will be used for new users. Individual users'
        ' can override the default in their own settings. The default is to use a cover grid.'
    ),
)
assert len(raw_options) % 4 == 0

_options_list: list[Option] = []


def grouper[T](n: int, iterable: Iterable[T], fillvalue: T | None = None) -> zip_longest[tuple[T | None, ...]]:
    "grouper(3, 'ABCDEFG', 'x') --> ABC DEF Gxx"
    args = [iter(iterable)] * n
    return zip_longest(*args, fillvalue=fillvalue)


for shortdoc, name, default, doc in grouper(4, raw_options):
    choices = None
    if isinstance(default, Choices):
        choices = sorted(default)
        default = default.default
    _options_list.append(Option(cast('str', name), default, cast('str | None', doc), cast('str', shortdoc), choices))
options: OrderedDict[str, Option] = OrderedDict([(o.name, o) for o in sorted(_options_list, key=attrgetter('name'))])
del raw_options, _options_list


class Options:
    __slots__ = tuple(name for name in options)

    # Type annotations for all options (for static analysis). Must be kept in
    # sync with OptionsKwargs
    ssl_certfile: str | None
    ssl_keyfile: str | None
    timeout: float
    ajax_timeout: float
    shutdown_timeout: float
    allow_socket_preallocation: bool
    max_header_line_size: float
    max_request_body_size: float
    compress_min_size: int
    worker_count: int
    max_jobs: int
    max_job_time: int
    port: int
    url_prefix: str | None
    num_per_page: int
    use_bonjour: bool
    max_opds_items: int
    max_opds_ungrouped_items: int
    listen_on: str | None
    fallback_to_detected_interface: bool
    use_sendfile: bool
    max_log_size: int
    log_not_found: bool
    auth: bool
    remote_user_behind_reverse_proxy: bool
    trusted_proxies: str | None
    local_write: bool
    trusted_ips: str | None
    userdb: str | None
    auth_mode: str
    ban_for: int
    ban_after: int
    ignored_fields: str | None
    displayed_fields: str | None
    book_list_mode: str

    def __init__(self, **kwargs: Unpack[OptionsKwargs]) -> None:
        for opt in options.values():
            setattr(self, opt.name, kwargs.get(opt.name, opt.default))
        self.listen_on = normalize_listen_on(self.listen_on)


def normalize_listen_on(val: str | None) -> str | None:
    """
    Remove surrounding whitespace and quotes from the listen_on value. Users
    sometimes enter the address in quotes, as in the option's documentation,
    which would otherwise cause binding to fail.
    """
    if not val:
        return None
    val = val.strip()
    while len(val) > 1 and val[0] == val[-1] and val[0] in '"\'':
        val = val[1:-1].strip()
    return val or None


def validate_listen_on(val: str | None) -> str | None:
    """
    Check that val is something the server can bind to. Returns None if it is
    valid, otherwise an error message suitable for showing to the user. Can
    block while resolving host names.
    """
    import ipaddress
    import re
    import socket

    val = normalize_listen_on(val)
    if not val:
        return None
    try:
        ipaddress.ip_address(val)
    except ValueError:
        pass
    else:
        return None
    # Check the syntax before resolving, as resolving names containing
    # characters not allowed in host names can take a long time to fail
    label = r'[a-zA-Z0-9_](?:[a-zA-Z0-9_-]{0,61}[a-zA-Z0-9_])?'
    if len(val) > 253 or re.fullmatch(rf'{label}(?:\.{label})*\.?', val) is None:
        return _('{0} is not a valid IP address or host name').format(val)
    try:
        socket.getaddrinfo(val, None, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
    except (OSError, UnicodeError) as err:
        return _('{0} is not a valid IP address or host name, with error: {1}').format(val, err)
    return None


def opt_to_cli_help(opt: Option) -> str:
    ans = opt.shortdoc
    if not ans.endswith('.'):
        ans += '.'
    if opt.longdoc:
        ans += '\n\t' + opt.longdoc
    return ans


def bool_callback(option: OptparseOption, opt_str: str, value: object, parser: OptionParser, *args: object, **kwargs: object) -> None:
    setattr(parser.values, option.dest, opt_str.startswith('--enable-'))  # ty: ignore[invalid-argument-type]


def boolean_option(add_option: Callable[..., object], opt: Option) -> None:
    name = opt.name.replace('_', '-')
    help = opt_to_cli_help(opt)
    help += '\n' + (_('By default, this option is enabled.') if opt.default else _('By default, this option is disabled.'))
    add_option('--enable-' + name, '--disable-' + name, action='callback', callback=bool_callback, help=help)


def opts_to_parser(usage: str) -> OptionParser:
    from calibre.utils.config import OptionParser

    parser = OptionParser(usage)
    for opt in options.values():
        add_option = partial(parser.add_option, dest=opt.name, help=opt_to_cli_help(opt), default=opt.default)
        if opt.default is True or opt.default is False:
            boolean_option(add_option, opt)
        elif opt.choices:
            name = '--' + opt.name.replace('_', '-')
            add_option(name, choices=opt.choices)
        else:
            name = '--' + opt.name.replace('_', '-')
            otype = 'string'
            if isinstance(opt.default, numbers.Number):
                otype = type(opt.default).__name__
            add_option(name, type=otype)

    return parser


DEFAULT_CONFIG = os.path.join(config_dir, 'server-config.txt')


def parse_config_file(path: str = DEFAULT_CONFIG) -> Options:
    try:
        with ExclusiveFile(path) as f:
            raw = f.read().decode('utf-8')
    except OSError as err:
        if err.errno != errno.ENOENT:
            raise
        raw = ''
    ans: dict[str, object] = {}
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith('#'):
            continue
        key, rest = line.partition(' ')[::2]
        opt = options.get(key)
        if opt is None:
            continue
        val = rest
        if isinstance(opt.default, bool):
            val = val.lower() in ('true', 'yes', 'y')
        elif isinstance(opt.default, numbers.Number):
            try:
                val = type(opt.default)(rest)
            except Exception:
                raise ValueError(f'The value for {key}: {rest} is not a valid number')
        elif opt.choices:
            if rest not in opt.choices:
                raise ValueError(f'The value for {key}: {rest} is not valid')
        ans[key] = val
    return Options(**cast('OptionsKwargs', ans))


def write_config_file(opts: Options, path: str = DEFAULT_CONFIG) -> None:
    changed = {name: getattr(opts, name) for name in options if getattr(opts, name) != options[name].default}
    lines = []
    for name in sorted(changed):
        o = options[name]
        lines.append('# ' + o.shortdoc)
        if o.longdoc:
            lines.append('# ' + o.longdoc)
        lines.append(f'{name} {changed[name]}')
    raw = '\n'.join(lines).encode('utf-8')
    with ExclusiveFile(path) as f:
        f.truncate()
        f.write(raw)


_server_config_cache: Options | None = None


def server_config(refresh: bool = False) -> Options:
    global _server_config_cache
    if refresh or _server_config_cache is None:
        _server_config_cache = parse_config_file()
    return _server_config_cache


def change_settings(**kwds: Unpack[OptionsKwargs]) -> None:
    global _server_config_cache
    new_opts: dict[str, object] = {}
    opts = server_config()
    changes = dict(kwds)
    for name in options:
        if name in changes:
            new_opts[name] = changes[name]
        else:
            new_opts[name] = getattr(opts, name)
    new_opts_obj = Options(**cast('OptionsKwargs', new_opts))
    _server_config_cache = new_opts_obj
    write_config_file(new_opts_obj)
