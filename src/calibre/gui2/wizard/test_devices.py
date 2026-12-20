#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest


class TestWizardDevices(unittest.TestCase):
    def test_output_profiles_exist(self) -> None:
        from calibre.customize.profiles import output_profiles
        from calibre.gui2.wizard import get_devices

        known = {p.short_name for p in output_profiles}
        for dev in get_devices():
            with self.subTest(device=dev.__name__):
                self.assertIn(dev.output_profile, known)
                # The wizard only reads output_profile, short_name would be silently ignored
                self.assertNotIn('short_name', vars(dev))


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestWizardDevices)
