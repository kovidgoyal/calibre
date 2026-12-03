#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests for the MTP driver that do not need a connected device.
"""

import unittest
from unittest.mock import patch

from calibre.devices.mtp.driver import UploadProgress


class TestUploadProgress(unittest.TestCase):
    def test_upload_progress(self) -> None:
        reports: list[tuple[float, str]] = []
        now = [100.0]
        with patch('calibre.devices.mtp.driver.time.monotonic', lambda: now[0]):
            p = UploadProgress(lambda frac, msg: reports.append((frac, msg)), 1, 4, 'A Title')
            # Reports within the throttle interval are dropped
            p(10, 100)
            self.assertEqual(reports, [])
            now[0] += 1
            p(50, 100)
            self.assertEqual(len(reports), 1)
            self.assertAlmostEqual(reports[0][0], 1.5 / 4)
            self.assertIn('A Title', reports[0][1])
            p(60, 100)
            self.assertEqual(len(reports), 1)
            # Fractions are clamped and zero sized files do not divide by zero
            now[0] += 1
            p(200, 100)
            self.assertAlmostEqual(reports[-1][0], 2 / 4)
            now[0] += 1
            p(0, 0)
            self.assertAlmostEqual(reports[-1][0], 2 / 4)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestUploadProgress)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
