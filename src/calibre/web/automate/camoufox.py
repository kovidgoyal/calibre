#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""The name of :mod:`calibre.web.automate.camoucat` from before the browser
was renamed from Camoufox to Camoucat, kept for code that still imports it."""

import sys

from calibre.web.automate import camoucat

sys.modules[__name__] = camoucat
