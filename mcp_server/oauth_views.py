"""
OAuth 2.1 endpoints for the MCP connector besides the django-oauth-toolkit
views under /oauth/: Dynamic Client Registration (RFC 7591) and the discovery
documents (RFC 9728 protected resource metadata, RFC 8414 authorization server
metadata).
"""
import json
import time
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from oauth2_provider.models import get_application_model

from .oauth_validator import is_loopback_uri

SCOPE = 'mcp'
LOOPBACK_CALLBACK_PATH = '/callback'


def redirect_uri_allowed(uri):
    if not isinstance(uri, str):
        return False
    if uri in settings.MCP_OAUTH_ALLOWED_REDIRECT_URIS:
        return True
    parts = urlsplit(uri)
    try:
        parts.port  # raises ValueError for an invalid port
    except ValueError:
        return False
    return (
        is_loopback_uri(uri)
        and parts.path == LOOPBACK_CALLBACK_PATH
        and not parts.query and not parts.fragment
        and '@' not in parts.netloc
    )


def _error(error, description, status=400):
    return JsonResponse({'error': error, 'error_description': description}, status=status)


def _owner():
    """The single superuser owns registered clients; otherwise no owner."""
    superusers = list(get_user_model().objects.filter(is_superuser=True)[:2])
    return superusers[0] if len(superusers) == 1 else None


@csrf_exempt
@require_POST
def register_client(request):
    try:
        metadata = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return _error('invalid_client_metadata', 'Body must be valid JSON.')
    if not isinstance(metadata, dict):
        return _error('invalid_client_metadata', 'Body must be a JSON object.')

    redirect_uris = metadata.get('redirect_uris')
    if (
        not isinstance(redirect_uris, list) or not redirect_uris
        or not all(redirect_uri_allowed(uri) for uri in redirect_uris)
    ):
        return _error('invalid_redirect_uri', 'redirect_uris contains a URI that is not allowed.')

    client_name = metadata.get('client_name')
    if not isinstance(client_name, str) or not client_name.strip():
        client_name = 'MCP-Client'
    client_name = client_name.strip()[:255]

    Application = get_application_model()
    application = Application.objects.create(
        name=client_name,
        user=_owner(),
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=' '.join(redirect_uris),
        skip_authorization=False,
    )
    return JsonResponse({
        'client_id': application.client_id,
        'client_id_issued_at': int(time.time()),
        'client_name': application.name,
        'redirect_uris': redirect_uris,
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'none',
    }, status=201)


@require_GET
def protected_resource_metadata(request, *args, **kwargs):
    return JsonResponse({
        'resource': settings.MCP_RESOURCE_URL,
        'authorization_servers': [settings.MCP_OAUTH_ISSUER],
        'scopes_supported': [SCOPE],
        'bearer_methods_supported': ['header'],
    })


@require_GET
def authorization_server_metadata(request):
    issuer = settings.MCP_OAUTH_ISSUER
    return JsonResponse({
        'issuer': issuer,
        'authorization_endpoint': issuer + reverse('oauth2_provider:authorize'),
        'token_endpoint': issuer + reverse('oauth2_provider:token'),
        'registration_endpoint': issuer + reverse('mcp_oauth_register'),
        'revocation_endpoint': issuer + reverse('oauth2_provider:revoke-token'),
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': ['none'],
        'scopes_supported': [SCOPE],
    })
