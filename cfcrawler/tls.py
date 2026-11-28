import ssl
import typing
from functools import lru_cache

import typing_extensions as te
from httpcore import (
    AsyncConnectionPool,
    AsyncHTTPProxy,
    AsyncSOCKSProxy,
    ConnectionPool,
    HTTPProxy,
    SOCKSProxy,
)

from cfcrawler.types import Browser


def mimic_tls_fingerprint_from_browser(
    pool: typing.Union[
        AsyncConnectionPool,
        AsyncHTTPProxy,
        AsyncSOCKSProxy,
        ConnectionPool,
        HTTPProxy,
        SOCKSProxy,
    ],
    browser: Browser,
    ecdh_curve: typing.Optional[str] = None,
    cipher_suite: typing.Optional[str] = None,
):
    if pool._ssl_context is None:
        pool._ssl_context = ssl.create_default_context()

    cipher_suite = cipher_suite or get_cipher_suite(browser)
    # Browsers offer several groups (x25519, P-256, ...). Pinning a single curve
    # is itself a bot fingerprint and makes Akamai-fronted hosts abort the handshake.
    if ecdh_curve:
        pool._ssl_context.set_ecdh_curve(ecdh_curve)
    pool._ssl_context.set_ciphers(cipher_suite)
    pool._ssl_context.check_hostname = False

    pool._ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
    pool._ssl_context.maximum_version = ssl.TLSVersion.TLSv1_3
    pool._ssl_context = pool._ssl_context


@lru_cache
def get_cipher_suite(browser: Browser) -> str:
    # TLS 1.2 suites in the order each browser sends them; TLS 1.3 suites
    # are not configurable through the stdlib and already match OpenSSL's order.
    if browser == Browser.CHROME:
        cipher_suites = [
            "ECDHE-ECDSA-AES128-GCM-SHA256",
            "ECDHE-RSA-AES128-GCM-SHA256",
            "ECDHE-ECDSA-AES256-GCM-SHA384",
            "ECDHE-RSA-AES256-GCM-SHA384",
            "ECDHE-ECDSA-CHACHA20-POLY1305",
            "ECDHE-RSA-CHACHA20-POLY1305",
            "ECDHE-RSA-AES128-SHA",
            "ECDHE-RSA-AES256-SHA",
            "AES128-GCM-SHA256",
            "AES256-GCM-SHA384",
            "AES128-SHA",
            "AES256-SHA",
        ]
    elif browser == Browser.FIREFOX:
        cipher_suites = [
            "ECDHE-ECDSA-AES128-GCM-SHA256",
            "ECDHE-RSA-AES128-GCM-SHA256",
            "ECDHE-ECDSA-CHACHA20-POLY1305",
            "ECDHE-RSA-CHACHA20-POLY1305",
            "ECDHE-ECDSA-AES256-GCM-SHA384",
            "ECDHE-RSA-AES256-GCM-SHA384",
            "ECDHE-ECDSA-AES256-SHA",
            "ECDHE-ECDSA-AES128-SHA",
            "ECDHE-RSA-AES128-SHA",
            "ECDHE-RSA-AES256-SHA",
            "AES128-GCM-SHA256",
            "AES256-GCM-SHA384",
            "AES128-SHA",
            "AES256-SHA",
        ]
    else:
        te.assert_never(browser)
    return ":".join(cipher_suites)
