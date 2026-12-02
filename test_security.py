"""Tests for how the importer handles its credentials, TLS and the plaintext hotlist files.

Each test names the acceptance criterion it covers:
  AC2  the API key travels in the Authorization header and TLS is verified
  AC3  temp files are deleted after a run, pass or fail
  AC4  a failed request does not write the key to the log
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import requests
import yaml

import hotlistimport
import print_alert_lists
from print_alert_lists import (AlertListManager, advanced_config_lines, auth_request_args, redact,
                               redacted_config, tls_verify)

API_KEY = 'a1234b5789c1234d5678a1234b5789c1234d5678'
SMTP_PASSWORD = 'smtp-s3cret-value'


class FakeResponse(object):
    def __init__(self, status_code=200, content=b'[]'):
        self.status_code = status_code
        self.content = content
        self.ok = 200 <= status_code < 300


def call_text(mocked):
    """Everything a mocked requests call put on the wire except its headers"""
    args, kwargs = mocked.call_args
    wire = dict(kwargs)
    wire.pop('headers', None)
    return repr(args) + repr(wire)


class AuthArgsTest(unittest.TestCase):

    def test_ac2_api_key_goes_in_the_authorization_header(self):
        headers, params = auth_request_args({'api_key': API_KEY, 'company_id': 'co'})
        self.assertEqual(headers['Authorization'], 'Token ' + API_KEY)
        self.assertEqual(params, {})

    def test_ac2_legacy_flag_restores_the_query_string(self):
        headers, params = auth_request_args({'api_key': API_KEY, 'api_key_in_url': True})
        self.assertNotIn('Authorization', headers)
        self.assertEqual(params, {'api_key': API_KEY})

    def test_company_id_auth_is_unchanged(self):
        headers, params = auth_request_args({'company_id': 'co', 'api_key': ''})
        self.assertNotIn('Authorization', headers)
        self.assertEqual(params, {'company_id': 'co'})

    def test_ac2_tls_is_verified_unless_turned_off(self):
        self.assertIs(tls_verify({}), True)
        self.assertIs(tls_verify({'verify_ssl': True}), True)
        self.assertIs(tls_verify({'verify_ssl': False}), False)
        self.assertEqual(tls_verify({'ca_bundle': '/etc/ca.pem'}), '/etc/ca.pem')
        self.assertIs(tls_verify({'verify_ssl': False, 'ca_bundle': '/etc/ca.pem'}), False)


class AlertListManagerTest(unittest.TestCase):

    CONF = {'server_base_url': 'https://scout.example', 'api_key': API_KEY}

    def test_ac2_list_request_keeps_the_key_out_of_the_url(self):
        with mock.patch.object(print_alert_lists.requests, 'get', return_value=FakeResponse()) as get:
            AlertListManager(self.CONF)
        args, kwargs = get.call_args
        self.assertEqual(args[0], 'https://scout.example/api/v2/alert-lists/')
        self.assertEqual(kwargs['headers']['Authorization'], 'Token ' + API_KEY)
        self.assertIs(kwargs['verify'], True)
        self.assertNotIn(API_KEY, call_text(get))

    def test_ac2_create_request_keeps_the_key_out_of_the_url_and_body(self):
        with mock.patch.object(print_alert_lists.requests, 'get', return_value=FakeResponse()):
            manager = AlertListManager(self.CONF)
        created = FakeResponse(201, b'{"id": 42}')
        with mock.patch.object(print_alert_lists.requests, 'post', return_value=created) as post:
            self.assertEqual(manager.get_or_create_list('Stolen'), 42)
        args, kwargs = post.call_args
        self.assertEqual(kwargs['headers']['Authorization'], 'Token ' + API_KEY)
        self.assertEqual(kwargs['data'], {'name': 'Stolen'})
        self.assertIs(kwargs['verify'], True)
        self.assertNotIn(API_KEY, call_text(post))

    def test_ac2_verify_ssl_false_reaches_requests(self):
        conf = dict(self.CONF, verify_ssl=False)
        with mock.patch.object(print_alert_lists.requests, 'get', return_value=FakeResponse()) as get:
            AlertListManager(conf)
        self.assertIs(get.call_args[1]['verify'], False)


class RedactionTest(unittest.TestCase):

    def test_ac4_redact_removes_every_secret(self):
        conf = {'api_key': API_KEY, 'smtp_password': SMTP_PASSWORD, 'company_id': 'co-9f3'}
        text = redact('GET /x?api_key=%s by co-9f3 with %s' % (API_KEY, SMTP_PASSWORD), conf)
        self.assertNotIn(API_KEY, text)
        self.assertNotIn(SMTP_PASSWORD, text)
        self.assertNotIn('co-9f3', text)

    def test_ac4_proxy_password_is_redacted(self):
        conf = {'proxy_host': 'http://svc:pr0xy-pass@10.0.0.5:8080'}
        self.assertEqual(redact('Using proxy http://svc:pr0xy-pass@10.0.0.5:8080', conf),
                         'Using proxy http://svc:<redacted>@10.0.0.5:8080')
        self.assertEqual(redacted_config(conf)['proxy_host'], 'http://svc:<redacted>@10.0.0.5:8080')
        self.assertEqual(redact('10.0.0.5:8080', {'proxy_host': '10.0.0.5:8080'}), '10.0.0.5:8080')

    def test_empty_secret_does_not_blank_the_text(self):
        self.assertEqual(redact('nothing to hide', {'api_key': '', 'smtp_password': None}), 'nothing to hide')


class AdvancedConfigTest(unittest.TestCase):

    def test_gui_carries_the_advanced_settings_over(self):
        existing = {'api_key': API_KEY, 'verify_ssl': False, 'ca_bundle': '/etc/ca.pem', 'keep_temp_files': True}
        parsed = yaml.safe_load('\n'.join(advanced_config_lines(existing)))
        self.assertEqual(parsed, {'verify_ssl': False, 'ca_bundle': '/etc/ca.pem', 'keep_temp_files': True})

    def test_no_existing_config(self):
        self.assertEqual(advanced_config_lines(None), [])

    def test_non_mapping_config_is_ignored(self):
        self.assertEqual(advanced_config_lines('just a string'), [])
        self.assertEqual(advanced_config_lines(['verify_ssl']), [])


class ImportRunTest(unittest.TestCase):
    """Runs import_hotlist end to end against a mocked web server"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.source = os.path.join(self.dir, 'plates.txt')
        with open(self.source, 'w') as f:
            f.write('ABC123\nXYZ789\n')
        self.dat = os.path.join(self.dir, 'import.dat')
        self.csv = os.path.join(self.dir, 'import.csv')
        self.log = os.path.join(self.dir, 'hotlist.log')
        self.conf = {
            'server_base_url': 'https://scout.example',
            'api_key': API_KEY,
            'smtp_password': SMTP_PASSWORD,
            'hotlist_parser': 'simple',
            'hotlist_path': self.source,
            'temp_dat_file': self.dat,
            'temp_csv_file': self.csv,
            'log_file': self.log,
            'alert_types': [{'name': 'Simple', 'match_strategy': 'exact'}],
        }
        manager = mock.Mock()
        manager.get_or_create_list.return_value = 7
        patcher = mock.patch.object(hotlistimport, 'AlertListManager', return_value=manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch.object(hotlistimport.time, 'sleep')
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.addCleanup(self._close_log_handlers)

    @staticmethod
    def _close_log_handlers():
        import logging
        logger = logging.getLogger('HotlistImport Log')
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    def run_import(self, **overrides):
        conf = dict(self.conf, **overrides)
        config_file = os.path.join(self.dir, 'hotlist.yaml')
        with open(config_file, 'w') as f:
            yaml.safe_dump(conf, f)
        return hotlistimport.import_hotlist(config_file)

    def read_log(self):
        self._close_log_handlers()
        with open(self.log) as f:
            return f.read()

    def test_ac2_upload_sends_the_key_in_the_header_and_verifies_tls(self):
        seen = {}

        def fake_post(url, **kwargs):
            seen['url'] = url
            seen['kwargs'] = kwargs
            seen['csv'] = kwargs['files']['files'].read()
            return FakeResponse()

        with mock.patch.object(hotlistimport.requests, 'post', side_effect=fake_post) as post:
            self.assertEqual(self.run_import(), 0)
        self.assertEqual(seen['url'], 'https://scout.example/api/alert-group-import-csv/')
        self.assertEqual(seen['kwargs']['headers']['Authorization'], 'Token ' + API_KEY)
        self.assertIs(seen['kwargs']['verify'], True)
        self.assertNotIn(API_KEY, call_text(post))
        self.assertIn(b'ABC123', seen['csv'])

    def test_ac3_temp_files_are_removed_after_a_successful_run(self):
        with mock.patch.object(hotlistimport.requests, 'post', return_value=FakeResponse()):
            self.assertEqual(self.run_import(), 0)
        self.assertFalse(os.path.exists(self.dat))
        self.assertFalse(os.path.exists(self.csv))
        self.assertTrue(os.path.exists(self.source), 'the hotlist source itself must not be deleted')

    def test_ac3_temp_files_are_removed_when_the_upload_fails(self):
        with mock.patch.object(hotlistimport.requests, 'post', return_value=FakeResponse(500, b'boom')):
            self.assertEqual(self.run_import(), 1)
        self.assertFalse(os.path.exists(self.dat))
        self.assertFalse(os.path.exists(self.csv))

    def test_ac3_temp_files_are_removed_when_the_run_raises(self):
        with mock.patch.object(hotlistimport.factory, 'get_parser', side_effect=RuntimeError('parser blew up')):
            self.assertEqual(self.run_import(), 1)
        self.assertFalse(os.path.exists(self.dat))
        self.assertFalse(os.path.exists(self.csv))

    def test_ac3_keep_temp_files_leaves_them(self):
        with mock.patch.object(hotlistimport.requests, 'post', return_value=FakeResponse()):
            self.assertEqual(self.run_import(keep_temp_files=True), 0)
        self.assertTrue(os.path.exists(self.dat))
        self.assertTrue(os.path.exists(self.csv))

    def test_ac4_startup_config_dump_hides_the_secrets(self):
        with mock.patch.object(hotlistimport.requests, 'post', return_value=FakeResponse()):
            self.run_import()
        log = self.read_log()
        self.assertIn('Starting import using config', log)
        self.assertNotIn(API_KEY, log)
        self.assertNotIn(SMTP_PASSWORD, log)

    def test_ac4_failed_request_does_not_log_the_key(self):
        # With the legacy flag the key is in the URL, which is what requests puts in its error text.
        error = requests.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='scout.example', port=443): Max retries exceeded with url: "
            "/api/alert-group-import-csv/?api_key=%s" % API_KEY)
        with mock.patch.object(hotlistimport.requests, 'post', side_effect=error):
            self.assertEqual(self.run_import(api_key_in_url=True), 1)
        log = self.read_log()
        self.assertIn('Max retries exceeded', log)
        self.assertNotIn(API_KEY, log)

    def test_ac4_failure_email_does_not_carry_the_key(self):
        error = RuntimeError('could not reach /api/?api_key=%s' % API_KEY)
        with mock.patch.object(hotlistimport.factory, 'get_parser', side_effect=error), \
                mock.patch.object(hotlistimport, 'send_email') as send_email:
            self.assertEqual(self.run_import(), 1)
        body = send_email.call_args[0][2]
        self.assertIn('could not reach', body)
        self.assertNotIn(API_KEY, body)


if __name__ == '__main__':
    unittest.main()
