#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import gc
from functools import partial
from typing import TYPE_CHECKING

from qt.core import Qt

from calibre.gui2 import Dispatcher
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.tools import fetch_scheduled_recipe
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.gui2.tools import RecipeFetchArg
    from calibre.ptempfile import PersistentTemporaryFile
    from calibre.utils.ipc.job import BaseJob


class FetchNewsAction(InterfaceAction):
    name = 'Fetch News'
    action_spec = (
        _('Fetch news'),
        'news.png',
        _('Download news in e-book form from various websites all over the world'),
        _('F'),
    )

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        self.qaction.setEnabled(enabled)
        self.menuless_qaction.setEnabled(enabled)

    def genesis(self) -> None:
        self.conversion_jobs: dict[BaseJob, tuple[list[PersistentTemporaryFile], str, RecipeFetchArg]] = {}

    def init_scheduler(self) -> None:
        from calibre.gui2.dialogs.scheduler import Scheduler

        self.scheduler = Scheduler(self.gui)
        self.scheduler.start_recipe_fetch.connect(self.download_scheduled_recipe, type=Qt.ConnectionType.QueuedConnection)
        self.qaction.setMenu(self.scheduler.news_menu)
        self.qaction.triggered.connect(self.scheduler.show_dialog)

    def initialization_complete(self) -> None:
        self.connect_scheduler()

    def connect_scheduler(self) -> None:
        self.scheduler.delete_old_news.connect(self.gui.library_view.model().delete_books_by_id, type=Qt.ConnectionType.QueuedConnection)

    def download_custom_recipe(self, title: str, urn: str) -> None:
        from calibre.gui2.dialogs.scheduler import confirm_camoucat_download

        if not confirm_camoucat_download(self.scheduler.recipe_model, (urn,)):
            return
        arg: RecipeFetchArg = {'title': title, 'urn': urn, 'username': None, 'password': None}
        func, args, desc, fmt, temp_files = fetch_scheduled_recipe(arg)
        job = self.gui.job_manager.run_job(Dispatcher(self.custom_recipe_fetched), func, args=args, description=desc)
        self.conversion_jobs[job] = (temp_files, fmt, arg)
        self.gui.status_bar.show_message(_('Fetching news from ') + arg['title'], 2000)

    def custom_recipe_fetched(self, job: BaseJob) -> None:
        temp_files, fmt, arg = self.conversion_jobs.pop(job)
        fname = temp_files[0].name
        if job.failed:
            return self.gui.job_exception(job)
        self.gui.library_view.model().add_news(fname, arg)

    def download_scheduled_recipe(self, arg: RecipeFetchArg) -> None:
        func, args, desc, fmt, temp_files = fetch_scheduled_recipe(arg)
        job = self.gui.job_manager.run_job(Dispatcher(self.scheduled_recipe_fetched), func, args=args, description=desc)
        self.conversion_jobs[job] = (temp_files, fmt, arg)
        self.gui.status_bar.show_message(_('Fetching news from ') + arg['title'], 2000)

    def scheduled_recipe_fetched(self, job: BaseJob) -> None:
        temp_files, fmt, arg = self.conversion_jobs.pop(job)
        fname = temp_files[0].name
        if job.failed:
            self.scheduler.recipe_download_failed(arg)
            return self.gui.job_exception(job, retry_func=partial(self.scheduler.download_clicked, arg['urn']))
        id = self.gui.library_view.model().add_news(fname, arg)
        assert id is not None

        # Arg may contain a "keep_issues" variable. If it is non-zero,
        # delete all but newest x issues.
        try:
            keep_issues = int(arg['keep_issues'])
        except Exception:
            keep_issues = 0
        if keep_issues > 0:
            ids_with_tag = sorted(
                self.gui.current_db.tags_older_than(arg['title'], None, must_have_tag=_('News'), must_have_authors=['calibre']),
                reverse=True,
            )
            ids_to_delete = ids_with_tag[keep_issues:]
            if ids_to_delete:
                self.gui.library_view.model().delete_books_by_id(ids_to_delete)

        self.gui.library_view.model().beginResetModel(), self.gui.library_view.model().endResetModel()
        sync = self.gui.news_to_be_synced
        sync.add(id)
        self.gui.news_to_be_synced = sync
        self.scheduler.recipe_downloaded(arg)
        self.gui.status_bar.show_message(arg['title'] + _(' fetched.'), 3000)
        self.gui.email_news(id)
        self.gui.sync_news()
        gc.collect()
