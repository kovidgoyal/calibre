#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from functools import partial
from typing import TYPE_CHECKING, Any

from qt.core import QFormLayout, QLabel, QLineEdit, QWidget

from calibre.ai.nvidia import NvidiaAI
from calibre.ai.prefs import decode_secret, encode_secret, pref_for_provider, set_prefs_for_provider
from calibre.ai.utils import configure, model_choice_config_widget, model_choice_strategy_config_widget, plugin_for_name
from calibre.gui2 import error_dialog
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.ai import AICapabilities
    from calibre.ai.nvidia.backend import Model as AIModel
else:
    AIModel = object

pref = partial(pref_for_provider, NvidiaAI.name)


def backend() -> Any:  # ruff: ignore[any-type]
    return plugin_for_name(NvidiaAI.name).builtin_live_module


def available_models() -> dict[str, AIModel] | None:
    # Listing the models NVIDIA offers needs a network request, which can
    # fail. None means the list is unavailable, as opposed to an empty list
    # of models.
    try:
        return backend().get_available_models()
    except Exception:
        return None


def text_models() -> tuple[tuple[str, str], ...]:
    # The (id, name) pairs of the models usable for text tasks. NVIDIA has
    # no human readable model names, so the id is used as the name.
    if (models := available_models()) is None:
        return ()
    b = backend()
    return tuple((m.id, m.id) for m in sorted((m for m in models.values() if b.is_text_model(m)), key=lambda m: primary_sort_key(m.id)))


class ConfigWidget(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        l = QFormLayout(self)
        l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        la = QLabel(
            '<p>'
            + _(
                'You have to create a free account at {0}, then generate an <i>API key</i>.'
                ' The models can be used free of charge, but the number of queries per minute is limited,'
                ' and NVIDIA changes the set of available models often.'
                ' See the NVIDIA <a href="{1}">privacy policy</a> for how your data is handled.'
            ).format(
                '<a href="https://build.nvidia.com">NVIDIA Build</a>',
                'https://www.nvidia.com/en-us/about-nvidia/privacy-policy/',
            )
        )
        la.setWordWrap(True)
        la.setOpenExternalLinks(True)
        l.addRow(la)

        self.api_key_edit = a = QLineEdit(self)
        a.setPlaceholderText(_('An API key is required'))
        l.addRow(_('API &key:'), a)
        if key := pref('api_key'):
            a.setText(decode_secret(key))
        self.model_strategy = ms = model_choice_strategy_config_widget(pref('model_choice_strategy', 'medium'), self)
        l.addRow(_('Model &choice strategy:'), ms)
        self.text_model_choice = tm = model_choice_config_widget(text_models(), pref('text_model', ''), parent=self)
        tm.setToolTip(
            '<p>' + _('The model to use for text queries. If not specified, an appropriate model is chosen automatically based on the "Model choice strategy".')
        )
        l.addRow(_('Model for &text tasks:'), tm)

    def restrict_to_purpose(self, purpose: AICapabilities) -> None:
        lay = self.layout()
        assert isinstance(lay, QFormLayout)
        for w in (self.model_strategy, self.text_model_choice):
            lay.setRowVisible(w, purpose.supports_text_to_text)

    def set_model(self, model_id: str, purpose: AICapabilities) -> bool:
        # Make the specified model be used for text tasks, returning False if
        # NVIDIA does not offer that model.
        if not purpose.supports_text_to_text:
            return False
        tm = self.text_model_choice
        idx = tm.findData(model_id)
        if idx < 0:
            models = available_models()
            if models is not None and model_id not in models:
                return False
            # either the model is offered but not recognized as a text
            # model, or the list of models could not be fetched, so trust
            # the caller
            tm.addItem(model_id, model_id)
            idx = tm.count() - 1
        tm.setCurrentIndex(idx)
        return True

    @property
    def api_key(self) -> str:
        return self.api_key_edit.text().strip()

    @property
    def model_choice_strategy(self) -> str:
        return self.model_strategy.currentData()

    @property
    def text_model(self) -> str:
        return self.text_model_choice.currentData()

    @property
    def settings(self) -> dict[str, str]:
        return {
            'api_key': encode_secret(self.api_key),
            'model_choice_strategy': self.model_choice_strategy,
            'text_model': self.text_model,
        }

    @property
    def is_ready_for_use(self) -> bool:
        return bool(self.api_key)

    def validate(self) -> bool:
        if not self.is_ready_for_use:
            error_dialog(self, _('No API key'), _('You must supply an API key to use NVIDIA.'), show=True)
            return False
        return True

    def save_settings(self) -> None:
        set_prefs_for_provider(NvidiaAI.name, self.settings)


if __name__ == '__main__':
    configure(NvidiaAI.name)
