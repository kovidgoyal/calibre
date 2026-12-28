#!/usr/bin/env python
# License: GPLv3 Copyright: 2018, Kovid Goyal <kovid at kovidgoyal.net>

import json as stdlib_json
import os
import reprlib
import shutil
import tempfile
from threading import Lock
from typing import TYPE_CHECKING

from calibre.customize.ui import available_output_formats, input_profiles, output_profiles, run_plugins_on_postconvert
from calibre.db.errors import NoSuchBook
from calibre.srv.changes import formats_added
from calibre.srv.errors import BookNotFound, HTTPBadRequest, HTTPForbidden, HTTPNotFound
from calibre.srv.routes import endpoint, json
from calibre.srv.utils import get_library_data, is_recipe_fmt
from calibre.utils.localization import _
from calibre.utils.monotonic import monotonic
from calibre.utils.shared_file import share_open

if TYPE_CHECKING:
    from collections.abc import Iterable

    from calibre.customize.profiles import InputProfile, OutputProfile
    from calibre.db.cache import Cache
    from calibre.ebooks.conversion.config import GuiRecommendations
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData
    from calibre.srv.jobs import Job

receive_data_methods = {'POST'}
conversion_jobs: dict[int | None, JobStatus] = {}
cache_lock = Lock()

# Conversion options that must never be honoured when they come from a remote
# client of the content server, regardless of whether they are advertised by
# /conversion/book-data. They either take a filesystem path or URL (which would
# let a client read arbitrary server-side files, perform SSRF or manipulate the
# filesystem) or deliberately weaken a security guard. cover and
# read_metadata_from_opf are additionally set by the server itself in
# convert_book(), so a client must never be able to override them.
FORBIDDEN_CLIENT_OPTIONS = frozenset({
    'cover',
    'read_metadata_from_opf',
    'debug_pipeline',
    'allow_local_files_outside_root',
    'extract_to',
})


class JobStatus:
    traceback: str | None

    def __init__(
        self, job_id: int | None, book_id: int, tdir: str, library_id: str, pathtoebook: str, conversion_data: dict, username: str | None = None
    ) -> None:
        self.job_id = job_id
        self.username = username
        self.log = self.traceback = ''
        self.book_id = book_id
        # sanitize output_fmt to prevent path traversal
        output_fmt = conversion_data['output_fmt'].replace('/', '').replace('\\', '').lower()
        self.output_path = os.path.join(tdir, 'output.' + output_fmt)
        self.tdir = tdir
        self.library_id, self.pathtoebook = library_id, pathtoebook
        self.conversion_data = conversion_data
        self.running = self.ok = True
        self.last_check_at = monotonic()
        self.was_aborted = False

    def cleanup(self) -> None:
        safe_delete_tree(self.tdir)
        self.log = self.traceback = ''

    @property
    def current_status(self) -> tuple[float, str]:
        try:
            with share_open(os.path.join(self.tdir, 'status'), 'rb') as f:
                lines = f.read().decode('utf-8').splitlines()
        except Exception:
            lines = ()
        for line in reversed(lines):
            if line.endswith('|||'):
                p, msg = line.partition(':')[::2]
                percent = float(p)
                msg = msg[:-3]
                return percent, msg
        return 0, ''


def expire_old_jobs() -> None:
    now = monotonic()
    with cache_lock:
        remove = [job_id for job_id, job_status in conversion_jobs.items() if now - job_status.last_check_at >= 360]
        for job_id in remove:
            job_status = conversion_jobs.pop(job_id)
            job_status.cleanup()


def safe_delete_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def safe_delete_tree(path: str) -> None:
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def job_done(job: Job) -> None:
    with cache_lock:
        try:
            job_status = conversion_jobs[job.job_id]
        except KeyError:
            return
        job_status.running = False
        if job.failed:
            job_status.ok = False
            job_status.log = job.read_log()
            job_status.was_aborted = job.was_aborted
            job_status.traceback = job.traceback
    safe_delete_file(job_status.pathtoebook)


def convert_book(path_to_ebook: str, opf_path: str, cover_path: str | None, output_fmt: str, recs: list[tuple[str, object, int]]) -> None:
    from calibre.customize.conversion import OptionRecommendation
    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import Log

    # These are set by the server itself and must take precedence over anything
    # the client requested. merge_ui_recommendations() will not override an
    # option that has already reached the HIGH level, so these must be merged
    # *before* the client supplied recommendations to ensure the client cannot
    # override them by relying on the ordering of the recommendation list.
    server_recs = [('verbose', 2, OptionRecommendation.HIGH), ('read_metadata_from_opf', opf_path, OptionRecommendation.HIGH)]
    if cover_path:
        server_recs.append(('cover', cover_path, OptionRecommendation.HIGH))
    log = Log()
    os.chdir(os.path.dirname(path_to_ebook))
    status_file = share_open('status', 'wb')

    def notification(percent: float, msg: str = '') -> None:
        status_file.write(f'{percent}:{msg}|||\n'.encode())
        status_file.flush()

    output_path = os.path.abspath('output.' + output_fmt.lower())
    # The metadata can be edited by remote users, so do not allow it to embed
    # arbitrary local images readable by the server into the jacket. Similarly, the
    # book files can be uploaded by remote users, so do not allow running recipes.
    # The conversion options come from remote users, so do not allow extra_css to
    # be used to read files on the server.
    plumber = Plumber(
        path_to_ebook,
        output_path,
        log,
        report_progress=notification,
        override_input_metadata=True,
        allow_local_jacket_images=False,
        allow_recipes=False,
        allow_extra_css_path=False,
    )
    plumber.merge_ui_recommendations(server_recs)
    plumber.merge_ui_recommendations(recs)
    plumber.run()


def sanitize_conversion_options(ctx: Context, db: Cache, input_fmt: str, output_fmt: str, book_id: int, client_options: dict[str, object]) -> dict[str, object]:
    """Restrict the conversion options supplied by a (remote) client to the set
    that the server actually advertises through /conversion/book-data, and drop
    any option that is dangerous to expose remotely. Without this a client can
    set *any* conversion option, including ones that take a filesystem path or
    URL (cover, read_metadata_from_opf, debug_pipeline) or that weaken a security
    guard (allow_local_files_outside_root)."""
    allowed = set(get_conversion_options(input_fmt, output_fmt, book_id, db)['options'])
    ans = {}
    for name, val in client_options.items():
        if name in FORBIDDEN_CLIENT_OPTIONS:
            if ctx.log is not None:
                ctx.log.warn(f'Ignoring conversion option {name!r} from client: not allowed via the network API')
            continue
        if name not in allowed:
            if ctx.log is not None:
                ctx.log.warn(f'Ignoring conversion option {name!r} from client: not exposed by the conversion API')
            continue
        if name == 'extra_css' and not (val is None or isinstance(val, str)):
            # An integer would be treated as a file descriptor
            if ctx.log is not None:
                ctx.log.warn(f'Ignoring conversion option {name!r} from client: must be a string')
            continue
        ans[name] = val
    return ans


def save_client_conversion_options(db: Cache, book_id: int, recs: GuiRecommendations) -> None:
    """Store the options of a conversion requested by a (remote) client as the
    conversion settings of the book. These settings are later used by trusted
    code, such as the GUI, which reads extra_css from a file if it is a path. So
    do not store a new value of extra_css that could be a path to a file."""
    from calibre.ebooks.conversion.config import GuiRecommendations, load_specifics, save_specifics

    css = recs.get('extra_css')
    if css and ('/' in css or '\\' in css) and css != load_specifics(db, book_id).get('extra_css'):
        recs = GuiRecommendations(recs)
        del recs['extra_css']
    save_specifics(db, book_id, recs)


def queue_job(ctx: Context, rd: RequestData, library_id: str, db: Cache, fmt: str, book_id: int, conversion_data: dict) -> int | None:
    from calibre.customize.conversion import OptionRecommendation
    from calibre.ebooks.conversion.config import GuiRecommendations
    from calibre.ebooks.metadata.opf2 import metadata_to_opf

    tdir = tempfile.mkdtemp(dir=rd.tdir)
    with tempfile.NamedTemporaryFile(prefix='', suffix=('.' + fmt.lower()), dir=tdir, delete=False) as src_file:
        db.copy_format_to(book_id, fmt, src_file)
    with tempfile.NamedTemporaryFile(prefix='', suffix='.jpeg', dir=tdir, delete=False) as cover_file:
        cover_copied = db.copy_cover_to(book_id, cover_file)
    cover_path = cover_file.name if cover_copied else None
    mi = db.get_metadata(book_id)
    mi.application_id = mi.uuid
    raw = metadata_to_opf(mi, mark_fallback_language=True)
    with tempfile.NamedTemporaryFile(prefix='', suffix='.opf', dir=tdir, delete=False) as opf_file:
        opf_file.write(raw)
    recs = GuiRecommendations()
    recs.update(sanitize_conversion_options(ctx, db, fmt, conversion_data['output_fmt'], book_id, conversion_data['options']))
    recs['gui_preferred_input_format'] = conversion_data['input_fmt'].lower()
    save_client_conversion_options(db, book_id, recs)
    recs = [(k, v, OptionRecommendation.HIGH) for k, v in recs.items()]

    job_id = ctx.start_job(
        f'Convert book {book_id} ({fmt})',
        'calibre.srv.convert',
        'convert_book',
        args=(src_file.name, opf_file.name, cover_path, conversion_data['output_fmt'], recs),
        job_done_callback=job_done,
    )
    expire_old_jobs()
    with cache_lock:
        conversion_jobs[job_id] = JobStatus(job_id, book_id, tdir, library_id, src_file.name, conversion_data, username=rd.username)
    return job_id


@endpoint(
    '/conversion/start/{book_id}',
    postprocess=json,
    needs_db_write=True,
    types={'book_id': int},
    methods=receive_data_methods,
)
def start_conversion(ctx: Context, rd: RequestData, book_id: int) -> int | None:
    db, library_id = get_library_data(ctx, rd)[:2]
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    try:
        data = stdlib_json.loads(rd.request_body_file.read())
    except ValueError as err:
        raise HTTPBadRequest(f'Invalid conversion request: {err}')
    if not isinstance(data, dict):
        raise HTTPBadRequest('Invalid conversion request: must be a JSON object')
    if not isinstance(data.setdefault('options', {}), dict):
        raise HTTPBadRequest('Invalid conversion request: options must be a JSON object')
    # input_fmt is used to build the path of the source file, so it must be
    # one of the formats the book actually has, not an arbitrary string
    input_fmt = data.get('input_fmt')
    if not isinstance(input_fmt, str):
        raise HTTPBadRequest(f'Unsupported input format: {reprlib.repr(input_fmt)}')
    if is_recipe_fmt(input_fmt):
        raise HTTPForbidden('Converting recipe files is not allowed, as they allow code execution')
    input_fmt = data['input_fmt'] = input_fmt.upper()
    if input_fmt not in db.formats(book_id):
        raise HTTPBadRequest(f'Unsupported input format: {reprlib.repr(input_fmt)}')
    # output_fmt is used to build the path the worker writes to, so it must be
    # the name of an actual output format, not an arbitrary string
    output_fmt = data.get('output_fmt')
    if not isinstance(output_fmt, str) or output_fmt.lower() not in available_output_formats():
        raise HTTPBadRequest(f'Unsupported output format: {reprlib.repr(output_fmt)}')
    data['output_fmt'] = output_fmt.lower()
    job_id = queue_job(ctx, rd, library_id, db, input_fmt, book_id, data)
    return job_id


@endpoint(
    '/conversion/status/{job_id}',
    postprocess=json,
    needs_db_write=True,
    types={'job_id': int},
    methods=receive_data_methods,
)
def conversion_status(ctx: Context, rd: RequestData, job_id: int) -> dict[str, object]:
    db, library_id = get_library_data(ctx, rd)[:2]
    with cache_lock:
        job_status = conversion_jobs.get(job_id)
        # Job ids are sequential, so only the user that started the job, in
        # the library it was started in, may query, abort or complete it
        if job_status is None or job_status.username != rd.username or job_status.library_id != library_id:
            raise HTTPNotFound(f'No job with id: {job_id}')
        job_status.last_check_at = monotonic()
        if job_status.running:
            percent, msg = job_status.current_status
            if rd.query.get('abort_job'):
                ctx.abort_job(job_id)
            return {'running': True, 'percent': percent, 'msg': msg}

        del conversion_jobs[job_id]

    try:
        # Access to the book may have been revoked while the job was running
        if not ctx.has_id(rd, db, job_status.book_id):
            raise BookNotFound(job_status.book_id, db)
        ans = {
            'running': False,
            'ok': job_status.ok,
            'was_aborted': job_status.was_aborted,
            'traceback': job_status.traceback,
            'log': job_status.log,
        }
        if job_status.ok:
            fmt = job_status.output_path.rpartition('.')[-1]
            try:
                db.add_format(job_status.book_id, fmt, job_status.output_path)
            except NoSuchBook:
                raise HTTPNotFound(f'book_id {job_status.book_id} not found in library')
            run_plugins_on_postconvert(db, job_status.book_id, fmt)
            ctx.notify_changes(db.backend.library_path, formats_added({job_status.book_id: (fmt.upper(),)}))
            ans['size'] = os.path.getsize(job_status.output_path)
            ans['fmt'] = fmt
        return ans
    finally:
        job_status.cleanup()


def get_conversion_options(input_fmt: str, output_fmt: str, book_id: int, db: Cache) -> dict:
    from calibre.customize.conversion import OptionRecommendation
    from calibre.ebooks.conversion.config import OPTIONS, load_defaults, load_specifics, options_for_input_fmt, options_for_output_fmt
    from calibre.ebooks.conversion.plumber import create_dummy_plumber

    plumber = create_dummy_plumber(input_fmt, output_fmt)
    specifics = load_specifics(db, book_id)
    options_dict: dict = {}
    disabled_set: set = set()
    defaults_dict: dict = {}
    help_dict: dict = {}
    ans = {
        'options': options_dict,
        'disabled': disabled_set,
        'defaults': defaults_dict,
        'help': help_dict,
        'input_plugin_name': plumber.input_plugin.commit_name,
        'output_plugin_name': plumber.output_plugin.commit_name,
        'input_ui_data': plumber.input_plugin.ui_data,
        'output_ui_data': plumber.output_plugin.ui_data,
    }

    def merge_group(group_name: str | None, option_names: Iterable[str]) -> None:
        if not group_name or group_name in ('debug', 'metadata'):
            return
        defs = load_defaults(group_name)
        defs.merge_recommendations(plumber.get_option_by_name, OptionRecommendation.LOW, option_names)
        specifics.merge_recommendations(plumber.get_option_by_name, OptionRecommendation.HIGH, option_names, only_existing=True)
        defaults = defs.as_dict()['options']
        for k in defs:
            if k in specifics:
                defs[k] = specifics[k]
        defs = defs.as_dict()
        options_dict.update(defs['options'])
        disabled_set.update(defs['disabled'])
        defaults_dict.update(defaults)
        ans['help'] = plumber.get_all_help()

    for group_name, option_names in OPTIONS['pipe'].items():
        merge_group(group_name, option_names)

    group_name, option_names = options_for_input_fmt(input_fmt)
    merge_group(group_name, option_names)
    group_name, option_names = options_for_output_fmt(output_fmt)
    merge_group(group_name, option_names)

    ans['disabled'] = tuple(disabled_set)
    return ans


_profiles_cache: dict[str, dict[str, dict[str, str]]] | None = None


def profiles() -> dict[str, dict[str, dict[str, str]]]:
    global _profiles_cache
    if _profiles_cache is None:

        def desc(profile: InputProfile | OutputProfile) -> dict[str, str]:
            w, h = profile.screen_size
            if w >= 10000:
                ss = _('unlimited')
            else:
                ss = _('%(width)d x %(height)d pixels') % dict(width=w, height=h)
            ss = _('Screen size: %s') % ss
            return {'name': profile.name, 'description': (f'{profile.description} [{ss}]')}

        _profiles_cache = {}
        _profiles_cache['input'] = {p.short_name: desc(p) for p in input_profiles()}
        _profiles_cache['output'] = {p.short_name: desc(p) for p in output_profiles()}
    return _profiles_cache


@endpoint('/conversion/book-data/{book_id}', postprocess=json, types={'book_id': int})
def conversion_data(ctx: Context, rd: RequestData, book_id: int) -> dict[str, object]:
    from calibre.ebooks.conversion.config import NoSupportedInputFormats, get_input_format_for_book, get_sorted_output_formats

    db = get_library_data(ctx, rd)[0]
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    try:
        input_format, input_formats = get_input_format_for_book(db, book_id)
    except NoSupportedInputFormats:
        input_formats = []
    else:
        input_formats = [x for x in input_formats if not is_recipe_fmt(x)]
        requested_fmt = rd.query.get('input_fmt')
        if requested_fmt and requested_fmt.lower() in input_formats:
            input_format = requested_fmt.lower()
        if input_format in input_formats:
            input_formats.remove(input_format)
            input_formats.insert(0, input_format)
    input_fmt = input_formats[0] if input_formats else 'epub'
    output_formats = get_sorted_output_formats(rd.query.get('output_fmt'))
    ans = {
        'input_formats': [x.upper() for x in input_formats],
        'output_formats': output_formats,
        'profiles': profiles(),
        'conversion_options': get_conversion_options(input_fmt, output_formats[0], book_id, db),
        'title': db.field_for('title', book_id),
        'authors': db.field_for('authors', book_id),
        'book_id': book_id,
    }
    return ans
