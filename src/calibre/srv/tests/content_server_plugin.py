#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, calibre contributors

from typing import TYPE_CHECKING, Never
from unittest.mock import Mock, patch

from calibre.srv.routes import endpoint
from calibre.srv.tests.base import BaseTest, TestServer

if TYPE_CHECKING:
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData
    from calibre.srv.routes import RouteFunction, Router


class TestContentServerPlugin(BaseTest):
    def test_default_book_details_actions(self) -> None:
        from calibre.customize import ContentServerPlugin

        self.assertEqual(ContentServerPlugin(None).book_details_actions(42), ())

    def test_book_details_actions_are_aggregated(self) -> None:
        from calibre.srv.ajax import book_actions

        actions = [{'label': 'Test action', 'url': '/test/action/42'}]

        class TestPlugin:
            name = 'Test Content Plugin'

            def book_details_actions(self, book_id: int) -> list[dict[str, object]]:
                return actions

        ctx, rd, db = Mock(), Mock(), Mock()
        ctx.has_id.return_value = True
        with (
            patch('calibre.srv.ajax.get_db', return_value=db),
            patch('calibre.customize.ui.content_server_plugins', return_value=(TestPlugin(),)),
        ):
            self.assertEqual(book_actions(ctx, rd, 42, 'library'), actions)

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
