#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING

from calibre.customize import AIProviderPlugin
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.ai import AICapabilities
else:
    AICapabilities = object


class NvidiaAI(AIProviderPlugin):
    name = 'NVIDIA'
    version = (1, 0, 0)
    description = _('Free of charge access to AI models hosted by NVIDIA')
    author = 'Kovid Goyal'
    builtin_live_module_name = 'calibre.ai.nvidia.backend'

    @property
    def capabilities(self) -> AICapabilities:
        from calibre.ai import AICapabilities

        return AICapabilities.text_to_text
