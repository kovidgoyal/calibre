#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from kgcss import serialize_string

from calibre import prepare_string_for_xml
from calibre.gui2.tweak_book import current_container, tprefs

DEFAULT_TEMPLATES = {
    'html': '''\
<?xml version='1.0' encoding='utf-8'?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <title>{TITLE}</title>
</head>

<body>
    %CURSOR%
</body>
</html>
''',
    'css': '''\
@charset "utf-8";
/* Styles for {TITLE} */
%CURSOR%
''',
}


def raw_template_for(syntax: str) -> str:
    return tprefs['templates'].get(syntax, DEFAULT_TEMPLATES.get(syntax, ''))


def template_for(syntax: str) -> str:
    mi = current_container().mi
    data = {
        'TITLE': mi.title,
        'AUTHOR': ' & '.join(mi.authors),
    }
    if syntax == 'css':
        # Escape for use in both quoted CSS strings and comments
        data = {k: serialize_string(v)[1:-1].replace("'", "\\'").replace('*/', '*\\/') for k, v in data.items()}
    else:
        data = {k: prepare_string_for_xml(v, True) for k, v in data.items()}
    return raw_template_for(syntax).format(**data)
