#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Check for security fixes that are newer than the running version of calibre.

This is only for the official calibre binaries, distributions manage security
updates for their own packages.
"""

import json
import os
import re
import time
from typing import Any, NamedTuple

from calibre.constants import isfrozen, numeric_version
from calibre.utils.https import get_https_resource_securely

SECURITY_FEED_URL = 'https://calibre-ebook.com/security.json'
FEED_FORMAT = 1
# Only these severities are brought to the attention of the user, in decreasing
# order of severity. Lesser ones are covered by the normal update notification.
NOTIFY_SEVERITIES = ('critical', 'high')
REMINDER_INTERVAL = 7 * 24 * 60 * 60  # seconds


class SecurityFix(NamedTuple):
    fixed_in: tuple[int, ...]
    severity: str
    title: str
    cves: tuple[str, ...]


def is_security_check_enabled() -> bool:
    # Flatpak packages the official binaries, but has its own update mechanism
    return isfrozen and not os.path.exists('/.flatpak-info')


def parse_feed(raw: bytes, current_version: tuple[int, ...] = numeric_version) -> list[SecurityFix]:
    """
    Return the fixes from the feed that are serious enough to notify the user
    about and are not present in current_version. Most severe and most recent
    fixes are first. Malformed entries are ignored.
    """
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('format') != FEED_FORMAT:
        raise ValueError('The security feed is in an unknown format')
    ans = []
    for x in data['fixes']:
        try:
            severity, title, version = x['severity'], x['title'], x['fixed_in']
            if severity not in NOTIFY_SEVERITIES or not isinstance(title, str) or re.fullmatch(r'\d+\.\d+\.\d+', version) is None:
                continue
            fixed_in = tuple(map(int, version.split('.')))
            cves = tuple(c for c in x.get('cves', ()) if isinstance(c, str))
        except AttributeError, KeyError, TypeError:
            continue
        if fixed_in > current_version:
            ans.append(SecurityFix(fixed_in, severity, title, cves))
    ans.sort(key=lambda f: f.fixed_in, reverse=True)
    ans.sort(key=lambda f: NOTIFY_SEVERITIES.index(f.severity))
    return ans


def get_security_fixes() -> list[SecurityFix]:
    # cacerts=None means verify against the public certificate authorities, as
    # calibre-ebook.com does not use the private calibre certificate authority
    return parse_feed(get_https_resource_securely(SECURITY_FEED_URL, cacerts=None))


def has_critical_fix(fixes: list[SecurityFix]) -> bool:
    return any(f.severity == 'critical' for f in fixes)


def reminder_record(fixes: list[SecurityFix], now: float | None = None) -> dict[str, Any]:
    "What to remember when the user has been shown a notification about these fixes"
    newest = max((f.fixed_in for f in fixes if f.severity == 'critical'), default=(0, 0, 0))
    return {'newest': list(newest), 'time': time.time() if now is None else now}


def is_reminder_due(fixes: list[SecurityFix], record: dict[str, Any] | None, now: float | None = None) -> bool:
    "Whether the user should be interrupted with a notification about these fixes"
    if not has_critical_fix(fixes):
        return False
    if not record:
        return True
    current = reminder_record(fixes, now)
    try:
        elapsed = current['time'] - record['time']
        has_newer_fix = current['newest'] > list(record['newest'])
    except KeyError, TypeError:
        return True  # the saved record is corrupted
    # a negative elapsed time means the system clock was changed
    return has_newer_fix or elapsed >= REMINDER_INTERVAL or elapsed < 0
