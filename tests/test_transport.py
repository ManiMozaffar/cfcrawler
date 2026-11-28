import asyncio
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
    # a deep backlog: the load test opens hundreds of connections at once
    server_cls = type(
        "Server", (http.server.ThreadingHTTPServer,), {"request_queue_size": 512}
    )
    server = server_cls(("127.0.0.1", 0), EchoHandler)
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


async def _held_server(release: "asyncio.Event", body_size: int = 0):
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                (
                    int(line.split(b":")[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                0,
            )
            await reader.readexactly(length)
            await release.wait()
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
            await writer.drain()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, b"x" * 300_000])
async def test_trace_reports_the_request_sent_before_the_response(
    body: typing.Optional[bytes],
):
    """httpx code waits on httpcore's `send_request_body.complete` (e.g. to fire a bid
    while a search is in flight): it must come once the request is out, not at response."""
    release = asyncio.Event()
    server, url = await _held_server(release)
    events: typing.List[str] = []
    sent = asyncio.Event()

    async def trace(name: str, info: dict) -> None:
        events.append(name)
        if name.endswith("send_request_body.complete"):
            sent.set()

    async with server, AsyncClient(browser=Browser.CHROME, trust_env=False) as client:
        method = "GET" if body is None else "POST"
        request = client.build_request(
            method, url, content=body, extensions={"trace": trace}
        )
        response_task = asyncio.create_task(client.send(request))
        await asyncio.wait_for(sent.wait(), timeout=5)
        assert not response_task.done()
        release.set()
        assert (await response_task).text == "ok"

        events.clear()
        await client.get(url, extensions={"trace": trace})

    assert "connection.connect_tcp.complete" not in events  # reused the connection


@pytest.mark.asyncio
async def test_trace_reports_new_connections():
    release = asyncio.Event()
    release.set()
    server, url = await _held_server(release)
    events: typing.List[str] = []

    async def trace(name: str, info: dict) -> None:
        events.append(name)

    async with server, AsyncClient(browser=Browser.CHROME, trust_env=False) as client:
        await client.get(url, extensions={"trace": trace})
    assert events == [
        "connection.connect_tcp.complete",
        "http11.send_request_headers.complete",
        "http11.send_request_body.complete",
    ]


@pytest.mark.asyncio
async def test_traced_requests_survive_load_and_abandoned_streams(server_url: str):
    """curl must never call a debug callback curl_cffi already freed: that crashes."""
    import gc

    async def trace(name: str, info: dict) -> None:
        gc.collect()

    async with AsyncClient(browser=Browser.CHROME, trust_env=False) as client:

        async def one(i: int) -> None:
            if i % 3 == 0:
                async with client.stream(
                    "GET", server_url, extensions={"trace": trace}
                ):
                    pass  # closed without reading the body
            else:
                await client.get(server_url, extensions={"trace": trace})

        await asyncio.gather(*(one(i) for i in range(300)))
        gc.collect()
        assert (await client.get(server_url)).json() == {"hello": "world"}


@pytest.mark.asyncio
async def test_traced_streams_abandoned_mid_body_dont_crash():
    import gc

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")
                for _ in range(100):  # a slow body the client walks away from
                    writer.write(b"400\r\n" + b"x" * 1024 + b"\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.001)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except Exception:
            pass

    async def trace(name: str, info: dict) -> None:
        gc.collect()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    async with server, AsyncClient(browser=Browser.CHROME, trust_env=False) as client:

        async def abandon() -> None:
            async with client.stream("GET", url, extensions={"trace": trace}) as resp:
                async for _ in resp.aiter_raw():
                    break
            gc.collect()

        for _ in range(3):
            await asyncio.gather(*(abandon() for _ in range(20)))
