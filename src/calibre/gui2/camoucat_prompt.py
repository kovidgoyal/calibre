#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""Asking the user for permission before downloading the Camoucat browser,
which is used by some metadata sources and stores, see :mod:`calibre.web.automate`."""

from enum import Enum, auto
from typing import TYPE_CHECKING

from qt.core import QMessageBox, Qt

from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable

    from qt.core import QWidget


class Choice(Enum):
    download = auto()
    do_without = auto()
    cancel = auto()


# Set once the user agrees to camoucat being downloaded, so that they are not
# asked again while the download, which takes a while, is still in progress
download_approved = False


def camoucat_download_needed() -> bool:
    from calibre.web.automate import download_deps
    from calibre.web.automate.metadata import deps

    # Live versions of download_deps older than this calibre lack the function,
    # and those from before the browser was renamed from Camoufox use the old name
    live = deps()
    check: Callable[[], bool] = (
        getattr(live, 'camoucat_download_needed', None) or getattr(live, 'camoufox_download_needed', None) or download_deps.camoucat_download_needed
    )
    return check()


def prompt_needed() -> bool:
    """Whether :func:`ask_to_download_camoucat` would ask the user anything.
    Useful to avoid the work of finding out what needs the browser when it
    does not matter."""
    return not download_approved and camoucat_download_needed()


def ask_to_download_camoucat(parent: QWidget | None, needed_by: str, alternative: str, do_without_text: str) -> Choice:
    """Ask the user for permission to download the Camoucat browser, unless it
    is already installed or the user already agreed to it being downloaded.

    needed_by is HTML saying what needs the browser and why, alternative is a
    sentence describing what happens if the user chooses to do without the
    browser and do_without_text is the text of the button for that choice.
    Must be called in the GUI thread.
    """
    global download_approved
    if not prompt_needed():
        return Choice.download
    d = QMessageBox(parent)
    d.setIcon(QMessageBox.Icon.Question)
    d.setWindowTitle(_('Download the Camoucat browser?'))
    d.setTextFormat(Qt.TextFormat.RichText)
    d.setText('<p>' + needed_by)
    d.setInformativeText(
        '<p>'
        + _(
            'Camoucat is a modified version of the Firefox browser that calibre runs invisibly in the background.'
            ' It is not installed yet, so calibre must download it. The download is over a gigabyte in size'
            ' and is installed separately from any other browsers you have. Until the download completes, the browser cannot be used.'
        )
        + '<p>'
        + _('Do you want to download Camoucat?')
        + ' '
        + alternative
    )
    download_button = d.addButton(_('&Download Camoucat'), QMessageBox.ButtonRole.AcceptRole)
    do_without_button = d.addButton(do_without_text, QMessageBox.ButtonRole.DestructiveRole)
    cancel_button = d.addButton(QMessageBox.StandardButton.Cancel)
    d.setDefaultButton(download_button)
    d.setEscapeButton(cancel_button)
    d.exec()
    clicked = d.clickedButton()
    if clicked is download_button:
        download_approved = True
        return Choice.download
    if clicked is do_without_button:
        return Choice.do_without
    return Choice.cancel
