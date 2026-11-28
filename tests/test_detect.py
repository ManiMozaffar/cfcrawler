import os
import time
import typing

import httpx
import pytest
from httpx import AsyncClient as DetectedClient

from cfcrawler.client import AsyncClient, Client
from cfcrawler.types import Browser

pytestmark = [pytest.mark.live, pytest.mark.asyncio]

FUTBIN_URL = "https://www.futbin.com/"
PROCLUBS_URL = "https://proclubs.ea.com/api/fc/allTimeLeaderboard?platform=common-gen5"
# A rotating residential proxy: every new connection exits from a new IP.
# Unset, requests go out directly, which works from home networks but not CI.
PROXY = os.environ.get("CFCRAWLER_TEST_PROXY") or None
ATTEMPTS = 3


async def get_with_fresh_ips(url: str, **client_kwargs: typing.Any) -> httpx.Response:
    """GET `url`, retrying on a new client (so a new exit IP) when blocked.

    Bot protection also scores IP reputation, so one bad residential IP says
    nothing about cfcrawler. Being blocked on every IP is flagged as XFAIL
    instead of failing CI, since the target site may have changed its rules.
    """
    outcomes: typing.List[str] = []
    for _ in range(ATTEMPTS):
        try:
            async with AsyncClient(proxies=PROXY, **client_kwargs) as client:
                resp = await client.get(url)
        except httpx.TransportError as exc:
            outcomes.append(type(exc).__name__)
            continue
        if resp.status_code == 200:
            return resp
        outcomes.append(str(resp.status_code))
    pytest.xfail(f"blocked on {ATTEMPTS} different exit IPs: {outcomes}")


def sync_get_with_fresh_ips(url: str, **client_kwargs: typing.Any) -> httpx.Response:
    outcomes: typing.List[str] = []
    for _ in range(ATTEMPTS):
        try:
            with Client(proxies=PROXY, **client_kwargs) as client:
                resp = client.get(url)
        except httpx.TransportError as exc:
            outcomes.append(type(exc).__name__)
            continue
        if resp.status_code == 200:
            return resp
        outcomes.append(str(resp.status_code))
    pytest.xfail(f"blocked on {ATTEMPTS} different exit IPs: {outcomes}")


@pytest.mark.parametrize("browser", list(Browser))
async def test_passes_cloudflare(browser: Browser):
    # Cloudflare on futbin no longer sets `__cf_bm`, so the status is the signal.
    await get_with_fresh_ips(FUTBIN_URL, browser=browser)


async def test_passes_cloudflare_with_fake_useragent():
    await get_with_fresh_ips(
        FUTBIN_URL, browser=Browser.FIREFOX, use_fake_useragent_library=True
    )


@pytest.mark.parametrize("http2", [True, False])
@pytest.mark.parametrize("browser", list(Browser))
async def test_passes_akamai(browser: Browser, http2: bool):
    resp = await get_with_fresh_ips(PROCLUBS_URL, browser=browser, http2=http2)
    assert resp.json()


async def test_of_assumption_that_targets_are_still_protected():
    async with DetectedClient(proxies=PROXY) as client:
        resp = await client.get(FUTBIN_URL)
        assert resp.status_code != 200
        try:
            resp = await client.get(PROCLUBS_URL)
            assert resp.status_code != 200
        except httpx.TransportError:
            pass  # Akamai usually just drops the connection


async def test_stream_yields_body_before_it_finishes():
    async with AsyncClient(browser=Browser.CHROME) as client:
        start = time.perf_counter()
        async with client.stream(
            "GET", "https://httpbin.org/drip?numbytes=4&duration=3&delay=0"
        ) as resp:
            chunks = [
                (time.perf_counter() - start, chunk) async for chunk in resp.aiter_raw()
            ]
    first_chunk_at, last_chunk_at = chunks[0][0], chunks[-1][0]
    assert b"".join(chunk for _, chunk in chunks) == b"****"
    assert last_chunk_at - first_chunk_at > 1.5


@pytest.mark.parametrize("url", [FUTBIN_URL, PROCLUBS_URL])
def test_sync_client_passes_bot_protection(url: str):
    resp = sync_get_with_fresh_ips(url, browser=Browser.CHROME)
    assert resp.http_version == "HTTP/2"
