"""
ASGI middleware guarding the MCP Streamable HTTP endpoint with OAuth 2.1
access tokens issued by MoneyPlan itself (django-oauth-toolkit, see
config/urls.py and mcp_server/oauth_views.py).

Only `Authorization: Bearer <access_token>` is accepted. Unauthenticated
requests get a 401 with a `WWW-Authenticate` header pointing at the protected
resource metadata (RFC 9728) so MCP clients can start the OAuth flow.

Every response gets `Cache-Control: no-store`. Requests that don't arrive over
HTTPS (per X-Forwarded-Proto, set by the reverse proxy) are rejected unless
MCP_REQUIRE_HTTPS is disabled (e.g. for local development).
"""
import hmac
import json
from types import SimpleNamespace

from asgiref.sync import sync_to_async
from django.conf import settings
from oauth2_provider.oauth2_validators import OAuth2Validator

MCP_SCOPE = 'mcp'


def _extract_token(scope):
    headers = dict(scope.get('headers') or [])
    auth_header = headers.get(b'authorization', b'').decode('latin-1')
    if auth_header.lower().startswith('bearer '):
        return auth_header[len('bearer '):].strip() or None
    return None


def _is_https(scope):
    if scope.get('scheme') == 'https':
        return True
    headers = dict(scope.get('headers') or [])
    forwarded_proto = headers.get(b'x-forwarded-proto', b'').decode('latin-1').lower()
    return forwarded_proto == 'https'


def access_token_is_valid(token):
    """True for an existing, unexpired OAuth access token with scope `mcp`
    that belongs to an active user. Synchronous (touches the database)."""
    if not token:
        return False
    # The request URI is the MCP resource itself: django-oauth-toolkit (>= 3.4)
    # checks a token bound to a resource indicator (RFC 8707, sent e.g. by
    # Jeeves) against it and refuses such a token for an empty URI.
    request = SimpleNamespace(user=None, uri=settings.MCP_RESOURCE_URL)
    if not OAuth2Validator().validate_bearer_token(token, [MCP_SCOPE], request):
        return False
    user = getattr(request, 'user', None)
    return bool(user and user.is_active)


def token_is_valid(token):
    """Constant-time check against the optional static settings.MCP_ACCESS_TOKEN.

    Only used by the attachment upload API (curl from agent environments);
    /mcp itself accepts OAuth access tokens only.
    """
    expected = settings.MCP_ACCESS_TOKEN
    if not expected or not token:
        return False
    return hmac.compare_digest(token, expected)


def extract_token_from_django_request(request):
    """Bearer token from the Authorization header of a regular (WSGI) Django view."""
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if auth_header.lower().startswith('bearer '):
        return auth_header[len('bearer '):].strip() or None
    return None


async def _send_json_error(send, status, message, www_authenticate=None):
    body = json.dumps({'error': message}).encode('utf-8')
    headers = [
        (b'content-type', b'application/json'),
        (b'cache-control', b'no-store'),
    ]
    if www_authenticate:
        headers.append((b'www-authenticate', www_authenticate.encode('latin-1')))
    await send({'type': 'http.response.start', 'status': status, 'headers': headers})
    await send({'type': 'http.response.body', 'body': body})


def _resource_metadata_url():
    return f'{settings.MCP_OAUTH_ISSUER}/.well-known/oauth-protected-resource/mcp'


class OAuthBearerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        if settings.MCP_REQUIRE_HTTPS and not _is_https(scope):
            await _send_json_error(send, 403, 'HTTPS required')
            return

        challenge = f'Bearer resource_metadata="{_resource_metadata_url()}"'
        token = _extract_token(scope)
        if not token:
            await _send_json_error(send, 401, 'Missing access token', challenge)
            return
        if not await sync_to_async(access_token_is_valid)(token):
            await _send_json_error(
                send, 401, 'Invalid or expired access token',
                f'{challenge}, error="invalid_token"',
            )
            return

        async def send_with_no_store(message):
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers') or [])
                headers.append((b'cache-control', b'no-store'))
                message = {**message, 'headers': headers}
            await send(message)

        await self.app(scope, receive, send_with_no_store)
