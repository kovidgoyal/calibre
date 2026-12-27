#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import json
import unittest
from typing import Any
from unittest.mock import patch

from calibre.utils import security_updates
from calibre.utils.security_updates import REMINDER_INTERVAL, is_reminder_due, is_security_check_enabled, parse_feed, reminder_record


def feed(*fixes: Any, format: int = 1) -> bytes:  # ruff: ignore[any-type]
    return json.dumps({'format': format, 'latest': '9.9.9', 'fixes': fixes}).encode()


def fix(fixed_in: str, severity: str = 'critical', title: str = 'title', **kw: Any) -> dict[str, Any]:  # ruff: ignore[any-type]
    return {'fixed_in': fixed_in, 'severity': severity, 'title': title, **kw}


class TestSecurityUpdates(unittest.TestCase):
    def test_parse_feed(self) -> None:
        raw = feed(
            fix('9.3.0', 'high', 'a', cves=['CVE-2026-1111']),
            fix('9.2.1', title='b'),
            fix('9.2.0', title='already fixed'),
            fix('9.1.0', title='older'),
            fix('9.4.0', title='c'),
            fix('9.4.0', 'medium'),
            fix('9.4.0', 'low'),
            fix('9.4', title='bad version'),
            {'severity': 'critical'},
            'junk',
        )
        fixes = parse_feed(raw, (9, 2, 0))
        # most severe first, then most recent, point releases count
        self.assertEqual([f.title for f in fixes], ['c', 'b', 'a'])
        self.assertEqual(fixes[-1].cves, ('CVE-2026-1111',))
        self.assertEqual(parse_feed(raw, (9, 4, 0)), [])
        self.assertEqual(parse_feed(feed(), (9, 2, 0)), [])
        for bad in (feed(format=2), b'[]', b'not json'):
            with self.assertRaises(ValueError, msg=bad):
                parse_feed(bad)

    def test_only_official_binaries(self) -> None:
        for frozen, flatpak, expected in ((True, False, True), (False, False, False), (True, True, False)):
            with patch.object(security_updates, 'isfrozen', frozen), patch('os.path.exists', return_value=flatpak):
                self.assertEqual(is_security_check_enabled(), expected, f'{frozen=} {flatpak=}')

    def test_reminders(self) -> None:
        def fixes(*specs: dict[str, Any]) -> list[Any]:
            return parse_feed(feed(*specs), (1, 0, 0))

        critical = fixes(fix('2.0.0'))
        self.assertTrue(is_reminder_due(critical, None, 100))
        self.assertFalse(is_reminder_due([], None, 100))
        self.assertFalse(is_reminder_due(fixes(fix('2.0.0', 'high')), None, 100))
        bad_records: tuple[Any, ...] = ('x', {'time': 1}, {'time': 'x', 'newest': []}, {'time': 1, 'newest': 2})
        for corrupted in bad_records:
            self.assertTrue(is_reminder_due(critical, corrupted, 100), corrupted)
        record = reminder_record(critical, 100)
        self.assertFalse(is_reminder_due(critical, record, 100 + REMINDER_INTERVAL - 1))
        self.assertTrue(is_reminder_due(critical, record, 100 + REMINDER_INTERVAL))
        self.assertTrue(is_reminder_due(critical, record, 99))
        # a new critical fix is notified immediately, a new high severity one is not
        self.assertTrue(is_reminder_due(fixes(fix('2.0.0'), fix('2.0.1')), record, 101))
        self.assertFalse(is_reminder_due(fixes(fix('2.0.0'), fix('3.0.0', 'high')), record, 101))


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestSecurityUpdates)
