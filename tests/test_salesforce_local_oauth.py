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
    def test_endpoint_selection_and_response_routing(self):
        cases = [
            ({}, None, {'instance_url': 'https://instance.example.com'},
             'https://login.salesforce.com', 'https://instance.example.com'),
            ({'is_sandbox': True}, None,
             {'service_url': 'https://service.example.com'},
             'https://test.salesforce.com', 'https://service.example.com'),
            ({'is_sandbox': True}, 'https://customer.example.com/',
             {'instance_url': 'https://instance.example.com',
              'service_url': 'https://service.example.com'},
             'https://customer.example.com', 'https://instance.example.com'),
            ({}, 'https://customer.example.com',
             {'service_url': 'https://service.example.com'},
             'https://customer.example.com', 'https://service.example.com'),
            ({}, 'https://customer.example.com/', {},
             'https://customer.example.com', 'https://customer.example.com'),
            ({'base_url': 'https://local.example.com/'},
             'https://customer.example.com', {},
             'https://local.example.com', 'https://local.example.com'),
            ({'base_url': ' https://local.example.com/proxy/// '},
             'http://ignored.example.com', {},
             'https://local.example.com/proxy', 'https://local.example.com/proxy'),
            ({}, None,
             {'service_url': ' https://service.example.com/proxy/ '},
             'https://login.salesforce.com', 'https://service.example.com/proxy'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for local, base_url, routing, exchange_base, api_base in cases:
                with self.subTest(local=local, base_url=base_url, routing=routing):
                    response = mock.Mock()
                    response.json.return_value = {
                        'access_token': 'opaque-token', **routing}
                    session = mock.Mock()
                    session.post.return_value = response
                    client = LocalOAuthClient(
                        _local_oauth(Path(directory) / 'tokens.jsonl', **local),
                        session=session,
                        base_url=base_url)

                    credentials = client.fetch_credentials('startup')

                    self.assertEqual(credentials['access_token'], 'opaque-token')
                    self.assertEqual(credentials['instance_url'], api_base)
                    self.assertEqual(
                        session.post.call_args.args[0],
                        exchange_base + '/services/oauth2/token')
                    self.assertFalse(
                        session.post.call_args.kwargs['allow_redirects'])
                    self.assertNotIn('verify', session.post.call_args.kwargs)

    def test_rejects_unsafe_effective_base_before_posting_secrets(self):
        invalid_urls = [
            'http://customer.example.com', '//customer.example.com',
            '/proxy', 'https:///proxy', 'https://user:secret@example.com',
            'https://@example.com', 'https://example.com?secret=value',
            'https://example.com#fragment', 'https://example.com?',
            'https://example.com#', '   ', 'https://example.com:bad',
            'https://exa mple.com', 'https://example.com\\@other.com',
            'https://[invalid', 123,
        ]
        with tempfile.TemporaryDirectory() as directory:
            for url in invalid_urls:
                for location in ('local', 'top_level'):
                    with self.subTest(url=url, location=location):
                        session = mock.Mock()
                        config = _local_oauth(Path(directory) / 'tokens.jsonl')
                        kwargs = {'base_url': url}
                        if location == 'local':
                            config['base_url'] = url
                            kwargs['base_url'] = 'https://safe.example.com'
                        with self.assertRaisesRegex(LocalOAuthError, 'HTTPS URL'):
                            LocalOAuthClient(config, session=session, **kwargs)
                        session.post.assert_not_called()

    def test_rejects_unsafe_returned_routes_before_using_or_logging_tokens(self):
        with tempfile.TemporaryDirectory() as directory:
            for field in ('instance_url', 'service_url'):
                for url in (
                        'http://instance.example.com', '/proxy',
                        'https://user:secret@example.com',
                        'https://example.com?secret=value',
                        'https://example.com#fragment'):
                    with self.subTest(field=field, url=url):
                        response = requests.Response()
                        response.status_code = 200
                        response._content = json.dumps({
                            'access_token': 'opaque-token',
                            'refresh_token': 'rotated-token',
                            field: url,
                        }).encode()
                        session = mock.Mock()
                        session.post.return_value = response
                        log_path = Path(directory) / 'tokens.jsonl'
                        client = LocalOAuthClient(
                            _local_oauth(log_path), session=session)
                        with self.assertRaisesRegex(LocalOAuthError, 'HTTPS URL'):
                            client.fetch_credentials('startup')
                        self.assertEqual(client.refresh_token, 'refresh-token-1')
                        self.assertEqual(log_path.read_text(), '')

    def test_redirects_fail_without_following_or_consuming_token_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            for status in (300, 301, 302, 303, 307, 308):
                with self.subTest(status=status):
                    response = requests.Response()
                    response.status_code = status
                    response.headers['Location'] = 'http://other.example.com/token'
                    response.json = mock.Mock()
                    session = mock.Mock()
                    session.post.return_value = response
                    client = LocalOAuthClient(
                        _local_oauth(Path(directory) / 'tokens.jsonl'),
                        session=session)
                    with self.assertRaisesRegex(
                            LocalOAuthError, 'token exchange failed'):
                        client.fetch_credentials('startup')
                    session.post.assert_called_once()
                    self.assertFalse(
                        session.post.call_args.kwargs['allow_redirects'])
                    self.assertNotIn('verify', session.post.call_args.kwargs)
                    response.json.assert_not_called()

    def test_missing_routing_without_configured_base_url_still_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            response = mock.Mock()
            response.json.return_value = {'access_token': 'opaque-token'}
            session = mock.Mock()
            session.post.return_value = response
            client = LocalOAuthClient(
                _local_oauth(Path(directory) / 'tokens.jsonl'),
                session=session)

            with self.assertRaisesRegex(LocalOAuthError, 'missing instance_url'):
                client.fetch_credentials('startup')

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
    def test_local_refresh_rebases_pending_requests_across_path_prefixes(
            self, session_factory):
        for initial, periodic, recovered in (
                ('https://one.example.com', 'https://two.example.com/proxy',
                 'https://customer.example.com'),
                ('https://one.example.com/old', 'https://two.example.com/new',
                 'https://customer.example.com/recovered'),
                ('https://one.example.com/old', 'https://two.example.com',
                 'https://customer.example.com')):
            with self.subTest(initial=initial, periodic=periodic):
                session = session_factory.return_value
                session.reset_mock()
                responses = []
                for payload in (
                        {'access_token': 'opaque-1', 'instance_url': initial},
                        {'access_token': 'opaque-2', 'service_url': periodic},
                        {'access_token': 'opaque-3'}):
                    response = requests.Response()
                    response.status_code = 200
                    response._content = json.dumps(payload).encode()
                    responses.append(response)
                session.post.side_effect = responses
                success = requests.Response()
                success.status_code = 200
                expired = requests.Response()
                expired.status_code = 401
                session.get.side_effect = [success, expired, success]
                with tempfile.TemporaryDirectory() as directory:
                    salesforce = Salesforce(
                        default_start_date='2020-01-01T00:00:00Z',
                        source_type='object',
                        object_name='Account',
                        auth_mode='local',
                        local_oauth=_local_oauth(Path(directory) / 'tokens.jsonl'),
                        base_url=recovered + '/')
                    salesforce.login()
                    salesforce._last_broker_check_at -= (
                        salesforce.refresh_check_after_seconds + 1)
                    path = '/services/data/v52.0/queryAll?q=Name%3D%27Test%27'
                    params = {'limit': 5}
                    salesforce._make_request(
                        'GET', initial + path, params=params,
                        headers=salesforce._get_standard_headers())
                    salesforce._make_request(
                        'GET', salesforce.instance_url + path, params=params,
                        headers=salesforce._get_standard_headers())

                    self.assertEqual(
                        [request.args[0] for request in session.get.call_args_list],
                        [periodic + path, periodic + path, recovered + path])
                    self.assertEqual(session.get.call_count, 3)
                    self.assertEqual(
                        session.get.call_args.kwargs['params'], params)
                    self.assertEqual(
                        session.get.call_args.kwargs['headers']['Authorization'],
                        'Bearer opaque-3')
                    self.assertEqual(
                        [request.args[0] for request in session.post.call_args_list],
                        [recovered + '/services/oauth2/token'] * 3)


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
