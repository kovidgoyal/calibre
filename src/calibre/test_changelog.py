#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import runpy
import unittest
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

PARSER = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'setup', 'changelog.py')


@unittest.skipUnless(os.path.exists(PARSER), 'the changelog parser is only available when running from source')
class TestChangelog(unittest.TestCase):
    def parse(self, *lines: str) -> dict[str, Any]:
        parse: Callable[..., list[dict[str, Any]]] = runpy.run_path(PARSER)['parse']
        raw = '\n'.join(('{{{ 1.0.0 2026-01-01', ':: bug fixes', *lines, '}}}'))
        return parse(raw, parse_dates=False)[0]

    def test_security_annotations(self) -> None:
        from calibre.linux import make_appdata_releases

        revision = self.parse(
            '- [security:low] One (CVE-2026-1111)',
            '- [major security:critical 123] Two',
            '',
            '  Also CVE-2026-22222 and CVE-2026-1111',
            '',
            '- [456] Three',
        )
        one, two, three = revision['bug fixes']
        self.assertEqual(one['security'], 'low')
        self.assertEqual(one['title'], 'One (CVE-2026-1111)')
        self.assertEqual((two['security'], two['type'], two['tickets']), ('critical', 'major', [123]))
        self.assertNotIn('security', three)
        self.assertEqual(one['cves'], ['CVE-2026-1111'])
        self.assertEqual(two['cves'], ['CVE-2026-22222', 'CVE-2026-1111'])
        self.assertNotIn('cves', three)
        # the last item of an entry is finalized like all others
        last = self.parse('- Five', '', '  Fixes CVE-2026-3333', '')['bug fixes'][0]
        self.assertEqual((last['description'], last['cves']), ('Fixes CVE-2026-3333', ['CVE-2026-3333']))

        release = make_appdata_releases([revision])[0]
        self.assertEqual(release.get('urgency'), 'critical')
        self.assertEqual([x.text for x in release.findall('issues/issue')], ['CVE-2026-1111', 'CVE-2026-22222'])
        self.assertIn('Security (low): One', ''.join(release.find('description').itertext()))

        release = make_appdata_releases([self.parse('- Four')])[0]
        self.assertIsNone(release.get('urgency'))
        self.assertIsNone(release.find('issues'))

        for bad in ('security', 'security:', 'security:severe', 'security:low security:high'):
            with self.assertRaises(ValueError, msg=bad):
                self.parse(f'- [{bad}] title')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestChangelog)
