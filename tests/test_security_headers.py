from unittest import IsolatedAsyncioTestCase


class SecurityHeaderTests(IsolatedAsyncioTestCase):
    async def response(self, path, headers):
        from app.security_headers import SecurityHeadersMiddleware

        messages = []

        async def app(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 206, 'headers': headers})
            self.assertEqual(len(messages), 1)
            await send({'type': 'http.response.body', 'body': b'a', 'more_body': True})
            self.assertEqual(len(messages), 2)
            await send({'type': 'http.response.body', 'body': b'b'})

        async def send(message):
            messages.append(message)

        await SecurityHeadersMiddleware(app)({'type': 'http', 'path': path}, None, send)
        self.assertEqual([m['body'] for m in messages[1:]], [b'a', b'b'])
        return dict(messages[0]['headers'])

    async def test_html_receives_strict_policy_and_cannot_weaken_existing_policy(self):
        headers = await self.response('/', [(b'content-type', b'Text/HTML; charset=utf-8'),
                                            (b'Content-Security-Policy', b"default-src *")])
        policy = headers[b'content-security-policy']
        self.assertIn(b"default-src 'none'", policy)
        self.assertIn(b"frame-ancestors 'none'", policy)
        self.assertNotIn(b'unsafe-inline', policy)
        self.assertNotIn(b'unsafe-eval', policy)
        self.assertEqual(headers[b'x-content-type-options'], b'nosniff')
        self.assertEqual(headers[b'referrer-policy'], b'no-referrer')

    async def test_api_forces_no_store_and_keeps_existing_private_no_store(self):
        for old, expected in ((b'public, max-age=3600', b'no-store'),
                              (b'ext="a,no-store,b", max-age=3600', b'no-store'),
                              (b'private, no-store', b'private, no-store')):
            headers = await self.response('/api/media/123/0', [(b'cache-control', old)])
            self.assertEqual(headers[b'cache-control'], expected)

    async def test_comment_sandbox_is_preserved_even_if_html(self):
        headers = await self.response('/api/comment-assets/asset', [
            (b'content-type', b'text/html'),
            (b'content-security-policy', b"default-src 'none'; sandbox"),
        ])
        self.assertEqual(headers[b'content-security-policy'], b"default-src 'none'; sandbox")
        self.assertEqual(headers[b'cache-control'], b'no-store')
