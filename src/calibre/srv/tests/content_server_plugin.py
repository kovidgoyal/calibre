#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, calibre contributors

from typing import TYPE_CHECKING, Never
from unittest.mock import Mock

from calibre.srv.routes import endpoint
from calibre.srv.tests.base import BaseTest, LibraryBaseTest, TestServer

if TYPE_CHECKING:
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData
    from calibre.srv.routes import RouteFunction, Router


class TestContentServerPlugin(BaseTest):
    def test_default_book_details_actions(self) -> None:
        from calibre.customize import BookAction, ContentServerPlugin

        self.assertEqual(ContentServerPlugin(None).book_details_actions(Mock(), Mock()), ())
        action = BookAction('Test', '/test/{book_id}/{library_id}', 'send', 'Test action')
        self.assertEqual(action.url, '/test/{book_id}/{library_id}')

    def test_basic_endpoint_registration(self) -> None:
        from calibre.customize import ContentServerPlugin

        class TestPlugin(ContentServerPlugin):
            name = 'Test Content Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/test-plugin/hello', auth_required=False)
                def hello(ctx: Context, rd: RequestData) -> str:
                    return 'hello'

                return [hello]

        plugin = TestPlugin(None)
        endpoints = list(plugin.content_server_endpoints())
        self.assertEqual(len(endpoints), 1)
        self.assertTrue(getattr(endpoints[0], 'is_endpoint', False))
        self.assertEqual(endpoints[0].route, '/test-plugin/hello')
        self.assertFalse(endpoints[0].auth_required)

    def test_default_empty_endpoints(self) -> None:
        from calibre.customize import ContentServerPlugin

        plugin = ContentServerPlugin(None)
        endpoints = plugin.content_server_endpoints()
        self.assertEqual(len(list(endpoints)), 0)

    def test_multiple_endpoints(self) -> None:
        from calibre.customize import ContentServerPlugin

        class MultiPlugin(ContentServerPlugin):
            name = 'Multi Route Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/multi/a')
                def a(ctx: Context, rd: RequestData) -> None:
                    pass

                @endpoint('/multi/b', auth_required=False)
                def b(ctx: Context, rd: RequestData) -> None:
                    pass

                @endpoint('/multi/{x}', types={'x': int})
                def c(ctx: Context, rd: RequestData, x: int) -> None:
                    pass

                return [a, b, c]

        plugin = MultiPlugin(None)
        eps = list(plugin.content_server_endpoints())
        self.assertEqual(len(eps), 3)
        self.assertTrue(eps[0].auth_required)
        self.assertFalse(eps[1].auth_required)
        self.assertEqual(eps[2].types, {'x': int})


class TestBookDetailsActions(LibraryBaseTest):
    def test_interface_data_serializes_actions_with_prefix_and_ignores_bad_plugins(self) -> None:
        import json
        from typing import cast

        from calibre.customize import BookAction, ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins

        class GoodPlugin(ContentServerPlugin):
            name = 'Test Book Details Actions'

            def book_details_actions(self, ctx: 'Context', rd: 'RequestData') -> tuple[BookAction, ...]:
                self.got_context = ctx is not None
                self.got_request_data = rd is not None
                return (BookAction('Test action', '/test/{book_id}/{library_id}', 'send'),)

        class BrokenPlugin(ContentServerPlugin):
            name = 'Test Broken Book Details Actions'

            def book_details_actions(self, ctx: 'Context', rd: 'RequestData') -> tuple[BookAction, ...]:
                return (
                    BookAction('Valid action from plugin', '/valid/{book_id}'),
                    BookAction(cast(str, object()), '/not-json-safe/{book_id}'),
                )

        class RaisingPlugin(ContentServerPlugin):
            name = 'Test Raising Book Details Actions'

            def book_details_actions(self, ctx: 'Context', rd: 'RequestData') -> tuple[BookAction, ...]:
                raise RuntimeError('plugin action declaration failed')

        good, bad, raising = GoodPlugin(None), BrokenPlugin(None), RaisingPlugin(None)
        original_plugins = list(_initialized_plugins)
        _initialized_plugins[:] = [raising, bad, good]
        try:
            with self.create_server(url_prefix='/calibre') as server:
                conn = server.connect()
                conn.request('GET', '/calibre/interface-data/update')
                response = conn.getresponse()
                raw_body = response.read()
                self.assertEqual(response.status, 200)
                self.assertTrue(good.got_context)
                self.assertTrue(good.got_request_data)
                body = json.loads(raw_body)
                self.assertEqual(body['book_details_actions'], [{
                    'label': 'Valid action from plugin',
                    'url': '/calibre/valid/{book_id}',
                    'icon': 'ellipsis-h',
                    'tooltip': '',
                    'enabled': True,
                }, {
                    'label': 'Test action',
                    'url': '/calibre/test/{book_id}/{library_id}',
                    'icon': 'send',
                    'tooltip': '',
                    'enabled': True,
                }])
                self.assertIsInstance(body, dict)
        finally:
            _initialized_plugins[:] = original_plugins

    def test_plugin_action_route_checks_book_access(self) -> None:
        import os
        from base64 import standard_b64encode
        from http.client import NOT_FOUND, OK, UNAUTHORIZED

        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins
        from calibre.srv.errors import BookNotFound
        from calibre.srv.utils import get_db

        class ActionPagePlugin(ContentServerPlugin):
            name = 'Test Book Action Page'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/test-book-action/{book_id}/{library_id}', types={'book_id': int})
                def action_page(ctx: Context, rd: RequestData, book_id: int, library_id: str) -> str:
                    db = get_db(ctx, rd, library_id)
                    if not ctx.has_id(rd, db, book_id):
                        raise BookNotFound(book_id, db)
                    return 'ok'

                return [action_page]

        plugin = ActionPagePlugin(None)
        original_plugins = list(_initialized_plugins)
        _initialized_plugins.append(plugin)
        try:
            with self.create_server(auth=True, auth_mode='basic') as server:
                ctx = server.handler.router.ctx
                self.assertIsNotNone(ctx)
                assert ctx is not None
                db = ctx.library_broker.get(None)
                self.assertIsNotNone(db)
                assert db is not None
                ctx.user_manager.add_user(
                    'limited', 'test',
                    restriction={'library_restrictions': {os.path.basename(self.library_path): 'id:1'}},
                )
                conn = server.connect()
                auth = b'Basic ' + standard_b64encode(b'limited:test')

                def status_for(book_id: int, authenticated: bool = True) -> int:
                    headers = {'Authorization': auth.decode('ascii')} if authenticated else {}
                    conn.request('GET', f'/test-book-action/{book_id}/{db.server_library_id}', headers=headers)
                    response = conn.getresponse()
                    status = response.status
                    response.read()
                    return status

                self.assertEqual(status_for(1), OK)
                self.assertEqual(status_for(3), NOT_FOUND)
                self.assertEqual(status_for(1, authenticated=False), UNAUTHORIZED)
        finally:
            _initialized_plugins[:] = original_plugins

    def test_removed_per_book_action_endpoint_is_not_routed(self) -> None:
        from http.client import NOT_FOUND

        with self.create_server() as server:
            conn = server.connect()
            conn.request('GET', '/ajax/book-actions/1')
            self.assertEqual(conn.getresponse().status, NOT_FOUND)


class TestPluginDiscovery(BaseTest):
    """
    Test that ContentServerPlugin endpoints are discovered and registered.
    Uses Router directly rather than Handler to avoid PyQt6 dependency
    in the test environment (calibre.srv.ajax -> calibre.ebooks.covers -> QtGui).
    """

    def setUp(self) -> None:
        from calibre.customize.ui import _initialized_plugins, config

        self._orig_plugins = list(_initialized_plugins)
        self._orig_disabled = set(config['disabled_plugins'])

    def tearDown(self) -> None:
        from calibre.customize.ui import _initialized_plugins, config

        _initialized_plugins[:] = self._orig_plugins
        config['disabled_plugins'] = self._orig_disabled

    def _register_all_plugin_routes(self, router: Router) -> None:
        from calibre.customize.ui import content_server_plugins

        for plugin in content_server_plugins():
            for ep in plugin.content_server_endpoints():
                try:
                    router.add(ep)
                except ValueError:
                    pass

    def test_plugin_routes_loaded(self) -> None:
        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins
        from calibre.srv.routes import Router

        class RoutePlugin(ContentServerPlugin):
            name = 'Test Route Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/test-route/ping', auth_required=False)
                def ping(ctx: Context, rd: RequestData) -> str:
                    return 'pong'

                return [ping]

        plugin = RoutePlugin(None)
        _initialized_plugins.append(plugin)
        router = Router()
        self._register_all_plugin_routes(router)
        router.finalize()
        path = tuple(filter(None, '/test-route/ping'.split('/')))
        ep, args = router.find_route(path)
        self.assertEqual(ep.route, '/test-route/ping')
        self.assertFalse(ep.auth_required)
        _initialized_plugins.remove(plugin)

    def test_plugin_request_bodies(self) -> None:
        "Test that public plugin endpoints receive request bodies only if they ask for them"
        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins
        from calibre.srv.http_response import create_http_handler
        from calibre.srv.routes import Router

        def has_key(ctx: Context, rd: RequestData) -> bool:
            return rd.inheaders.get('X-Key') == 'secret'

        class UploadPlugin(ContentServerPlugin):
            name = 'Upload Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/upload/public', auth_required=False, methods=('POST',))
                def public(ctx: Context, rd: RequestData) -> str:
                    return rd.read().decode()

                @endpoint('/upload/keyed', auth_required=False, methods=('POST',), accepts_body=has_key)
                def keyed(ctx: Context, rd: RequestData) -> str:
                    return rd.read().decode()

                return [public, keyed]

        plugin = UploadPlugin(None)
        _initialized_plugins.append(plugin)
        router = Router()
        self._register_all_plugin_routes(router)
        _initialized_plugins.remove(plugin)
        router.finalize()
        with TestServer(None) as server:
            server.loop.handler = create_http_handler(router.dispatch, body_filter=router.accepts_body)
            conn = server.connect()
            for path, key, expected in (('public', 'secret', b''), ('keyed', 'wrong', b''), ('keyed', 'secret', b'data')):
                conn.request('POST', '/upload/' + path, body=b'data', headers={'X-Key': key})
                self.assertEqual(conn.getresponse().read(), expected, (path, key))

    def test_disabled_plugin_skipped(self) -> None:
        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins, config
        from calibre.srv.routes import HTTPNotFound, Router

        class RoutePlugin(ContentServerPlugin):
            name = 'Disabled Route Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/disabled-route/test', auth_required=False)
                def test(ctx: Context, rd: RequestData) -> str:
                    return 'test'

                return [test]

        plugin = RoutePlugin(None)
        _initialized_plugins.append(plugin)
        config['disabled_plugins'].add(plugin.name)
        router = Router()
        self._register_all_plugin_routes(router)
        router.finalize()
        path = tuple(filter(None, '/disabled-route/test'.split('/')))
        with self.assertRaises(HTTPNotFound):
            router.find_route(path)
        _initialized_plugins.remove(plugin)

    def test_plugin_conflict_does_not_override(self) -> None:
        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins
        from calibre.srv.routes import Router

        @endpoint('/test-route/ping', auth_required=False)
        def original(ctx: Context, rd: RequestData) -> str:
            return 'original'

        class OverridePlugin(ContentServerPlugin):
            name = 'Override Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/test-route/ping', auth_required=False)
                def duplicate(ctx: Context, rd: RequestData) -> str:
                    return 'duplicate'

                return [duplicate]

        plugin = OverridePlugin(None)
        _initialized_plugins.append(plugin)
        router = Router()
        router.add(original)
        self._register_all_plugin_routes(router)
        router.finalize()
        path = tuple(filter(None, '/test-route/ping'.split('/')))
        ep, args = router.find_route(path)
        self.assertEqual(ep.__name__, 'original')
        _initialized_plugins.remove(plugin)

    def test_broken_plugin_does_not_block_others(self) -> None:
        from calibre.customize import ContentServerPlugin
        from calibre.customize.ui import _initialized_plugins
        from calibre.srv.routes import Router

        class GoodPlugin(ContentServerPlugin):
            name = 'Good Plugin'

            def content_server_endpoints(self) -> list[RouteFunction]:
                @endpoint('/good/hello', auth_required=False)
                def hello(ctx: Context, rd: RequestData) -> str:
                    return 'hello'

                return [hello]

        class BrokenPlugin(ContentServerPlugin):
            name = 'Broken Plugin'

            def content_server_endpoints(self) -> Never:
                raise RuntimeError('oops')

        good = GoodPlugin(None)
        broken = BrokenPlugin(None)
        _initialized_plugins.append(good)
        _initialized_plugins.append(broken)
        router = Router()
        from calibre.customize.ui import content_server_plugins

        for plugin in content_server_plugins():
            try:
                endpoints = plugin.content_server_endpoints()
            except Exception:
                continue
            for ep in endpoints:
                try:
                    router.add(ep)
                except ValueError:
                    pass
        router.finalize()
        path = tuple(filter(None, '/good/hello'.split('/')))
        ep, args = router.find_route(path)
        self.assertEqual(ep.route, '/good/hello')
        _initialized_plugins.remove(good)
        _initialized_plugins.remove(broken)
