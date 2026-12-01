#!/usr/bin/env python
# License: GPL v3 Copyright: 2021, Kovid Goyal <kovid at kovidgoyal.net>

import importlib
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import re
    from collections.abc import Callable


def form_to_compiled_form(form: str) -> str:
    return form.rpartition('.')[0] + '_ui.py'


def find_forms(srcdir: str) -> list[str]:
    base = os.path.join(srcdir, 'calibre', 'gui2')
    forms = []
    for root, _, files in os.walk(base):
        for name in files:
            if name.endswith('.ui'):
                forms.append(os.path.abspath(os.path.join(root, name)))

    return forms


def ensure_icons_built(resource_dir: str, force_compile: bool, info: Callable[..., object]) -> None:
    icons = os.path.join(resource_dir, 'icons.rcc')
    images_dir = os.path.join(resource_dir, 'images')
    if os.path.exists(icons) and not force_compile:
        limit = os.stat(icons).st_mtime
        for x in os.scandir(images_dir):
            if x.name.endswith('.png'):
                st = x.stat(follow_symlinks=False)
                if st.st_mtime >= limit:
                    break
        else:
            return
    info('Building icons.rcc')
    from calibre.utils.rcc import compile_icon_dir_as_themes

    compile_icon_dir_as_themes(images_dir, icons)


def build_forms(
    srcdir: str, info: Callable[..., object] | None = None, summary: bool = False, check_for_migration: bool = False, check_icons: bool = True
) -> None:
    import re

    from qt.core import QT_VERSION_STR

    qt_major = QT_VERSION_STR.split('.')[0]
    m = importlib.import_module(f'PyQt{qt_major}.uic')

    from polyglot.io import PolyglotStringIO

    forms = find_forms(srcdir)
    if info is None:
        info = print

    num = 0
    transdef_pat = re.compile(r'^\s+_translate\s+=\s+QtCore.QCoreApplication.translate$', flags=re.MULTILINE)
    transpat = re.compile(r'_translate\s*\(.+?,\s+"(.+?)(?<!\\)"\)', re.DOTALL)

    # Ensure that people running from source have all their forms rebuilt for
    # the qt5 migration
    force_compile = os.environ.get('CALIBRE_FORCE_BUILD_UI_FORMS', '') in ('1', 'yes', 'true')
    if check_for_migration:
        from calibre.gui2 import gprefs

        force_compile |= not gprefs.get(f'migrated_forms_to_qt{qt_major}', False)

    icon_constructor_pat = re.compile(r'\s*\S+\s+=\s+QtGui.QIcon\(\)')
    icon_pixmap_adder_pat = re.compile(r'''(\S+?)\.addPixmap\(.+?(['"]):/images/([^'"]+)\2.+''')

    def icon_pixmap_sub(match: re.Match[str]) -> str:
        ans = match.group(1) + ' = QtGui.QIcon.ic(' + match.group(2) + match.group(3) + match.group(2) + ')'
        return ans

    for form in forms:
        compiled_form = form_to_compiled_form(form)
        if force_compile or not os.path.exists(compiled_form) or os.stat(form).st_mtime > os.stat(compiled_form).st_mtime:
            if not summary:
                info('\tCompiling form', form)
            buf = PolyglotStringIO()
            try:
                m.compileUi(form, buf)
            except Exception as e:
                raise ValueError(f'Failed to comfile form: {form} with error: {e}') from e
            dat = buf.getvalue()
            dat = dat.replace('import images_rc', '')
            dat = transdef_pat.sub('', dat)
            dat = transpat.sub(r'_("\1")', dat)
            dat = dat.replace('_("MMM yyyy")', '"MMM yyyy"')
            dat = dat.replace('_("d MMM yyyy")', '"d MMM yyyy"')
            dat = icon_constructor_pat.sub('', dat)
            dat = icon_pixmap_adder_pat.sub(icon_pixmap_sub, dat)
            if not isinstance(dat, bytes):
                dat = dat.encode('utf-8')
            with open(compiled_form, 'wb') as f:
                f.write(dat)
            num += 1
    if num:
        info(f'Compiled {num} forms')
    if check_icons:
        resource_dir = os.path.join(os.path.dirname(srcdir), 'resources')
        ensure_icons_built(resource_dir, force_compile, info)
    if check_for_migration and force_compile:
        gprefs.set(f'migrated_forms_to_qt{qt_major}', True)
