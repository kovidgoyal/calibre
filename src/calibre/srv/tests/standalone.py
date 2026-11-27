#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from calibre.srv.tests.base import SimpleTest


class TestStandalone(SimpleTest):
    def test_remote_user_behind_reverse_proxy_requires_auth(self) -> None:
        from calibre.srv.standalone import main

        with self.assertRaises(SystemExit):
            main(['%prog', '--remote-user-behind-reverse-proxy'])
