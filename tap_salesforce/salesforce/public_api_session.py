import os
import socket
from ipaddress import IPv6Address, ip_address

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util.connection import allowed_gai_family

from tap_salesforce.salesforce.exceptions import TapSalesforceException


def _is_public_address(host):
    address = ip_address(host)
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address.is_site_local or address.sixtofour or address.teredo:
            # Do not let legacy site-local or tunneled endpoints bypass the IPv4 checks.
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


class _PublicHTTPSConnection(HTTPSConnection):
    """Dial a validated address without changing urllib3's TLS hostname."""

    def _new_conn(self):
        try:
            addresses = socket.getaddrinfo(
                self._dns_host.strip('[]'), self.port,
                allowed_gai_family(), socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise NameResolutionError(self.host, self, exc) from exc

        last_error = None
        for family, socktype, proto, _, sockaddr in addresses:
            if family not in (socket.AF_INET, socket.AF_INET6) or not _is_public_address(sockaddr[0]):
                continue
            sock = None
            try:
                # Connect to the exact numeric address we checked, without a second lookup.
                sock = socket.socket(family, socktype, proto)
                for option in self.socket_options or ():
                    sock.setsockopt(*option)
                sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last_error = exc
                if sock is not None:
                    sock.close()

        if isinstance(last_error, socket.timeout):
            raise ConnectTimeoutError(self, 'Salesforce API connection timed out') from last_error
        if last_error is not None:
            raise NewConnectionError(self, 'Could not connect to Salesforce API') from last_error
        raise TapSalesforceException('Salesforce API endpoint has no public IP address')


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicHTTPSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme,
            'https': _PublicHTTPSConnectionPool,
        }

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        raise TapSalesforceException('Brokered Salesforce API requests do not support proxies')


def create_public_api_session():
    session = requests.Session()
    # An environment proxy could resolve the hostname and bypass this connection check.
    # Do not offer ambient .netrc credentials to the broker-provided hostname either.
    session.trust_env = False
    session.verify = os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE') or True
    session.adapters.pop('http://').close()
    session.mount('https://', _PublicHTTPSAdapter())
    return session
