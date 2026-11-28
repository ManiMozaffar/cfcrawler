import typing

import httpx
from curl_cffi import CurlHttpVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests import exceptions as curl_exceptions
from typing_extensions import assert_never

from cfcrawler.types import Browser

# Already decoded by curl, so httpx must not decode or length-check the body again.
DECODED_BODY_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


def get_impersonate_target(browser: Browser) -> str:
    if browser == Browser.CHROME:
        return "chrome"
    elif browser == Browser.FIREFOX:
        return "firefox"
    else:
        assert_never(browser)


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
        verify: bool = True,
        proxy: typing.Optional[str] = None,
    ):
        self._session = AsyncSession(
            impersonate=get_impersonate_target(browser),  # type: ignore[arg-type]
            http_version=None if http2 else CurlHttpVersion.V1_1,
            verify=verify,
            proxy=proxy,
            # httpx already sends the browser headers in browser order.
            default_headers=False,
            allow_redirects=False,
            discard_cookies=True,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout", {})
        try:
            # ponytail: body is buffered, so `client.stream()` works but holds the
            # whole response in memory; switch to curl_cffi's `stream=True` if needed.
            response = await self._session.request(
                method=request.method,  # type: ignore[arg-type]
                url=str(request.url),
                headers=request.headers.multi_items(),
                content=await request.aread() or None,
                # curl treats 0 as "no limit", httpx uses None.
                timeout=(timeout.get("connect") or 0, timeout.get("read") or 0),
                accept_encoding=request.headers.get("accept-encoding"),
            )
        except curl_exceptions.Timeout as exc:
            raise httpx.ReadTimeout(str(exc), request=request) from exc
        except curl_exceptions.ConnectionError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except curl_exceptions.RequestException as exc:
            raise httpx.TransportError(str(exc), request=request) from exc

        return httpx.Response(
            status_code=response.status_code,
            headers=[
                (key, value or "")
                for key, value in response.headers.multi_items()
                if key.lower() not in DECODED_BODY_HEADERS
            ],
            content=response.content,
            request=request,
        )

    async def aclose(self) -> None:
        await self._session.close()
