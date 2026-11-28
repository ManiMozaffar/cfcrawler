import httpx
import pytest
from httpx import AsyncClient as DetectedClient

from cfcrawler.client import AsyncClient
from cfcrawler.types import Browser

PROCLUBS_URL = "https://proclubs.ea.com/api/fc/allTimeLeaderboard?platform=common-gen5"


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", list(Browser))
async def test_passes_cloudflare(browser: Browser):
    # Cloudflare on futbin no longer sets `__cf_bm`, so the status is the signal.
    async with AsyncClient(browser=browser) as client:
        resp = await client.get("https://www.futbin.com/")
    assert resp.status_code == 200, resp.text[:500]


@pytest.mark.asyncio
async def test_passes_cloudflare_with_fake_useragent():
    async with AsyncClient(
        browser=Browser.FIREFOX, use_fake_useragent_library=True
    ) as client:
        resp = await client.get("https://www.futbin.com/")
    assert resp.status_code == 200, resp.text[:500]


@pytest.mark.asyncio
@pytest.mark.parametrize("http2", [True, False])
@pytest.mark.parametrize("browser", list(Browser))
async def test_passes_akamai(browser: Browser, http2: bool):
    async with AsyncClient(browser=browser, http2=http2) as client:
        resp = await client.get(PROCLUBS_URL)
    assert resp.status_code == 200
    assert resp.json()


@pytest.mark.asyncio
async def test_of_assumption_that_targets_are_still_protected():
    async with DetectedClient() as client:
        resp = await client.get("https://www.futbin.com/")
        assert resp.status_code != 200
        try:
            resp = await client.get(PROCLUBS_URL)
            assert resp.status_code != 200
        except httpx.TransportError:
            pass  # Akamai usually just drops the connection
