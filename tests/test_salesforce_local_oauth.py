import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from tap_salesforce import resolve_auth_mode, validate_config
from tap_salesforce.salesforce import Salesforce
from tap_salesforce.salesforce.local_oauth import (
    LOCAL_OAUTH_REQUEST_TIMEOUT_SECONDS,
    LocalOAuthClient,
    LocalOAuthError,
    validate_local_oauth_config,
)


class _RedirectAdapter(requests.adapters.BaseAdapter):
    def __init__(self, status_code):
        super().__init__()
        self.status_code = status_code
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = (
            self.status_code if request.url.startswith('https://') else 200)
        response.headers['Location'] = 'http://insecure.example/oauth/token'
        response._content = json.dumps({
            'access_token': 'redirect-access-token',
            'instance_url': 'https://instance.example',
            'refresh_token': 'redirect-refresh-token',
        }).encode('utf-8')
        return response

    def close(self):
        pass


def _local_oauth(log_path, **overrides):
    config = {
        'client_id': 'client-id',
        'client_secret': 'client-secret',
        'refresh_token': 'refresh-token-1',
        'refresh_token_log_path': str(log_path),
    }
    config.update(overrides)
    return config


def _tap_config(local_oauth):
    return {
        'start_date': '2020-01-01T00:00:00Z',
        'api_type': 'REST',
        'select_fields_by_default': True,
        'source_type': 'object',
        'object_name': 'Account',
        'auth_mode': 'local',
        'local_oauth': local_oauth,
    }


class LocalOAuthConfigTests(unittest.TestCase):
    def test_accepts_explicit_local_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            config = _tap_config(_local_oauth(
                Path(directory) / 'tokens.jsonl'))

            validate_config(config)

            self.assertEqual(resolve_auth_mode(config), 'local')

    def test_local_oauth_block_does_not_enable_mode_implicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            config = _tap_config(_local_oauth(
                Path(directory) / 'tokens.jsonl'))
            del config['auth_mode']

            with self.assertRaisesRegex(
                    Exception, "token_broker is required unless auth_mode is 'local'"):
                validate_config(config)

    def test_token_broker_takes_precedence_over_local_mode(self):
        config = _tap_config('ignored-invalid-local-config')
        config['token_broker'] = {
            'endpoint': 'https://broker.example/token',
            'connection_id': 'connection-id',
            'task_auth_token': 'task-token',
        }

        validate_config(config)

        self.assertEqual(resolve_auth_mode(config), 'broker')

    def test_rejects_non_boolean_sandbox_flag(self):
        with self.assertRaisesRegex(
                LocalOAuthError, 'is_sandbox must be a boolean'):
            validate_local_oauth_config(_local_oauth(
                'tokens.jsonl',
                is_sandbox='true'))


class LocalOAuthClientTests(unittest.TestCase):
    def test_uses_sandbox_endpoint_and_preserves_request_secrets_in_memory_only(self):
        self._assert_default_endpoint(False, 'login.salesforce.com')
        self._assert_default_endpoint(True, 'test.salesforce.com')

    def _assert_default_endpoint(self, is_sandbox, domain):
        with tempfile.TemporaryDirectory() as directory:
            response = mock.Mock()
            response.json.return_value = {
                'access_token': 'access-token',
                'instance_url': 'https://example.my.salesforce.com',
                'issued_at': '12345',
            }
            response.raise_for_status.return_value = None
            session = mock.Mock()
            session.post.return_value = response
            log_path = Path(directory) / 'tokens.jsonl'
            client = LocalOAuthClient(
                _local_oauth(log_path, is_sandbox=is_sandbox),
                session=session)

            credentials = client.fetch_credentials('startup')

            self.assertEqual(credentials['access_token'], 'access-token')
            session.post.assert_called_once_with(
                'https://{}/services/oauth2/token'.format(domain),
                data={
                    'grant_type': 'refresh_token',
                    'client_id': 'client-id',
                    'client_secret': 'client-secret',
                    'refresh_token': 'refresh-token-1',
                },
                timeout=LOCAL_OAUTH_REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False)
            self.assertEqual(log_path.read_text(encoding='utf-8'), '')

    def test_custom_url_and_response_routing(self):
        cases = [
            ({'service_url': 'https://service.example'}, 'https://service.example'),
            ({'instance_url': 'https://instance.example',
              'service_url': 'https://service.example'}, 'https://instance.example'),
            ({'instance_url': ' ',
              'service_url': 'https://service.example'}, 'https://service.example'),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                session = mock.Mock()
                session.post.return_value.json.return_value = {
                    'access_token': 'opaque-token', **payload,
                }
                client = LocalOAuthClient(
                    _local_oauth(Path(directory) / 'tokens.jsonl',
                                 base_url='https://custom.example/proxy/', is_sandbox=True),
                    session=session, base_url='http://ignored.example')

                credentials = client.fetch_credentials('startup')
                client.fetch_credentials('periodic')

                self.assertEqual(credentials['instance_url'], expected)
                self.assertEqual(
                    [entry.args[0] for entry in session.post.call_args_list],
                    ['https://custom.example/proxy/services/oauth2/token'] * 2)

    def test_rejects_downgrade_redirects_without_forwarding_credentials(self):
        for status_code in (307, 308):
            with self.subTest(status_code=status_code), \
                    tempfile.TemporaryDirectory() as directory, \
                    requests.Session() as session:
                adapter = _RedirectAdapter(status_code)
                session.trust_env = False
                session.mount('https://', adapter)
                session.mount('http://', adapter)
                log_path = Path(directory) / 'tokens.jsonl'
                client = LocalOAuthClient(
                    _local_oauth(log_path, base_url='https://oauth.example'),
                    session=session)

                with self.assertLogs(
                        'tap_salesforce.salesforce.local_oauth',
                        level='ERROR') as captured:
                    with self.assertRaisesRegex(
                            LocalOAuthError, 'Local OAuth token exchange failed'):
                        client.fetch_credentials('startup')

                self.assertEqual(
                    [request.url for request in adapter.requests],
                    ['https://oauth.example/services/oauth2/token'])
                self.assertEqual(adapter.requests[0].method, 'POST')
                self.assertIn(
                    'client_secret=client-secret', adapter.requests[0].body)
                self.assertIn(
                    'refresh_token=refresh-token-1', adapter.requests[0].body)
                self.assertEqual(client.refresh_token, 'refresh-token-1')
                self.assertEqual(log_path.read_text(encoding='utf-8'), '')
                logged = ' '.join(captured.output)
                for secret in ('client-secret', 'refresh-token-1',
                               'redirect-access-token', 'redirect-refresh-token'):
                    self.assertNotIn(secret, logged)

    def test_rejects_unsafe_or_malformed_base_urls_before_request(self):
        urls = (
            'http://public.example', 'ftp://public.example',
            '//public.example', 'https://', 'https://[invalid',
            'https://public.example:invalid', 'https://public.example:65536',
            'https://public example', 'https://public.example\n', 123,
        )
        for base_url in urls:
            for source in ('nested', 'top-level'):
                with self.subTest(base_url=base_url, source=source), \
                        tempfile.TemporaryDirectory() as directory:
                    session = mock.Mock()
                    config = _local_oauth(Path(directory) / 'tokens.jsonl')
                    if source == 'nested':
                        config['base_url'] = base_url
                    client = LocalOAuthClient(
                        config, session=session,
                        base_url=base_url if source == 'top-level' else None)

                    with self.assertRaisesRegex(LocalOAuthError, 'valid HTTPS URL'):
                        client.fetch_credentials('startup')

                    session.post.assert_not_called()

    def test_uses_top_level_https_proxy_url_with_certificate_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.return_value.json.return_value = {
                'access_token': 'access-token',
                'instance_url': 'https://instance.example',
            }
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'),
                session=session, base_url='https://proxy.example:8443/oauth/')

            client.fetch_credentials('startup')

            session.post.assert_called_once_with(
                'https://proxy.example:8443/oauth/services/oauth2/token',
                data={
                    'grant_type': 'refresh_token',
                    'client_id': 'client-id',
                    'client_secret': 'client-secret',
                    'refresh_token': 'refresh-token-1',
                },
                timeout=LOCAL_OAUTH_REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False)

    def test_rejects_response_without_api_url(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.return_value.json.return_value = {
                'access_token': 'opaque-token',
            }
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl',
                             base_url='https://custom.example'),
                session=session)
            with self.assertRaisesRegex(LocalOAuthError, 'instance_url or service_url'):
                client.fetch_credentials('startup')

    @mock.patch('tap_salesforce.salesforce.local_oauth.LOGGER')
    def test_appends_each_rotated_token_with_timestamp_and_uses_latest_token(
            self, logger):
        with tempfile.TemporaryDirectory() as directory:
            first_response = mock.Mock()
            first_response.json.return_value = {
                'access_token': 'access-token-1',
                'instance_url': 'https://example.my.salesforce.com',
                'issued_at': '1',
                'refresh_token': 'refresh-token-2',
            }
            first_response.raise_for_status.return_value = None
            second_response = mock.Mock()
            second_response.json.return_value = {
                'access_token': 'access-token-2',
                'instance_url': 'https://example.my.salesforce.com',
                'issued_at': '2',
                'refresh_token': 'refresh-token-3',
            }
            second_response.raise_for_status.return_value = None
            session = mock.Mock()
            session.post.side_effect = [first_response, second_response]
            log_path = Path(directory) / 'tokens.jsonl'
            client = LocalOAuthClient(_local_oauth(log_path), session=session)

            client.fetch_credentials('startup')
            client.fetch_credentials('periodic')

            entries = [
                json.loads(line)
                for line in log_path.read_text(encoding='utf-8').splitlines()
            ]
            self.assertEqual(
                [entry['refresh_token'] for entry in entries],
                ['refresh-token-2', 'refresh-token-3'])
            self.assertTrue(all(entry['timestamp'].endswith('Z')
                                for entry in entries))
            self.assertEqual(
                session.post.call_args_list[1].kwargs['data']['refresh_token'],
                'refresh-token-2')
            logged = str(logger.mock_calls)
            self.assertNotIn('refresh-token-1', logged)
            self.assertNotIn('refresh-token-2', logged)
            self.assertNotIn('refresh-token-3', logged)
            self.assertIn('new_refresh_token_returned=%s', logged)
            self.assertIn('refresh_token_logged=%s', logged)
            self.assertIn(str(log_path), logged)


class LocalOAuthSalesforceTests(unittest.TestCase):
    @mock.patch('tap_salesforce.salesforce.requests.Session')
    def test_custom_base_url_does_not_override_broker_routing(self, session):
        session.return_value.get.return_value.headers = {
            'Sforce-Limit-Info': 'api-usage=1/1000',
        }
        session.return_value.post.return_value.json.return_value = {
            'accessToken': 'opaque-token',
            'instanceUrl': 'https://broker-instance.example',
            'tokenVersion': '1',
        }
        salesforce = Salesforce(
            default_start_date='2020-01-01T00:00:00Z',
            source_type='object',
            object_name='Account',
            base_url='https://custom.example',
            token_broker={
                'endpoint': 'https://broker.example/token',
                'connection_id': 'connection-id',
                'task_auth_token': 'task-token',
            })

        salesforce.login()
        salesforce.describe()

        self.assertEqual(session.return_value.post.call_args.args[0],
                         'https://broker.example/token')
        self.assertEqual(session.return_value.get.call_args.args[0],
                         'https://broker-instance.example/services/data/v52.0/sobjects/Account/describe')

    @mock.patch('tap_salesforce.salesforce.requests.Session')
    def test_app_config_base_url_routes_exchange_and_service_url_routes_api(self, session):
        with tempfile.TemporaryDirectory() as directory:
            session.return_value.get.return_value.headers = {
                'Sforce-Limit-Info': 'api-usage=1/1000',
            }
            session.return_value.post.return_value.json.return_value = {
                'access_token': 'opaque-token',
                'service_url': 'https://service.example',
            }
            salesforce = Salesforce(
                default_start_date='2020-01-01T00:00:00Z',
                source_type='object',
                object_name='Account',
                auth_mode='local',
                base_url='https://custom.example/',
                local_oauth=_local_oauth(Path(directory) / 'tokens.jsonl'))

            salesforce.login()
            salesforce.describe()

            self.assertEqual(session.return_value.post.call_args.args[0],
                             'https://custom.example/services/oauth2/token')
            self.assertEqual(session.return_value.get.call_args.args[0],
                             'https://service.example/services/data/v52.0/sobjects/Account/describe')

    @mock.patch.object(Salesforce, '_login_local')
    def test_existing_refresh_reasons_dispatch_to_local_oauth(self, login_local):
        with tempfile.TemporaryDirectory() as directory:
            salesforce = Salesforce(
                default_start_date='2020-01-01T00:00:00Z',
                source_type='object',
                object_name='Account',
                auth_mode='local',
                local_oauth=_local_oauth(
                    Path(directory) / 'tokens.jsonl'))

            salesforce.login()
            salesforce._refresh_auth('periodic')
            salesforce._refresh_auth('invalid_session')

            self.assertEqual(
                login_local.call_args_list,
                [
                    mock.call('startup'),
                    mock.call('periodic'),
                    mock.call('invalid_session'),
                ])


if __name__ == '__main__':
    unittest.main()
