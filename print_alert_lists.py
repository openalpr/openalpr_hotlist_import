#!/usr/bin/python
import json
import os
import sys
import time
from argparse import ArgumentParser

import requests
import yaml


USER_AGENT = 'OpenALPR Hotlist Importer'

# Config keys whose values must never reach a log, an e-mail or a URL.
SECRET_KEYS = ('api_key', 'company_id', 'smtp_password', 'hotlist_password', 'hotlist_http_basic_password')

REDACTED = '<redacted>'


def secret_values(conf_data):
    """Return the non-empty secret values in a config, longest first"""
    values = set()
    for key in SECRET_KEYS:
        value = conf_data.get(key)
        if value is not None and str(value).strip() != '':
            values.add(str(value))
    proxy_password = _proxy_password(conf_data.get('proxy_host'))
    if proxy_password:
        values.add(proxy_password)
    return sorted(values, key=len, reverse=True)


def _proxy_password(proxy_host):
    """Password from a proxy_host written as [scheme://]user:password@host:port, if any"""
    if not proxy_host or '@' not in str(proxy_host):
        return None
    userinfo = str(proxy_host).rsplit('@', 1)[0].split('://')[-1]
    if ':' not in userinfo:
        return None
    return userinfo.split(':', 1)[1] or None


def redact(text, conf_data):
    """Replace every secret value from the config that appears in text"""
    text = str(text)
    for value in secret_values(conf_data):
        text = text.replace(value, REDACTED)
    return text


def redacted_config(conf_data):
    """Copy of the config that is safe to log"""
    safe = dict(conf_data)
    for key in SECRET_KEYS:
        if safe.get(key) is not None and str(safe[key]).strip() != '':
            safe[key] = REDACTED
    if safe.get('proxy_host'):
        safe['proxy_host'] = redact(safe['proxy_host'], conf_data)
    return safe


def tls_verify(conf_data):
    """Value for the ``verify`` argument of requests.

    Certificates are verified unless the config says ``verify_ssl: false``.
    ``ca_bundle`` names a CA file for servers signed by a private CA.
    """
    if conf_data.get('verify_ssl', True) is False:
        return False
    if conf_data.get('ca_bundle'):
        return conf_data['ca_bundle']
    return True


def auth_request_args(conf_data):
    """Return ``(headers, params)`` that authenticate a request to the web server.

    The API key travels in the ``Authorization`` header so it is not written to
    proxy and web server access logs. ``api_key_in_url: true`` restores the old
    query-string behavior for web servers too old to accept the header.
    """
    headers = {'User-Agent': USER_AGENT}
    params = {}
    api_key = conf_data.get('api_key')
    if api_key:
        if conf_data.get('api_key_in_url', False) is True:
            params['api_key'] = api_key
        else:
            headers['Authorization'] = 'Token %s' % api_key
    else:
        params['company_id'] = conf_data['company_id']
    return headers, params


# Settings the GUI has no field for. It rewrites the config file from its fields
# on every save, so it carries these over from the file it is replacing.
ADVANCED_KEYS = ('verify_ssl', 'ca_bundle', 'api_key_in_url', 'keep_temp_files')


def advanced_config_lines(existing_conf):
    """YAML lines that preserve the advanced settings of an existing config"""
    lines = []
    for key in ADVANCED_KEYS:
        if isinstance(existing_conf, dict) and existing_conf.get(key) is not None:
            value = existing_conf[key]
            if isinstance(value, bool):
                value = 'true' if value else 'false'
            lines.append('%s: %s' % (key, value))
    return lines


def base_url(conf_data):
    url = conf_data['server_base_url']
    if not url.endswith('/'):
        url += '/'
    return url


# https://cloud.openalpr.com/api/alert-lists/
# TODO build all URLs with os.path.join to ensure we don't have any double //
# TODO update alprweb Django code to accept POST with or without trailing forward slash
# TODO compatibility option for on-prem webservers which don't support v2 alert API

class AlertListManager:

    def __init__(self, conf_data):
        self.server_url = conf_data['server_base_url']
        self.company_id = conf_data.get('company_id')
        self.api_key = conf_data.get('api_key')
        self.conf_data = conf_data
        self.proxies = None
        self.headers, self.auth_params = auth_request_args(conf_data)
        self.verify = tls_verify(conf_data)

        list_url = '%sapi/v2/alert-lists/' % base_url(conf_data)
        params = dict(self.auth_params)
        params['page_size'] = 5000

        if conf_data.get('proxy_host'):
            proxy_host = conf_data['proxy_host']
            print("Using proxy {}".format(redact(proxy_host, conf_data)))
            self.proxies = {
                'http': proxy_host,
                'https': proxy_host
            }

        retries = 0
        success = False
        while retries < 5:
            r = requests.get(list_url, params=params, verify=self.verify, headers=self.headers,
                             proxies=self.proxies)

            if not r.ok:
                retries += 1
                time.sleep(3.0)
                continue

            success = True
            break

        if not success:
            raise Exception("Unable to request alert data from web server (status code %d)" % (r.status_code))

        data_obj = json.loads(r.content)
        self.alert_lists = data_obj

    def print_lists(self):
        for result in self.alert_lists:
            print("{}  -ID: {}\n".format(result['name'], result['id']))

    def get_list(self, alert_id):
        for result in self.alert_lists:
            if result['id'] == alert_id:
                return alert_id

    def get_or_create_list(self, name):

        for result in self.alert_lists:
            if result['name'] == name:
                return result['id']

        # List doesn't already exist, let's create it

        list_url = '%sapi/v2/alert-lists/' % base_url(self.conf_data)

        postargs = {
            'name': name
        }

        r = requests.post(list_url, params=self.auth_params, verify=self.verify, data=postargs,
                          headers=self.headers, proxies=self.proxies)

        if r.status_code != 200 and r.status_code != 201:
            print(r.content)
            raise Exception("Non 200 response code: %d" % r.status_code)

        data_obj = json.loads(r.content)
        return data_obj['id']


if __name__ == "__main__":

    parser = ArgumentParser(description='OpenALPR Hotlist Parser')

    parser.add_argument(dest="config_file", action="store", metavar='config_file',
                        help="Config file used for OpenALPR Hotlist import")

    options = parser.parse_args()

    if not os.path.isfile(options.config_file):
        print("Config file does not exist")
        sys.exit(1)

    with open(options.config_file, 'r') as confin:
        config_data = yaml.safe_load(confin)

    alert_list_manager = AlertListManager(config_data)

    alert_list_manager.print_lists()
