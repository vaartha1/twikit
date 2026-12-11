import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bs4 import BeautifulSoup

from twikit.x_client_transaction.transaction import ClientTransaction


class XWebTransactionTest(unittest.IsolatedAsyncioTestCase):
    async def test_follows_hashed_imports_and_only_fetches_x_cdn(self):
        base = 'https://abs.twimg.com/x-web/'
        bodies = {
            base + 'entry.js': 'import "./assets/main.js";',
            base + 'assets/main.js': (
                'import("../signing.js").then(m=>m.default());'
                'import("../../../external.js").then(m=>m.default());'
            ),
            base + 'signing.js': 'parseInt(a[2],16)*parseInt(a[12],16)',
        }
        session = AsyncMock()
        session.request.side_effect = lambda **kwargs: SimpleNamespace(
            status_code=200, text=bodies[kwargs['url']]
        )
        page = BeautifulSoup(f'<script>import("{base}entry.js")</script>', 'html.parser')

        self.assertEqual(await ClientTransaction().get_indices(page, session, {}), (2, [12]))
        self.assertEqual(
            [call.kwargs['url'] for call in session.request.await_args_list],
            list(bodies),
        )

    async def test_static_imports_cannot_exhaust_the_signing_fetch_budget(self):
        base = 'https://abs.twimg.com/x-web/'
        bodies = {
            base + 'entry.js': 'import "./first.js";import "./second.js";',
            base + 'first.js': '',
            base + 'second.js': 'import("./signing.js").then(m=>m.default());',
            base + 'signing.js': 'parseInt(a[2],16)*parseInt(a[12],16)',
        }
        session = AsyncMock()
        session.request.side_effect = lambda **kwargs: SimpleNamespace(
            status_code=200, text=bodies[kwargs['url']]
        )
        page = BeautifulSoup(f'<script>import("{base}entry.js")</script>', 'html.parser')

        with patch('twikit.x_client_transaction.transaction.MAX_STATIC_IMPORTS', 2):
            self.assertEqual(await ClientTransaction().get_indices(page, session, {}), (2, [12]))

        self.assertEqual(session.request.await_count, len(bodies))

    async def test_failed_initialization_does_not_mark_transaction_ready(self):
        tx = ClientTransaction()
        page = BeautifulSoup('<html></html>', 'html.parser')

        with patch('twikit.x_client_transaction.transaction.handle_x_migration', return_value=page):
            with self.assertRaisesRegex(Exception, 'KEY_BYTE'):
                await tx.init(AsyncMock(), {})

        self.assertIsNone(tx.home_page_response)


    def test_animation_parser_ignores_text_and_stylesheet_nodes(self):
        page = BeautifulSoup(
            """
            <style id="loading-x-anim-styles"></style>
            <div id="loading-x-anim-container">
            <svg id="loading-x-anim-0">
              <g>
                <path d="unused" />
                <!-- X may format the animation SVG with whitespace or comments. -->
                <path d="M00000000C1 2 3" />
              </g>
              <style>svg { display: none; }</style>
            </svg>
            </div>
            """,
            'html.parser',
        )

        self.assertEqual(ClientTransaction().get_2d_array([0] * 6, page), [[], [1, 2, 3]])
