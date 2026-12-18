#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

# Imports {{{
import argparse
import ast
import atexit
import bz2
import errno
import glob
import gzip
import io
import json
import os
import random
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from contextlib import closing
from datetime import datetime
from email.utils import parsedate
from functools import partial
from multiprocessing.pool import ThreadPool
from typing import NamedTuple
from xml.sax.saxutils import escape, quoteattr

try:
    from html import unescape as u
except ImportError:
    from HTMLParser import HTMLParser

    u = HTMLParser().unescape

try:
    from urllib.parse import parse_qs, urlparse
except ImportError:
    from urlparse import parse_qs, urlparse


try:
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, build_opener, urlopen
except Exception:
    from urllib2 import HTTPError, Request, URLError, build_opener, urlopen
# }}}

USER_AGENT = 'calibre mirror'
MR_URL = 'https://www.mobileread.com/forums/'
IS_PRODUCTION = os.path.exists('/srv/plugins')
PLUGINS = 'plugins.json.bz2'
INDEX = MR_URL + 'showpost.php?p=1362767&postcount=1'
# INDEX = 'file:///t/raw.html'

socket.setdefaulttimeout(30)


class IndexEntry(NamedTuple):
    name: str
    url: str
    donate: str | None
    history: bool
    uninstall: tuple[str, ...] | None
    deprecated: bool
    thread_id: str | None
    category: str


def read(url, get_info=False):  # {{{
    if url.startswith('file://'):
        return urlopen(url).read()
    opener = build_opener()
    opener.addheaders = [
        ('User-Agent', USER_AGENT),
        ('Accept-Encoding', 'gzip,deflate'),
    ]
    # Sporadic network failures in rackspace, so retry with random sleeps.
    # Also retry on HTTP 429 (rate-limit) with exponential backoff: 5s, 10s, 20s, 40s, 60s, 60s, ...
    for i in range(10):
        try:
            res = opener.open(url)
            break
        except HTTPError as e:
            if e.code != 429 or i == 9:
                raise
            time.sleep(min(5 * (2**i), 60))
        except URLError as e:
            if not isinstance(e.reason, socket.timeout) or i == 9:
                raise
            time.sleep(random.randint(10, 45))
    info = res.info()
    encoding = info.get('Content-Encoding')
    raw = res.read()
    res.close()
    if encoding and encoding.lower() in {'gzip', 'x-gzip', 'deflate'}:
        if encoding.lower() == 'deflate':
            raw = zlib.decompress(raw)
        else:
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    if get_info:
        return raw, info
    return raw


# }}}


def url_to_plugin_id(url, deprecated):
    query = parse_qs(urlparse(url).query)
    ans = (query['t'] if 't' in query else query['p'])[0]
    if deprecated:
        ans += '-deprecated'
    return ans


def decode_html(raw_bytes, info=None):
    charset = 'cp1252'
    if info is not None:
        try:
            content_type = info.get('Content-Type', '')
            if 'charset=' in content_type:
                charset = content_type.split('charset=')[-1].strip()
        except Exception:
            pass
    c = charset.lower().replace('_', '-').replace(' ', '')
    if c in ('iso-8859-1', 'latin-1', 'latin1', 'iso8859-1', 'iso_8859-1'):
        charset = 'cp1252'
    try:
        return raw_bytes.decode(charset, 'replace')
    except Exception:
        return raw_bytes.decode('cp1252', 'replace')


def parse_index(raw=None):  # {{{
    if raw is None:
        res = read(INDEX, get_info=True)
        if isinstance(res, tuple):
            raw_bytes, info = res
            raw = decode_html(raw_bytes, info)
        else:
            raw = decode_html(res)

    dpat = re.compile(r'''(?is)Donate\s*:\s*<a\s+href=['"](.+?)['"]''')
    key_pat = re.compile(r'''(?is)(History|Uninstall)\s*:\s*([^<;]+)[<;]''')
    entries = []
    dep_start = -1
    category_offsets = []
    deprecated_category = 'Deprecated/Renamed/Retired'
    for match in re.finditer(r'''<b>\s*(.+?)\s*Plugins:?\s*</b>''', raw):
        category = match.group(1).strip()
        category_offsets.append((category, match.start()))
        if category == deprecated_category:
            dep_start = match.start()
    if dep_start < 1:
        raise ValueError('Could not find start of deprecated plugins')
    category_offsets = tuple(reversed(category_offsets))

    def category_at(offset):
        for category, q in category_offsets:
            if offset >= q:
                return category
        raise ValueError('Could not find category for offset: ' + str(offset))

    for match in re.finditer(r'''(?is)<li.+?<a\s+href=['"](https://www\.mobileread\.com/forums/showthread\.php\?[pt]=\d+).+?>(.+?)<(.+?)</li>''', raw):
        name, url, rest = u(match.group(2)), u(match.group(1)), match.group(3)
        category = category_at(match.start(2))
        deprecated = category == deprecated_category
        donate = uninstall = None
        history = False
        m = dpat.search(rest)
        if m is not None:
            donate = u(m.group(1))
        for m in key_pat.finditer(rest):
            k = m.group(1).lower()
            if k == 'history' and m.group(2).strip().lower() in {'yes', 'true'}:
                history = True
            elif k == 'uninstall':
                uninstall = tuple(x.strip() for x in m.group(2).strip().split(','))

        thread_id = url_to_plugin_id(url, deprecated)
        entries.append(IndexEntry(name, url, donate, history, uninstall, deprecated, thread_id, category))

    names_by_thread_id = {}
    for entry in entries:
        names_by_thread_id.setdefault(entry.thread_id, []).append(entry.name)
    conflicts = {tid: names for tid, names in names_by_thread_id.items() if len(names) > 1}
    for thread_id, names in conflicts.items():
        log(f'Ignoring plugins with the same thread_id ({thread_id}):', ', '.join(names))
    for entry in entries:
        if entry.thread_id not in conflicts:
            yield entry


# }}}


def parse_plugin_zip_url(raw):
    for m in re.finditer(r'''(?is)<a\s+href=['"](attachment.php\?[^'"]+?)['"][^>]*>([^<>]+?\.zip)\s*<''', raw):
        url, name = u(m.group(1)), u(m.group(2).strip())
        if name.lower().endswith('.zip'):
            return MR_URL + url, name
    return None, None


def load_plugins_index():
    try:
        with open(PLUGINS, 'rb') as f:
            raw = f.read()
    except OSError as err:
        if err.errno == errno.ENOENT:
            return {}
        raise
    return json.loads(bz2.decompress(raw))


# Get metadata from plugin zip file {{{


def convert_node(fields, x, names=None, import_data=None):
    if names is None:
        names = {}
    name = x.__class__.__name__

    def conv(x):
        return convert_node(fields, x, names=names, import_data=import_data)

    if name == 'Str':
        return x.s.decode('utf-8') if isinstance(x.s, bytes) else x.s
    elif name == 'Num':
        return x.n
    elif name == 'Constant':
        return x.value
    elif name in {'Set', 'List', 'Tuple'}:
        func = {'Set': set, 'List': list, 'Tuple': tuple}[name]
        return func(list(map(conv, x.elts)))
    elif name == 'Dict':
        keys, values = list(map(conv, x.keys)), list(map(conv, x.values))
        return dict(zip(keys, values))
    elif name == 'Call':
        if len(x.args) != 1 and len(x.keywords) != 0:
            raise TypeError(f'Unsupported function call for fields: {fields}')
        return tuple(map(conv, x.args))[0]
    elif name == 'Name':
        if x.id not in names:
            if import_data is not None and x.id in import_data[0]:
                return get_import_data(x.id, import_data[0][x.id], *import_data[1:])
            raise ValueError(f'Could not find name {x.id} for fields: {fields}')
        return names[x.id]
    elif name == 'BinOp':
        if x.right.__class__.__name__ == 'Str':
            return x.right.s.decode('utf-8') if isinstance(x.right.s, bytes) else x.right.s
        if x.right.__class__.__name__ == 'Constant' and isinstance(x.right.value, str):
            return x.right.value
    elif name == 'Attribute':
        return conv(getattr(conv(x.value), x.attr))
    elif name == 'IfExp':
        # Conditional expressions like: description = 'x' if _ES else 'y'
        # The test usually depends on runtime state (such as the UI
        # language) that cannot be evaluated statically, so use the else
        # branch, which is conventionally the default, unless the test is
        # a literal constant.
        if x.test.__class__.__name__ == 'Constant':
            return conv(x.body if x.test.value else x.orelse)
        try:
            return conv(x.orelse)
        except TypeError, ValueError:
            return conv(x.body)
    raise TypeError(f'Unknown datatype {x} for fields: {fields}')


class Alias(NamedTuple):
    name: str
    asname: str | None


class Module:
    pass


def get_import_data(name, mod, zf, names):
    mod = mod.split('.')
    if mod[0] == 'calibre_plugins':
        mod = mod[2:]
    is_module_import = not mod
    if is_module_import:
        mod = [name]
    mod = '/'.join(mod) + '.py'
    if mod in names:
        raw = zf.open(names[mod]).read()
        module = ast.parse(raw, filename='__init__.py')
        top_level_assigments = [x for x in ast.iter_child_nodes(module) if x.__class__.__name__ == 'Assign']
        module = Module()
        for node in top_level_assigments:
            targets = {getattr(t, 'id', None) for t in node.targets}
            targets.discard(None)
            for x in targets:
                if is_module_import:
                    setattr(module, x, node.value)
                elif x == name:
                    return convert_node({x}, node.value)
        if is_module_import:
            return module
        raise ValueError(f'Failed to find name: {name!r} in module: {mod!r}')
    else:
        raise ValueError(f'Failed to find module: {mod!r}')


def parse_metadata(raw, namelist, zf):
    module = ast.parse(raw, filename='__init__.py')
    top_level_imports = [x for x in ast.iter_child_nodes(module) if x.__class__.__name__ == 'ImportFrom']
    top_level_classes = tuple(x for x in ast.iter_child_nodes(module) if x.__class__.__name__ == 'ClassDef')
    top_level_assigments = [x for x in ast.iter_child_nodes(module) if x.__class__.__name__ == 'Assign']
    defaults = {
        'name': '',
        'description': '',
        'supported_platforms': ['windows', 'osx', 'linux'],
        'version': (1, 0, 0),
        'author': 'Unknown',
        'minimum_calibre_version': (0, 9, 42),
    }
    field_names = set(defaults)
    imported_names = {}

    plugin_import_found = set()
    all_imports = []
    for node in top_level_imports:
        names = getattr(node, 'names', [])
        mod = getattr(node, 'module', None)
        if names and mod:
            names = [Alias(n.name, getattr(n, 'asname', None)) for n in names]
            if (
                mod
                in {
                    'calibre.customize',
                    'calibre.customize.conversion',
                    'calibre.ebooks.metadata.sources.base',
                    'calibre.ebooks.metadata.sources.amazon',
                    'calibre.ebooks.metadata.covers',
                    'calibre.devices.interface',
                    'calibre.ebooks.metadata.fetch',
                    'calibre.customize.builtins',
                }
                or re.match(r'calibre\.devices\.[a-z0-9]+\.driver', mod) is not None
            ):
                inames = {n.asname or n.name for n in names}
                inames = {x for x in inames if x.lower() != x}
                plugin_import_found |= inames
            else:
                all_imports.append((mod, [n.name for n in names]))
                for alias in names:
                    imported_names[alias.asname or alias.name] = mod
    if not plugin_import_found:
        return all_imports

    import_data = (imported_names, zf, namelist)

    names = {}
    top_level_ann_assigments = [x for x in ast.iter_child_nodes(module) if x.__class__.__name__ == 'AnnAssign']
    for node in top_level_assigments:
        targets = {getattr(t, 'id', None) for t in node.targets}
        targets.discard(None)
        for x in targets - field_names:
            try:
                val = convert_node({x}, node.value, import_data=import_data)
            except Exception:
                pass
            else:
                names[x] = val
    for node in top_level_ann_assigments:
        if node.value is None:
            continue
        x = getattr(node.target, 'id', None)
        if x is None or x in field_names:
            continue
        try:
            val = convert_node({x}, node.value, import_data=import_data)
        except Exception:
            pass
        else:
            names[x] = val

    def parse_class(node):
        class_assigments = [x for x in ast.iter_child_nodes(node) if x.__class__.__name__ == 'Assign']
        class_ann_assigments = [x for x in ast.iter_child_nodes(node) if x.__class__.__name__ == 'AnnAssign']
        found = {}
        for node in class_assigments:
            targets = {getattr(t, 'id', None) for t in node.targets}
            targets.discard(None)
            fields = field_names.intersection(targets)
            if fields:
                val = convert_node(fields, node.value, names=names, import_data=import_data)
                for field in fields:
                    found[field] = val
        for node in class_ann_assigments:
            if node.value is None:
                continue
            target_id = getattr(node.target, 'id', None)
            if target_id is None:
                continue
            fields = field_names.intersection({target_id})
            if fields:
                val = convert_node(fields, node.value, names=names, import_data=import_data)
                for field in fields:
                    found[field] = val
        return found

    if top_level_classes:
        for node in top_level_classes:
            bases = {getattr(x, 'id', None) for x in node.bases}
            if not bases.intersection(plugin_import_found):
                continue
            found = parse_class(node)
            if 'name' in found and 'author' in found:
                defaults.update(found)
                return defaults
        for node in top_level_classes:
            found = parse_class(node)
            if 'name' in found and 'author' in found and 'version' in found:
                defaults.update(found)
                return defaults

    raise ValueError('Could not find plugin class')


def parse_plugin(raw, names, zf):
    ans = parse_metadata(raw, names, zf)
    if isinstance(ans, dict):
        return ans
    # The plugin is importing its base class from somewhere else, le sigh
    for mod, _ in ans:
        mod = mod.split('.')
        if mod[0] == 'calibre_plugins':
            mod = mod[2:]
        mod = '/'.join(mod) + '.py'
        if mod in names:
            raw = zf.open(names[mod]).read()
            ans = parse_metadata(raw, names, zf)
            if isinstance(ans, dict):
                return ans

    raise ValueError('Failed to find plugin class')


def get_plugin_init(zf):
    metadata = None
    names = {x.decode('utf-8') if isinstance(x, bytes) else x: x for x in zf.namelist()}
    inits = [x for x in names if x.rpartition('/')[-1] == '__init__.py']
    inits.sort(key=lambda x: x.count('/'))
    if inits and inits[0] == '__init__.py':
        metadata = names[inits[0]]
    else:
        # Legacy plugin
        for name, val in names.items():
            if name.endswith('plugin.py'):
                metadata = val
                break
    if metadata is None:
        raise ValueError('No __init__.py found in plugin')
    return zf.open(metadata).read(), names


def get_plugin_info(raw_zip):
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        raw, names = get_plugin_init(zf)
        try:
            return parse_plugin(raw, names, zf)
        except (SyntaxError, TabError, IndentationError):  # fmt: skip
            with tempfile.NamedTemporaryFile(suffix='.zip') as f:
                f.write(raw_zip)
                f.flush()
                res = subprocess.run(['python2', __file__, f.name], stdout=subprocess.PIPE)
                if res.returncode == 0:
                    return json.loads(res.stdout)
            raise


# }}}


def update_plugin_from_entry(plugin, entry):
    plugin['index_name'] = entry.name
    plugin['thread_url'] = entry.url
    plugin['category'] = entry.category
    for x in ('donate', 'history', 'deprecated', 'uninstall', 'thread_id'):
        plugin[x] = getattr(entry, x)


def fetch_plugin(old_index, entry):
    lm_map = {plugin['thread_id']: plugin for plugin in old_index.values()}
    res = read(entry.url, get_info=True)
    raw = decode_html(*res)
    url, name = parse_plugin_zip_url(raw)
    if url is None:
        raise ValueError(f'Failed to find zip file URL for entry: {entry!r}')
    plugin = lm_map.get(entry.thread_id)

    if plugin is not None:
        # Previously downloaded plugin
        lm = datetime(*tuple(map(int, re.split(r'\D', plugin['last_modified'])))[:6])
        request = Request(url)
        request.get_method = lambda: 'HEAD'
        with closing(urlopen(request)) as response:
            info = response.info()
        slm = datetime(*parsedate(info.get('Last-Modified'))[:6])
        if lm >= slm:
            # The previously downloaded plugin zip file is up-to-date
            update_plugin_from_entry(plugin, entry)
            return plugin

    raw, info = read(url, get_info=True)
    slm = datetime(*parsedate(info.get('Last-Modified'))[:6])
    plugin = get_plugin_info(raw)
    plugin['last_modified'] = slm.isoformat()
    plugin['file'] = f'staging_{entry.thread_id}.zip'
    plugin['size'] = len(raw)
    plugin['original_url'] = url
    update_plugin_from_entry(plugin, entry)
    with open(plugin['file'], 'wb') as f:
        f.write(raw)
    return plugin


def parallel_fetch(old_index, entry):
    try:
        return fetch_plugin(old_index, entry)
    except Exception:
        import traceback

        return traceback.format_exc()


def log(*args, **kwargs):
    print(*args, **kwargs)
    with open('log', 'a') as f:
        kwargs['file'] = f
        print(*args, **kwargs)


def atomic_write(raw, name):
    with tempfile.NamedTemporaryFile(dir=os.getcwd(), delete=False) as f:
        f.write(raw)
        os.fchmod(f.fileno(), stat.S_IREAD | stat.S_IWRITE | stat.S_IRGRP | stat.S_IROTH)
        os.rename(f.name, name)


def fetch_plugins(old_index, thread_id=None):
    all_entries = tuple(parse_index())
    if not all_entries:
        raise SystemExit('Could not find any plugins, probably the markup on the MR index page has changed')
    if thread_id is not None:
        entries = tuple(e for e in all_entries if e.thread_id == thread_id)
        if not entries:
            raise SystemExit(f'No plugin with thread_id {thread_id!r} found in the MR index')
        ans = dict(old_index)
    else:
        entries = all_entries
        ans = {}
    pool = ThreadPool(processes=min(10, len(entries)))
    with closing(pool):
        result = pool.map(partial(parallel_fetch, old_index), entries)
    for entry, plugin in zip(entries, result):
        if isinstance(plugin, dict):
            ans[entry.name] = plugin
        else:
            if entry.name in old_index:
                ans[entry.name] = old_index[entry.name]
            log('Failed to get plugin', entry.name, 'at', datetime.now().isoformat(), 'with error:')
            log(plugin)
    # Move staged files
    for plugin in ans.values():
        if plugin['file'].startswith('staging_'):
            src = plugin['file']
            plugin['file'] = src.partition('_')[-1]
            os.rename(src, plugin['file'])
    raw = bz2.compress(json.dumps(ans, sort_keys=True, indent=4, separators=(',', ': ')).encode('utf-8'))
    atomic_write(raw, PLUGINS)
    if thread_id is None:
        # Cleanup any extra .zip files only on full sync
        all_plugin_files = {p['file'] for p in ans.values()}
        extra = set(glob.glob('*.zip')) - all_plugin_files
        for x in extra:
            os.unlink(x)
    return ans


def plugin_to_index(plugin, count):
    title = '<h3><img src="plugin-icon.png"><a href={} title="Plugin forum thread">{}</a></h3>'.format(quoteattr(plugin['thread_url']), escape(plugin['name']))
    released = datetime(*tuple(map(int, re.split(r'\D', plugin['last_modified'])))[:6]).strftime('%e %b, %Y').lstrip()
    details = [
        'Version: <b>{}</b>'.format(escape('.'.join(map(str, plugin['version'])))),
        f'Released: <b>{escape(released)}</b>',
        'Author: {}'.format(escape(plugin['author'])),
        'calibre: {}'.format(escape('.'.join(map(str, plugin['minimum_calibre_version'])))),
        'Platforms: {}'.format(escape(', '.join(sorted(plugin['supported_platforms']) or ['all']))),
    ]
    if plugin['uninstall']:
        details.append('Uninstall: {}'.format(escape(', '.join(plugin['uninstall']))))
    if plugin['donate']:
        details.append('<a href={} title="Donate">Donate</a>'.format(quoteattr(plugin['donate'])))
    block = []
    for li in details:
        if li.startswith('calibre:'):
            block.append('<br>')
        block.append(f'<li>{li}</li>')
    block = '<ul>{}</ul>'.format('\n'.join(block))
    downloads = (f'\xa0<span class="download-count">[{count} total downloads]</span>') if count else ''
    zipfile = '<div class="end"><a href={} title="Download plugin" download={}>Download plugin \u2193</a>{}</div>'.format(
        quoteattr(plugin['file']), quoteattr(plugin['name'] + '.zip'), downloads
    )
    desc = plugin['description'] or ''
    if desc:
        desc = f'<p>{desc}</p>'
    return f'{title}\n{desc}\n{block}\n{zipfile}\n\n'


def create_index(index, raw_stats):
    plugins = []
    stats = {}
    for name in sorted(index):
        plugin = index[name]
        if not plugin['deprecated']:
            count = raw_stats.get(plugin['file'].rpartition('.')[0], 0)
            if count > 0:
                stats[plugin['name']] = count
            plugins.append(plugin_to_index(plugin, count))
    index = '''\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Index of calibre plugins</title>
<link rel="icon" type="image/x-icon" href="//calibre-ebook.com/favicon.ico" />
<style type="text/css">
body { background-color: #eee; }
a { text-decoration: none }
a:hover, h3:hover { color: red }
a:visited { color: blue }
ul { list-style-type: none; font-size: smaller }
li { display: inline }
li+li:before { content: " - " }
.end { border-bottom: solid 1pt black; padding-bottom: 0.5ex; margin-bottom: 4ex; }
h1 img, h3 img { vertical-align: middle; margin-right: 0.5em; }
h1 { text-align: center }
.download-count { color: gray; font-size: smaller }
</style>
</head>
<body>
<h1><img src="//manual.calibre-ebook.com/_static/logo.png">Index of calibre plugins</h1>
<div style="text-align:center"><a href="stats.html">Download counts for all plugins</a></div>
%s
</body>
</html>''' % ('\n'.join(plugins))  # ruff: ignore[printf-string-formatting]
    raw = index.encode('utf-8')
    try:
        with open('index.html', 'rb') as f:
            oraw = f.read()
    except OSError:
        oraw = None
    if raw != oraw:
        atomic_write(raw, 'index.html')

    def plugin_stats(x):
        name, count = x
        return f'<tr><td>{escape(name)}</td><td>{count}</td></tr>\n'

    pstats = list(map(plugin_stats, sorted(stats.items(), reverse=True, key=lambda x: x[1])))
    stats = '''\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Stats for calibre plugins</title>
<link rel="icon" type="image/x-icon" href="//calibre-ebook.com/favicon.ico" />
<style type="text/css">
body { background-color: #eee; }
h1 img, h3 img { vertical-align: middle; margin-right: 0.5em; }
h1 { text-align: center }
</style>
</head>
<body>
<h1><img src="//manual.calibre-ebook.com/_static/logo.png">Stats for calibre plugins</h1>
<table>
<tr><th>Plugin</th><th>Total downloads</th></tr>
%s
</table>
</body>
</html>
    ''' % ('\n'.join(pstats))  # ruff: ignore[printf-string-formatting]
    raw = stats.encode('utf-8')
    try:
        with open('stats.html', 'rb') as f:
            oraw = f.read()
    except OSError:
        oraw = None
    if raw != oraw:
        atomic_write(raw, 'stats.html')


_singleinstance = None


def singleinstance():
    global _singleinstance
    s = _singleinstance = socket.socket(socket.AF_UNIX)
    try:
        s.bind(b'\0calibre-plugins-mirror-singleinstance')
    except OSError as err:
        if getattr(err, 'errno', None) == errno.EADDRINUSE:
            return False
        raise
    return True


def update_stats():
    log = olog = 'stats.log'
    if not os.path.exists(log):
        return {}
    stats = {}
    if IS_PRODUCTION:
        try:
            with open('stats.json', 'rb') as f:
                stats = json.load(f)
        except OSError as err:
            if err.errno != errno.ENOENT:
                raise
        if os.geteuid() != 0:
            return stats
        log = 'rotated-' + log
        os.rename(olog, log)
        subprocess.check_call(['/usr/sbin/nginx', '-s', 'reopen'])
        atexit.register(os.remove, log)
    pat = re.compile(rb'GET /(\d+)(?:-deprecated){0,1}\.zip')
    with open(log, 'rb') as f:
        for line in f:
            m = pat.search(line)
            if m is not None:
                plugin = m.group(1).decode('utf-8')
                stats[plugin] = stats.get(plugin, 0) + 1
    data = json.dumps(stats, indent=2)
    if not isinstance(data, bytes):
        data = data.encode('utf-8')
    with open('stats.json', 'wb') as f:
        f.write(data)
    return stats


def parse_single_plugin(zipfile_path):
    with zipfile.ZipFile(zipfile_path) as zf:
        raw, names = get_plugin_init(zf)
        ans = parse_plugin(raw, names, zf)
        sys.stdout.write(json.dumps(ans, ensure_ascii=True))


def main():
    p = argparse.ArgumentParser(description='Mirror calibre plugins from the forums. Or parse a single plugin zip file if specified on the command line')
    p.add_argument('plugin_path', nargs='?', default='', help='Path to plugin zip file to parse')
    WORKDIR = '/srv/plugins' if IS_PRODUCTION else '/t/plugins'
    p.add_argument('-o', '--output-dir', default=WORKDIR, help='Where to place the mirrored plugins. Default is: ' + WORKDIR)
    p.add_argument('--thread-id', default=None, help='Only download/update the plugin with this thread ID (e.g. 1234 or 1234-deprecated)')
    args = p.parse_args()
    if args.plugin_path:
        return parse_single_plugin(args.plugin_path)

    os.makedirs(args.output_dir, exist_ok=True)
    os.chdir(args.output_dir)
    if os.geteuid() == 0 and not singleinstance():
        print('Another instance of plugins-mirror is running', file=sys.stderr)
        raise SystemExit(1)
    open('log', 'w').close()
    stats = update_stats()
    try:
        plugins_index = load_plugins_index()
        plugins_index = fetch_plugins(plugins_index, thread_id=args.thread_id)
        create_index(plugins_index, stats)
    except KeyboardInterrupt:
        raise SystemExit('Exiting on user interrupt')
    except Exception:
        import traceback

        log('Failed to run at:', datetime.now().isoformat())
        log(traceback.format_exc())
        raise SystemExit(1)


# }}}


def test_parse_metadata():  # {{{
    raw = b'''\
import os
from calibre.customize import FileTypePlugin
# import_placeholder

MV = (0, 7, 53)

class HelloWorld(FileTypePlugin):

    name: str           = _('name') # Name of the plugin
    description         = {1, 2}
    supported_platforms = ['windows', 'osx', 'linux'] # Platforms this plugin will run on
    author              = 'Acme Inc.' # The author of this plugin
    version: dict[str, int]       = {1:'a', 'b':2}
    file_types          = set(['epub', 'mobi']) # The file types that this plugin will be applied to
    on_postprocess      = True # Run this plugin after conversion is complete
    minimum_calibre_version = MV
    '''
    vals = {
        'name': 'name',
        'description': {1, 2},
        'supported_platforms': ['windows', 'osx', 'linux'],
        'author': 'Acme Inc.',
        'version': {1: 'a', 'b': 2},
        'minimum_calibre_version': (0, 7, 53),
    }
    assert parse_metadata(raw, None, None) == vals
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('very/lovely.py', raw.replace(b'MV = (0, 7, 53)', b'from very.ver import MV'))
        zf.writestr('very/ver.py', b'MV = (0, 7, 53)')
        zf.writestr('__init__.py', b'from xxx import yyy\nfrom very.lovely import HelloWorld')
    assert get_plugin_info(buf.getvalue()) == vals
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('very/ver.py', b'NAME = "name"\nVERSION = (1,2,3)')
        zf.writestr(
            '__init__.py',
            raw.replace(b"_('name')", b'NAME').replace(b"{1:'a', 'b':2}", b'VERSION').replace(b'# import_placeholder', b'from very.ver import NAME, VERSION'),
        )
    vals['version'] = (1, 2, 3)
    assert get_plugin_info(buf.getvalue()) == vals

    # Test: annotated top-level variable used as class attribute value
    raw2 = b'''\
from calibre.customize import FileTypePlugin

MV: tuple = (0, 8, 0)

class MyPlugin(FileTypePlugin):
    name: str = 'TestPlugin'
    author: str = 'Test Author'
    version = MV
    minimum_calibre_version = MV
    description = 'A test plugin'
    supported_platforms = ['linux']
    '''
    vals2 = {
        'name': 'TestPlugin',
        'description': 'A test plugin',
        'supported_platforms': ['linux'],
        'author': 'Test Author',
        'version': (0, 8, 0),
        'minimum_calibre_version': (0, 8, 0),
    }
    assert parse_metadata(raw2, None, None) == vals2

    # Test: annotation without value (bare annotation) is ignored gracefully
    raw3 = b'''\
from calibre.customize import FileTypePlugin

class MyPlugin(FileTypePlugin):
    name: str = 'BareAnnot'
    author: str = 'Some Author'
    description: str
    version = (2, 0, 0)
    minimum_calibre_version = (1, 0, 0)
    supported_platforms: list = ['windows', 'linux']
    '''
    vals3 = {
        'name': 'BareAnnot',
        'description': '',
        'supported_platforms': ['windows', 'linux'],
        'author': 'Some Author',
        'version': (2, 0, 0),
        'minimum_calibre_version': (1, 0, 0),
    }
    assert parse_metadata(raw3, None, None) == vals3

    # Test: multiple classes, only the one inheriting from a plugin base is used
    raw4 = b'''\
from calibre.customize import FileTypePlugin

class Helper:
    name = 'should-be-ignored'
    author = 'ignored'

class RealPlugin(FileTypePlugin):
    name = 'RealPlugin'
    author = 'Real Author'
    version = (3, 1, 4)
    minimum_calibre_version = (0, 9, 42)
    supported_platforms = ['windows', 'osx', 'linux']
    description = 'The real one'
    '''
    vals4 = {
        'name': 'RealPlugin',
        'description': 'The real one',
        'supported_platforms': ['windows', 'osx', 'linux'],
        'author': 'Real Author',
        'version': (3, 1, 4),
        'minimum_calibre_version': (0, 9, 42),
    }
    assert parse_metadata(raw4, None, None) == vals4

    # Test: all class attributes are type-annotated
    raw5 = b'''\
from calibre.customize import FileTypePlugin

class FullAnnotPlugin(FileTypePlugin):
    name: str = 'AllAnnotated'
    description: str = 'fully annotated plugin'
    supported_platforms: list = ['osx']
    author: str = 'Annotated Author'
    version: tuple = (1, 2, 3)
    minimum_calibre_version: tuple = (0, 9, 42)
    '''
    vals5 = {
        'name': 'AllAnnotated',
        'description': 'fully annotated plugin',
        'supported_platforms': ['osx'],
        'author': 'Annotated Author',
        'version': (1, 2, 3),
        'minimum_calibre_version': (0, 9, 42),
    }
    assert parse_metadata(raw5, None, None) == vals5

    # Test: conditional expressions with a runtime dependent test
    raw6 = b'''\
from calibre.customize import InterfaceActionBase
from calibre.utils.localization import get_lang

_ES = get_lang().startswith('es')

class CondPlugin(InterfaceActionBase):
    name = 'CondPlugin'
    description = 'Descripcion' if _ES else 'Description'
    author = 'Cond Author'
    version = (1, 0, 0) if True else (2, 0, 0)
    minimum_calibre_version = (5, 0, 0)
    '''
    vals6 = {
        'name': 'CondPlugin',
        'description': 'Description',
        'supported_platforms': ['windows', 'osx', 'linux'],
        'author': 'Cond Author',
        'version': (1, 0, 0),
        'minimum_calibre_version': (5, 0, 0),
    }
    assert parse_metadata(raw6, None, None) == vals6


# }}}


if __name__ == '__main__':
    # Run test_parse_metadata() with:
    # python -c 'import runpy; runpy.run_path("setup/plugins_mirror.py")["test_parse_metadata"]()'
    # import pprint
    # pprint.pprint(get_plugin_info(open(sys.argv[-1], 'rb').read()))

    # print('\n'.join(map(str, parse_index())))

    main()
