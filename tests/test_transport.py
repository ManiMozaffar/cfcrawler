import gzip
import http.server
import json
import socket
import ssl
import threading
import typing

import httpx
import pytest
from curl_cffi import CurlECode, CurlError

from cfcrawler import AsyncClient, AsyncCurlTransport, Client, SyncCurlTransport
from cfcrawler.transport import to_curl_cert, to_curl_verify, to_httpx_error
from cfcrawler.types import Browser


class EchoHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = gzip.compress(b'{"hello": "world"}')
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps(dict(self.headers.items())).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: typing.Any) -> None:
        pass


@pytest.fixture(scope="module")
def server_url() -> typing.Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_httpx_proxy_mappings_route_through_curl():
    client = AsyncClient(
        browser=Browser.CHROME,
        proxies={"all://": "http://proxy:8080", "all://example.com": None},
    )
    direct = client._transport_for_url(httpx.URL("https://example.com/"))
    proxied = client._transport_for_url(httpx.URL("https://other.com/"))

    assert direct is client._custom_transport
    assert isinstance(proxied, AsyncCurlTransport)
    assert proxied is not client._custom_transport
    assert proxied._session.proxies == {"all": "http://proxy:8080"}


def test_sync_client_routes_proxies_through_curl():
    client = Client(browser=Browser.CHROME, proxies="http://user:pass@proxy:8080")
    proxied = client._transport_for_url(httpx.URL("https://other.com/"))
    assert isinstance(proxied, SyncCurlTransport)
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


@pytest.mark.parametrize(
    "code, message, expected",
    [
        (
            CurlECode.OPERATION_TIMEDOUT,
            "Connection timed out after 1001 ms",
            httpx.ConnectTimeout,
        ),
        (CurlECode.OPERATION_TIMEDOUT, "Operation too slow", httpx.ReadTimeout),
        (CurlECode.COULDNT_RESOLVE_HOST, "Could not resolve host", httpx.ConnectError),
        (CurlECode.RECV_ERROR, "CONNECT tunnel failed, response 403", httpx.ProxyError),
        (CurlECode.PARTIAL_FILE, "transfer closed", httpx.RemoteProtocolError),
        (CurlECode.BAD_CONTENT_ENCODING, "bad encoding", httpx.DecodingError),
        (CurlECode.FAILED_INIT, "something else", httpx.TransportError),
    ],
)
def test_curl_errors_map_to_httpx_errors(code: int, message: str, expected: type):
    request = httpx.Request("GET", "https://example.com/")
    error = to_httpx_error(request, CurlError(message, code=code))  # type: ignore[arg-type]
    assert type(error) is expected
    assert getattr(error, "request") is request


def test_sync_client_behaves_like_httpx(server_url: str, closed_port_url: str):
    with Client(browser=Browser.FIREFOX) as client:
        resp = client.get(server_url)
        assert resp.json() == {"hello": "world"}
        assert resp.http_version == "HTTP/1.1"
        assert resp.headers["content-encoding"] == "gzip"
        assert "infos" in resp.extensions["curl"]

        echoed = client.post(server_url, content=b"abc").json()
        assert "Content-Type" not in echoed

        with pytest.raises(httpx.UnsupportedProtocol):
            client.get("ftp://example.com/")
        with pytest.raises(httpx.ConnectError):
            client.get(closed_port_url)


@pytest.mark.asyncio
async def test_async_client_behaves_like_httpx(server_url: str, closed_port_url: str):
    async with AsyncClient(browser=Browser.CHROME, local_address="127.0.0.1") as client:
        resp = await client.get(server_url)
        assert resp.json() == {"hello": "world"}
        assert resp.headers["content-length"] == str(
            len(gzip.compress(b'{"hello": "world"}'))
        )

        async with client.stream("GET", server_url) as stream:
            raw = b"".join([chunk async for chunk in stream.aiter_raw()])
        assert raw[:2] == b"\x1f\x8b"  # still gzip: httpx, not curl, decodes

        echoed = (await client.post(server_url, content=b"abc")).json()
        assert "Content-Type" not in echoed

        with pytest.raises(httpx.UnsupportedProtocol):
            await client.get("ftp://example.com/")
        with pytest.raises(httpx.ConnectError):
            await client.get(closed_port_url)


@pytest.mark.asyncio
async def test_transport_works_with_httpx2(server_url: str, closed_port_url: str):
    httpx2 = pytest.importorskip("httpx2")
    transport = AsyncCurlTransport(impersonate="chrome", default_headers=True)
    async with httpx2.AsyncClient(transport=transport) as client:
        resp = await client.get(server_url)
        assert isinstance(resp, httpx2.Response)
        assert resp.json() == {"hello": "world"}

        echoed = (await client.post(server_url, content=b"x")).json()
        assert "python-httpx" not in echoed.get("User-Agent", "")

        with pytest.raises(httpx2.ConnectError):
            await client.get(closed_port_url)
