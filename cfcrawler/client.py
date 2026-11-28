import random
import typing
from functools import lru_cache

from httpx import AsyncHTTPTransport, Headers, Proxy, _types
from httpx._client import AsyncClient as _AsyncClient
from httpx._config import (
    DEFAULT_LIMITS,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_CONFIG,
    Limits,
)
from httpx._transports.base import AsyncBaseTransport
from typing_extensions import assert_never

from cfcrawler.tls import mimic_tls_fingerprint_from_browser
from cfcrawler.transport import CurlTransport
from cfcrawler.types import Browser
from cfcrawler.user_agent import (
    get_all_ua_for_specific_browser,
    get_browser_headers,
    get_user_agent_headers,
)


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


class AsyncClient(_AsyncClient):
    def __init__(
        self,
        *,
        browser: typing.Optional[Browser] = None,
        default_user_agent: typing.Optional[str] = None,
        cipher_suite: typing.Optional[str] = None,
        ecdh_curve: typing.Optional[str] = None,
        user_agent_factory: typing.Optional[typing.Callable[[], str]] = None,
        use_fake_useragent_library: bool = False,
        transport: typing.Optional[AsyncHTTPTransport] = None,
        auth: typing.Optional[_types.AuthTypes] = None,
        params: typing.Optional[_types.QueryParamTypes] = None,
        headers: typing.Optional[_types.HeaderTypes] = None,
        cookies: typing.Optional[_types.CookieTypes] = None,
        verify: _types.VerifyTypes = False,
        cert: typing.Optional[_types.CertTypes] = None,
        http1: bool = True,
        http2: bool = True,
        proxies: typing.Optional[_types.ProxiesTypes] = None,
        mounts: typing.Optional[typing.Mapping[str, AsyncBaseTransport]] = None,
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
        self.browser: Browser = browser or random.choice(
            [Browser.CHROME, Browser.FIREFOX]
        )
        self.user_agent_factory = user_agent_factory
        self.use_fake_useragent_library = use_fake_useragent_library
        self.default_user_agent = default_user_agent
        self._custom_transport = transport or CurlTransport(
            self.browser, http2=http2, verify=verify, cert=cert, limits=limits
        )
        self.ecdh_curve = ecdh_curve
        self._http2 = http2
        self.cipher_suite = cipher_suite

        super().__init__(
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
    ) -> AsyncBaseTransport:
        # httpx builds one transport per proxy pattern (incl. env proxies) and
        # routes requests itself; each one just needs the browser handshake too.
        # `http2` arrives as False because the client hides it from httpx.
        return CurlTransport(
            self.browser,
            http2=self._http2,
            verify=verify,
            cert=cert,
            proxy=proxy,
            limits=limits,
        )

    def rotate_useragent(self):
        user_agent_headers = get_user_agent_headers(self.get_random_user_agent())
        for client_hint in ("sec-ch-ua", "sec-ch-ua-platform"):
            if client_hint not in user_agent_headers:
                self.headers.pop(client_hint, None)
        self._set_headers_in_place(user_agent_headers.items())
        # Only a caller-supplied httpx transport still uses Python's `ssl`;
        # the default CurlTransport already sends the real browser handshake.
        if isinstance(self._custom_transport, AsyncHTTPTransport):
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
