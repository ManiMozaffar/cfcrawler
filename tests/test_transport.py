import ssl

import httpx

from cfcrawler.client import AsyncClient
from cfcrawler.transport import CurlTransport, to_curl_cert, to_curl_verify
from cfcrawler.types import Browser


def test_httpx_proxy_mappings_route_through_curl():
    client = AsyncClient(
        browser=Browser.CHROME,
        proxies={"all://": "http://proxy:8080", "all://example.com": None},
    )
    direct = client._transport_for_url(httpx.URL("https://example.com/"))
    proxied = client._transport_for_url(httpx.URL("https://other.com/"))

    assert direct is client._custom_transport
    assert isinstance(proxied, CurlTransport)
    assert proxied is not client._custom_transport
    assert proxied._session.proxies == {"all": "http://proxy:8080"}


def test_proxy_credentials_go_to_curl():
    client = AsyncClient(browser=Browser.CHROME, proxies="http://user:pass@proxy:8080")
    proxied = client._transport_for_url(httpx.URL("https://other.com/"))
    assert isinstance(proxied, CurlTransport)
    assert proxied._session.proxy_auth == ("user", "pass")


def test_httpx_verify_and_cert_forms_map_to_curl():
    assert to_curl_verify(False) is False
    assert to_curl_verify("/ca.pem") == "/ca.pem"
    assert to_curl_verify(ssl.create_default_context()) is True
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    assert to_curl_verify(unverified) is False

    assert to_curl_cert("/c.pem") == "/c.pem"
    assert to_curl_cert(("/c.pem", "/k.pem")) == ("/c.pem", "/k.pem")
    assert to_curl_cert(("/c.pem", None, None)) == "/c.pem"
