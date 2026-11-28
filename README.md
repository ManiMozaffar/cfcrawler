# cfcrawler

[![Release](https://img.shields.io/github/v/release/ManiMozaffar/cfcrawler)](https://img.shields.io/github/v/release/ManiMozaffar/cfcrawler)
[![Build status](https://img.shields.io/github/actions/workflow/status/ManiMozaffar/cfcrawler/main.yml?branch=main)](https://github.com/ManiMozaffar/cfcrawler/actions/workflows/main.yml?query=branch%3Amain)
[![codecov](https://codecov.io/gh/ManiMozaffar/cfcrawler/branch/main/graph/badge.svg)](https://codecov.io/gh/ManiMozaffar/cfcrawler)
[![Commit activity](https://img.shields.io/github/commit-activity/m/ManiMozaffar/cfcrawler)](https://img.shields.io/github/commit-activity/m/ManiMozaffar/cfcrawler)
[![License](https://img.shields.io/github/license/ManiMozaffar/cfcrawler)](https://img.shields.io/github/license/ManiMozaffar/cfcrawler)

Cloudflare scraper and cralwer written in Async, In-place library for HTTPX. Crawl website that has cloudflare enabled, easier than ever!

This library is a HTTP client designed to crawl websites protected by Cloudflare, even when their bot detection system is active. If you're already using httpx, you can switch to this library easily since it's a drop-in replacement. Just change the import, and you're good to go.

- **Github repository**: <https://github.com/ManiMozaffar/cfcrawler/>

## Installation

To install base package, you can do:

```bash
pip install cfcrawler
```

To install `fake-useragent` backend support to rotate user agents, you can do:

```bash
pip install "cfcrawler[ua]"
```

## Getting started

To use library, simply replace your aiohttp client with ours! It's completely in-place :)

```python
from cfcrawler import AsyncClient

async def get(url):
    client = AsyncClient()
    await client.get(url)

```

By default, we're using one random user agent, which is still undetected in tests.
To rotate user agent, you need to explicitly call `rotate_useragent` method.
By default, we have a pool of few user agents, But you can also install extra optional dependencies to have a big pool of user agents to rotate between them.

```python
from cfcrawler import AsyncClient

client = AsyncClient(use_fake_useragent_library=True) # one random user agent is selected
# do something
client.rotate_useragent() # user agent is rotated
# do something
client.rotate_useragent() # user agent is rotated again
# do something
```

You can also specify which browser you want to use

```python
from cfcrawler.types import Browser
from cfcrawler import AsyncClient

AsyncClient(browser=Browser.CHROME)
```

If you wish to have your own user agent pool, you can pass the factory callable to the client

```python
from cfcrawler import AsyncClient

def my_useragent_factory():
    return "My User Agent" # your implementation

client = AsyncClient(user_agent_factory=my_useragent_factory)
```

For sync code there is `Client`, the `httpx.Client` counterpart with the same options:

```python
from cfcrawler import Client

with Client() as client:
    client.get(url)
```

### Fingerprint options

Both clients take every `httpx` argument (`proxies`, `verify`, `cert`, `limits`, `timeout`, `mounts`, ...) plus:

```python
AsyncClient(
    browser=Browser.CHROME,     # headers, user agents and TLS profile
    impersonate="chrome131",    # any curl_cffi target, e.g. "safari", "firefox"
    ja3="771,4865-...",         # custom TLS fingerprint
    akamai="1:65536;...",       # custom HTTP/2 fingerprint
    extra_fp={...},             # more fingerprint knobs, see curl_cffi docs
    local_address="10.0.0.2",   # local IP or interface to send from
)
```

curl's raw response and timing info are available as `response.extensions["curl"]`.

### Using the transport with your own httpx / httpx2 client

`AsyncCurlTransport` and `SyncCurlTransport` work with plain `httpx` and with [httpx2](https://github.com/pydantic/httpx2) (`pip install "cfcrawler[httpx2]"`). With `default_headers=True` curl sends the impersonated browser's headers:

```python
import httpx2
from cfcrawler import AsyncCurlTransport

client = httpx2.AsyncClient(
    transport=AsyncCurlTransport(impersonate="chrome", default_headers=True)
)
```

Responses and errors come from the request's library, e.g. `httpx2.ConnectTimeout`.

The async transport also emits httpcore's `trace` events when a request sets `extensions={"trace": ...}`: `connection.connect_tcp.complete` on a new connection, and `http11.send_request_body.complete` (or `http2.…`) once the request is on the wire, before the response. Code timed on those events keeps working.

## How this library works

### The Problem

Websites using Cloudflare often rely on a bot detection mechanism that works by checking your TLS Fingerprint. So, what's a TLS Fingerprint? When you connect to a website that uses HTTPS, the first thing that happens is the exchange of a "Client Hello" message. This message tells the server some basic info about your client, like the TLS version you support and a list of cipher suites, and etc.

### What's a Cipher Suite?

A cipher suite is a set of cryptographic algorithms that the client and server use to establish a secure connection. Each browser or client has its own specific list of cipher suites, and their order is unique. For instance, Chrome has its own list, Firefox has another, and Python's requests library has a completely different one.

### The Detection

Cloudflare figures out if you're not a real browser by comparing your TLS Fingerprint—which is a combination of the TLS version and cipher suite order—with your user-agent. If there's a mismatch, like if your user-agent says you're Chrome but your cipher suites suggest you're a Python script, Cloudflare knows you're not a browser and blocks the request.

### How My Library Helps

Matching only the cipher suites is no longer enough: Cloudflare and Akamai look at the whole Client Hello (supported groups, GREASE, extensions such as ALPS and certificate compression) and at HTTP/2 settings. Python's `ssl` module sits on OpenSSL, which cannot produce any of those browser-specific fields.

So cfcrawler sends requests through [curl_cffi](https://github.com/lexiforest/curl_cffi), whose bundled curl is built on BoringSSL (Chrome's TLS library) and reproduces real browser handshakes. It is plugged in as an httpx transport, so `AsyncClient` is still a regular `httpx.AsyncClient`: headers, cookies, redirects, auth, event hooks and `httpx.Response` all behave as before. cfcrawler also sends the browser's own headers (`sec-ch-ua`, `sec-fetch-*`, ...) in the browser's order, matched to the rotated user agent.

`http2=True` is the default, because a "browser" that only speaks HTTP/1.1 is itself a bot signal. If you pass your own `transport=`, cfcrawler falls back to the old OpenSSL cipher tuning on it.

Requires Python 3.10+.

## Running the tests

```bash
uv run pytest -m "not live"   # offline
uv run pytest -m live -rxX    # hits futbin (Cloudflare) and EA Pro Clubs (Akamai)
```

Bot protection also scores IP reputation, and datacenter IPs (like CI runners) get challenged regardless of fingerprint. Live tests therefore read a rotating residential proxy from `CFCRAWLER_TEST_PROXY` (e.g. `http://login:password@host:port`), either from your shell or from a gitignored `.env` file. Each live test retries on up to 3 fresh exit IPs; if all are blocked it is reported as XFAIL instead of failing. On GitHub the proxy lives in the `live-tests` environment, whose runs need a maintainer's approval.

## Coming Next

1. CF JS Challenge solver
2. Captcha solver integration (2Captcha and etc)
