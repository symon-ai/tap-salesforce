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
from tap_salesforce.salesforce.rest import Rest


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

    def test_rejects_invalid_oauth_origins(self):
        for value in (
                None, 42, '', 'http://example.com',
                'https://user:secret@example.com',
                'https://example.com/services/oauth2/token',
                'https://example.com?', 'https://example.com/#',
                'https://example.com:65536', 'https://exa\tmple.com',
                'https://localhost', 'https://sfdc.internal', 'https://home.arpa',
                'https://127.0.0.1', 'https://2130706433', 'https://[::1]'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(LocalOAuthError, 'local_oauth.base_url'):
                    validate_local_oauth_config(_local_oauth(
                        'tokens.jsonl', base_url=value))


class LocalOAuthClientTests(unittest.TestCase):
    def test_uses_sandbox_endpoint_and_preserves_request_secrets_in_memory_only(self):
        with tempfile.TemporaryDirectory() as directory:
            response = mock.Mock(status_code=200)
            response.json.return_value = {
                'access_token': 'access-token',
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
            self.assertEqual(credentials['instance_url'], 'https://test.salesforce.com')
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

    def test_uses_production_when_no_endpoint_is_configured_or_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.return_value = mock.Mock(
                status_code=200, **{'json.return_value': {'access_token': 'opaque'}})
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)

            credentials = client.fetch_credentials('startup')

            self.assertEqual(
                session.post.call_args.args[0],
                'https://login.salesforce.com/services/oauth2/token')
            self.assertEqual(credentials['instance_url'], 'https://login.salesforce.com')

    def test_rejects_redirect_before_reading_token_body(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            session.post.return_value = mock.Mock(status_code=307)
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)

            with self.assertRaisesRegex(LocalOAuthError, 'redirect'):
                client.fetch_credentials('startup')

            self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
            session.post.return_value.json.assert_not_called()

    def test_rejects_invalid_returned_instance_instead_of_using_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            session = mock.Mock()
            response = session.post.return_value
            response.status_code = 200
            response.json.return_value = {
                'access_token': 'opaque',
                'instance_url': 'https://127.0.0.1',
                'service_url': 'https://alias.example.com',
            }
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'), session=session)

            with self.assertRaisesRegex(LocalOAuthError, 'response instance_url'):
                client.fetch_credentials('startup')

    @mock.patch('tap_salesforce.salesforce.local_oauth.LOGGER')
    def test_appends_each_rotated_token_with_timestamp_and_uses_latest_token(
            self, logger):
        with tempfile.TemporaryDirectory() as directory:
            first_response = mock.Mock(status_code=200)
            first_response.json.return_value = {
                'access_token': 'access-token-1',
                'instance_url': 'https://example.my.salesforce.com',
                'issued_at': '1',
                'refresh_token': 'refresh-token-2',
            }
            first_response.raise_for_status.return_value = None
            second_response = mock.Mock(status_code=200)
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
    def test_rest_queries_use_resolved_origin_across_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            salesforce = Salesforce(
                default_start_date='2020-01-01T00:00:00Z',
                source_type='object',
                object_name='Account',
                auth_mode='local',
                local_oauth=_local_oauth(
                    Path(directory) / 'tokens.jsonl',
                    base_url='https://custom.example.com:8443/',
                    is_sandbox=True))

            def token_response(**payload):
                response = mock.Mock(status_code=200)
                response.json.return_value = payload
                return response

            denied = mock.Mock(status_code=401)
            denied.raise_for_status.side_effect = requests.HTTPError(response=denied)
            page = mock.Mock(headers={})
            page.json.return_value = {'records': [{'Id': 'account'}]}
            with mock.patch.object(salesforce.session, 'post', side_effect=[
                token_response(access_token='opaque-one'),
                token_response(
                    access_token='opaque-two',
                    service_url='https://service.example.com/'),
                token_response(
                    access_token='opaque-three',
                    instance_url='https://instance.example.com/',
                    service_url='https://ignored.example.com'),
                token_response(access_token='opaque-four'),
            ]) as post, mock.patch.object(
                salesforce.session, 'get', side_effect=[page, denied, page, page],
            ) as get:
                rest = Rest(salesforce)

                def query():
                    return list(rest._query_recur(
                        'SELECT Id FROM Account', {},
                        '2020-01-01T00:00:00Z'))

                salesforce.login()
                self.assertEqual(query(), [{'Id': 'account'}])
                salesforce._refresh_auth('periodic')
                self.assertEqual(query(), [{'Id': 'account'}])
                salesforce._refresh_auth('periodic')
                self.assertEqual(query(), [{'Id': 'account'}])

            self.assertEqual(
                [entry.args[0] for entry in post.call_args_list],
                ['https://custom.example.com:8443/services/oauth2/token'] * 4)
            self.assertEqual(
                [entry.args[0] for entry in get.call_args_list],
                [f'{origin}/services/data/v52.0/queryAll' for origin in (
                    'https://custom.example.com:8443',
                    'https://service.example.com',
                    'https://instance.example.com',
                    'https://instance.example.com',
                )])
            self.assertEqual(
                get.call_args.kwargs['headers']['Authorization'], 'Bearer opaque-four')

    @mock.patch('backoff._sync.time.sleep')
    def test_network_retry_keeps_origin_returned_by_periodic_refresh(self, _sleep):
        with tempfile.TemporaryDirectory() as directory:
            salesforce = Salesforce(
                default_start_date='2020-01-01T00:00:00Z',
                source_type='object',
                object_name='Account',
                auth_mode='local',
                local_oauth=_local_oauth(
                    Path(directory) / 'tokens.jsonl',
                    base_url='https://auth.example.com'))
            startup = mock.Mock(status_code=200)
            startup.json.return_value = {'access_token': 'first'}
            refreshed = mock.Mock(status_code=200)
            refreshed.json.return_value = {
                'access_token': 'second', 'service_url': 'https://api.example.com'}
            page = mock.Mock(headers={})
            page.json.return_value = {'records': [{'Id': 'account'}]}
            with mock.patch.object(salesforce.session, 'post', side_effect=[startup, refreshed]), \
                    mock.patch.object(salesforce.session, 'get', side_effect=[
                        requests.Timeout('transient'), page]) as get:
                salesforce.login()
                salesforce._last_broker_check_at -= salesforce.refresh_check_after_seconds
                self.assertEqual(list(Rest(salesforce)._query_recur(
                    'SELECT Id FROM Account', {}, '2020-01-01T00:00:00Z')),
                    [{'Id': 'account'}])
            self.assertEqual([attempt.args[0] for attempt in get.call_args_list],
                             ['https://api.example.com/services/data/v52.0/queryAll'] * 2)
            self.assertEqual([attempt.kwargs['headers']['Authorization']
                              for attempt in get.call_args_list], ['Bearer second'] * 2)


if __name__ == '__main__':
    unittest.main()
