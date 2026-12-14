#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

from collections import defaultdict
from io import BytesIO
from threading import Thread
from typing import TYPE_CHECKING, NamedTuple

from qt.core import QComboBox, QDateTime, QDialog, QDialogButtonBox, QFont, QGridLayout, QIcon, QLabel, QProgressBar, QSize, QStyle, Qt, QVBoxLayout, pyqtSignal

from calibre import human_readable, prints
from calibre.constants import DEBUG
from calibre.db import _get_next_series_num_for_list
from calibre.ebooks.metadata import authors_to_string, string_to_authors, title_sort
from calibre.ebooks.metadata.opf2 import OPF
from calibre.gui2 import UNDEFINED_QDATETIME, FunctionDispatcher, error_dialog, gprefs, info_dialog
from calibre.gui2.custom_column_widgets import populate_metadata_page
from calibre.gui2.dialogs.metadata_bulk_ui import Ui_MetadataBulkDialog
from calibre.gui2.dialogs.tag_editor import TagEditor
from calibre.gui2.widgets import LineEditECM
from calibre.startup import connect_lambda
from calibre.utils.config import dynamic, prefs, tweaks
from calibre.utils.date import internal_iso_format_string, qt_to_dt
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, ngettext
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import datetime

    from qt.core import QAbstractButton, QWidget

    from calibre.db.legacy import LibraryDatabase
    from calibre.ebooks.metadata.author_mapper import CompiledRules
    from calibre.ebooks.metadata.tag_mapper import Rule
    from calibre.gui2.custom_column_widgets import BulkBase
    from calibre.gui2.library.models import BooksModel
    from calibre.gui2.tag_mapper import RulesDialog as RulesDialogBase


null = object()


class Settings(NamedTuple):
    remove_all: bool
    remove: list[str]
    add: list[str]
    au: str
    aus: str
    do_aus: bool
    rating: int
    pub: str
    do_series: bool
    do_autonumber: bool
    do_swap_ta: bool
    do_remove_conv: bool
    do_auto_author: bool
    series: str
    do_series_restart: bool
    series_start_value: float
    series_increment: float
    do_title_case: bool
    cover_action: str | None
    clear_series: bool
    clear_pub: bool
    pubdate: datetime | None
    adddate: datetime | None
    do_title_sort: bool
    languages: list[str]
    clear_languages: bool
    restore_original: bool
    comments: str | object
    generate_cover_settings: Mapping[str, object] | None
    read_file_metadata: bool
    casing_algorithm: str
    do_compress_cover: bool
    compress_cover_quality: int
    tag_map_rules: Sequence[Rule]
    author_map_rules: Sequence[Rule]
    publisher_map_rules: Sequence[Rule]
    series_map_rules: Sequence[Rule]
    # Set from author_map_rules in MyBlockingBusy.do_all()
    compiled_author_map_rules: CompiledRules = ()


class Caser(LineEditECM):
    def __init__(self, title: str) -> None:
        self.title = title

    def text(self) -> str:
        return self.title

    def setText(self, a0: str | None) -> None:
        self.title = a0 or ''

    def hasSelectedText(self) -> bool:
        return False


class MyBlockingBusy(QDialog):  # {{{
    all_done = pyqtSignal()
    progress_update = pyqtSignal(int)
    progress_finished_cur_step = pyqtSignal()
    progress_next_step_range = pyqtSignal(int)

    def __init__(
        self,
        args: Settings,
        ids: list[int],
        db: LibraryDatabase,
        refresh_books: set[int],
        cc_widgets: Iterable[BulkBase],
        s_r_func: Callable[[int], bool | None],
        do_sr: object,
        sr_calls: dict[str, dict[int, object]],
        parent: QWidget | None = None,
        window_title: str = _('Working'),
    ) -> None:
        QDialog.__init__(self, parent)

        self._layout = l = QVBoxLayout()
        self.setLayout(l)
        self.cover_sizes = {'old': 0, 'new': 0}
        # Every Path that will be taken in do_all
        options = [
            args.cover_action == 'fromfmt' or args.read_file_metadata,
            args.do_swap_ta,
            args.do_title_case and not args.do_swap_ta,
            args.do_title_sort,
            bool(args.au),
            args.do_auto_author,
            bool(args.aus) and args.do_aus,
            args.cover_action in {'remove', 'generate', 'trim', 'clone', 'ai_generate'},
            args.restore_original,
            args.rating != -1,
            args.clear_pub,
            bool(args.pub),
            args.clear_series,
            args.pubdate is not None,
            args.adddate is not None,
            args.do_series,
            bool(args.series) and args.do_autonumber,
            args.comments is not null,
            args.do_remove_conv,
            args.clear_languages,
            args.remove_all,
            bool(do_sr),
            args.do_compress_cover,
        ]
        self.selected_options = sum(options)
        if args.tag_map_rules:
            self.selected_options += 1
        if args.author_map_rules:
            self.selected_options += 1
        if args.publisher_map_rules:
            self.selected_options += 1
        if args.series_map_rules:
            self.selected_options += 1
        if DEBUG:
            print(f'Number of steps for bulk metadata: {self.selected_options}')
            print('Optionslist: ')
            print(options)

        self.msg = QLabel(_('Processing %d books, please wait...') % len(ids))
        self._label_font = QFont()
        self._label_font.setPointSize(self._label_font.pointSize() + 8)
        self.msg.setFont(self._label_font)
        self.current_step_pb = QProgressBar(self)
        self.current_step_pb.setFormat(_('Current step progress: %p %'))
        if self.selected_options > 1:
            # More than one Option needs to be done! Add Overall ProgressBar
            self.overall_pb = QProgressBar(self)
            self.overall_pb.setRange(0, self.selected_options)
            self.overall_pb.setValue(0)
            self.overall_pb.setFormat(_('Step %v/%m'))
            self._layout.addWidget(self.overall_pb)
            self._layout.addSpacing(15)
        self.current_option = 0
        self.current_step_value = 0
        self._layout.addWidget(self.current_step_pb)
        self._layout.addSpacing(15)
        self._layout.addWidget(self.msg, 0, Qt.AlignmentFlag.AlignHCenter)
        self.setWindowTitle(window_title + '...')
        self.setMinimumWidth(200)
        self.resize(self.sizeHint())
        self.error = None
        self.all_done.connect(self.on_all_done, type=Qt.ConnectionType.QueuedConnection)
        self.progress_update.connect(self.on_progress_update, type=Qt.ConnectionType.QueuedConnection)
        self.progress_finished_cur_step.connect(self.on_progress_finished_cur_step, type=Qt.ConnectionType.QueuedConnection)
        self.progress_next_step_range.connect(self.on_progress_next_step_range, type=Qt.ConnectionType.QueuedConnection)
        self.args, self.ids = args, ids
        self.db, self.cc_widgets = db, cc_widgets
        self.s_r_func = FunctionDispatcher(s_r_func)
        self.do_sr = do_sr
        self.sr_calls = sr_calls
        self.refresh_books = refresh_books

    def accept(self) -> None:
        pass

    def reject(self) -> None:
        pass

    def on_progress_update(self, processed_steps: int) -> None:
        """
        This signal should be emitted if a step can be traced with numbers.
        """
        self.current_step_value += processed_steps
        self.current_step_pb.setValue(self.current_step_value)

    def on_progress_finished_cur_step(self) -> None:
        if self.selected_options > 1:
            self.current_option += 1
            self.overall_pb.setValue(self.current_option)

    def on_progress_next_step_range(self, steps_of_progress: int) -> None:
        """
        If steps_of_progress equals 0 results this in a indetermined ProgressBar
        Otherwise the range is from 0..steps_of_progress
        """
        self.current_step_value = 0
        self.current_step_pb.setRange(0, steps_of_progress)

    def on_all_done(self) -> None:
        if not self.error:
            # The cc widgets can only be accessed in the GUI thread
            try:
                for w in self.cc_widgets:
                    w.commit(self.ids)
            except Exception as err:
                import traceback

                self.error = (err, traceback.format_exc())
        QDialog.accept(self)

    def exec(self) -> int:
        self._worker = Thread(target=self.do_it)
        self._worker.start()
        return QDialog.exec(self)

    exec_ = exec

    def do_it(self) -> None:
        try:
            self.do_all()
        except Exception as err:
            import traceback

            try:
                err = str(err)
            except Exception:
                err = repr(err)
            self.error = (err, traceback.format_exc())

        self.all_done.emit()

    def read_file_metadata(self, args: Settings) -> None:
        from calibre.utils.ipc.simple_worker import offload_worker

        db = self.db.new_api
        worker = offload_worker()
        try:
            self.progress_next_step_range.emit(len(self.ids))
            for book_id in self.ids:
                fmts = db.formats(book_id, verify_formats=False)
                paths = list(filter(None, [db.format_abspath(book_id, fmt) for fmt in fmts]))
                if paths:
                    ret = worker(
                        'calibre.ebooks.metadata.worker',
                        'read_metadata_bulk',
                        args.read_file_metadata,
                        args.cover_action == 'fromfmt',
                        paths,
                    )
                    if ret['tb'] is not None:
                        prints(ret['tb'])
                    else:
                        ans = ret['result']
                        opf, cdata = ans['opf'], ans['cdata']
                        if opf is not None:
                            try:
                                mi = OPF(BytesIO(opf), populate_spine=False, try_to_guess_cover=False).to_book_metadata()
                            except Exception:
                                import traceback

                                traceback.print_exc()
                            else:
                                db.set_metadata(book_id, mi, allow_case_change=True)
                        if cdata is not None:
                            try:
                                db.set_cover({book_id: cdata})
                            except Exception:
                                import traceback

                                traceback.print_exc()
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()
        finally:
            worker.shutdown()

    def do_all(self) -> None:
        cache = self.db.new_api
        args = self.args
        from_file = args.cover_action == 'fromfmt' or args.read_file_metadata
        if args.author_map_rules:
            from calibre.ebooks.metadata.author_mapper import compile_rules

            args = args._replace(compiled_author_map_rules=compile_rules(args.author_map_rules))
        if from_file:
            old = prefs['read_file_metadata']
            if not old:
                prefs['read_file_metadata'] = True
            try:
                self.read_file_metadata(args)
            finally:
                if old != prefs['read_file_metadata']:
                    prefs['read_file_metadata'] = old

        def change_title_casing(val: str) -> str:
            caser = Caser(val)
            getattr(caser, args.casing_algorithm)()
            return caser.title

        # Title and authors
        if args.do_swap_ta:
            self.progress_next_step_range.emit(3)
            title_map = cache.all_field_for('title', self.ids)
            authors_map = cache.all_field_for('authors', self.ids)
            self.progress_update.emit(1)

            def new_title(authors: Sequence[str]) -> str:
                ans = authors_to_string(authors)
                return change_title_casing(ans) if args.do_title_case else ans

            new_title_map = {bid: new_title(authors) for bid, authors in authors_map.items()}
            new_authors_map = {bid: string_to_authors(title) for bid, title in title_map.items()}
            self.progress_update.emit(1)
            cache.set_field('authors', new_authors_map)
            cache.set_field('title', new_title_map)
            self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        if args.do_title_case and not args.do_swap_ta:
            self.progress_next_step_range.emit(0)
            title_map = cache.all_field_for('title', self.ids)
            cache.set_field('title', {bid: change_title_casing(title) for bid, title in title_map.items()})
            self.progress_finished_cur_step.emit()

        if args.do_title_sort:
            self.progress_next_step_range.emit(2)
            lang_map = cache.all_field_for('languages', self.ids)
            title_map = cache.all_field_for('title', self.ids)
            self.progress_update.emit(1)

            def get_sort(book_id: int) -> str:
                if args.languages:
                    lang = args.languages[0]
                else:
                    try:
                        lang = lang_map[book_id][0]
                    except KeyError, IndexError, TypeError, AttributeError:
                        lang = 'eng'
                return title_sort(title_map[book_id], lang=lang)

            cache.set_field('sort', {bid: get_sort(bid) for bid in self.ids})
            self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        if args.au:
            self.progress_next_step_range.emit(0)
            self.processed_books = 0
            authors = string_to_authors(args.au)
            cache.set_field('authors', {bid: authors for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.do_auto_author:
            self.progress_next_step_range.emit(0)
            aus_map = cache.author_sort_strings_for_books(self.ids)
            cache.set_field('author_sort', {book_id: ' & '.join(aus_map[book_id]) for book_id in aus_map})
            self.progress_finished_cur_step.emit()

        if args.aus and args.do_aus:
            self.progress_next_step_range.emit(0)
            cache.set_field('author_sort', {bid: args.aus for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.author_map_rules:
            self.progress_next_step_range.emit(0)
            from calibre.ebooks.metadata.author_mapper import map_authors

            authors_map = cache.all_field_for('authors', self.ids)
            changed, sorts = {}, {}
            for book_id, authors in authors_map.items():
                new_authors = map_authors(authors, args.compiled_author_map_rules)
                if tuple(new_authors) != tuple(authors):
                    changed[book_id] = new_authors
                    sorts[book_id] = cache.author_sort_from_authors(new_authors)
            cache.set_field('authors', changed)
            cache.set_field('author_sort', sorts)
            self.progress_finished_cur_step.emit()

        # Covers
        if args.cover_action == 'remove':
            self.progress_next_step_range.emit(0)
            cache.set_cover({bid: None for bid in self.ids})
            self.progress_finished_cur_step.emit()

        elif args.cover_action == 'generate':
            self.progress_next_step_range.emit(len(self.ids))
            from calibre.ebooks.covers import generate_cover

            for book_id in self.ids:
                mi = self.db.get_metadata(book_id, index_is_id=True)
                cdata = generate_cover(mi, prefs=args.generate_cover_settings)
                cache.set_cover({book_id: cdata})
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        elif args.cover_action == 'trim':
            self.progress_next_step_range.emit(len(self.ids))
            from calibre.utils.img import image_from_data, image_to_data, remove_borders_from_image

            for book_id in self.ids:
                cdata = cache.cover(book_id)
                if cdata:
                    img = image_from_data(cdata)
                    nimg = remove_borders_from_image(img)
                    if nimg is not img:
                        cdata = image_to_data(nimg)
                        cache.set_cover({book_id: cdata})
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        elif args.cover_action == 'clone':
            self.progress_next_step_range.emit(len(self.ids))
            cdata = None
            for book_id in self.ids:
                cdata = cache.cover(book_id)
                if cdata:
                    break
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

            if cdata:
                self.progress_next_step_range.emit(0)
                cache.set_cover({bid: cdata for bid in self.ids if bid != book_id})
                self.progress_finished_cur_step.emit()

        elif args.cover_action == 'ai_generate':
            self.progress_next_step_range.emit(len(self.ids))
            from calibre.ai import ImageGenerationOptions
            from calibre.ai.prefs import plugin_for_purpose
            from calibre.gui2.dialogs.llm_cover import COVER_PURPOSE, build_generation_prompt, cover_prefs, style_by_name

            plugin = plugin_for_purpose(COVER_PURPOSE)
            if plugin is None or not plugin.is_ready_for_use:
                raise Exception(_('No AI provider capable of image generation is configured.'))
            p = cover_prefs()
            options = ImageGenerationOptions(aspect_ratio=p['aspect_ratio'])
            prompt_text = style_by_name(p['last_style']).template
            for book_id in self.ids:
                mi = self.db.get_metadata(book_id, index_is_id=True)
                prompt = build_generation_prompt(
                    mi,
                    prompt_text,
                    bool(p['include_title']),
                    bool(p['include_authors']),
                    bool(p['include_series']),
                    bool(p['include_comments']),
                )
                res = plugin.generate_image(prompt, options=options)
                if res.exception is not None:
                    details = f'\n{res.error_details}' if res.error_details else ''
                    raise Exception(_('Failed to generate cover: {}{}').format(res.exception, details))
                if res.image is not None:
                    cache.set_cover({book_id: res.image.data})
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        if args.restore_original:
            self.progress_next_step_range.emit(len(self.ids))
            for book_id in self.ids:
                formats = cache.formats(book_id)
                originals = tuple(x.upper() for x in formats if x.upper().startswith('ORIGINAL_'))
                for ofmt in originals:
                    cache.restore_original_format(book_id, ofmt)
                self.progress_update.emit(1)
            self.progress_finished_cur_step.emit()

        # Various fields
        if args.rating != -1:
            self.progress_next_step_range.emit(0)
            cache.set_field('rating', {bid: args.rating for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.clear_pub:
            self.progress_next_step_range.emit(0)
            cache.set_field('publisher', {bid: '' for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.pub:
            self.progress_next_step_range.emit(0)
            cache.set_field('publisher', {bid: args.pub for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.publisher_map_rules:
            self.progress_next_step_range.emit(0)
            from calibre.ebooks.metadata.tag_mapper import map_tags

            publishers_map = cache.all_field_for('publisher', self.ids)
            changed = {}
            for book_id, publisher in publishers_map.items():
                if publisher is None:  # map_tags() fails on None
                    continue
                new_publishers = map_tags([publisher], args.publisher_map_rules, separator='')
                new_publisher = new_publishers[0] if new_publishers else ''
                if new_publisher != publisher:
                    changed[book_id] = new_publisher
            cache.set_field('publisher', changed)
            self.progress_finished_cur_step.emit()

        if args.series_map_rules:
            self.progress_next_step_range.emit(0)
            from calibre.ebooks.metadata.tag_mapper import map_tags

            series_map = cache.all_field_for('series', self.ids)
            changed = {}
            for book_id, series in series_map.items():
                if series is None:  # map_tags() fails on None
                    continue
                new_series = map_tags([series], args.series_map_rules, separator='')
                new_series = new_series[0] if new_series else ''
                if new_series != series:
                    changed[book_id] = new_series
            cache.set_field('series', changed)
            self.progress_finished_cur_step.emit()

        if args.clear_series:
            self.progress_next_step_range.emit(0)
            cache.set_field('series', {bid: '' for bid in self.ids})
            cache.set_field('series_index', {bid: 1.0 for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.pubdate is not None:
            self.progress_next_step_range.emit(0)
            cache.set_field('pubdate', {bid: args.pubdate for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.adddate is not None:
            self.progress_next_step_range.emit(0)
            cache.set_field('timestamp', {bid: args.adddate for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.do_series:
            self.progress_next_step_range.emit(0)
            current_indices: dict[int, float] = {} if args.do_series_restart else cache.get_next_series_num_for(args.series, current_indices=True)
            cache.set_field('series', {bid: args.series for bid in self.ids})
            self.progress_finished_cur_step.emit()
            if not args.series:
                self.progress_next_step_range.emit(0)
                cache.set_field('series_index', {bid: 1.0 for bid in self.ids})
                self.progress_finished_cur_step.emit()
            else:

                def next_series_num(bid: int, i: int) -> float:
                    if args.do_series_restart:
                        return args.series_start_value + (i * args.series_increment)
                    next_num = _get_next_series_num_for_list(sorted(current_indices.values()), unwrap=False)
                    current_indices[bid] = next_num
                    return next_num

                smap = {bid: next_series_num(bid, i) for i, bid in enumerate(self.ids)}
                if args.do_autonumber:
                    self.progress_next_step_range.emit(0)
                    cache.set_field('series_index', smap)
                    self.progress_finished_cur_step.emit()
                elif tweaks['series_index_auto_increment'] != 'no_change':
                    self.progress_next_step_range.emit(0)
                    cache.set_field('series_index', {bid: 1.0 for bid in self.ids})
                    self.progress_finished_cur_step.emit()

        if args.comments is not null:
            self.progress_next_step_range.emit(0)
            cache.set_field('comments', {bid: args.comments for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.do_remove_conv:
            self.progress_next_step_range.emit(0)
            cache.delete_conversion_options(self.ids)
            self.progress_finished_cur_step.emit()

        if args.clear_languages:
            self.progress_next_step_range.emit(0)
            cache.set_field('languages', {bid: () for bid in self.ids})
            self.progress_finished_cur_step.emit()
        elif args.languages:
            self.progress_next_step_range.emit(0)
            cache.set_field('languages', {bid: args.languages for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.remove_all:
            self.progress_next_step_range.emit(0)
            cache.set_field('tags', {bid: () for bid in self.ids})
            self.progress_finished_cur_step.emit()

        if args.add or args.remove:
            self.progress_next_step_range.emit(0)
            self.db.bulk_modify_tags(self.ids, add=args.add, remove=args.remove)
            self.progress_finished_cur_step.emit()

        if args.tag_map_rules:
            self.progress_next_step_range.emit(0)
            from calibre.ebooks.metadata.tag_mapper import map_tags

            tags_map = cache.all_field_for('tags', self.ids)
            changed = {}
            for book_id, tags in tags_map.items():
                new_tags = map_tags(tags, args.tag_map_rules)
                if new_tags != tags:
                    changed[book_id] = new_tags
            cache.set_field('tags', changed)
            self.progress_finished_cur_step.emit()

        if args.do_compress_cover:
            self.progress_next_step_range.emit(len(self.ids))

            def pc(book_id: int, old_sz: int, new_sz: int | str) -> None:
                if isinstance(new_sz, int):
                    self.cover_sizes['old'] += old_sz
                    self.cover_sizes['new'] += new_sz
                self.progress_update.emit(1)

            self.db.new_api.compress_covers(self.ids, args.compress_cover_quality, pc)
            self.progress_finished_cur_step.emit()

        if self.do_sr:
            self.progress_next_step_range.emit(len(self.ids))
            for book_id in self.ids:
                ans = self.s_r_func(book_id)
                if isinstance(ans, bool) and not ans:
                    break
                self.progress_update.emit(1)
            if self.sr_calls:
                self.progress_next_step_range.emit(len(self.sr_calls))
                self.progress_update.emit(0)
                for field, book_id_val_map in self.sr_calls.items():
                    self.refresh_books.update(self.db.new_api.set_field(field, book_id_val_map))
                    self.progress_update.emit(1)
                self.progress_finished_cur_step.emit()
            self.progress_finished_cur_step.emit()


# }}}


class MetadataBulkDialog(QDialog, Ui_MetadataBulkDialog):
    def __init__(self, window: QWidget | None, rows: list[int], model: BooksModel, starting_tab: int, refresh_books: set[int]) -> None:
        QDialog.__init__(self, window)
        self.setupUi(self)
        self.series.set_sort_func(title_sort)
        self.model = model
        db = model.db
        assert db is not None
        self.db = db
        self.refresh_book_list.setChecked(gprefs['refresh_book_list_on_bulk_edit'])
        self.refresh_book_list.toggled.connect(self.save_refresh_booklist)
        self.ids = [self.db.id(r) for r in rows]
        cache = self.db.new_api
        cover_source = next((book_id for book_id in self.ids if cache.field_for('cover', book_id)), None)
        if cover_source is not None:
            title = cache.field_for('title', cover_source)
            self.cover_clone.setToolTip(str(self.cover_clone.toolTip()) + f' ({title})')
        self.setWindowTitle(ngettext('Editing metadata for one book', 'Editing metadata for {} books', len(rows)).format(len(rows)))
        self.write_series = False
        self.changed = False
        self.refresh_books = refresh_books
        self.comments = null
        self.comments_button.clicked.connect(self.set_comments)

        all_tags = self.db.new_api.all_field_names('tags')
        self.tags.update_items_cache(all_tags)
        self.tags.set_elide_mode(Qt.TextElideMode.ElideMiddle)
        self.remove_tags.update_items_cache(all_tags)
        self.remove_tags.set_elide_mode(Qt.TextElideMode.ElideMiddle)

        self.initialize_combos()

        self.series.currentIndexChanged.connect(self.series_changed)
        connect_lambda(self.rating.currentIndexChanged, self, lambda self: self.apply_rating.setChecked(True))
        self.series.editTextChanged.connect(self.series_changed)
        self.tag_editor_button.clicked.connect(self.tag_editor)
        self.autonumber_series.stateChanged[int].connect(self.auto_number_changed)
        pubdate_format = tweaks['gui_pubdate_display_format']
        if pubdate_format == 'iso':
            pubdate_format = internal_iso_format_string()
        if pubdate_format is not None:
            self.pubdate.setDisplayFormat(pubdate_format)
        self.pubdate.setSpecialValueText(_('Undefined'))
        self.clear_pubdate_button.clicked.connect(self.clear_pubdate)
        self.pubdate.dateTimeChanged.connect(self.do_apply_pubdate)
        self.adddate.setDateTime(QDateTime.currentDateTime())
        adddate_format = tweaks['gui_timestamp_display_format']
        if adddate_format == 'iso':
            adddate_format = internal_iso_format_string()
        if adddate_format is not None:
            self.adddate.setDisplayFormat(adddate_format)
        self.adddate.setSpecialValueText(_('Undefined'))
        self.clear_adddate_button.clicked.connect(self.clear_adddate)
        self.adddate.dateTimeChanged.connect(self.do_apply_adddate)
        hseps = self.db.new_api.hierarchy_separators()
        self.series.set_hierarchy_separator(hseps.get('series', ''))
        self.tags.set_hierarchy_separator(hseps.get('tags', ''))
        self.remove_tags.set_hierarchy_separator(hseps.get('tags', ''))
        self.casing_algorithm.addItems([
            _('Title case'),
            _('Capitalize'),
            _('Upper case'),
            _('Lower case'),
            _('Swap case'),
        ])
        self.casing_map = ['title_case', 'capitalize', 'upper_case', 'lower_case', 'swap_case']
        prevca = gprefs.get('bulk-mde-casing-algorithm', 'title_case')
        idx = max(0, self.casing_map.index(prevca))
        self.casing_algorithm.setCurrentIndex(idx)
        self.casing_algorithm.setEnabled(False)
        connect_lambda(
            self.change_title_to_title_case.toggled,
            self,
            lambda self: self.casing_algorithm.setEnabled(self.change_title_to_title_case.isChecked()),
        )

        if len(self.db.custom_field_keys(include_composites=False)) == 0:
            self.central_widget.removeTab(1)
        else:
            self.create_custom_column_editors()

        self.s_r_w.prepare_search_and_replace(self.db, self.ids, self.s_r_run_sequence)

        self.button_box.clicked.connect(self.button_clicked)
        apply_btn = self.button_box.button(QDialogButtonBox.StandardButton.Apply)
        assert apply_btn is not None
        apply_btn.setToolTip(_('Immediately make all changes without closing the dialog. This operation cannot be canceled or undone'))
        self.do_again = False
        self.restore_geometry(gprefs, 'bulk_metadata_window_geometry')

        self.languages.init_langs(self.db)
        self.languages.setEditText('')
        self.authors.setFocus(Qt.FocusReason.OtherFocusReason)
        self.generate_cover_settings = None
        self.button_config_cover_gen.clicked.connect(self.customize_cover_generation)
        if tweaks['hide_ai_features']:
            self.cover_ai_generate.setVisible(False)
        self.button_transform_tags.clicked.connect(self.transform_tags)
        self.button_transform_authors.clicked.connect(self.transform_authors)
        self.button_transform_publishers.clicked.connect(self.transform_publishers)
        self.button_transform_series.clicked.connect(self.transform_series)
        self.tag_map_rules = self.author_map_rules = self.publisher_map_rules = self.series_map_rules = ()
        tuple(
            (
                b.clicked.connect(self.clear_transform_rules_for),
                b.setIcon(QIcon.ic('clear_left.png')),
                b.setToolTip(_('Clear the rules')),
            )
            for b in (self.button_clear_tags_rules, self.button_clear_authors_rules, self.button_clear_publishers_rules, self.button_clear_series_rules)
        )
        self.update_transform_labels()
        if starting_tab < 0:
            starting_tab = gprefs.get('bulk_metadata_window_tab', 0)
        self.central_widget.setCurrentIndex(starting_tab)
        self.exec()

    def update_transform_labels(self) -> None:
        def f(label: QLabel, count: int) -> None:
            if count:
                label.setText(_('Number of rules: {}').format(count))
            else:
                label.setText(_('There are currently no rules'))

        f(self.label_transform_tags, len(self.tag_map_rules))
        f(self.label_transform_authors, len(self.author_map_rules))
        f(self.label_transform_publishers, len(self.publisher_map_rules))
        f(self.label_transform_series, len(self.series_map_rules))
        self.button_clear_tags_rules.setVisible(bool(self.tag_map_rules))
        self.button_clear_authors_rules.setVisible(bool(self.author_map_rules))
        self.button_clear_publishers_rules.setVisible(bool(self.publisher_map_rules))
        self.button_clear_series_rules.setVisible(bool(self.series_map_rules))

    def clear_transform_rules_for(self) -> None:
        sender = self.sender()
        assert sender is not None
        n = sender.objectName()
        if 'tags' in n:
            self.tag_map_rules = ()
        elif 'authors' in n:
            self.author_map_rules = ()
        elif 'publisher' in n:
            self.publisher_map_rules = ()
        elif 'series' in n:
            self.series_map_rules = ()
        self.update_transform_labels()

    def _change_transform_rules(self, RulesDialog: type[RulesDialogBase], which: str) -> None:
        d = RulesDialog(self)
        pref = f'{which}_map_on_bulk_metadata_rules'
        previously_used = gprefs.get(pref)
        if previously_used:
            d.rules = previously_used
        if d.exec() == QDialog.DialogCode.Accepted:
            setattr(self, f'{which}_map_rules', d.rules)
            gprefs.set(pref, d.rules)
            self.update_transform_labels()

    def transform_tags(self) -> None:
        from calibre.gui2.tag_mapper import RulesDialog

        self._change_transform_rules(RulesDialog, 'tag')

    def transform_authors(self) -> None:
        from calibre.gui2.author_mapper import RulesDialog

        self._change_transform_rules(RulesDialog, 'author')

    def transform_publishers(self) -> None:
        from calibre.gui2.publisher_mapper import RulesDialog

        self._change_transform_rules(RulesDialog, 'publisher')

    def transform_series(self) -> None:
        from calibre.gui2.series_mapper import RulesDialog

        self._change_transform_rules(RulesDialog, 'series')

    def sizeHint(self) -> QSize:
        # The tabs are inside scroll areas, whose size hints do not account for
        # their contents, so calculate a size large enough to show the first
        # tab without scrolling instead of simply filling the screen. Font
        # metrics are used so that the dialog scales with the user's font size.
        fm = self.fontMetrics()
        nw = 125 * fm.averageCharWidth()
        layout = self.layout()
        assert layout is not None
        margins = layout.contentsMargins()
        style = self.style()
        assert style is not None
        frame = style.pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth, None, self)
        vbar = self.scrollArea1.verticalScrollBar()
        assert vbar is not None
        # Width available to the contents of the tab, allowing for the dialog
        # margins, the tab widget frame and a vertical scroll bar
        cw = nw - margins.left() - margins.right() - 2 * frame - vbar.sizeHint().width()
        btab_layout = self.btab.layout()
        assert btab_layout is not None
        nh = btab_layout.heightForWidth(cw)
        tab_bar = self.central_widget.tabBar()
        assert tab_bar is not None
        nh += tab_bar.sizeHint().height() + self.button_box.sizeHint().height()
        nh += margins.top() + margins.bottom() + layout.spacing() + 2 * frame
        screen = self.screen()
        assert screen is not None
        geom = screen.availableSize()
        return QSize(max(400, min(nw, geom.width() - 70)), max(300, min(nh, geom.height() - 50)))

    def customize_cover_generation(self) -> None:
        from calibre.gui2.covers import CoverSettingsDialog

        d = CoverSettingsDialog(parent=self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.generate_cover_settings = d.prefs_for_rendering

    def set_comments(self) -> None:
        from calibre.gui2.dialogs.comments_dialog import CommentsDialog

        d = CommentsDialog(self, self.comments if isinstance(self.comments, str) else '', _('Comments'))
        if d.exec() == QDialog.DialogCode.Accepted:
            self.comments = d.textbox.html
            b = self.comments_button
            b.setStyleSheet('QPushButton { font-weight: bold }')
            if str(b.text())[-1] != '*':
                b.setText(str(b.text()) + ' *')

    def save_refresh_booklist(self, *args: object) -> None:
        gprefs['refresh_book_list_on_bulk_edit'] = bool(self.refresh_book_list.isChecked())

    def save_state(self, *args: object) -> None:
        self.save_geometry(gprefs, 'bulk_metadata_window_geometry')
        gprefs['bulk_metadata_window_tab'] = self.central_widget.currentIndex()

    def do_apply_pubdate(self, *args: object) -> None:
        self.apply_pubdate.setChecked(True)

    def clear_pubdate(self, *args: object) -> None:
        self.pubdate.setDateTime(UNDEFINED_QDATETIME)

    def do_apply_adddate(self, *args: object) -> None:
        self.apply_adddate.setChecked(True)

    def clear_adddate(self, *args: object) -> None:
        self.adddate.setDateTime(UNDEFINED_QDATETIME)

    def button_clicked(self, which: QAbstractButton) -> None:
        if which == self.button_box.button(QDialogButtonBox.StandardButton.Apply):
            self.do_again = True
            self.accept()

    def create_custom_column_editors(self) -> None:
        w = self.tab
        layout = QGridLayout()
        self.custom_column_widgets, self.__cc_spacers = populate_metadata_page(layout, self.db, self.ids, parent=w, two_column=False, bulk=True)
        w.setLayout(layout)
        self.__custom_col_layouts = [layout]
        ans = self.custom_column_widgets
        for i in range(len(ans) - 1):
            cur, nxt = ans[i].widgets, ans[i + 1].widgets
            assert cur is not None and nxt is not None
            w.setTabOrder(cur[-1], nxt[1])
            for c in range(2, len(cur), 2):
                w.setTabOrder(cur[c - 1], cur[c + 1])

    def initialize_combos(self) -> None:
        self.initalize_authors()
        self.initialize_series()
        self.initialize_publisher()
        for x in ('authors', 'publisher', 'series'):
            x = getattr(self, x)
            x.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            x.setMinimumContentsLength(25)

    def initalize_authors(self) -> None:
        all_authors = self.db.all_authors()
        all_authors.sort(key=lambda x: sort_key(x[1]))

        self.authors.set_separator('&')
        self.authors.set_space_before_sep(True)
        self.authors.set_add_separator(tweaks['authors_completer_append_separator'])
        self.authors.update_items_cache(self.db.new_api.all_field_names('authors'))
        self.authors.show_initial_value('')

    def initialize_series(self) -> None:
        self.series.set_separator(None)
        self.series.update_items_cache(self.db.new_api.all_field_names('series'))
        self.series.show_initial_value('')
        self.publisher.set_add_separator(False)

    def initialize_publisher(self) -> None:
        self.publisher.update_items_cache(self.db.new_api.all_field_names('publisher'))
        self.publisher.set_add_separator(False)
        self.publisher.show_initial_value('')

    def tag_editor(self, *args: object) -> None:
        d = TagEditor(self, self.db, None)
        d.exec()
        if d.result() == QDialog.DialogCode.Accepted:
            tag_string = ', '.join(d.tags)
            self.tags.setText(tag_string)
            all_tags = self.db.new_api.all_field_names('tags')
            self.tags.update_items_cache(all_tags)
            self.remove_tags.update_items_cache(all_tags)

    def auto_number_changed(self, state: int) -> None:
        self.series_start_number.setEnabled(bool(state))
        self.series_increment.setEnabled(bool(state))
        if state:
            self.series_numbering_restarts.setEnabled(True)
        else:
            self.series_numbering_restarts.setEnabled(False)
            self.series_numbering_restarts.setChecked(False)
            self.series_start_number.setValue(1.0)
            self.series_increment.setValue(1.0)

    def reject(self) -> None:
        self.save_state()
        QDialog.reject(self)

    def accept(self) -> None:
        self.save_state()
        if len(self.ids) < 1:
            return QDialog.accept(self)
        if self.s_r_w.sequence:
            # The search/replace in the form is not run when running a sequence
            do_sr = True
        else:
            do_sr = bool(self.s_r_w.sf_itemdata(None) and self.s_r_w.search_for.text())
        if do_sr and not self.s_r_w.sequence and self.s_r_w.error is not None:
            error_dialog(
                self,
                _('Search/replace invalid'),
                _('Search/replace is invalid: %s') % error_message(self.s_r_w.error),
                show=True,
            )
            return
        self.changed = bool(self.ids)
        # Cache values from GUI so that Qt widgets are not used in
        # non GUI thread
        for w in getattr(self, 'custom_column_widgets', []):
            w.gui_val  # ruff: ignore[useless-expression]

        remove_all = self.remove_all_tags.isChecked()
        remove = []
        if not remove_all:
            remove = str(self.remove_tags.text()).strip().split(',')
        add = str(self.tags.text()).strip().split(',')
        au = str(self.authors.text())
        aus = str(self.author_sort.text())
        do_aus = self.author_sort.isEnabled()
        rating = self.rating.rating_value
        if not self.apply_rating.isChecked():
            rating = -1
        pub = str(self.publisher.text())
        do_series = self.write_series
        clear_series = self.clear_series.isChecked()
        clear_pub = self.clear_pub.isChecked()
        series = str(self.series.currentText()).strip()
        do_autonumber = self.autonumber_series.isChecked()
        do_series_restart = self.series_numbering_restarts.isChecked()
        series_start_value = self.series_start_number.value()
        series_increment = self.series_increment.value()
        do_swap_ta = self.swap_title_and_author.isChecked()
        do_remove_conv = self.remove_conversion_settings.isChecked()
        do_auto_author = self.auto_author_sort.isChecked()
        do_title_case = self.change_title_to_title_case.isChecked()
        do_title_sort = self.update_title_sort.isChecked()
        do_compress_cover = self.compress_cover_images.isChecked()
        compress_cover_quality = self.compress_quality.value()
        read_file_metadata = self.read_file_metadata.isChecked()
        clear_languages = self.clear_languages.isChecked()
        restore_original = self.restore_original.isChecked()
        languages = self.languages.lang_codes
        pubdate = adddate = None
        if self.apply_pubdate.isChecked():
            pubdate = qt_to_dt(self.pubdate.dateTime(), as_utc=False)
        if self.apply_adddate.isChecked():
            adddate = qt_to_dt(self.adddate.dateTime(), as_utc=False)

        cover_action = None
        if self.cover_remove.isChecked():
            cover_action = 'remove'
        elif self.cover_generate.isChecked():
            cover_action = 'generate'
        elif self.cover_from_fmt.isChecked():
            cover_action = 'fromfmt'
        elif self.cover_trim.isChecked():
            cover_action = 'trim'
        elif self.cover_clone.isChecked():
            cover_action = 'clone'
        elif self.cover_ai_generate.isChecked():
            cover_action = 'ai_generate'

        args = Settings(
            remove_all,
            remove,
            add,
            au,
            aus,
            do_aus,
            rating,
            pub,
            do_series,
            do_autonumber,
            do_swap_ta,
            do_remove_conv,
            do_auto_author,
            series,
            do_series_restart,
            series_start_value,
            series_increment,
            do_title_case,
            cover_action,
            clear_series,
            clear_pub,
            pubdate,
            adddate,
            do_title_sort,
            languages,
            clear_languages,
            restore_original,
            self.comments,
            self.generate_cover_settings,
            read_file_metadata,
            self.casing_map[self.casing_algorithm.currentIndex()],
            do_compress_cover,
            compress_cover_quality,
            self.tag_map_rules,
            self.author_map_rules,
            self.publisher_map_rules,
            self.series_map_rules,
        )
        if DEBUG:
            print('Running bulk metadata operation with settings:')
            print(args)

        self.s_r_w.set_field_calls = defaultdict(dict)
        bb = MyBlockingBusy(
            args,
            self.ids,
            self.db,
            self.refresh_books,
            getattr(self, 'custom_column_widgets', []),
            self.s_r_w.do_search_replace,
            do_sr,
            self.s_r_w.set_field_calls,
            parent=self,
        )

        # The metadata backup thread causes database commits
        # which can slow down bulk editing of large numbers of books
        self.model.stop_metadata_backup()
        try:
            bb.exec()
        finally:
            self.model.start_metadata_backup()

        del bb.db, bb.cc_widgets
        del bb._worker

        if bb.error is not None:
            error_dialog(self, _('Failed'), str(bb.error[0]), det_msg=bb.error[1], show=True)
            return

        dynamic['s_r_search_mode'] = self.s_r_w.search_mode.currentIndex()
        gprefs.set('bulk-mde-casing-algorithm', args.casing_algorithm)
        self.db.clean()
        if args.do_compress_cover:
            total_old, total_new = bb.cover_sizes['old'], bb.cover_sizes['new']
            if total_old > 0:
                percent = (total_old - total_new) / total_old
                info_dialog(
                    self,
                    _('Covers compressed'),
                    _('Covers were compressed by {percent:.1%} from a total size of {old} to {new}.').format(
                        percent=percent, old=human_readable(total_old), new=human_readable(total_new)
                    ),
                ).exec()
        return QDialog.accept(self)

    def series_changed(self, *args: object) -> None:
        self.write_series = bool(str(self.series.currentText()).strip())
        self.autonumber_series.setEnabled(True)

    def s_r_run_sequence(self) -> None:
        self.do_again = True
        self.accept()
