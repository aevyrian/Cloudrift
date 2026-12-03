"""Response security policy without reading or buffering ASGI bodies."""


HTML_CSP = (
    b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
    b"media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; "
    b"object-src 'none'; frame-ancestors 'none'"
)
_COMMENT_CSP = b"default-src 'none'; sandbox"


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path = scope['path']

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                headers = [(name.lower(), value) for name, value in message.get('headers', ())]

                def values(name):
                    return [value for key, value in headers if key == name]

                def replace(name, value):
                    headers[:] = [(key, val) for key, val in headers if key != name]
                    headers.append((name, value))

                replace(b'x-content-type-options', b'nosniff')
                replace(b'referrer-policy', b'no-referrer')
                if path.startswith('/api/'):
                    cache = values(b'cache-control')
                    directives = {directive.strip().lower() for value in cache for directive in value.split(b',')}
                    if b'no-store' not in directives or b'public' in directives or any(b'"' in value for value in cache):
                        replace(b'cache-control', b'no-store')
                html = any(value.split(b';', 1)[0].strip().lower() == b'text/html'
                           for value in values(b'content-type'))
                policies = values(b'content-security-policy')
                comment_sandbox = (path.startswith('/api/comment-assets/')
                                   and any(policy.strip() == _COMMENT_CSP for policy in policies))
                if html and not comment_sandbox and HTML_CSP not in policies:
                    # Enforced CSP headers intersect, so retain any stricter downstream directives.
                    headers.append((b'content-security-policy', HTML_CSP))
                message = {**message, 'headers': headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
