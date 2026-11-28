import re
import typing
from functools import lru_cache

from typing_extensions import assert_never

from cfcrawler.types import Browser

# Browsers freeze the OS part of the UA, so these are what real traffic sends.
CHROME_PLATFORMS = {
    "Windows NT 10.0; Win64; x64": '"Windows"',
    "Macintosh; Intel Mac OS X 10_15_7": '"macOS"',
    "X11; Linux x86_64": '"Linux"',
}
FIREFOX_PLATFORMS = [
    "Windows NT 10.0; Win64; x64",
    "Macintosh; Intel Mac OS X 10.15",
    "X11; Linux x86_64",
    "X11; Ubuntu; Linux x86_64",
]
CHROME_MAJOR_VERSIONS = [146, 147, 148, 149, 150, 151, 152]
FIREFOX_MAJOR_VERSIONS = [150, 151, 152, 153, 154, 155]


@lru_cache
def get_all_chrome_ua() -> typing.List[str]:
    return [
        f"Mozilla/5.0 ({os}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36"
        for os in CHROME_PLATFORMS
        for version in CHROME_MAJOR_VERSIONS
    ]


@lru_cache
def get_all_firefox_ua() -> typing.List[str]:
    return [
        f"Mozilla/5.0 ({os}; rv:{version}.0) Gecko/20100101 Firefox/{version}.0"
        for os in FIREFOX_PLATFORMS
        for version in FIREFOX_MAJOR_VERSIONS
    ]


def get_all_ua_for_specific_browser(browser: Browser) -> typing.List[str]:
    if browser == Browser.CHROME:
        return get_all_chrome_ua()
    elif browser == Browser.FIREFOX:
        return get_all_firefox_ua()
    else:
        assert_never(browser)


def get_browser_headers(browser: Browser) -> typing.Dict[str, str]:
    """Headers a browser sends on a top-level navigation, in its own order.

    Akamai and Cloudflare score requests that lack these (e.g. `sec-fetch-*`)
    as bots even when the TLS fingerprint passes.
    """
    if browser == Browser.CHROME:
        return {
            "sec-ch-ua": "",
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": "",
            "upgrade-insecure-requests": "1",
            "user-agent": "",
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
            "sec-fetch-site": "none",
            "sec-fetch-mode": "navigate",
            "sec-fetch-user": "?1",
            "sec-fetch-dest": "document",
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": "en-US,en;q=0.9",
            "priority": "u=0, i",
        }
    elif browser == Browser.FIREFOX:
        return {
            "user-agent": "",
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "en-US,en;q=0.5",
            "accept-encoding": "gzip, deflate, br, zstd",
            "upgrade-insecure-requests": "1",
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "sec-fetch-user": "?1",
            "priority": "u=0, i",
        }
    else:
        assert_never(browser)


def get_user_agent_headers(user_agent: str) -> typing.Dict[str, str]:
    """The user agent plus the client hints that must agree with it."""
    headers = {"user-agent": user_agent}
    chrome = re.search(r"Chrome/(\d+)", user_agent)
    if chrome is None:
        return headers

    version = chrome.group(1)
    headers["sec-ch-ua"] = (
        f'"Chromium";v="{version}", "Google Chrome";v="{version}", "Not_A Brand";v="99"'
    )
    headers["sec-ch-ua-platform"] = next(
        (hint for os, hint in CHROME_PLATFORMS.items() if os in user_agent),
        '"Windows"',
    )
    return headers
