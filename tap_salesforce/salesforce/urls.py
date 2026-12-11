import re
from ipaddress import IPv6Address
from urllib.parse import unquote, urlsplit, urlunsplit

from requests.utils import requote_uri


def _has_invalid_url_characters(value):
    return any(char.isspace() or ord(char) < 32 or ord(char) == 127
               for char in value) or '\\' in value


def _has_invalid_path(path):
    decoded_path = unquote(path)
    return (
        re.search(r'%(?![0-9a-fA-F]{2})', path)
        or '\\' in decoded_path
        or any(part in ('.', '..') for part in decoded_path.split('/'))
    )


def normalize_https_base_url(value, field):
    """Validate a credential destination without including it in errors."""
    error = '{} must be an HTTPS URL without credentials, query, or fragment'.format(field)
    if (not isinstance(value, str) or _has_invalid_url_characters(value)
            or '?' in value or '#' in value):
        raise ValueError(error)

    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        if (parts.scheme != 'https' or not hostname
                or not re.fullmatch(r'(?:\[[^\]]+\]|[^:@%]+)(?::[0-9]+)?', parts.netloc)
                or parts.port == 0 or _has_invalid_path(parts.path)):
            raise ValueError
        if parts.netloc.startswith('['):
            IPv6Address(hostname)
        else:
            labels = hostname.encode('idna').decode('ascii').removesuffix('.').split('.')
            if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label, re.I)
                       for label in labels):
                raise ValueError
        path = requote_uri(parts.path).rstrip('/')
    except ValueError:
        raise ValueError(error) from None

    return urlunsplit((parts.scheme, parts.netloc, path, '', ''))


def api_request_path(url, base_url):
    """Extract the Salesforce path so a retry can use the refreshed API base."""
    parts = urlsplit(url)
    prefix = urlsplit(base_url).path
    path = parts.path.removeprefix(prefix) if parts.path.startswith(prefix + '/') else parts.path
    return urlunsplit(('', '', path, parts.query, ''))


def pagination_path(next_url, base_url):
    """Accept Salesforce-relative paths, including ones prefixed by a proxy."""
    error = 'Salesforce returned an invalid pagination URL'
    if (not isinstance(next_url, str) or _has_invalid_url_characters(next_url)
            or next_url.startswith('//') or '#' in next_url):
        raise ValueError(error)
    try:
        parts = urlsplit(next_url)
        if parts.scheme or parts.netloc or not parts.path or _has_invalid_path(parts.path):
            raise ValueError
        path = '/' + requote_uri(parts.path).lstrip('/')
    except ValueError:
        raise ValueError(error) from None
    prefix = urlsplit(base_url).path
    if path.startswith(prefix + '/services/'):
        path = path.removeprefix(prefix)
    return urlunsplit(('', '', path, parts.query, ''))
