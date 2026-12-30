#!/usr/bin/env python
# License: GPL v3 Copyright: 2020, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
import tempfile
from typing import TYPE_CHECKING, overload

from calibre.constants import cache_dir, config_dir
from calibre.utils.config import JSONConfig
from calibre.utils.date import isoformat, utcnow
from calibre.utils.filenames import atomic_rename
from calibre.utils.lock import ExclusiveFile

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from calibre.gui2.viewer import ViewerProfileSettings

vprefs = JSONConfig('viewer-webengine')
viewer_config_dir = os.path.join(config_dir, 'viewer')
vprefs.defaults['session_data'] = {}
vprefs.defaults['local_storage'] = {}
vprefs.defaults['main_window_state'] = None
vprefs.defaults['main_window_geometry'] = None
vprefs.defaults['old_prefs_migrated'] = False
vprefs.defaults['bookmarks_sort'] = 'title'
vprefs.defaults['highlight_export_format'] = 'txt'
vprefs.defaults['auto_update_lookup'] = True
vprefs.defaults['saved_window_sizes'] = {}


def saved_window_sizes() -> dict[str, tuple[int, int]]:
    ans = {}
    for name, size in (vprefs['saved_window_sizes'] or {}).items():
        try:
            width, height = map(int, size)
        except Exception:
            continue
        if width > 0 and height > 0:
            ans[name] = width, height
    return ans


def save_window_size(name: str, size: tuple[int, int] | None) -> None:
    "Save size under name, or, when size is None, delete the size saved under name"
    sizes = saved_window_sizes()
    if size is None:
        sizes.pop(name, None)
    else:
        sizes[name] = int(size[0]), int(size[1])
    vprefs['saved_window_sizes'] = sizes


@overload
def get_session_pref(name: str, default: None = None, group: str | None = 'standalone_misc_settings') -> object: ...
@overload
def get_session_pref(name: str, default: bool, group: str | None = 'standalone_misc_settings') -> bool: ...
@overload
def get_session_pref(name: str, default: str, group: str | None = 'standalone_misc_settings') -> str: ...
@overload
def get_session_pref[T](name: str, default: Sequence[T], group: str | None = 'standalone_misc_settings') -> Sequence[T]: ...
@overload
def get_session_pref[T](name: str, default: T, group: str | None = 'standalone_misc_settings') -> T: ...
def get_session_pref(name: str, default: object = None, group: str | None = 'standalone_misc_settings') -> object:
    sd = vprefs['session_data']
    g = sd.get(group, {}) if group else sd
    return g.get(name, default)


def set_session_pref(name: str, val: object = None, group: str | None = 'standalone_misc_settings') -> None:
    sd = vprefs['session_data']
    g = sd.get(group, {}) if group else sd
    if val is None:
        g.pop(name, None)
    else:
        g[name] = val
    vprefs['session_data'] = sd


def reading_rates_path() -> str:
    return os.path.join(cache_dir(), 'viewer-reading-rates.json')


def get_existing_reading_rates() -> dict[str, object]:
    path = reading_rates_path()
    existing = {}
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError:
        pass
    else:
        try:
            existing = json.loads(raw)
        except Exception:
            pass
    return existing


def write_atomically(path: str, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as f:
        f.write(data)
    try:
        atomic_rename(f.name, path)
    except OSError:
        os.remove(f.name)
        raise


def save_reading_rates(key: str, rates: object) -> None:
    path = reading_rates_path()
    try:
        # Other viewer processes could be updating the rates for other books
        with ExclusiveFile(path + '.lock'):
            existing = get_existing_reading_rates()
            existing.pop(key, None)
            existing[key] = rates
            while len(existing) > 50:
                expired = next(iter(existing))
                del existing[expired]
            write_atomically(path, json.dumps(existing, indent=2).encode('utf-8'))
    except Exception:
        import traceback

        traceback.print_exc()


def load_reading_rates(key: str) -> object:
    existing = get_existing_reading_rates()
    return existing.get(key)


def delete_all_reading_rates() -> None:
    path = reading_rates_path()
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        import traceback

        traceback.print_exc()


def expand_profile_user_names(user_names: Iterable[str]) -> set[str]:
    user_names = set(user_names)
    sau = get_session_pref('sync_annots_user', default='')
    if sau:
        if sau == '*':
            sau = 'user:'
        if 'viewer:' in user_names:
            user_names.add(sau)
        elif sau in user_names:
            user_names.add('viewer:')
    return user_names


def load_viewer_profiles(*user_names: str) -> dict[str, ViewerProfileSettings]:
    names = expand_profile_user_names(user_names)
    ans = {}
    try:
        with open(os.path.join(viewer_config_dir, 'profiles.json'), 'rb') as f:
            raw = json.loads(f.read())
    except FileNotFoundError:
        return ans
    for uname, profiles in raw.items():
        if uname in names:
            for profile_name, profile in profiles.items():
                if profile_name not in ans or ans[profile_name]['__timestamp__'] <= profile['__timestamp__']:
                    ans[profile_name] = profile
    return ans


def save_viewer_profile(profile_name: str, profile: str | bytes | Mapping[str, object] | None, *user_names: str) -> None:
    names = expand_profile_user_names(user_names)
    if isinstance(profile, (str, bytes)):
        profile = json.loads(profile)
    if isinstance(profile, dict):
        profile['__timestamp__'] = isoformat(utcnow())
        from calibre.gui2.viewer.toolbars import DEFAULT_ACTIONS, current_actions

        ca = current_actions()
        s = {}
        if ca != DEFAULT_ACTIONS:
            s['toolbar-actions'] = ca
        if s:
            profile['__standalone_extra_settings__'] = s
    try:
        with open(os.path.join(viewer_config_dir, 'profiles.json'), 'rb') as f:
            raw = json.loads(f.read())
    except FileNotFoundError:
        raw = {}
    for name in names:
        if isinstance(profile, dict):
            raw.setdefault(name, {})[profile_name] = profile
        elif name in raw:
            raw[name].pop(profile_name, None)
    write_atomically(os.path.join(viewer_config_dir, 'profiles.json'), json.dumps(raw, indent=2, sort_keys=True).encode())
