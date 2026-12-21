#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Helpers for user supplied icons that have separate variants for light and dark
themes. The variants are distinguished by a suffix on the file name, for example:
``ok.png``, ``ok-for-light-theme.png`` and ``ok-for-dark-theme.png``. This module
deliberately does not depend on Qt so that it can be used by the content server.
"""

import os
import tempfile
from typing import TYPE_CHECKING, NamedTuple

from calibre.utils.filenames import atomic_rename

if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest import TestSuite

LIGHT_THEME_SUFFIX = '-for-light-theme'
DARK_THEME_SUFFIX = '-for-dark-theme'


class ThemedIconPaths(NamedTuple):
    # Each entry is the path to an existing file or the empty string
    base: str
    light: str
    dark: str

    @property
    def primary(self) -> str:
        "The path to use when the theme is unknown or when only a single file can be used"
        return self.base or self.light or self.dark

    @property
    def is_themed(self) -> bool:
        "True if more than one variant exists"
        return sum(1 for x in self if x) > 1

    def for_theme(self, is_dark: bool) -> str:
        if is_dark:
            return self.dark or self.base or self.light
        return self.light or self.base or self.dark


def strip_theme_suffix(name: str) -> str:
    root, ext = os.path.splitext(name)
    return root.removesuffix(DARK_THEME_SUFFIX).removesuffix(LIGHT_THEME_SUFFIX) + ext


def escape_theme_suffix(root: str) -> str:
    """
    Ensure that a generated file name root (without extension) does not end
    with a theme suffix, so that it cannot be confused with a theme variant of
    some other icon.
    """
    if root.endswith((LIGHT_THEME_SUFFIX, DARK_THEME_SUFFIX)):
        root += '_'
    return root


def theme_variant_names(name: str) -> tuple[str, str, str]:
    """
    Return the (base, light, dark) variant names for name, which is used
    as is for the base variant, no theme suffix is removed from it.
    """
    root, ext = os.path.splitext(name)
    return name, root + LIGHT_THEME_SUFFIX + ext, root + DARK_THEME_SUFFIX + ext


def themed_icon_paths(path: str) -> ThemedIconPaths:
    """
    Return the paths of the existing theme variants of the icon at path. Any
    theme suffix in path is first removed, so that passing the path to any one
    of the variants finds all of them.
    """
    path = os.path.join(os.path.dirname(path), strip_theme_suffix(os.path.basename(path)))
    return ThemedIconPaths(*(x if os.path.isfile(x) else '' for x in theme_variant_names(path)))


def remove_themed_icon_files(path: str) -> list[tuple[str, OSError]]:
    """
    Remove the icon at path and all its theme variants. Missing files are
    ignored. Returns a list of (path, error) for files that could not be removed.
    """
    failures: list[tuple[str, OSError]] = []
    for x in theme_variant_names(path):
        try:
            os.remove(x)
        except FileNotFoundError:
            pass
        except OSError as err:
            failures.append((x, err))
    return failures


def rename_themed_icon_files(src: str, dest: str) -> None:
    "Rename the icon at src and all its theme variants to dest. Raises OSError on failure."
    for s, d in zip(theme_variant_names(src), theme_variant_names(dest)):
        if os.path.isfile(s):
            atomic_rename(s, d)


def save_themed_icon(src: str, dest_dir: str, dest_name: str, convert: Callable[[str], bytes]) -> None:
    """
    Save the image at src as the icon dest_name in dest_dir. If src has
    light/dark theme variants (for example foo.png and foo-for-dark-theme.png)
    they are all saved, using the same theme suffixes on dest_name. dest_name
    itself is always written, using the base variant if present otherwise the
    light, then the dark variant, so that code that is not theme aware keeps
    working. Variants of dest_name that are not present in src are removed.

    convert is called with the path of each source file and must return the
    data to write. Files are replaced atomically and nothing is changed in
    dest_dir if reading or converting any source file fails. Raises
    ValueError or OSError on failure.
    """
    variants = themed_icon_paths(src)
    if not variants.primary:
        raise ValueError(f'The icon file {src} does not exist')
    # Read everything before changing anything, in case src is in dest_dir
    base_name, light_name, dark_name = theme_variant_names(dest_name)
    data = {base_name: convert(variants.primary)}
    if variants.is_themed:
        if variants.light:
            data[light_name] = convert(variants.light)
        if variants.dark:
            data[dark_name] = convert(variants.dark)
    os.makedirs(dest_dir, exist_ok=True)
    for name, raw in data.items():
        fd, tpath = tempfile.mkstemp(dir=dest_dir, suffix='.tmp')
        try:
            with open(fd, 'wb') as f:
                f.write(raw)
            atomic_rename(tpath, os.path.join(dest_dir, name))
        except BaseException:
            os.remove(tpath)
            raise
    for name in (light_name, dark_name):
        if name not in data:
            try:
                os.remove(os.path.join(dest_dir, name))
            except FileNotFoundError:
                pass


def find_tests() -> TestSuite:
    import shutil
    import unittest

    class TestThemedIcons(unittest.TestCase):
        def setUp(self) -> None:
            self.tdir = tempfile.mkdtemp()

        def tearDown(self) -> None:
            shutil.rmtree(self.tdir)

        def touch(self, *names: str) -> None:
            for name in names:
                with open(os.path.join(self.tdir, name), 'w') as f:
                    f.write(name)

        def p(self, name: str) -> str:
            return os.path.join(self.tdir, name) if name else ''

        def contents(self, subdir: str = '') -> dict[str, str]:
            d = os.path.join(self.tdir, subdir)
            ans = {}
            for x in os.listdir(d):
                if os.path.isfile(q := os.path.join(d, x)):
                    with open(q) as f:
                        ans[x] = f.read()
            return ans

        def test_themed_icon_paths(self) -> None:
            p = self.p
            self.touch('a.png')
            t = themed_icon_paths(p('a.png'))
            self.assertEqual(t, (p('a.png'), '', ''))
            self.assertFalse(t.is_themed)
            self.assertEqual(t.for_theme(True), p('a.png'))
            self.touch('a-for-dark-theme.png')
            for q in ('a.png', 'a-for-dark-theme.png', 'a-for-light-theme.png'):
                t = themed_icon_paths(p(q))
                self.assertEqual(t, (p('a.png'), '', p('a-for-dark-theme.png')))
                self.assertTrue(t.is_themed)
                self.assertEqual(t.primary, p('a.png'))
                self.assertEqual(t.for_theme(True), p('a-for-dark-theme.png'))
                self.assertEqual(t.for_theme(False), p('a.png'))
            self.touch('b-for-light-theme.png', 'b-for-dark-theme.png')
            t = themed_icon_paths(p('b-for-dark-theme.png'))
            self.assertEqual(t, ('', p('b-for-light-theme.png'), p('b-for-dark-theme.png')))
            self.assertEqual(t.primary, p('b-for-light-theme.png'))
            self.assertEqual(themed_icon_paths(p('missing.png')), ('', '', ''))
            self.assertEqual(strip_theme_suffix('x-for-light-theme.jpg'), 'x.jpg')
            self.assertEqual(escape_theme_suffix('x-for-dark-theme'), 'x-for-dark-theme_')
            self.assertEqual(escape_theme_suffix('x'), 'x')

        def test_remove_and_rename(self) -> None:
            p = self.p
            self.touch('a.png', 'a-for-light-theme.png', 'a-for-dark-theme.png', 'ab.png')
            rename_themed_icon_files(p('a.png'), p('c.png'))
            self.assertEqual(sorted(os.listdir(self.tdir)), ['ab.png', 'c-for-dark-theme.png', 'c-for-light-theme.png', 'c.png'])
            self.assertEqual(remove_themed_icon_files(p('c.png')), [])
            self.assertEqual(os.listdir(self.tdir), ['ab.png'])

        def test_save_themed_icon(self) -> None:
            p = self.p
            dest = p('dest')

            def convert(path: str) -> bytes:
                with open(path, 'rb') as f:
                    return f.read()

            def save(src: str, name: str = 'i.png') -> dict[str, str]:
                save_themed_icon(p(src), dest, name, convert)
                return self.contents('dest')

            self.touch('plain.png', 'pair.png', 'pair-for-dark-theme.png', 'lt-for-light-theme.png', 'lt-for-dark-theme.png')
            self.assertEqual(save('plain.png'), {'i.png': 'plain.png'})
            self.assertEqual(save('pair-for-dark-theme.png'), {'i.png': 'pair.png', 'i-for-dark-theme.png': 'pair-for-dark-theme.png'})
            # light+dark without a base still writes the base, and the stale dark variant is replaced
            self.assertEqual(
                save('lt-for-dark-theme.png'),
                {'i.png': 'lt-for-light-theme.png', 'i-for-light-theme.png': 'lt-for-light-theme.png', 'i-for-dark-theme.png': 'lt-for-dark-theme.png'},
            )
            # Switching back to a plain icon removes the old variants
            self.assertEqual(save('plain.png'), {'i.png': 'plain.png'})
            # Re-saving an icon from the destination folder itself does not lose data
            save('pair.png')
            self.assertEqual(save('dest/i-for-dark-theme.png'), {'i.png': 'pair.png', 'i-for-dark-theme.png': 'pair-for-dark-theme.png'})
            # Other icons are untouched
            self.assertEqual(save('plain.png', 'j.png')['i.png'], 'pair.png')

            # A failure to convert any variant changes nothing
            def bad_convert(path: str) -> bytes:
                if 'dark' in path:
                    raise ValueError('bad image')
                return convert(path)

            before = self.contents('dest')
            with self.assertRaises(ValueError):
                save_themed_icon(p('lt-for-light-theme.png'), dest, 'i.png', bad_convert)
            with self.assertRaises(ValueError):
                save_themed_icon(p('missing.png'), dest, 'i.png', convert)
            self.assertEqual(self.contents('dest'), before)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestThemedIcons)
