from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_application_model


def create_access_token(scope='mcp', expires_in=3600, username='mcp-user', is_active=True,
                        token='test-access-token'):
    """Create a user, a public OAuth application and an access token; return the token string."""
    user, _ = get_user_model().objects.get_or_create(username=username, defaults={'is_active': is_active})
    if user.is_active != is_active:
        user.is_active = is_active
        user.save()
    application = get_application_model().objects.create(
        name='Test-Client', user=None, client_type='public',
        authorization_grant_type='authorization-code',
        redirect_uris='https://claude.ai/api/mcp/auth_callback',
    )
    get_access_token_model().objects.create(
        user=user, application=application, token=token, scope=scope,
        expires=timezone.now() + timedelta(seconds=expires_in),
    )
    return token
