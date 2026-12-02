#!/usr/bin/python
import base64
import gzip
import json
import logging
import os
import platform
import smtplib
import sys
import time
import traceback
import warnings
from argparse import ArgumentParser
from email.mime.text import MIMEText
from glob import glob
from logging.handlers import RotatingFileHandler
from shutil import copyfile, copyfileobj
from urllib.request import Request

import requests
import yaml
from urllib3.exceptions import InsecureRequestWarning

if sys.version_info.major == 3:
    from pyzipper import is_zipfile as is_zipfile
    from pyzipper import AESZipFile as zipreader
    from urllib import request as url_lib
elif sys.version_info.major == 2:
    from zipfile import is_zipfile as is_zipfile
    from zipfile import ZipFile as zipreader
    import urllib as url_lib
from parsers import factory
from print_alert_lists import AlertListManager, auth_request_args, base_url, redact, redacted_config, tls_verify

WINDOWS = platform.system().lower().find('windows') == 0


def is_gzip(filepath):
    """Determine whether file candidate uses gzip compression

    Adapted from https://stackoverflow.com/a/47080739/7446465

    The most reliable method for checking gzip compression appears to be
    comparing the first two bytes. These should almost always be 1f 8b, and it
    is highly unlikely an ordinary text file starts with these (since that
    would be illegal in UTF-8).

    :param str filepath: Full path to file on disk
    :return bool: Whether or not filepath uses gzip. Returns false if path is
        not a file for consistency with ``pyzipper.is_zipfile()`` behavior
    """
    if not os.path.isfile(filepath):
        return False
    with open(filepath, 'rb') as f:
        return f.read(2) == b'\x1f\x8b'


class RedactingFormatter(logging.Formatter):
    """Formatter that removes the config's secrets from every log line, tracebacks included"""

    def __init__(self, conf_data, fmt=None, datefmt=None):
        logging.Formatter.__init__(self, fmt, datefmt)
        self.conf_data = conf_data

    def format(self, record):
        return redact(logging.Formatter.format(self, record), self.conf_data)


def remove_temp_files(conf_data, downloaded_files, logger):
    """Delete the plaintext hotlist copies this run wrote: the staged source, the converted CSV and any download"""
    if conf_data.get('keep_temp_files', False) is True:
        logger.info("keep_temp_files is set, leaving temp files in place")
        return
    candidates = [conf_data.get('temp_dat_file'), conf_data.get('temp_csv_file')] + list(downloaded_files)
    for path in candidates:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                os.remove(path)
                logger.info("Removed temp file %s" % path)
        except OSError as er:
            logger.warning("Could not remove temp file %s - %s" % (path, er))


def send_email(config_obj, subject, message, logger):
    if not config_obj.get('smtp_server'):
        return

    try:
        logger.info("Sending e-mail: %s" % subject)
        smtp_server = config_obj['smtp_server'].strip()
        smtp_port = config_obj.get('smtp_port', 80)
        smtp_username = config_obj.get('smtp_username', '').strip()
        smtp_password = config_obj.get('smtp_password', '').strip()
        smtp_domain = config_obj.get('smtp_domain', '').strip()

        smtp_recipients = [config_obj.get('smtp_recipient', '').strip()]
        smtp_sender = config_obj.get('smtp_sender', '').strip()

        if smtp_port == 25:
            smtp_obj = smtplib.SMTP(smtp_server, smtp_port, smtp_domain, timeout=45)
        else:
            smtp_obj = smtplib.SMTP_SSL(smtp_server, smtp_port, smtp_domain, timeout=45)

        msg = MIMEText(message, 'html', 'utf-8')
        msg['Subject'] = subject
        msg['From'] = smtp_sender
        msg['To'] = ", ".join(smtp_recipients)

        if len(smtp_username) > 0:
            smtp_obj.login(smtp_username, smtp_password)

        smtp_obj.sendmail(smtp_sender, smtp_recipients, msg.as_string())
        smtp_obj.close()
        logger.info("E-mail sent")
    except Exception as er:
        logger.exception("Exception sending e-mail - {}".format(er))


def get_color(config_obj, color):
    if color in config_obj.get('car_colors', {}):
        return config_obj['car_colors'][color]
    return color


def run_yamls(config_path, foreground=False, skip_upload=False):
    """Check whether CLI arg is a single YAML path or a directory containing several"""
    if os.path.isfile(config_path):
        yamls = [config_path]
    elif os.path.isdir(config_path):
        yamls = glob(os.path.join(config_path, '*.yaml'))
        if len(yamls) == 0:
            print('Directory does not contain any *.yaml files: %s' % config_path)
            sys.exit(1)
    else:
        print('No such file or directory: %s' % config_path)
        sys.exit(1)
    exit_statuses = []
    for y in yamls:
        exit_statuses.append(import_hotlist(y, foreground, skip_upload))
    if all([e == 0 for e in exit_statuses]):
        return 0
    else:
        return 1


def import_hotlist(config_file, foreground=False, skip_upload=False):
    with open(config_file, 'r') as conf:
        if yaml.__version__ >= '5.1':
            conf_data = yaml.load(conf, Loader=yaml.FullLoader)
        else:
            conf_data = yaml.load(conf)

    # Setup the logging
    logger = logging.getLogger('HotlistImport Log')
    if sys.version_info >= (3, 2) and logger.hasHandlers():
        logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    if foreground or not conf_data.get('log_file'):
        handler = logging.StreamHandler()
        handler.setFormatter(RedactingFormatter(conf_data))
        logger.addHandler(handler)
    else:
        # add a rotating file handler
        handler = RotatingFileHandler(conf_data['log_file'],
                                      maxBytes=conf_data.get('log_max_size_mb', 100) * 1024 * 1024,
                                      backupCount=conf_data.get('log_archives', 5))
        fmt = RedactingFormatter(conf_data, "%(asctime)-15s: %(message)s", datefmt='%Y-%m-%dT%H:%M:%S')
        handler.setFormatter(fmt)
        logger.addHandler(handler)

    logger.info("Starting import using config: \n" + json.dumps(redacted_config(conf_data), indent=2))
    if 'cloud.openalpr.com' in conf_data['server_base_url'] and conf_data['server_base_url'].split(':')[0] != 'https':
        logger.warning('Cloud webserver should be prefixed with HTTPS')

    # Iterate through the list multiple times for each alert type
    # e.g., stolen vehicles, etc.
    failed_uploads = []
    downloaded_files = []
    verify = tls_verify(conf_data)
    if verify is False:
        logger.warning('verify_ssl is false: the web server certificate is NOT being verified')
        warnings.simplefilter('ignore', InsecureRequestWarning)
    try:
        for alert_type in conf_data.get('alert_types', []):
            try:
                hotlist_path = alert_type['hotlist_path'] if 'hotlist_path' in alert_type else conf_data['hotlist_path']
                hotlist_source_file = hotlist_path
                # If this is a file that we need to fetch from a URL, download it first and attempt to get the
                # actual file name from the URL path. Once we have that, set things up as if we were working with
                # a local file.
                # TODO this doesn't handle the scenario where the URL actually downloads something but the file is not in the path
                # TODO logic is getting complicated/repetitive with multiple compression types > abstract into manager class
                if hotlist_path.lower().startswith('http://') or hotlist_path.lower().startswith('https://'):
                    logger.info("Hotlist path is a URL, try to download it: %s" % hotlist_path)
                    download_url = hotlist_path
                    request = Request(download_url)
                    request.add_header('User-Agent', 'OpenALPR Hotlist Importer')
                    hotlist_path_parts = hotlist_path.lower().rsplit("/", 1)
                    derived_filename = hotlist_path_parts[1]
                    if derived_filename is None:
                        raise RuntimeError('Could not extract file name from URL path %s' % hotlist_path_parts)
                    logger.info("Downloading file " + derived_filename)

                    if conf_data.get('proxy_host'):
                        proxy_host = conf_data.get('proxy_host')
                        logger.info("Using proxy {}".format(proxy_host))
                        proxy = url_lib.ProxyHandler({
                            'http': proxy_host,
                            'https': proxy_host
                        })
                        opener = url_lib.build_opener(proxy)
                        url_lib.install_opener(opener)

                    if conf_data.get('hotlist_http_basic_username') and conf_data.get('hotlist_http_basic_password'):
                        logger.info("Found Basic Auth download credentials, applying them now")
                        userpass = conf_data['hotlist_http_basic_username'] + ':' + conf_data['hotlist_http_basic_password']
                        encoded_u = base64.b64encode(userpass.encode()).decode()
                        request.add_header('Authorization', "Basic %s" % encoded_u)

                    dest_path = os.path.dirname(hotlist_path)
                    hotlist_source_file = os.path.join(dest_path, derived_filename)
                    downloaded_files.append(os.path.abspath(derived_filename))
                    with open(derived_filename, 'wb') as f:
                        f.write(url_lib.urlopen(request).read())
                        f.close()

                if not os.path.isfile(hotlist_source_file):
                    logger.error("Could not find hotlist file: %s" % hotlist_path)
                    sys.exit(1)

                logger.info("Using local file as source: %s" % hotlist_source_file)
                password = conf_data.get('hotlist_password')
                if password is not None:
                    if sys.version_info.major != 3:
                        raise RuntimeError('Python 3.x is required for handling encrypted zip files')
                    password = password.encode('utf-8')
                if is_zipfile(hotlist_source_file):
                    logger.info("File is Zip!")
                    with zipreader(hotlist_source_file, 'r') as zip_file:
                        all_files = zip_file.namelist()

                        if len(all_files) == 1:
                            # Just process the one file and write to output
                            content = zip_file.read(all_files[0], pwd=password)

                            lines = [l for l in content.decode("utf-8").splitlines() if l != ""]
                            with open(conf_data['temp_dat_file'], 'w') as f:
                                for l in lines:
                                    f.write("%s%s" % (l, '\n'))
                        else:
                            logger.info("The specified zip file contains multiple files.  Must specify the file in the path (e.g., c:\\hotlists\\thefile.zip\\fileinside")

                elif is_gzip(hotlist_source_file):
                    logger.info("File is Gzip!")
                    with gzip.open(hotlist_source_file, 'rb') as f_in:
                        with open(conf_data['temp_dat_file'], 'wb') as f_out:
                            copyfileobj(f_in, f_out)

                elif '.zip' in hotlist_source_file:
                    folder_path = os.path.dirname(hotlist_source_file)
                    with zipreader(folder_path, 'r') as f:
                        content = {name: f.read(name, pwd=password) for name in f.namelist()}
                    zip_name = os.path.dirname(hotlist_source_file).split(os.sep)[-1].split('.')[0]
                    dat_file = os.path.basename(hotlist_source_file)
                    if dat_file not in content:
                        dat_file_alt = os.path.join(zip_name, os.path.basename(hotlist_source_file))
                        if dat_file_alt not in content:
                            logging.error("Neither {} nor {} exist in zip archive {}".format(
                                dat_file, dat_file_alt, folder_path))
                            sys.exit(1)
                        else:
                            dat_file = dat_file_alt
                    lines = [l for l in content[dat_file].decode("utf-8").splitlines() if l != ""]
                    with open(conf_data['temp_dat_file'], 'w') as f:
                        for l in lines:
                            f.write("%s%s" % (l, '\n'))
                else:
                    copyfile(hotlist_source_file, conf_data['temp_dat_file'])

                hotlistparser = factory.get_parser(conf_data, alert_type)

                logger.info("Processing alert list for " + alert_type.get('name', ''))
                hotlistparser.parse(alert_type)

                logger.info("Wrote temp CSV %s" % (conf_data['temp_csv_file']))

                if not skip_upload:
                    alert_list_manager = AlertListManager(conf_data)

                    # if they don't specify a list ID explicitly, then create it
                    if 'openalpr_list_id' not in alert_type:
                        list_id = alert_list_manager.get_or_create_list(alert_type['name'])
                    else:
                        list_id = alert_list_manager.get_list(alert_type['openalpr_list_id'])

                    if list_id is None:
                        logger.warning(
                            "List does not exist %s (%d).  Skipping" % (alert_type['name'], alert_type['openalpr_list_id']))

                    retry = 0
                    total_attempts = 5
                    success = False

                    # TODO if CSV has > 250k lines, split into chunks to avoid timeouts
                    while retry < total_attempts and list_id is not None:
                        try:
                            retry += 1
                            logger.info("Starting upload for alert type %s, list %s (Attempt #%d)" % (alert_type['name'], str(list_id), retry))

                            # The CSV has been written, now let's push it to OpenALPR
                            upload_url = base_url(conf_data) + 'api/alert-group-import-csv/'
                            headers, params = auth_request_args(conf_data)

                            with open(conf_data['temp_csv_file'], 'rb') as f:
                                postargs = {
                                    'name': ('', 'import'),
                                    'pk': ('', str(list_id)),
                                    'files': f,
                                }

                                r = requests.post(upload_url, params=params, headers=headers, verify=verify,
                                                  files=postargs, data={'async': True})

                                logger.info("HTTP Import response: %s" % r.content)

                                if r.status_code != 200:
                                    logger.info("Non 200 Response: %d" % r.status_code)
                                    raise Exception("Non 200 response code")

                            success = True
                            break

                        except Exception as e:
                            retry_seconds = 30
                            logger.exception("Caught exception %s, waiting %d seconds to retry..." % (e, retry_seconds))
                            time.sleep(retry_seconds)

                    if not success:
                        logger.info("Failed to upload %s after %d attempts" % (alert_type['name'], total_attempts))
                        failed_uploads.append(alert_type['name'])

            except (KeyboardInterrupt, SystemExit):
                logger.info("Detected keyboard interrupt, exiting")
                sys.exit(1)

            except Exception as e:
                logger.exception("Caught exception - {}".format(e))
                send_email(conf_data, "OpenALPR CSV Import Unknown Error",
                           "Encountered unknown error processing CSV Import\n" + redact(traceback.format_exc(), conf_data),
                               logger)
                exit_status = 1
                return exit_status
    finally:
        remove_temp_files(conf_data, downloaded_files, logger)

    exit_status = 0

    if len(failed_uploads) > 0:
        all_failures = ", ".join(failed_uploads)
        send_email(conf_data, "OpenALPR CSV Import Failure (%d)" % (len(failed_uploads)),
                   "The following services failed to upload: " + all_failures, logger)
        exit_status = 1
    elif conf_data.get('send_email_on_success'):
        send_email(conf_data, "OpenALPR CSV Import Success", "Import completed successfully", logger)

    logger.info("Import complete")
    return exit_status


if __name__ == "__main__":

    parser = ArgumentParser(description='OpenALPR Hotlist Parser')

    parser.add_argument(dest="config_file", action="store", metavar='config_file',
                        help="Config file used for OpenALPR Hotlist import")

    parser.add_argument('-f', '--foreground', action='store_true', default=False,
                        help="Don't log to file, log to console")

    parser.add_argument('-s', '--skip_upload', action='store_true', default=False,
                        help="Skip uploading CSVs to the server, useful for testing parse")

    options = parser.parse_args()

    options.config_file = os.path.realpath(options.config_file)
    _exit_status = run_yamls(options.config_file, options.foreground, options.skip_upload)
    sys.exit(_exit_status)
