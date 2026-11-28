"""httpx transports that send requests through curl-impersonate.

Python's `ssl` (OpenSSL) cannot produce a browser's TLS ClientHello: no GREASE,
no X25519MLKEM768, one curve at most. Cloudflare and Akamai fingerprint that,
so the connection is delegated to curl_cffi while httpx keeps owning headers,
cookies, redirects, auth and content decoding.

The transports work with both httpx and httpx2: when httpx2 is installed they
subclass both libraries' base classes, and responses and errors are created
from the module the request came from.
"""

import asyncio
import contextlib
import contextvars
import functools
import ssl
import types
import typing

import httpx
from curl_cffi import CurlECode, CurlError, CurlHttpVersion, CurlInfo, CurlMOpt, CurlOpt
from curl_cffi.requests import AsyncSession, Session
from curl_cffi.requests import Response as CurlResponse
from curl_cffi.requests.impersonate import ExtraFingerprints, ExtraFpDict
from httpx import _types
from typing_extensions import assert_never

from cfcrawler.types import Browser

if typing.TYPE_CHECKING:
    httpx2: typing.Any = None
else:
    try:
        import httpx2
    except ImportError:
        httpx2 = None

UNLIMITED_CLIENTS = 1000
DEFAULT_LIMITS = httpx.Limits(
    max_connections=100, max_keepalive_connections=20, keepalive_expiry=5.0
)

# httpx exception names by curl error code, matching what httpx's own transports
# raise in the same situation. Codes that cover several cases are split by a
# substring of curl's message; "" is the fallback. Messages vary across libcurl
# versions, so each branch keeps a generic default.
CURL_ERRORS: typing.Dict[int, typing.Union[str, typing.Dict[str, str]]] = {
    CurlECode.UNSUPPORTED_PROTOCOL: {
        "not supported": "UnsupportedProtocol",
        "": "RemoteProtocolError",  # unsupported HTTP version in the response
    },
    CurlECode.COULDNT_CONNECT: {
        "CONNECT tunnel failed": "ProxyError",
        "": "ConnectError",
    },
    CurlECode.COULDNT_RESOLVE_HOST: "ConnectError",
    # httpx's own transports don't raise ProxyError for unreachable proxies either.
    CurlECode.COULDNT_RESOLVE_PROXY: "ConnectError",
    CurlECode.PROXY: "ProxyError",
    CurlECode.SSL_CONNECT_ERROR: "ConnectError",
    CurlECode.SSL_CERTPROBLEM: "ConnectError",
    CurlECode.SSL_CIPHER: "ConnectError",
    CurlECode.PEER_FAILED_VERIFICATION: "ConnectError",
    CurlECode.SSL_CACERT_BADFILE: "ConnectError",
    CurlECode.SSL_CRL_BADFILE: "ConnectError",
    CurlECode.SSL_ISSUER_ERROR: "ConnectError",
    CurlECode.SSL_PINNEDPUBKEYNOTMATCH: "ConnectError",
    CurlECode.SSL_INVALIDCERTSTATUS: "ConnectError",
    CurlECode.SSL_CLIENTCERT: "ConnectError",
    CurlECode.ECH_REQUIRED: "ConnectError",
    CurlECode.QUIC_CONNECT_ERROR: "ConnectError",
    # curl's READ/WRITE errors are about the request body and response callback,
    # not the socket, but these are still the closest httpx errors.
    CurlECode.READ_ERROR: "ReadError",
    CurlECode.WRITE_ERROR: "WriteError",
    CurlECode.RECV_ERROR: {
        "CONNECT tunnel failed": "ProxyError",
        "chunk": "RemoteProtocolError",
        "": "ReadError",
    },
    CurlECode.SEND_ERROR: "WriteError",
    CurlECode.WEIRD_SERVER_REPLY: "RemoteProtocolError",
    CurlECode.GOT_NOTHING: "RemoteProtocolError",
    CurlECode.PARTIAL_FILE: "RemoteProtocolError",  # closed before the full body
    CurlECode.HTTP2: "RemoteProtocolError",
    CurlECode.HTTP2_STREAM: "RemoteProtocolError",
    CurlECode.HTTP3: "RemoteProtocolError",
    CurlECode.BAD_CONTENT_ENCODING: "DecodingError",
    CurlECode.OPERATION_TIMEDOUT: {
        "Resolving timed out": "ConnectTimeout",
        "Connection timed out": "ConnectTimeout",
        "Failed to connect": "ConnectTimeout",
        "SSL connection timeout": "ConnectTimeout",
        # curl reports a stalled upload the same way, so writes land here too.
        "": "ReadTimeout",
    },
}

HTTP_VERSIONS = {
    CurlHttpVersion.V1_0: b"HTTP/1.0",
    CurlHttpVersion.V1_1: b"HTTP/1.1",
    CurlHttpVersion.V2_0: b"HTTP/2",
    CurlHttpVersion.V3: b"HTTP/3",
}


def get_impersonate_target(browser: Browser) -> str:
    if browser == Browser.CHROME:
        return "chrome"
    elif browser == Browser.FIREFOX:
        return "firefox"
    else:
        assert_never(browser)


def to_curl_verify(verify: _types.VerifyTypes) -> typing.Union[bool, str]:
    # curl runs on BoringSSL, so an SSLContext can only carry over whether it verifies.
    if isinstance(verify, ssl.SSLContext):
        return verify.verify_mode != ssl.CERT_NONE
    return verify


def to_curl_cert(
    cert: typing.Optional[_types.CertTypes],
) -> typing.Union[None, str, typing.Tuple[str, str]]:
    if cert is None or isinstance(cert, str):
        return cert
    cert_file, key_file = cert[0], cert[1]
    return cert_file if key_file is None else (cert_file, key_file)


def httpx_module_of(request: typing.Any) -> types.ModuleType:
    if httpx2 is not None and isinstance(request, httpx2.Request):
        return httpx2
    return httpx


@functools.lru_cache
def httpx_default_headers(
    module: types.ModuleType,
) -> typing.FrozenSet[typing.Tuple[str, str]]:
    return frozenset(module.Client(trust_env=False).headers.items())


def to_httpx_error(request: typing.Any, exc: CurlError) -> Exception:
    message = str(exc.args[0]) if exc.args else str(exc)
    names = CURL_ERRORS.get(int(exc.code or 0), "TransportError")
    if isinstance(names, dict):
        name = next(name for substring, name in names.items() if substring in message)
    else:
        name = names
    return getattr(httpx_module_of(request), name)(message, request=request)


@contextlib.contextmanager
def map_curl_errors(request: typing.Any) -> typing.Iterator[None]:
    try:
        yield
    except CurlError as exc:
        raise to_httpx_error(request, exc) from exc


def _bases(*bases: typing.Optional[type]) -> typing.Tuple[type, ...]:
    # Deduplicated: after `httpx2.alias_httpx()`, httpx *is* httpx2.
    return tuple(dict.fromkeys(base for base in bases if base is not None))


def _httpx2_base(name: str) -> typing.Optional[type]:
    return getattr(httpx2, name) if httpx2 is not None else None


if typing.TYPE_CHECKING:
    _AsyncByteStream = httpx.AsyncByteStream
    _SyncByteStream = httpx.SyncByteStream
    _AsyncBaseTransport = httpx.AsyncBaseTransport
    _BaseTransport = httpx.BaseTransport
else:

    class _AsyncByteStream(
        *_bases(httpx.AsyncByteStream, _httpx2_base("AsyncByteStream"))
    ): ...

    class _SyncByteStream(
        *_bases(httpx.SyncByteStream, _httpx2_base("SyncByteStream"))
    ): ...

    class _AsyncBaseTransport(
        *_bases(httpx.AsyncBaseTransport, _httpx2_base("AsyncBaseTransport"))
    ): ...

    class _BaseTransport(
        *_bases(httpx.BaseTransport, _httpx2_base("BaseTransport"))
    ): ...


class CurlAsyncByteStream(_AsyncByteStream):
    def __init__(self, request: typing.Any, response: CurlResponse):
        self._request = request
        self._response = response

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        with map_curl_errors(self._request):
            async for chunk in self._response.aiter_content():
                yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class CurlSyncByteStream(_SyncByteStream):
    def __init__(self, request: typing.Any, response: CurlResponse):
        self._request = request
        self._response = response

    def __iter__(self) -> typing.Iterator[bytes]:
        with map_curl_errors(self._request):
            yield from self._response.iter_content()

    def close(self) -> None:
        self._response.close()


class _CurlTransportBase:
    _stream_cls: typing.ClassVar[
        typing.Union[typing.Type[CurlAsyncByteStream], typing.Type[CurlSyncByteStream]]
    ]

    def __init__(
        self,
        browser: typing.Optional[Browser] = None,
        *,
        impersonate: typing.Optional[str] = None,
        http2: bool = True,
        verify: _types.VerifyTypes = True,
        cert: typing.Optional[_types.CertTypes] = None,
        proxy: typing.Union[str, httpx.Proxy, None] = None,
        limits: httpx.Limits = DEFAULT_LIMITS,
        local_address: typing.Optional[str] = None,
        ja3: typing.Optional[str] = None,
        akamai: typing.Optional[str] = None,
        extra_fp: typing.Union[ExtraFingerprints, ExtraFpDict, None] = None,
        default_headers: bool = False,
        curl_options: typing.Optional[typing.Dict[CurlOpt, typing.Any]] = None,
        curl_infos: typing.Optional[typing.List[CurlInfo]] = None,
    ):
        """
        Args:
            browser: Browser profile to impersonate, unless `impersonate` is set.
            impersonate: Any curl_cffi target, e.g. "chrome131" or "safari".
                Defaults to the latest Chrome.
            http2: Offer HTTP/2 (like the browser does); False forces HTTP/1.1.
            local_address: Local IP or interface name to send from.
            ja3, akamai, extra_fp: Custom TLS / HTTP/2 fingerprints, see
                https://curl-cffi.readthedocs.io/en/latest/impersonate/customize.html
            default_headers: Let curl send the impersonated browser's headers
                (for plain httpx/httpx2 clients). cfcrawler's clients send their
                own browser headers instead.
            curl_options: Extra raw curl options, applied last.
            curl_infos: curl infos to collect into `response.extensions["curl"]`.
        """
        self._limits = limits
        self._limits_applied = False
        self._default_headers = default_headers
        if isinstance(proxy, str):
            proxy = httpx.Proxy(proxy)
        if proxy is not None and proxy.headers:
            raise NotImplementedError("Custom proxy headers are not supported.")

        options: typing.Dict[CurlOpt, typing.Any] = {
            # httpx decodes by Content-Encoding like with its own transports, so
            # headers stay intact and `aiter_raw()` really is raw.
            CurlOpt.HTTP_CONTENT_DECODING: 0,
        }
        if limits.keepalive_expiry is not None:
            options[CurlOpt.MAXAGE_CONN] = max(1, round(limits.keepalive_expiry))
        if isinstance(cert, tuple) and len(cert) == 3 and cert[2]:
            options[CurlOpt.KEYPASSWD] = cert[2]
        options.update(curl_options or {})

        target = impersonate or get_impersonate_target(browser or Browser.CHROME)
        self._session_kwargs: typing.Dict[str, typing.Any] = dict(
            impersonate=target,
            ja3=ja3,
            akamai=akamai,
            extra_fp=extra_fp,
            http_version=None if http2 else CurlHttpVersion.V1_1,
            verify=to_curl_verify(verify),
            cert=to_curl_cert(cert),
            proxy=None if proxy is None else str(proxy.url),
            proxy_auth=None if proxy is None else proxy.auth,
            interface=local_address,
            # httpx already resolved HTTP(S)_PROXY / NO_PROXY into its mounts.
            trust_env=False,
            curl_options=options,
            curl_infos=curl_infos,
            default_headers=default_headers,
            allow_redirects=False,
            discard_cookies=True,
        )
        self._session = self._create_session()

    def _create_session(self) -> typing.Any:
        raise NotImplementedError

    def _request_kwargs(self, request: typing.Any) -> typing.Dict[str, typing.Any]:
        if request.url.scheme not in ("http", "https"):
            raise httpx_module_of(request).UnsupportedProtocol(
                f"Request URL has an unsupported protocol '{request.url.scheme}://'.",
                request=request,
            )
        headers: typing.List[typing.Tuple[str, typing.Optional[str]]] = list(
            request.headers.multi_items()
        )
        if self._default_headers:
            # Let curl's browser headers win over httpx's generic defaults.
            defaults = httpx_default_headers(httpx_module_of(request))
            headers = [(k, v) for k, v in headers if (k.lower(), v) not in defaults]
        if request.content and "content-type" not in request.headers:
            # curl_cffi adds `application/octet-stream`; httpx sends none.
            # A None value tells curl to drop the header.
            headers.append(("Content-Type", None))
        timeout = request.extensions.get("timeout", {})
        return dict(
            method=request.method,
            url=str(request.url),
            headers=headers,
            content=request.content or None,
            # curl treats 0 as "no limit", httpx uses None.
            timeout=(timeout.get("connect") or 0, timeout.get("read") or 0),
            accept_encoding=None,
            stream=True,
        )

    def _to_httpx_response(
        self, request: typing.Any, response: CurlResponse
    ) -> typing.Any:
        extensions: typing.Dict[str, typing.Any] = {
            "curl": {"response": response, "infos": response.infos},
        }
        http_version = HTTP_VERSIONS.get(CurlHttpVersion(response.http_version))
        if http_version is not None:
            extensions["http_version"] = http_version
        if response.reason:  # HTTP/2 and HTTP/3 have no reason phrase
            extensions["reason_phrase"] = response.reason.encode("ascii", "ignore")
        return httpx_module_of(request).Response(
            status_code=response.status_code,
            headers=[(k, v or "") for k, v in response.headers.multi_items()],
            stream=self._stream_cls(request, response),
            request=request,
            extensions=extensions,
        )


CURLINFO_TEXT = 0
_curl_debug_callback: contextvars.ContextVar[
    typing.Optional[typing.Callable[[int, bytes], None]]
] = contextvars.ContextVar("cfcrawler_curl_debug_callback", default=None)


class HttpcoreTraceEmulator:
    """Turns curl's verbose messages into the httpcore `trace` events that httpx code
    hooks into through `request.extensions["trace"]`:

    - `connection.connect_tcp.complete` when the request opened a new connection
    - `http11|http2.send_request_headers.complete` and `….send_request_body.complete`
      once the whole request is on the wire, before the response arrives
    """

    def __init__(
        self,
        trace: typing.Callable[
            [str, dict], typing.Coroutine[typing.Any, typing.Any, None]
        ],
    ):
        self._trace = trace
        self._prefix = "http11"
        self._sent = False
        self._pending: typing.List[asyncio.Task[None]] = []

    def on_curl_debug(self, kind: int, data: bytes) -> None:
        if kind != CURLINFO_TEXT:
            return
        if data.startswith(b"Established connection"):
            self._emit("connection.connect_tcp.complete")
        elif data.startswith(b"using HTTP/2"):
            self._prefix = "http2"
        elif data.startswith(
            (b"Request completely sent off", b"upload completely sent off")
        ):
            self.mark_sent()

    def mark_sent(self) -> None:
        if self._sent:
            return
        self._sent = True
        self._emit(f"{self._prefix}.send_request_headers.complete")
        self._emit(f"{self._prefix}.send_request_body.complete")

    def _emit(self, name: str) -> None:
        # curl calls back synchronously from inside the event loop; the trace is async.
        task = asyncio.get_running_loop().create_task(self._trace(name, {}))
        self._pending.append(task)

    async def wait(self) -> None:
        """Settle the events, and raise their errors, before the response goes back,
        as httpcore does."""
        if self._pending:
            await asyncio.gather(*self._pending)


class _TracingAsyncSession(AsyncSession):
    """Installs the running request's debug callback on the curl handle it gets.

    curl_cffi only takes curl options per session, so the callback rides on a context
    variable. The handle is reset when it goes back to the pool, so it lasts one request,
    and requests without a `trace` don't pay for curl's verbose mode.
    """

    async def pop_curl(self) -> typing.Any:
        curl = await super().pop_curl()
        callback = _curl_debug_callback.get()
        if callback is not None:
            curl.setopt(CurlOpt.VERBOSE, 1)
            curl.setopt(CurlOpt.DEBUGFUNCTION, callback)
        return curl

    def release_curl(self, curl: typing.Any) -> None:
        # curl_cffi frees the callback's handle before removing the curl handle, which
        # can still log; a callback into freed memory crashes the process.
        curl.setopt(CurlOpt.VERBOSE, 0)
        super().release_curl(curl)


class AsyncCurlTransport(_CurlTransportBase, _AsyncBaseTransport):
    """Async httpx/httpx2 transport with a real browser TLS and HTTP/2 fingerprint."""

    _stream_cls = CurlAsyncByteStream
    _session: AsyncSession

    def _create_session(self) -> AsyncSession:
        return _TracingAsyncSession(
            # curl_cffi caps in-flight requests at 10 by default; httpx at max_connections.
            max_clients=self._limits.max_connections or UNLIMITED_CLIENTS,
            **self._session_kwargs,
        )

    async def handle_async_request(self, request: typing.Any) -> typing.Any:
        self._apply_connection_limits()
        await request.aread()
        trace = request.extensions.get("trace")
        emulator = HttpcoreTraceEmulator(trace) if trace is not None else None
        previous = _curl_debug_callback.get()
        _curl_debug_callback.set(emulator.on_curl_debug if emulator else None)
        try:
            with map_curl_errors(request):
                response = await self._session.request(**self._request_kwargs(request))
        finally:
            # Not `reset(token)`: that raises when cleanup runs in another context, and
            # the raise would hide the request's own error.
            _curl_debug_callback.set(previous)
        if emulator is not None:
            # In case a libcurl version words its messages differently: by the time
            # the response headers are here, the request was surely sent.
            emulator.mark_sent()
            await emulator.wait()
        return self._to_httpx_response(request, response)

    def _apply_connection_limits(self) -> None:
        # curl's multi handle only exists once an event loop runs, so this can't
        # happen in __init__.
        if self._limits_applied:
            return
        acurl = self._session.acurl
        if self._limits.max_connections is not None:
            acurl.setopt(CurlMOpt.MAX_TOTAL_CONNECTIONS, self._limits.max_connections)
        if self._limits.max_keepalive_connections is not None:
            acurl.setopt(CurlMOpt.MAXCONNECTS, self._limits.max_keepalive_connections)
        self._limits_applied = True

    async def aclose(self) -> None:
        await self._session.close()


class SyncCurlTransport(_CurlTransportBase, _BaseTransport):
    """Sync httpx/httpx2 transport with a real browser TLS and HTTP/2 fingerprint."""

    _stream_cls = CurlSyncByteStream
    _session: Session

    def _create_session(self) -> Session:
        if self._limits.max_keepalive_connections is not None:
            self._session_kwargs["curl_options"][CurlOpt.MAXCONNECTS] = (
                self._limits.max_keepalive_connections
            )
        return Session(**self._session_kwargs)

    def handle_request(self, request: typing.Any) -> typing.Any:
        request.read()
        with map_curl_errors(request):
            # Typed Optional in curl_cffi; only None for non-HTTP results.
            response = typing.cast(
                CurlResponse, self._session.request(**self._request_kwargs(request))
            )
        return self._to_httpx_response(request, response)

    def close(self) -> None:
        self._session.close()


# cfcrawler 1.0.0 exported the async transport under this name.
CurlTransport = AsyncCurlTransport
