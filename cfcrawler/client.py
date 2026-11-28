import random
import typing
from functools import lru_cache

import httpx
from curl_cffi.requests.impersonate import ExtraFingerprints, ExtraFpDict
from httpx import AsyncHTTPTransport, Headers, HTTPTransport, Proxy, _types
from httpx._config import (
    DEFAULT_LIMITS,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_CONFIG,
    Limits,
)
from typing_extensions import assert_never

from cfcrawler.tls import mimic_tls_fingerprint_from_browser
from cfcrawler.transport import AsyncCurlTransport, SyncCurlTransport
from cfcrawler.types import Browser
from cfcrawler.user_agent import (
    get_all_ua_for_specific_browser,
    get_browser_headers,
    get_user_agent_headers,
)

Transport = typing.Union[httpx.AsyncBaseTransport, httpx.BaseTransport]


@lru_cache
def get_fake_ua_factory(browser: Browser):
    try:
        from fake_useragent import UserAgent
    except ImportError:
        raise ImportError(
            "You need to install fake-useragent library to use this feature."
            "Please run `pip install cfcrawler[ua]`"
        )

    if browser == Browser.CHROME:
        browsers = ["chrome"]
    elif browser == Browser.FIREFOX:
        browsers = ["firefox"]
    else:
        assert_never(browser)

    ua = UserAgent(browsers=browsers)
    return ua


class _BrowserClientMixin:
    """Shared by `Client` and `AsyncClient`: browser headers, user agent rotation
    and curl transports for the default route and every proxy route."""

    _curl_transport_cls: typing.ClassVar[
        typing.Union[typing.Type[AsyncCurlTransport], typing.Type[SyncCurlTransport]]
    ]

    if typing.TYPE_CHECKING:
        # Provided by httpx.Client / httpx.AsyncClient.
        @property
        def headers(self) -> Headers: ...

        @headers.setter
        def headers(self, headers: _types.HeaderTypes) -> None: ...

    def __init__(
        self,
        *,
        browser: typing.Optional[Browser] = None,
        default_user_agent: typing.Optional[str] = None,
        cipher_suite: typing.Optional[str] = None,
        ecdh_curve: typing.Optional[str] = None,
        user_agent_factory: typing.Optional[typing.Callable[[], str]] = None,
        use_fake_useragent_library: bool = False,
        impersonate: typing.Optional[str] = None,
        local_address: typing.Optional[str] = None,
        ja3: typing.Optional[str] = None,
        akamai: typing.Optional[str] = None,
        extra_fp: typing.Union[ExtraFingerprints, ExtraFpDict, None] = None,
        transport: typing.Optional[Transport] = None,
        auth: typing.Optional[_types.AuthTypes] = None,
        params: typing.Optional[_types.QueryParamTypes] = None,
        headers: typing.Optional[_types.HeaderTypes] = None,
        cookies: typing.Optional[_types.CookieTypes] = None,
        verify: _types.VerifyTypes = False,
        cert: typing.Optional[_types.CertTypes] = None,
        http1: bool = True,
        http2: bool = True,
        proxies: typing.Optional[_types.ProxiesTypes] = None,
        mounts: typing.Optional[typing.Mapping[str, typing.Any]] = None,
        timeout: _types.TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        event_hooks: typing.Optional[
            typing.Mapping[str, typing.List[typing.Callable[..., typing.Any]]]
        ] = None,
        base_url: _types.URLTypes = "",
        app: typing.Optional[typing.Callable[..., typing.Any]] = None,
        trust_env: bool = True,
        default_encoding: typing.Union[str, typing.Callable[[bytes], str]] = "utf-8",
    ):
        """
        Args:
            browser: Browser whose headers, user agents and TLS fingerprint are
                used; random by default.
            impersonate: Override the curl_cffi target for the TLS / HTTP/2
                fingerprint, e.g. "chrome131" or "safari".
            local_address: Local IP or interface name to send from.
            ja3, akamai, extra_fp: Custom TLS / HTTP/2 fingerprints, see
                https://curl-cffi.readthedocs.io/en/latest/impersonate/customize.html
            transport: Your own httpx transport. An httpx `HTTPTransport` /
                `AsyncHTTPTransport` gets the old OpenSSL cipher tuning
                (`cipher_suite`, `ecdh_curve`) instead of curl.

        Every other argument behaves as in httpx.
        """
        self.browser: Browser = browser or random.choice(
            [Browser.CHROME, Browser.FIREFOX]
        )
        self.user_agent_factory = user_agent_factory
        self.use_fake_useragent_library = use_fake_useragent_library
        self.default_user_agent = default_user_agent
        self.ecdh_curve = ecdh_curve
        self.cipher_suite = cipher_suite
        self._curl_kwargs: typing.Dict[str, typing.Any] = dict(
            impersonate=impersonate,
            http2=http2,
            local_address=local_address,
            ja3=ja3,
            akamai=akamai,
            extra_fp=extra_fp,
        )
        self._custom_transport = transport or self._curl_transport_cls(
            self.browser, verify=verify, cert=cert, limits=limits, **self._curl_kwargs
        )

        # Resolves to httpx.Client / httpx.AsyncClient via the subclasses' MRO.
        typing.cast(typing.Any, super()).__init__(
            auth=auth,
            params=params,
            headers=headers or {},
            cookies=cookies,
            timeout=timeout,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            event_hooks=event_hooks,
            base_url=base_url,
            verify=verify,
            cert=cert,
            # HTTP/2 is negotiated by the transport; httpx would only demand
            # the `h2` package for transports it builds itself.
            http2=False,
            transport=self._custom_transport,
            app=app,
            http1=http1,
            proxies=proxies,
            limits=limits,
            trust_env=trust_env,
            default_encoding=default_encoding,
            mounts=mounts,
        )
        # Bypass the `headers` setter: it prepends httpx's own defaults, and
        # header order is part of the browser fingerprint.
        self._headers = Headers(get_browser_headers(self.browser))
        self._set_headers_in_place(Headers(headers).multi_items())
        self.rotate_useragent()

    def _init_proxy_transport(
        self,
        proxy: Proxy,
        verify: _types.VerifyTypes = True,
        cert: typing.Optional[_types.CertTypes] = None,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        trust_env: bool = True,
    ) -> typing.Any:
        # httpx builds one transport per proxy pattern (incl. env proxies) and
        # routes requests itself; each one just needs the browser handshake too.
        # `http2` arrives as False because the client hides it from httpx.
        return self._curl_transport_cls(
            self.browser,
            verify=verify,
            cert=cert,
            proxy=proxy,
            limits=limits,
            **self._curl_kwargs,
        )

    def rotate_useragent(self):
        user_agent_headers = get_user_agent_headers(self.get_random_user_agent())
        for client_hint in ("sec-ch-ua", "sec-ch-ua-platform"):
            if client_hint not in user_agent_headers:
                self.headers.pop(client_hint, None)
        self._set_headers_in_place(user_agent_headers.items())
        # Only a caller-supplied httpx transport still uses Python's `ssl`;
        # the curl transports already send the real browser handshake.
        if isinstance(self._custom_transport, (AsyncHTTPTransport, HTTPTransport)):
            mimic_tls_fingerprint_from_browser(
                pool=self._custom_transport._pool,
                browser=self.browser,
                ecdh_curve=self.ecdh_curve,
                cipher_suite=self.cipher_suite,
            )

    def _set_headers_in_place(self, items: typing.Iterable[typing.Tuple[str, str]]):
        # `Headers.update` moves keys to the end; item assignment keeps their slot.
        for key, value in items:
            self.headers[key] = value

    def get_random_user_agent(self) -> str:
        if self.default_user_agent:
            return self.default_user_agent
        elif self.user_agent_factory:
            return self.user_agent_factory()
        elif self.use_fake_useragent_library:
            ua = get_fake_ua_factory(self.browser)
            return typing.cast(str, ua.random)
        else:
            return random.choice(get_all_ua_for_specific_browser(self.browser))


class AsyncClient(_BrowserClientMixin, httpx.AsyncClient):
    """`httpx.AsyncClient` that looks like a real browser to bot protection."""

    _curl_transport_cls = AsyncCurlTransport


class Client(_BrowserClientMixin, httpx.Client):
    """`httpx.Client` that looks like a real browser to bot protection."""

    _curl_transport_cls = SyncCurlTransport
