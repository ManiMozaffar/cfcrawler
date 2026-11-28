import contextlib
import ssl
import typing

import httpx
from curl_cffi import CurlHttpVersion, CurlMOpt, CurlOpt
from curl_cffi.requests import AsyncSession, Response
from curl_cffi.requests import exceptions as curl_exceptions
from httpx import _types
from typing_extensions import assert_never

from cfcrawler.types import Browser

UNLIMITED_CLIENTS = 1000
# Already decoded by curl, so httpx must not decode or length-check the body again.
DECODED_BODY_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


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


@contextlib.contextmanager
def map_curl_errors(request: httpx.Request) -> typing.Iterator[None]:
    try:
        yield
    except curl_exceptions.Timeout as exc:
        raise httpx.ReadTimeout(str(exc), request=request) from exc
    except curl_exceptions.ConnectionError as exc:
        raise httpx.ConnectError(str(exc), request=request) from exc
    except curl_exceptions.RequestException as exc:
        raise httpx.TransportError(str(exc), request=request) from exc


class CurlResponseStream(httpx.AsyncByteStream):
    def __init__(self, response: Response, request: httpx.Request):
        self._response = response
        self._request = request

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        with map_curl_errors(self._request):
            async for chunk in self._response.aiter_content():
                yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class CurlTransport(httpx.AsyncBaseTransport):
    """httpx transport that sends requests through curl-impersonate.

    Python's `ssl` (OpenSSL) cannot produce a browser's TLS ClientHello: no
    GREASE, no X25519MLKEM768, one curve at most. Cloudflare and Akamai both
    fingerprint that, so the handshake is delegated to curl_cffi while httpx
    keeps owning headers, cookies, redirects and auth.
    """

    def __init__(
        self,
        browser: Browser,
        *,
        http2: bool = True,
        verify: _types.VerifyTypes = True,
        cert: typing.Optional[_types.CertTypes] = None,
        proxy: typing.Optional[httpx.Proxy] = None,
        limits: httpx.Limits = httpx.Limits(
            max_connections=100, max_keepalive_connections=20, keepalive_expiry=5.0
        ),
    ):
        self._limits = limits
        self._limits_applied = False
        curl_options: typing.Dict[CurlOpt, typing.Any] = {}
        if limits.keepalive_expiry is not None:
            curl_options[CurlOpt.MAXAGE_CONN] = max(1, round(limits.keepalive_expiry))
        if isinstance(cert, tuple) and len(cert) == 3 and cert[2]:
            curl_options[CurlOpt.KEYPASSWD] = cert[2]
        if proxy is not None and proxy.headers:
            raise NotImplementedError("Custom proxy headers are not supported.")

        self._session = AsyncSession(
            impersonate=get_impersonate_target(browser),  # type: ignore[arg-type]
            http_version=None if http2 else CurlHttpVersion.V1_1,
            verify=to_curl_verify(verify),  # type: ignore[arg-type]
            cert=to_curl_cert(cert),
            proxy=None if proxy is None else str(proxy.url),
            proxy_auth=None if proxy is None else proxy.auth,
            # httpx already resolved HTTP(S)_PROXY / NO_PROXY into its mounts.
            trust_env=False,
            curl_options=curl_options,
            # curl_cffi caps in-flight requests at 10 by default; httpx at max_connections.
            max_clients=limits.max_connections or UNLIMITED_CLIENTS,
            # httpx already sends the browser headers in browser order.
            default_headers=False,
            allow_redirects=False,
            discard_cookies=True,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._apply_connection_limits()
        timeout = request.extensions.get("timeout", {})
        with map_curl_errors(request):
            response = await self._session.request(
                method=request.method,  # type: ignore[arg-type]
                url=str(request.url),
                headers=request.headers.multi_items(),
                content=await request.aread() or None,
                # curl treats 0 as "no limit", httpx uses None.
                timeout=(timeout.get("connect") or 0, timeout.get("read") or 0),
                accept_encoding=request.headers.get("accept-encoding"),
                stream=True,
            )

        return httpx.Response(
            status_code=response.status_code,
            headers=[
                (key, value or "")
                for key, value in response.headers.multi_items()
                if key.lower() not in DECODED_BODY_HEADERS
            ],
            stream=CurlResponseStream(response, request),
            request=request,
        )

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
