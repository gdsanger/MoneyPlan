import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from oauth2_provider.models import get_application_model

CLAUDE_REDIRECT = 'https://claude.ai/api/mcp/auth_callback'


def pkce_pair(verifier='v' * 64):
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b'=').decode()


@override_settings(MCP_OAUTH_ISSUER='https://mp.angerlabs.de', MCP_RESOURCE_URL='https://mp.angerlabs.de/mcp')
class MetadataTestCase(TestCase):
    def test_protected_resource_metadata(self):
        for path in ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp'):
            data = self.client.get(path).json()
            self.assertEqual(data, {
                'resource': 'https://mp.angerlabs.de/mcp',
                'authorization_servers': ['https://mp.angerlabs.de'],
                'scopes_supported': ['mcp'],
                'bearer_methods_supported': ['header'],
            })

    def test_authorization_server_metadata(self):
        data = self.client.get('/.well-known/oauth-authorization-server').json()
        self.assertEqual(data['issuer'], 'https://mp.angerlabs.de')
        self.assertEqual(data['authorization_endpoint'], 'https://mp.angerlabs.de/oauth/authorize/')
        self.assertEqual(data['token_endpoint'], 'https://mp.angerlabs.de/oauth/token/')
        self.assertEqual(data['registration_endpoint'], 'https://mp.angerlabs.de/oauth/register/')
        self.assertEqual(data['revocation_endpoint'], 'https://mp.angerlabs.de/oauth/revoke_token/')
        self.assertEqual(data['response_types_supported'], ['code'])
        self.assertEqual(data['grant_types_supported'], ['authorization_code', 'refresh_token'])
        self.assertEqual(data['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(data['token_endpoint_auth_methods_supported'], ['none'])
        self.assertEqual(data['scopes_supported'], ['mcp'])

    @override_settings(MCP_OAUTH_ISSUER='http://localhost:8000', MCP_RESOURCE_URL='http://localhost:8000/mcp')
    def test_settings_drive_urls(self):
        data = self.client.get('/.well-known/oauth-protected-resource').json()
        self.assertEqual(data['resource'], 'http://localhost:8000/mcp')
        self.assertEqual(data['authorization_servers'], ['http://localhost:8000'])


class RegistrationTestCase(TestCase):
    def _register(self, payload, raw=None):
        return self.client.post(
            '/oauth/register/', raw if raw is not None else json.dumps(payload),
            content_type='application/json',
        )

    def test_valid_registration_creates_public_client(self):
        response = self._register({'client_name': 'Claude', 'redirect_uris': [CLAUDE_REDIRECT]})
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['client_name'], 'Claude')
        self.assertEqual(data['redirect_uris'], [CLAUDE_REDIRECT])
        self.assertEqual(data['grant_types'], ['authorization_code', 'refresh_token'])
        self.assertEqual(data['response_types'], ['code'])
        self.assertEqual(data['token_endpoint_auth_method'], 'none')
        self.assertIn('client_id_issued_at', data)
        app = get_application_model().objects.get(client_id=data['client_id'])
        self.assertEqual(app.client_type, 'public')
        self.assertEqual(app.authorization_grant_type, 'authorization-code')
        self.assertFalse(app.skip_authorization)

    def test_loopback_uris_with_any_port_allowed(self):
        uris = ['http://localhost:53124/callback', 'http://127.0.0.1/callback', 'http://127.0.0.1:9/callback']
        response = self._register({'redirect_uris': uris})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['client_name'], 'MCP-Client')

    def test_other_redirect_uris_rejected(self):
        for uris in (
            ['https://evil.example.com/cb'],
            [CLAUDE_REDIRECT, 'https://evil.example.com/cb'],
            ['http://localhost:1234/other'],
            ['http://evil.example.com/callback'],
            ['https://localhost/callback'],
            [],
        ):
            response = self._register({'redirect_uris': uris})
            self.assertEqual(response.status_code, 400, uris)
            self.assertEqual(response.json()['error'], 'invalid_redirect_uri')
        self.assertEqual(get_application_model().objects.count(), 0)

    def test_broken_json_rejected(self):
        response = self._register(None, raw='{not json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_client_metadata')

    def test_jeeves_redirect_uri_allowed_by_default(self):
        response = self._register({
            'client_name': 'Jeeves',
            'redirect_uris': ['https://jeeves.angerlabs.de/verbindungen/oauth/callback/'],
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'none',
            'scope': 'mcp',
        })
        self.assertEqual(response.status_code, 201)

    def test_extra_redirect_uris_from_environment(self):
        import importlib
        import os
        from unittest import mock

        from config import settings as settings_module

        env = {'MCP_OAUTH_EXTRA_REDIRECT_URIS': ' https://a.example.com/cb , ,https://b.example.com/cb'}
        try:
            with mock.patch.dict(os.environ, env):
                reloaded = importlib.reload(settings_module)
            self.assertEqual(
                reloaded.MCP_OAUTH_ALLOWED_REDIRECT_URIS[-2:],
                ['https://a.example.com/cb', 'https://b.example.com/cb'],
            )
            self.assertIn(CLAUDE_REDIRECT, reloaded.MCP_OAUTH_ALLOWED_REDIRECT_URIS)
        finally:
            importlib.reload(settings_module)

    @override_settings(MCP_OAUTH_ALLOWED_REDIRECT_URIS=[CLAUDE_REDIRECT, 'https://other.example.com/cb'])
    def test_whitelist_extensible_via_setting(self):
        response = self._register({'redirect_uris': ['https://other.example.com/cb']})
        self.assertEqual(response.status_code, 201)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get('/oauth/register/').status_code, 405)


class CodeFlowTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('chris', password='pw')

    def _register(self, redirect_uri=CLAUDE_REDIRECT):
        response = self.client.post(
            '/oauth/register/', json.dumps({'redirect_uris': [redirect_uri]}),
            content_type='application/json',
        )
        return response.json()['client_id']

    def _authorize_params(self, client_id, redirect_uri=CLAUDE_REDIRECT, challenge=None, method='S256'):
        params = {
            'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri,
            'scope': 'mcp', 'state': 'xyz',
        }
        if challenge:
            params.update(code_challenge=challenge, code_challenge_method=method)
        return params

    def _full_flow(self, redirect_uri=CLAUDE_REDIRECT, registered=CLAUDE_REDIRECT, resource=None):
        client_id = self._register(registered)
        verifier, challenge = pkce_pair()
        params = self._authorize_params(client_id, redirect_uri, challenge)
        if resource:
            params['resource'] = resource

        self.client.logout()
        # Not logged in -> redirected to the MoneyPlan login, which returns here.
        response = self.client.get('/oauth/authorize/', params)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/accounts/login/'))

        self.client.login(username='chris', password='pw')
        response = self.client.get('/oauth/authorize/', params)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Zulassen')
        self.assertContains(response, 'Ablehnen')
        self.assertContains(response, urlsplit(redirect_uri).netloc)

        response = self.client.post('/oauth/authorize/', {**params, 'allow': 'Zulassen'})
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', redirect_uri)
        query = parse_qs(location.query)
        self.assertEqual(query['state'], ['xyz'])
        return client_id, verifier, query['code'][0]

    def _token(self, **data):
        # Django's test client form-encodes by default (application/x-www-form-urlencoded).
        return self.client.post('/oauth/token/', data)

    def test_full_flow_with_pkce_and_refresh_rotation(self):
        client_id, verifier, code = self._full_flow()
        response = self._token(
            grant_type='authorization_code', code=code, redirect_uri=CLAUDE_REDIRECT,
            client_id=client_id, code_verifier=verifier,
        )
        self.assertEqual(response.status_code, 200, response.content)
        tokens = response.json()
        self.assertEqual(tokens['scope'], 'mcp')
        self.assertEqual(tokens['expires_in'], 3600)

        from mcp_server.auth import access_token_is_valid
        self.assertTrue(access_token_is_valid(tokens['access_token']))

        response = self._token(
            grant_type='refresh_token', refresh_token=tokens['refresh_token'], client_id=client_id,
        )
        self.assertEqual(response.status_code, 200, response.content)
        refreshed = response.json()
        self.assertNotEqual(refreshed['refresh_token'], tokens['refresh_token'])

        response = self._token(
            grant_type='refresh_token', refresh_token=tokens['refresh_token'], client_id=client_id,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_grant')

    def _token_for_resource(self, resource):
        client_id, verifier, code = self._full_flow(resource=resource)
        response = self._token(
            grant_type='authorization_code', code=code, redirect_uri=CLAUDE_REDIRECT,
            client_id=client_id, code_verifier=verifier, resource=resource,
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['access_token']

    def test_token_bound_to_the_mcp_resource_is_accepted(self):
        # Clients like Jeeves send the resource indicator (RFC 8707) from the
        # protected resource metadata; such a token is audience-restricted.
        from oauth2_provider.models import get_access_token_model

        from mcp_server.auth import access_token_is_valid

        token = self._token_for_resource(settings.MCP_RESOURCE_URL)
        self.assertEqual(
            get_access_token_model().objects.get(token=token).resource,
            [settings.MCP_RESOURCE_URL],
        )
        self.assertTrue(access_token_is_valid(token))

    def test_token_bound_to_another_resource_is_refused(self):
        from mcp_server.auth import access_token_is_valid

        token = self._token_for_resource('https://other.example.com/mcp')
        self.assertFalse(access_token_is_valid(token))

    def test_loopback_redirect_with_arbitrary_port(self):
        for host in ('127.0.0.1', 'localhost'):
            uri = f'http://{host}:51789/callback'
            self._full_flow(redirect_uri=uri, registered=f'http://{host}/callback')

    def test_wrong_code_verifier_rejected(self):
        client_id, _verifier, code = self._full_flow()
        response = self._token(
            grant_type='authorization_code', code=code, redirect_uri=CLAUDE_REDIRECT,
            client_id=client_id, code_verifier='x' * 64,
        )
        self.assertEqual(response.status_code, 400)

    def test_authorize_without_pkce_rejected(self):
        client_id = self._register()
        self.client.login(username='chris', password='pw')
        params = self._authorize_params(client_id)
        response = self.client.get('/oauth/authorize/', params)
        self.assertNotEqual(response.status_code, 200)
        response = self.client.post('/oauth/authorize/', {**params, 'allow': 'Zulassen'})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('code', parse_qs(urlsplit(response['Location']).query))

    def test_authorize_with_plain_pkce_rejected(self):
        client_id = self._register()
        self.client.login(username='chris', password='pw')
        params = self._authorize_params(client_id, challenge='c' * 50, method='plain')
        response = self.client.post('/oauth/authorize/', {**params, 'allow': 'Zulassen'})
        self.assertNotIn('code', parse_qs(urlsplit(response['Location']).query)
                         if response.status_code == 302 else {})

    def test_unregistered_redirect_uri_rejected(self):
        client_id = self._register()
        self.client.login(username='chris', password='pw')
        _verifier, challenge = pkce_pair()
        params = self._authorize_params(client_id, 'https://evil.example.com/cb', challenge)
        response = self.client.get('/oauth/authorize/', params)
        self.assertEqual(response.status_code, 400)

    def test_denying_returns_access_denied(self):
        client_id = self._register()
        self.client.login(username='chris', password='pw')
        _verifier, challenge = pkce_pair()
        params = self._authorize_params(client_id, challenge=challenge)
        response = self.client.post('/oauth/authorize/', params)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response['Location']).query)['error'], ['access_denied'])
