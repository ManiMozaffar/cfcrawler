import pytest
from httpx import AsyncHTTPTransport

from cfcrawler.client import AsyncClient
from cfcrawler.types import Browser


@pytest.mark.asyncio
async def test_factory_works():
    ua_pool = ["Mozilla/5.0", "Mozilla/6.0"]
    client = AsyncClient(
        browser=Browser.CHROME, user_agent_factory=lambda: ua_pool.pop()
    )
    assert client.headers["User-Agent"] == "Mozilla/6.0"
    client.rotate_useragent()
    assert client.headers["User-Agent"] == "Mozilla/5.0"


@pytest.mark.asyncio
async def test_rotate_works_with_fake_lib():
    # This test is a bit flaky, but it's good enough for now.
    client = AsyncClient(browser=Browser.CHROME, use_fake_useragent_library=True)
    user_agents: set[str] = set()
    for _ in range(10):
        user_agent_one = client.headers["User-Agent"]
        client.rotate_useragent()
        user_agents.add(user_agent_one)

    assert len(user_agents) > 1  # might have repeated user agents


def test_headers_follow_browser_order_and_user_agent():
    client = AsyncClient(
        browser=Browser.CHROME,
        default_user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
        headers={"accept-language": "de-DE"},
    )
    assert list(client.headers.keys())[:3] == [
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
    ]
    assert 'v="150"' in client.headers["sec-ch-ua"]
    assert client.headers["sec-ch-ua-platform"] == '"macOS"'
    assert client.headers["accept-language"] == "de-DE"

    client = AsyncClient(
        browser=Browser.CHROME, user_agent_factory=lambda: "my-bot/1.0"
    )
    assert "sec-ch-ua" not in client.headers


def test_custom_httpx_transport_keeps_ssl_mimicry():
    transport = AsyncHTTPTransport()
    client = AsyncClient(browser=Browser.CHROME, transport=transport)
    client.rotate_useragent()
    assert client._custom_transport is transport
