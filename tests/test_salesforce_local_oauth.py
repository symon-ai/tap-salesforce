import json
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

import requests

from tap_salesforce import main_impl, resolve_auth_mode, validate_config
from tap_salesforce.salesforce import Salesforce
from tap_salesforce.salesforce.local_oauth import (
    LOCAL_OAUTH_REQUEST_TIMEOUT_SECONDS,
    LocalOAuthClient,
    LocalOAuthError,
    validate_local_oauth_config,
)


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

    def test_rejects_malformed_base_urls_without_echoing_them(self):
        invalid_urls = (
            42, '', 'http://example.test', 'https:///proxy',
            'https://user:secret@example.test/proxy',
            'https://example.test/proxy?token=secret',
            'https://example.test/proxy#secret', 'https://example.test:',
            'https://example.test:99999', 'https://[::1',
            'https://example.test/invalid\npath', 'https://example.test\\proxy',
            'https://bad%20host.test/proxy', 'https://example.test/proxy/%2e%2e',
        )
        for value in invalid_urls:
            for nested in (True, False):
                with self.subTest(value=value, nested=nested):
                    config = _tap_config(_local_oauth('tokens.jsonl'))
                    destination = config['local_oauth'] if nested else config
                    destination['base_url'] = value
                    with self.assertRaisesRegex(Exception, 'base_url must be an HTTPS URL') as ctx:
                        validate_config(config)
                    self.assertNotIn('secret', str(ctx.exception))


class LocalOAuthClientTests(unittest.TestCase):
    def test_uses_sandbox_endpoint_and_preserves_request_secrets_in_memory_only(self):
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
                _local_oauth(log_path, is_sandbox=True),
                session=session)

            credentials = client.fetch_credentials('startup')

            self.assertEqual(credentials['access_token'], 'access-token')
            session.post.assert_called_once_with(
                'https://test.salesforce.com/services/oauth2/token',
                data={
                    'grant_type': 'refresh_token',
                    'client_id': 'client-id',
                    'client_secret': 'client-secret',
                    'refresh_token': 'refresh-token-1',
                },
                timeout=LOCAL_OAUTH_REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False)
            self.assertEqual(log_path.read_text(encoding='utf-8'), '')

    def test_custom_token_endpoint_and_api_url_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl',
                             is_sandbox=True, base_url='https://proxy.example.test:8443/s%66/'),
                session=session)
            self.assertEqual(
                client.token_url, 'https://proxy.example.test:8443/sf/services/oauth2/token')

            instance_url = 'https://instance.example.test/instance'
            service_url = 'https://service.example.test/service'
            for endpoints, expected in (
                    ({'instance_url': instance_url + '/', 'service_url': service_url}, instance_url),
                    ({'instance_url': '  ', 'service_url': service_url + '/'}, service_url),
                    ({'service_url': ''}, 'https://proxy.example.test:8443/sf')):
                with self.subTest(endpoints=endpoints):
                    session.post.return_value.json.return_value = {
                        'access_token': 'access-token',
                        **endpoints,
                    }
                    self.assertEqual(client.fetch_credentials('startup')['instance_url'], expected)

            self.assertEqual(session.post.call_args.args[0], client.token_url)
            self.assertFalse(session.post.call_args.kwargs['allow_redirects'])

    def test_default_production_login_and_missing_api_url(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)
            self.assertEqual(client.token_url, 'https://login.salesforce.com/services/oauth2/token')
            session.post.return_value.json.return_value = {'access_token': 'access-token'}

            with self.assertRaisesRegex(LocalOAuthError, 'missing instance_url or service_url'):
                client.fetch_credentials('startup')

            session.post.return_value.json.return_value['service_url'] = 'https://service.example.test'
            self.assertEqual(client.fetch_credentials('startup')['instance_url'],
                             'https://service.example.test')

    def test_malformed_instance_url_does_not_fall_back_to_service_url(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.return_value.json.return_value = {
                'access_token': 'access-token',
                'instance_url': 'https://example.test/?secret=hidden',
                'service_url': 'https://service.example.test',
            }
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)
            with self.assertRaisesRegex(LocalOAuthError, 'response instance_url') as ctx:
                client.fetch_credentials('startup')
            self.assertNotIn('secret=hidden', str(ctx.exception))

    def test_token_exchange_does_not_follow_or_report_redirect_destination(self):
        def redirect(request, **_kwargs):
            response = requests.Response()
            response.status_code = 307
            response.request = request
            response.url = request.url
            response.headers['Location'] = 'https://elsewhere.example.test/?secret=hidden'
            response._content = b''
            response._content_consumed = True
            return response

        with tempfile.TemporaryDirectory() as directory, requests.Session() as session:
            session.trust_env = False
            adapter = mock.Mock()
            adapter.send.side_effect = redirect
            session.mount('https://', adapter)
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl',
                             base_url='https://proxy.example.test/sf'),
                session=session)

            with self.assertRaisesRegex(LocalOAuthError, 'returned a redirect') as ctx:
                client.fetch_credentials('startup')
            self.assertNotIn('secret=hidden', str(ctx.exception))
            adapter.send.assert_called_once()
            self.assertEqual(adapter.send.call_args.args[0].url, client.token_url)
            self.assertTrue(adapter.send.call_args.kwargs['verify'])

    def test_token_transport_error_has_no_sensitive_cause_in_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.side_effect = requests.RequestException('request failed with secret=hidden')
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)

            try:
                client.fetch_credentials('startup')
            except LocalOAuthError:
                self.assertNotIn('secret=hidden', traceback.format_exc())
            else:
                self.fail('Expected LocalOAuthError')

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
    def test_operator_controlled_local_oauth_keeps_normal_session(self):
        with tempfile.TemporaryDirectory() as directory:
            sf = Salesforce(
                default_start_date='2020-01-01T00:00:00Z',
                source_type='object',
                object_name='Account',
                auth_mode='local',
                local_oauth=_local_oauth(
                    Path(directory) / 'tokens.jsonl', base_url='https://127.0.0.1/sf'))
            self.addCleanup(sf.session.close)
            self.assertIs(sf.local_oauth_client.session, sf.session)
            self.assertTrue(sf.session.trust_env)
            self.assertIs(type(sf.session.get_adapter('https://127.0.0.1')),
                          requests.adapters.HTTPAdapter)

    def test_main_passes_top_level_base_url_to_local_oauth(self):
        with tempfile.TemporaryDirectory() as directory:
            config = _tap_config(_local_oauth(
                Path(directory) / 'tokens.jsonl',
                base_url='https://unused.example.test'))
            config['base_url'] = 'https://top-level.example.test/sf/'
            args = mock.Mock(config=config, discover=False, properties=None)
            with mock.patch('tap_salesforce.CONFIG', {}), mock.patch(
                    'tap_salesforce.singer_utils.parse_args', return_value=args), mock.patch(
                    'tap_salesforce.salesforce.requests.Session') as session_factory:
                post = session_factory.return_value.post
                post.return_value.json.return_value = {'access_token': 'access-token'}
                main_impl()

            post.assert_called_once()
            self.assertEqual(post.call_args.args[0],
                             'https://top-level.example.test/sf/services/oauth2/token')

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
