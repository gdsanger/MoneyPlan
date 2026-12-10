"""
OAuth2 validator for the MCP authorization server.

Differences from django-oauth-toolkit's default validator:
- Loopback redirect URIs (RFC 8252 §7.3, used by Claude Code) match on scheme,
  host and path only; the port is ignored — for ``localhost`` and
  ``127.0.0.1`` alike.
- Only PKCE ``S256`` is accepted; ``plain`` (or a missing method) is rejected.
"""
from urllib.parse import urlsplit

from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.oauth2 import InvalidRequestError

LOOPBACK_HOSTS = ('localhost', '127.0.0.1')


def is_loopback_uri(uri):
    parts = urlsplit(uri)
    return parts.scheme == 'http' and parts.hostname in LOOPBACK_HOSTS


def loopback_uris_match(uri, registered):
    """Compare two loopback URIs, ignoring the port."""
    a, b = urlsplit(uri), urlsplit(registered)
    return (
        is_loopback_uri(uri) and is_loopback_uri(registered)
        and a.hostname == b.hostname
        and a.path == b.path
        and a.query == b.query
        and not a.fragment
        and '@' not in a.netloc
    )


class MoneyPlanOAuth2Validator(OAuth2Validator):
    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        if super().validate_redirect_uri(client_id, redirect_uri, request, *args, **kwargs):
            return True
        if not is_loopback_uri(redirect_uri):
            return False
        return any(
            loopback_uris_match(redirect_uri, registered)
            for registered in request.client.redirect_uris.split()
        )

    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        if request.code_challenge_method != 'S256':
            raise InvalidRequestError(
                description='PKCE with code_challenge_method=S256 is required.',
                request=request,
            )
        return super().save_authorization_code(client_id, code, request, *args, **kwargs)
