# Copyright (c) Microsoft. All rights reserved.

"""Tests for ``DefaultHttpRequestHandler``.

These tests exercise the real handler against ``httpx.MockTransport`` (no real
network) to cover the parts of the handler not exercisable through the executor
stub: query-param URL composition, content-type forwarding, per-request
timeout overrides, multi-value response header preservation, and client
ownership semantics.
"""

from __future__ import annotations

import asyncio
import gzip
import sys
import zlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
import pytest

try:
    import powerfx  # noqa: F401

    _powerfx_available = True
except (ImportError, RuntimeError):
    _powerfx_available = False

# These tests don't actually need PowerFx, but the rest of the suite gates on
# Python versions and we keep behaviour consistent.
pytestmark = pytest.mark.skipif(
    sys.version_info >= (3, 14),
    reason="Skipped on Python 3.14+ to keep parity with rest of declarative suite",
)

from agent_framework_declarative._workflows._http_handler import (  # noqa: E402
    DefaultHttpRequestHandler,
    HttpRequestInfo,
)


def _make_handler(transport: httpx.MockTransport) -> DefaultHttpRequestHandler:
    """Return a handler with a MockTransport-backed caller-owned client."""
    client = httpx.AsyncClient(transport=transport)
    return DefaultHttpRequestHandler(client=client)


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False
        self.reads = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class TestRequestComposition:
    @pytest.mark.asyncio
    async def test_query_parameters_merged_into_url(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items",
                    query_parameters={"q": "alpha", "limit": "5"},
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        # httpx exposes the merged URL with QS appended
        assert req.url.params.get("q") == "alpha"
        assert req.url.params.get("limit") == "5"

    @pytest.mark.asyncio
    async def test_query_parameters_preserve_url_query_string(self) -> None:
        """query_parameters must be appended, not replace the URL's existing query string.

        Regression for https://github.com/microsoft/agent-framework/issues/7749:
        passing ``params=`` to httpx replaces the URL's existing query string, and the
        handler used to do exactly that — URL parameters (api-version, tenant, ...) were
        silently dropped. The .NET DefaultHttpRequestHandler.ResolveRequestUri preserves
        them; Python now matches that behavior.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items?api-version=2025-01-01&tenant=alpha",
                    query_parameters={"page": "2"},
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        # URL-supplied params are preserved and query_parameters are appended on top
        assert req.url.params.get("api-version") == "2025-01-01"
        assert req.url.params.get("tenant") == "alpha"
        assert req.url.params.get("page") == "2"

    @pytest.mark.asyncio
    async def test_query_parameters_append_before_fragment(self) -> None:
        """query_parameters must be inserted before any fragment, not appended after.

        Plain string concatenation would produce ``url#frag?key=val`` (an invalid URL
        — the query string must come before the fragment). The fix uses urlsplit so
        reassembly keeps the fragment last.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items?api-version=2025-01-01#section",
                    query_parameters={"page": "2"},
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        assert req.url.params.get("api-version") == "2025-01-01"
        assert req.url.params.get("page") == "2"
        # The fragment is preserved and stays last
        assert str(req.url).endswith("#section")
        assert req.url.fragment == "section"

    @pytest.mark.asyncio
    async def test_query_parameters_when_url_ends_with_question_mark(self) -> None:
        """query_parameters must append cleanly when the URL already ends with ``?``.

        urlsplit parses the trailing ``?`` as an empty query part, so the result is
        a clean ``?key=val`` rather than a malformed ``?&key=val`` that plain string
        concatenation would produce.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items?",
                    query_parameters={"page": "2"},
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        assert req.url.params.get("page") == "2"
        # Result is a clean query string, not && or && at the start
        assert str(req.url) == "https://api.example.test/items?page=2"

    @pytest.mark.asyncio
    async def test_query_parameters_preserve_client_level_params(self) -> None:
        """Client-level ``AsyncClient.params`` must survive alongside URL-embedded and
        ``query_parameters`` params.

        moonbox3 review on #7765: when a caller-supplied ``AsyncClient`` is built with
        ``params=``, letting httpx merge them drops the URL's own query outright. The
        handler composes the query itself and writes it over the built request's
        ``raw_path``, so every source survives.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        client = httpx.AsyncClient(
            params={"client-default": "v"},
            transport=httpx.MockTransport(respond),
        )
        handler = DefaultHttpRequestHandler(client=client)
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items?tenant=alpha&page=2",
                    query_parameters={"limit": "5"},
                )
            )
        finally:
            await handler.aclose()
            await client.aclose()

        req_url = str(captured["req"].url)
        for needle in ("client-default=v", "tenant=alpha", "page=2", "limit=5"):
            assert needle in req_url, f"missing {needle!r} in {req_url!r}"
        # Lower-precedence source's duplicate key is overridden (query_parameters win).
        assert "tenant=alpha" in req_url  # smoke: distinct keys all survive

    @pytest.mark.asyncio
    async def test_query_parameters_higher_precedence_than_client_params(self) -> None:
        """A client default is excluded by either request-level source, which both survive.

        ``query_parameters`` append to the URL query rather than replacing it, matching
        the .NET handler, so both request-level values are sent. The client-level param
        is a default and applies only for a key neither source mentions.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        client = httpx.AsyncClient(
            params={"key": "clientval"},
            transport=httpx.MockTransport(respond),
        )
        handler = DefaultHttpRequestHandler(client=client)
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items?key=urlval",
                    query_parameters={"key": "qpval"},
                )
            )
        finally:
            await handler.aclose()
            await client.aclose()

        assert captured["req"].url.raw_path == b"/items?key=urlval&key=qpval"

    @pytest.mark.asyncio
    async def test_query_parameters_empty_key_skipped(self) -> None:
        """Empty query-parameter keys are dropped (matches .NET ResolveRequestUri)."""
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items",
                    query_parameters={"": "shouldbedropped", "page": "2"},
                )
            )
        finally:
            await handler.aclose()

        req_url = str(captured["req"].url)
        assert "shouldbedropped" not in req_url
        assert "page=2" in req_url

    @pytest.mark.asyncio
    async def test_body_content_type_forwarded(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(204)

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="POST",
                    url="https://api.example.test/items",
                    body='{"k":"v"}',
                    body_content_type="application/json",
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        assert req.headers.get("content-type") == "application/json"
        assert req.content == b'{"k":"v"}'

    @pytest.mark.asyncio
    async def test_existing_content_type_header_not_overwritten(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="POST",
                    url="https://api.example.test/items",
                    headers={"Content-Type": "application/xml"},  # caller wins
                    body="<x/>",
                    body_content_type="application/json",
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        assert req.headers.get("content-type") == "application/xml"

    @pytest.mark.asyncio
    async def test_body_without_content_type_defaults_to_text_plain(self) -> None:
        """Match .NET DefaultHttpRequestHandler: body without explicit content type → ``text/plain``."""
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(204)

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="POST",
                    url="https://api.example.test/items",
                    body="hello",
                    # No body_content_type and no Content-Type header.
                )
            )
        finally:
            await handler.aclose()

        req = captured["req"]
        assert req.headers.get("content-type") == "text/plain"
        assert req.content == b"hello"


class TestTimeout:
    @pytest.mark.asyncio
    async def test_per_request_timeout_surfaces_as_timeout_exception(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            raise httpx.TimeoutException("simulated timeout", request=request)

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            with pytest.raises(httpx.TimeoutException):
                await handler.send(
                    HttpRequestInfo(
                        method="GET",
                        url="https://api.example.test/slow",
                        timeout_ms=50,
                    )
                )
        finally:
            await handler.aclose()


class TestResponseHeaders:
    @pytest.mark.asyncio
    async def test_multi_value_headers_preserved(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="ok",
                headers=[
                    ("Content-Type", "application/json"),
                    ("Set-Cookie", "a=1"),
                    ("Set-Cookie", "b=2"),
                ],
            )

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/x"))
        finally:
            await handler.aclose()

        assert result.is_success_status_code
        # The handler keeps multi-value headers as list[str].
        assert result.headers.get("set-cookie") == ["a=1", "b=2"]
        assert result.headers.get("content-type") == ["application/json"]


class TestClientOwnership:
    async def test_owned_client_is_closed_on_aclose(self) -> None:
        requests: list[httpx.Request] = []
        clients: list[httpx.AsyncClient] = []
        original_ctor = httpx.AsyncClient

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, headers={"Set-Cookie": "session=previous; Path=/; Secure"})

        def create_client(**kwargs: Any) -> httpx.AsyncClient:
            client = original_ctor(transport=httpx.MockTransport(respond), **kwargs)
            clients.append(client)
            return client

        handler = DefaultHttpRequestHandler()
        info = HttpRequestInfo(method="GET", url="https://api.example.test/x")
        with patch("httpx.AsyncClient", side_effect=create_client):
            for index in range(2):
                async with handler:
                    assert handler._owned_client is None
                    await handler.send(info)
                    await handler.send(info)
                    assert len(clients) == index + 1
                    assert handler._owned_client is clients[index]
                    assert not clients[index].is_closed
                    assert clients[index].timeout == httpx.Timeout(5.0)
                    assert not clients[index].follow_redirects
                assert handler._owned_client is None
                assert clients[index].is_closed
            await handler.aclose()
        assert clients[0].cookies.jar is not clients[1].cookies.jar
        assert all(not client.cookies for client in clients)
        assert all("Cookie" not in request.headers for request in requests)

    @pytest.mark.parametrize("provider_fallback", [False, True])
    @pytest.mark.parametrize("first_status", [200, 503])
    async def test_owned_client_does_not_replay_response_cookies(
        self, provider_fallback: bool, first_status: int
    ) -> None:
        requests: list[httpx.Request] = []
        response_cookies = ["session=first; Path=/; HttpOnly; Secure", "affinity=first; Path=/; Secure"]

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                first_status if len(requests) == 1 else 200,
                text="ok",
                headers=[("Set-Cookie", cookie) for cookie in response_cookies] if len(requests) == 1 else [],
            )

        async def provider(info: HttpRequestInfo) -> httpx.AsyncClient | None:
            return None

        original_ctor = httpx.AsyncClient

        def create_client(**kwargs: Any) -> httpx.AsyncClient:
            return original_ctor(transport=httpx.MockTransport(respond), **kwargs)

        with patch("httpx.AsyncClient", side_effect=create_client):
            async with DefaultHttpRequestHandler(client_provider=provider if provider_fallback else None) as handler:
                first = await handler.send(
                    HttpRequestInfo(
                        method="GET", url="https://api.example.test/x", headers={"Authorization": "caller-a"}
                    )
                )
                second = await handler.send(
                    HttpRequestInfo(
                        method="GET", url="https://api.example.test/x", headers={"Authorization": "caller-b"}
                    )
                )
                await handler.send(
                    HttpRequestInfo(
                        method="GET", url="https://api.example.test/x", headers={"Cookie": "explicit=caller"}
                    )
                )
        assert first.status_code == first_status
        assert first.is_success_status_code is (first_status == 200)
        assert first.headers["set-cookie"] == response_cookies
        assert second.is_success_status_code
        assert [request.headers.get("Authorization") for request in requests[:2]] == ["caller-a", "caller-b"]
        assert [request.headers.get("Cookie") for request in requests] == [None, None, "explicit=caller"]

    @pytest.mark.asyncio
    async def test_caller_owned_client_is_not_closed(self) -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="ok")))
        handler = DefaultHttpRequestHandler(client=client)
        await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/x"))
        await handler.aclose()
        assert not client.is_closed
        await client.aclose()  # cleanup

    async def test_concurrent_first_send_creates_single_owned_client(self) -> None:
        """Concurrent first-send calls must not race-leak duplicate clients.

        Without the lock, two concurrent calls on a fresh handler would each
        observe ``_owned_client is None`` and create their own
        ``httpx.AsyncClient``, orphaning one. Verify that lazy initialization
        is serialized: all concurrent sends end up using the same client and
        ``aclose()`` cleanly closes it.
        """
        original_ctor = httpx.AsyncClient
        clients: list[httpx.AsyncClient] = []
        requests: list[httpx.Request] = []
        first_headers_received = asyncio.Event()
        second_request_received = asyncio.Event()

        class PendingResponse(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                # HTTPX processes response cookies before reading the body.
                first_headers_received.set()
                await second_request_received.wait()
                yield b"ok"

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    200,
                    headers={"Set-Cookie": "session=first; Path=/; HttpOnly; Secure"},
                    stream=PendingResponse(),
                )
            second_request_received.set()
            return httpx.Response(200, text="ok")

        def create_client(**kwargs: Any) -> httpx.AsyncClient:
            client = original_ctor(transport=httpx.MockTransport(respond), **kwargs)
            clients.append(client)
            return client

        with patch("httpx.AsyncClient", side_effect=create_client):
            async with DefaultHttpRequestHandler() as handler:

                async def send(index: int) -> None:
                    if index:
                        await first_headers_received.wait()
                    result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/x"))
                    assert result.body == "ok"

                await asyncio.wait_for(asyncio.gather(*(send(index) for index in range(8))), timeout=5)
                assert len(clients) == 1
                assert handler._owned_client is clients[0]
        assert clients[0].is_closed
        assert len(requests) == 8
        assert all("Cookie" not in request.headers for request in requests)


class TestClientProvider:
    @pytest.mark.parametrize(
        ("query_parameters", "expected_query"),
        [
            ({}, "term=a%20b&download&x=1&y=2&x=3"),
            ({"term": "c d", "q": "a&b"}, "term=a%20b&download&x=1&y=2&x=3&term=c%20d&q=a%26b"),
            ({"q": "caf\u00e9", "": "ignored"}, "term=a%20b&download&x=1&y=2&x=3&q=caf%C3%A9"),
        ],
    )
    async def test_client_provider_receives_canonical_composed_url(
        self, query_parameters: dict[str, str], expected_query: str
    ) -> None:
        provider_urls: list[str] = []
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, text="ok")

        info = HttpRequestInfo(
            method="POST",
            url="https://API.EXAMPLE.TEST:443/items/../settings?term=a%20b&download&x=1&y=2&x=3#details",
            headers={"X-Request": "value"},
            query_parameters=dict(query_parameters),
            body="request body",
            body_content_type="text/plain",
            timeout_ms=1500,
            connection_name="example-connection",
        )
        original_url = info.url
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

            async def provider(request_info: HttpRequestInfo) -> httpx.AsyncClient:
                provider_urls.append(request_info.url)
                assert request_info is not info
                assert request_info.query_parameters == {}
                assert request_info.headers == info.headers
                assert request_info.headers is not info.headers
                assert request_info.method == info.method
                assert request_info.body == info.body
                assert request_info.body_content_type == info.body_content_type
                assert request_info.timeout_ms == info.timeout_ms
                assert request_info.connection_name == info.connection_name
                return client

            async with DefaultHttpRequestHandler(client_provider=provider) as handler:
                await handler.send(info)

        expected_url = f"https://api.example.test/settings?{expected_query}#details"
        assert [str(request.url) for request in requests] == [expected_url]
        assert provider_urls == [expected_url]
        assert info.url == original_url
        assert info.query_parameters == query_parameters
        assert info.headers == {"X-Request": "value"}
        assert requests[0].method == "POST"
        assert requests[0].content == b"request body"

    @pytest.mark.parametrize(
        ("path", "expected_status"),
        [
            pytest.param("items/list", 200, id="allowed-path"),
            pytest.param("settings/update", 403, id="restricted-path"),
            pytest.param("items/../settings/update", 403, id="normalized-restricted-path"),
        ],
    )
    async def test_client_provider_credentials_match_canonical_path(self, path: str, expected_status: int) -> None:
        requests: list[httpx.Request] = []
        protected_actions: list[str] = []
        credential = "Bearer synthetic-test-credential"

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            authenticated = request.headers.get("Authorization") == credential
            if request.url.path == "/settings/update" and authenticated:
                protected_actions.append(request.url.path)
            return httpx.Response(200 if authenticated else 403)

        async with (
            httpx.AsyncClient(
                headers={"Authorization": credential}, transport=httpx.MockTransport(respond)
            ) as authenticated_client,
            httpx.AsyncClient(transport=httpx.MockTransport(respond)) as anonymous_client,
        ):

            async def provider(info: HttpRequestInfo) -> httpx.AsyncClient:
                url = urlsplit(info.url)
                if url.scheme == "https" and url.netloc == "api.example.test" and url.path.startswith("/items/"):
                    return authenticated_client
                return anonymous_client

            async with DefaultHttpRequestHandler(client_provider=provider) as handler:
                result = await handler.send(HttpRequestInfo(method="POST", url=f"https://api.example.test/{path}"))

        assert result.status_code == expected_status
        assert len(requests) == 1
        assert requests[0].headers.get("Authorization") == (credential if expected_status == 200 else None)
        assert protected_actions == []

    @pytest.mark.parametrize("follow_redirects", [False, True])
    async def test_provider_client_retains_redirect_behavior(self, follow_redirects: bool) -> None:
        provider_urls: list[str] = []
        request_paths: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            request_paths.append(request.url.path)
            if request.url.path == "/start":
                return httpx.Response(307, headers={"Location": "/next"})
            return httpx.Response(200, text="ok")

        async with httpx.AsyncClient(
            follow_redirects=follow_redirects, transport=httpx.MockTransport(respond)
        ) as client:

            async def provider(info: HttpRequestInfo) -> httpx.AsyncClient:
                provider_urls.append(info.url)
                return client

            async with DefaultHttpRequestHandler(client_provider=provider) as handler:
                result = await handler.send(
                    HttpRequestInfo(method="GET", url="https://api.example.test/items/../start")
                )
            assert client.follow_redirects is follow_redirects
            assert not client.is_closed

        assert result.status_code == (200 if follow_redirects else 307)
        assert request_paths == (["/start", "/next"] if follow_redirects else ["/start"])
        assert provider_urls == ["https://api.example.test/start"]

    @pytest.mark.asyncio
    async def test_client_provider_overrides_default(self) -> None:
        captured: dict[str, str] = {}

        def primary(request: httpx.Request) -> httpx.Response:
            captured["transport"] = "primary"
            return httpx.Response(200, text="primary")

        def provided(request: httpx.Request) -> httpx.Response:
            captured["transport"] = "provided"
            return httpx.Response(200, text="provided")

        primary_client = httpx.AsyncClient(transport=httpx.MockTransport(primary))
        provided_client = httpx.AsyncClient(transport=httpx.MockTransport(provided))

        async def provider(info: HttpRequestInfo) -> httpx.AsyncClient:
            return provided_client

        handler = DefaultHttpRequestHandler(client=primary_client, client_provider=provider)
        try:
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/x"))
            assert result.body == "provided"
            assert captured["transport"] == "provided"
        finally:
            await handler.aclose()
            assert not primary_client.is_closed
            assert not provided_client.is_closed
            await primary_client.aclose()
            await provided_client.aclose()

    @pytest.mark.asyncio
    async def test_client_provider_returning_none_falls_back(self) -> None:
        captured: dict[str, str] = {}

        def primary(request: httpx.Request) -> httpx.Response:
            captured["transport"] = "primary"
            return httpx.Response(200, text="primary")

        async def provider(info: HttpRequestInfo) -> httpx.AsyncClient | None:
            return None

        primary_client = httpx.AsyncClient(transport=httpx.MockTransport(primary))
        handler = DefaultHttpRequestHandler(client=primary_client, client_provider=provider)
        try:
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/x"))
            assert result.body == "primary"
        finally:
            await handler.aclose()
            await primary_client.aclose()


class TestRequestAllowlist:
    @pytest.mark.parametrize(
        "info",
        [
            HttpRequestInfo(method="POST", url="https://api.example.test/catalog/list"),
            HttpRequestInfo(method="GET", url="https://api.example.test/catalog/recent"),
            HttpRequestInfo(method="GET", url="https://other.example.test/catalog/list"),
            HttpRequestInfo(
                method="GET", url="https://api.example.test/catalog/list", query_parameters={"limit": "10"}
            ),
            HttpRequestInfo(method="GET", url="https://api.example.test/catalog/list", headers={"Host": "other.test"}),
        ],
        ids=["method", "path", "origin", "query", "host-header"],
    )
    async def test_denies_unlisted_requests_before_client_selection(self, info: HttpRequestInfo) -> None:
        provider = AsyncMock(return_value=None)
        async with DefaultHttpRequestHandler(
            client_provider=provider, allowed_requests=[("GET", "https://api.example.test/catalog/list")]
        ) as handler:
            with pytest.raises(ValueError):
                await handler.send(info)

        provider.assert_not_awaited()

    async def test_empty_allowlist_denies_all_requests(self) -> None:
        provider = AsyncMock(return_value=None)
        async with DefaultHttpRequestHandler(client_provider=provider, allowed_requests=[]) as handler:
            with pytest.raises(ValueError, match="not in the request allowlist"):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/catalog/list"))

        provider.assert_not_awaited()

    @pytest.mark.parametrize(
        ("query", "expected_query"),
        [("?q={item}", b"q=%7Bitem%7D"), ("?", b"")],
        ids=["encode-query", "drop-empty-query"],
    )
    async def test_allowlist_and_dispatch_compose_queries_identically(self, query: str, expected_query: bytes) -> None:
        url = f"https://api.example.test/catalog/list{query}"
        respond = AsyncMock(return_value=httpx.Response(200))
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
            DefaultHttpRequestHandler(client=client, allowed_requests=[("GET", url)]) as handler,
        ):
            result = await handler.send(HttpRequestInfo(method="GET", url=url))

        assert result.status_code == 200
        respond.assert_awaited_once()
        assert respond.await_args is not None
        expected_target = b"/catalog/list" + (b"?" + expected_query if expected_query else b"")
        assert respond.await_args.args[0].url.raw_path == expected_target

    @pytest.mark.parametrize("use_provider", [False, True], ids=["configured-client", "provided-client"])
    async def test_rejects_client_host_override_without_dispatching(self, use_provider: bool) -> None:
        url = "https://api.example.test/catalog/list"
        respond = AsyncMock(return_value=httpx.Response(200))
        async with httpx.AsyncClient(headers={"Host": "other.test"}, transport=httpx.MockTransport(respond)) as client:
            provider = AsyncMock(return_value=client) if use_provider else None
            async with DefaultHttpRequestHandler(
                client=None if use_provider else client, client_provider=provider, allowed_requests=[("GET", url)]
            ) as handler:
                with pytest.raises(ValueError, match="must not override the Host header"):
                    await handler.send(HttpRequestInfo(method="GET", url=url))

        respond.assert_not_awaited()
        if provider is not None:
            provider.assert_awaited_once()

    @pytest.mark.parametrize(
        "url",
        [
            "/catalog/list",
            "ftp://api.example.test/catalog/list",
            "https://example-user@api.example.test/catalog/list",
            "https://api.example.test/catalog/list#details",
        ],
        ids=["relative", "unsupported-scheme", "credentials", "fragment"],
    )
    def test_rejects_invalid_allowlist_urls(self, url: str) -> None:
        with pytest.raises(ValueError, match="An allowlisted URL must be an absolute HTTP or HTTPS URL"):
            DefaultHttpRequestHandler(allowed_requests=[("GET", url)])

    @pytest.mark.parametrize("client_params", [None, {"region": "west"}], ids=["matches", "client-changes-url"])
    async def test_allowlist_controls_dispatch(self, client_params: dict[str, str] | None) -> None:
        url = "https://api.example.test/catalog/list?limit=10"
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(307, headers={"Location": "/catalog/recent"})

        async with httpx.AsyncClient(
            params=client_params, follow_redirects=True, transport=httpx.MockTransport(respond)
        ) as client:
            provider = AsyncMock(return_value=client)
            async with DefaultHttpRequestHandler(client_provider=provider, allowed_requests=[("GET", url)]) as handler:
                info = HttpRequestInfo(
                    method="GET", url="https://api.example.test/catalog/list", query_parameters={"limit": "10"}
                )
                if client_params is None:
                    result = await handler.send(info)
                    assert result.status_code == 307
                    assert [str(request.url) for request in requests] == [url]
                else:
                    with pytest.raises(ValueError):
                        await handler.send(info)
                    assert not requests

            provider.assert_awaited_once()
            assert provider.await_args is not None
            assert provider.await_args.args[0].url == url
            assert client.follow_redirects


class TestValidation:
    @pytest.mark.parametrize(
        ("url", "error_type"),
        [
            ("/items", ValueError),
            ("//api.example.test/items", ValueError),
            ("https:///items", ValueError),
            ("ftp://api.example.test/items", ValueError),
            ("https://api.example.test:invalid/items", httpx.InvalidURL),
            ("https://api.example.test/items\n", httpx.InvalidURL),
        ],
    )
    async def test_invalid_url_rejected_before_client_selection(self, url: str, error_type: type[Exception]) -> None:
        provider = AsyncMock(return_value=None)
        async with DefaultHttpRequestHandler(client_provider=provider) as handler:
            with pytest.raises(error_type):
                await handler.send(HttpRequestInfo(method="GET", url=url))
            assert handler._owned_client is None
        provider.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_url_raises(self) -> None:
        handler = DefaultHttpRequestHandler()
        with pytest.raises(ValueError):
            await handler.send(HttpRequestInfo(method="GET", url=""))

    @pytest.mark.asyncio
    async def test_empty_method_raises(self) -> None:
        handler = DefaultHttpRequestHandler()
        with pytest.raises(ValueError):
            await handler.send(HttpRequestInfo(method="", url="https://x.test/"))


class TestResponseBodyLimits:
    @pytest.mark.parametrize("limit", [sys.maxsize, sys.maxsize + 1, 10**100])
    @pytest.mark.parametrize("encoding", ["gzip", "deflate"])
    async def test_large_response_body_limit_accepts_small_encoded_body(self, limit: int, encoding: str) -> None:
        body = gzip.compress(b"ok") if encoding == "gzip" else zlib.compress(b"ok")
        stream = _ResponseStream([body])
        response = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=limit) as handler,
        ):
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert result.body == "ok"
        assert stream.closed

    @pytest.mark.parametrize("client_source", ["caller", "provider"])
    @pytest.mark.parametrize(
        ("client_encoding", "request_encoding", "expected"),
        [
            ("identity", None, "identity"),
            ("deflate;q=0.5", None, "deflate;q=0.5"),
            ("identity", "gzip", "gzip"),
        ],
    )
    async def test_selected_client_encoding_policy_is_preserved(
        self, client_source: str, client_encoding: str, request_encoding: str | None, expected: str
    ) -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, text="ok")

        async with httpx.AsyncClient(
            headers={"Accept-Encoding": client_encoding}, transport=httpx.MockTransport(respond)
        ) as client:

            async def provider(info: HttpRequestInfo) -> httpx.AsyncClient:
                return client

            async with DefaultHttpRequestHandler(
                client=client if client_source == "caller" else None,
                client_provider=provider if client_source == "provider" else None,
            ) as handler:
                result = await handler.send(
                    HttpRequestInfo(
                        method="GET",
                        url="https://api.example.test/items",
                        headers={"Accept-Encoding": request_encoding} if request_encoding is not None else {},
                    )
                )
            assert result.body == "ok"
            assert requests[0].headers["Accept-Encoding"] == expected
            assert client.headers["Accept-Encoding"] == client_encoding
            assert not client.is_closed

    @pytest.mark.parametrize("encoding", ["identity", "gzip", "gzip, gzip"])
    async def test_response_body_above_default_limit_is_rejected(self, encoding: str) -> None:
        body = b"a" * (10 * 1024 * 1024 + 1)
        for _ in range(encoding.count("gzip")):
            body = gzip.compress(body)

        stream = _ResponseStream([body])
        response = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
            async with DefaultHttpRequestHandler(client=client) as handler:
                with pytest.raises(httpx.StreamError, match="response body.*limit"):
                    await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
            assert stream.closed
            assert not client.is_closed

    @pytest.mark.parametrize("encoding", ["identity", "gzip", "gzip, gzip", "deflate", "raw-deflate"])
    @pytest.mark.parametrize("size", [127, 128, 129])
    async def test_configured_limit_counts_decoded_bytes(self, encoding: str, size: int) -> None:
        body = b"a" * size
        for _ in range(encoding.count("gzip")):
            body = gzip.compress(body)
        if encoding == "deflate":
            body = zlib.compress(body)
        elif encoding == "raw-deflate":
            compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
            body = compressor.compress(body) + compressor.flush()
        stream = _ResponseStream([body[index : index + 1] for index in range(len(body))])
        response = httpx.Response(200, headers={"Content-Encoding": encoding.replace("raw-", "")}, stream=stream)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
            async with DefaultHttpRequestHandler(client=client, max_response_body_bytes=128) as handler:
                if size > 128:
                    with pytest.raises(httpx.StreamError, match="response body.*limit"):
                        await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
                else:
                    result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
                    assert result.body == "a" * size
            assert stream.closed

    async def test_wire_limit_stops_before_next_chunk(self) -> None:
        stream = _ResponseStream([b"a" * 129, b"unused"])
        response = httpx.Response(200, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=128) as handler,
        ):
            with pytest.raises(httpx.StreamError, match="response body.*limit"):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert stream.reads == 1
        assert stream.closed

    async def test_intermediate_decoding_stage_is_limited(self) -> None:
        body = gzip.compress(gzip.compress(b"a" * 64, compresslevel=0))
        stream = _ResponseStream([body])
        response = httpx.Response(200, headers={"Content-Encoding": "gzip, gzip"}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=64) as handler,
        ):
            with pytest.raises(httpx.StreamError, match="response body.*limit"):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert stream.closed

    @pytest.mark.parametrize("intermediate_status", [307, 401])
    async def test_intermediate_response_is_limited_before_next_request(self, intermediate_status: int) -> None:
        requests: list[httpx.Request] = []
        stream = _ResponseStream([gzip.compress(b"a" * 129)])

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) > 1:
                return httpx.Response(200, text="ok")
            return httpx.Response(
                intermediate_status,
                headers={
                    "Content-Encoding": "gzip",
                    "Location": "/next",
                    "WWW-Authenticate": 'Digest realm="test", nonce="test", qop="auth"',
                },
                stream=stream,
            )

        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(respond),
                follow_redirects=True,
                auth=httpx.DigestAuth("user", "pass"),
            ) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=128) as handler,
        ):
            with pytest.raises(httpx.StreamError, match="response body.*limit"):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert len(requests) == 1
        assert stream.closed

    async def test_authentication_retry_retains_decoded_response(self) -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                401 if len(requests) == 1 else 200,
                headers={
                    "Content-Encoding": "gzip",
                    "WWW-Authenticate": 'Digest realm="test", nonce="test", qop="auth"',
                    "Content-Type": "text/plain; charset=iso-8859-1",
                },
                stream=_ResponseStream([gzip.compress(b"\xe9")]),
            )

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(respond), auth=httpx.DigestAuth("user", "pass")) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=128) as handler,
        ):
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert len(requests) == 2
        assert requests[1].headers["Authorization"].startswith("Digest ")
        assert result.status_code == 200
        assert result.body == "\u00e9"
        assert result.headers["content-encoding"] == ["gzip"]

    async def test_redirect_limit_and_cross_host_headers_are_preserved(self) -> None:
        requests: list[httpx.Request] = []
        streams: list[_ResponseStream] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            stream = _ResponseStream([gzip.compress(b"ok")])
            streams.append(stream)
            return httpx.Response(
                307,
                headers={"Content-Encoding": "gzip", "Location": "https://other.example.test/next"},
                stream=stream,
            )

        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(respond),
                follow_redirects=True,
                max_redirects=1,
                auth=httpx.BasicAuth("user", "pass"),
            ) as client,
            DefaultHttpRequestHandler(client=client) as handler,
        ):
            with pytest.raises(httpx.TooManyRedirects):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert len(requests) == 2
        assert "Authorization" in requests[0].headers
        assert "Authorization" not in requests[1].headers
        assert all(stream.closed for stream in streams)

    async def test_cancellation_closes_pending_response(self) -> None:
        started = asyncio.Event()

        class PendingStream(_ResponseStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                started.set()
                await asyncio.Event().wait()
                yield b"unused"

        stream = PendingStream([])
        response = httpx.Response(200, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client) as handler,
        ):
            task = asyncio.create_task(
                handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
            )
            await started.wait()
            assert task.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await task
            assert stream.closed
            assert not client.is_closed

    @pytest.mark.parametrize(
        ("method", "status"),
        [
            ("HEAD", 200),
            ("GET", 100),
            ("GET", 101),
            ("GET", 199),
            ("GET", 204),
            ("GET", 205),
            ("GET", 304),
            ("CONNECT", 200),
            ("CONNECT", 299),
        ],
    )
    async def test_empty_bodyless_response_does_not_require_encoded_body(self, method: str, status: int) -> None:
        stream = _ResponseStream([])
        response = httpx.Response(status, headers={"Content-Encoding": "gzip"}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client) as handler,
        ):
            result = await handler.send(HttpRequestInfo(method=method, url="https://api.example.test/items"))
        assert result.body == ""
        assert stream.closed

    @pytest.mark.parametrize("encoding", ["gzip", "deflate"])
    @pytest.mark.parametrize(("method", "status"), [("GET", 200), ("CONNECT", 300)])
    async def test_empty_encoded_response_with_body_is_rejected(self, encoding: str, method: str, status: int) -> None:
        stream = _ResponseStream([])
        response = httpx.Response(status, headers={"Content-Encoding": encoding}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client) as handler,
        ):
            with pytest.raises(httpx.DecodingError, match="Incomplete"):
                await handler.send(HttpRequestInfo(method=method, url="https://api.example.test/items"))
        assert stream.closed

    @pytest.mark.parametrize("chunk_size", [1, 166])
    async def test_raw_deflate_with_wrapped_header_prefix_is_decoded(self, chunk_size: int) -> None:
        body = bytes.fromhex("789c0063ff") + b"a" * 156 + bytes.fromhex("010000ffff")
        stream = _ResponseStream([body[index : index + chunk_size] for index in range(0, len(body), chunk_size)])
        response = httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=256) as handler,
        ):
            result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert result.body == "a" * 156
        assert stream.closed

    @pytest.mark.parametrize("encoding", ["gzip, deflate", "deflate, gzip", "deflate, deflate"])
    @pytest.mark.parametrize("size", [128, 129])
    async def test_mixed_encoding_finalization_preserves_limit(self, encoding: str, size: int) -> None:
        body = b"a" * size
        for stage in encoding.split(", "):
            body = gzip.compress(body) if stage == "gzip" else zlib.compress(body)
        stream = _ResponseStream([body[index : index + 1] for index in range(len(body))])
        response = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client, max_response_body_bytes=128) as handler,
        ):
            if size > 128:
                with pytest.raises(httpx.StreamError, match="response body.*limit"):
                    await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
            else:
                result = await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
                assert result.body == "a" * size
        assert stream.closed

    @pytest.mark.parametrize(
        ("encoding", "body"),
        [
            pytest.param("br", b"body", id="unsupported"),
            pytest.param("gzip", b"invalid", id="invalid-gzip"),
            pytest.param("gzip", gzip.compress(b"body", mtime=0)[:-1], id="incomplete-gzip"),
            pytest.param("deflate", zlib.compress(b"body")[:-1], id="incomplete-deflate"),
            pytest.param("gzip", gzip.compress(b"body", mtime=0) + b"extra", id="trailing-gzip-data"),
            pytest.param("gzip, gzip, gzip, gzip, gzip", b"body", id="excessive-encoding-stages"),
        ],
    )
    async def test_invalid_content_encoding_closes_response(self, encoding: str, body: bytes) -> None:
        stream = _ResponseStream([body])
        response = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client,
            DefaultHttpRequestHandler(client=client) as handler,
        ):
            with pytest.raises(httpx.DecodingError):
                await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/items"))
        assert stream.closed

    @pytest.mark.parametrize("limit", [0, -1, True, 1.5, None])
    def test_invalid_response_body_limit_is_rejected(self, limit: Any) -> None:
        with pytest.raises(ValueError, match="positive integer"):
            DefaultHttpRequestHandler(max_response_body_bytes=limit)


class TestAsyncContextManager:
    @pytest.mark.asyncio
    async def test_context_manager_closes_owned_client(self) -> None:
        async with DefaultHttpRequestHandler() as handler:
            owned = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="ok")))
            handler._owned_client = owned
        assert owned.is_closed


class TestRawQueryPreservation:
    """The URL's query must reach the wire byte-for-byte.

    Routing it through ``httpx.QueryParams`` -- via ``params=`` or the client's own
    params merge -- decodes and re-encodes it, which rewrites ``%20`` as ``+``, expands
    a bare flag into ``key=`` and reorders interleaved duplicates. Any of those can
    invalidate a presigned URL or change how the server reads the request.
    """

    @pytest.mark.asyncio
    async def test_url_query_is_sent_verbatim(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    # percent-encoded space, a bare flag, and duplicates interleaved
                    # around another key
                    url="https://api.example.test/s?term=a%20b&download&x=1&y=2&x=3",
                )
            )
        finally:
            await handler.aclose()

        assert captured["req"].url.raw_path == b"/s?term=a%20b&download&x=1&y=2&x=3"

    @pytest.mark.asyncio
    async def test_url_query_is_verbatim_even_when_client_params_are_set(self) -> None:
        """A client params merge drops the URL query outright, so it must be bypassed."""
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        client = httpx.AsyncClient(
            params={"api-version": "2024-01-01"},
            transport=httpx.MockTransport(respond),
        )
        handler = DefaultHttpRequestHandler(client=client)
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/s?term=a%20b&download&x=1&y=2&x=3",
                )
            )
        finally:
            await handler.aclose()
            await client.aclose()

        # The URL's bytes are untouched and the client default is appended after them.
        assert captured["req"].url.raw_path == (b"/s?term=a%20b&download&x=1&y=2&x=3&api-version=2024-01-01")

    @pytest.mark.asyncio
    async def test_appended_parameters_encode_space_as_percent20(self) -> None:
        """Appended values are encoded the same way a preserved URL query is."""
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/s",
                    query_parameters={"q": "a b", "sym": "a&b=c"},
                )
            )
        finally:
            await handler.aclose()

        assert captured["req"].url.raw_path == b"/s?q=a%20b&sym=a%26b%3Dc"

    @pytest.mark.asyncio
    async def test_client_param_applies_only_when_key_absent_from_both_sources(self) -> None:
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        client = httpx.AsyncClient(
            params={"in-url": "dropped", "in-explicit": "dropped", "unique": "kept"},
            transport=httpx.MockTransport(respond),
        )
        handler = DefaultHttpRequestHandler(client=client)
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/s?in-url=fromurl",
                    query_parameters={"in-explicit": "fromexplicit"},
                )
            )
        finally:
            await handler.aclose()
            await client.aclose()

        assert captured["req"].url.raw_path == (b"/s?in-url=fromurl&in-explicit=fromexplicit&unique=kept")

    @pytest.mark.parametrize("client_source", ["caller", "provider", "provider_none"])
    async def test_client_headers_cookies_auth_and_timeout_survive(self, client_source: str) -> None:
        """Building through the client keeps its configuration, params merge bypassed."""
        requests: list[httpx.Request] = []
        provider_urls: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, text="ok", headers={"Set-Cookie": "response=retained; Path=/; Secure"})

        auth = httpx.BasicAuth("user", "pass")
        client = httpx.AsyncClient(
            params={"api-version": "2024-01-01", "keep": "client", "extra": "client"},
            headers={"X-Client-Header": "client-value"},
            cookies={"session": "cookie-value"},
            auth=auth,
            timeout=17.0,
            follow_redirects=True,
            transport=httpx.MockTransport(respond),
        )

        async def provider(info: HttpRequestInfo) -> httpx.AsyncClient | None:
            provider_urls.append(info.url)
            return client if client_source == "provider" else None

        handler = DefaultHttpRequestHandler(
            client=client if client_source != "provider" else None,
            client_provider=provider if client_source != "caller" else None,
        )
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/items/../s?keep=me",
                    query_parameters={"extra": "a b"},
                    timeout_ms=4500,
                )
            )
            await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/s"))
            await handler.aclose()
            assert not client.is_closed
            assert handler._owned_client is None
            assert client.cookies["session"] == "cookie-value"
            assert client.cookies["response"] == "retained"
            assert client.auth is auth
            assert client.timeout == httpx.Timeout(17.0)
            assert client.follow_redirects
            assert set(requests[1].headers["Cookie"].split("; ")) == {
                "session=cookie-value",
                "response=retained",
            }
        finally:
            await handler.aclose()
            await client.aclose()

        request = requests[0]
        assert request.headers["X-Client-Header"] == "client-value"
        assert request.headers["Cookie"] == "session=cookie-value"
        assert request.headers["Authorization"].startswith("Basic ")
        assert request.extensions["timeout"] == {
            "connect": 4.5,
            "read": 4.5,
            "write": 4.5,
            "pool": 4.5,
        }
        assert request.url.raw_path == b"/s?keep=me&extra=a%20b&api-version=2024-01-01"
        assert provider_urls == (
            []
            if client_source == "caller"
            else ["https://api.example.test/s?keep=me&extra=a%20b", "https://api.example.test/s"]
        )

    @pytest.mark.asyncio
    async def test_non_ascii_url_query_is_percent_encoded_not_rejected(self) -> None:
        """Composing raw bytes must still escape what cannot go on the wire.

        A caller can hand us a URL whose query holds literal non-ASCII text, which has
        no byte representation in a request target. Only those characters are escaped;
        an already-valid query stays byte-identical.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/s?q=café&keep=%20"))
        finally:
            await handler.aclose()

        assert captured["req"].url.raw_path == b"/s?q=caf%C3%A9&keep=%20"

    @pytest.mark.asyncio
    async def test_presigned_style_query_survives_untouched(self) -> None:
        """A signature-bearing query reaches the server byte-identical.

        Verified against a real Azure Blob SAS URL: base64 and ``%3A`` happen to
        round-trip through ``QueryParams`` unchanged, so this shape was already intact
        before the handler stopped re-encoding. It is pinned because a scheme that signs
        a value holding an encoded space is not so lucky -- see
        ``test_encoded_space_in_a_signed_value_is_not_rewritten``.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        signed = b"sig=abc%2Bdef%3D&se=2026-01-01T00%3A00%3A00Z&sp=r&sv=2024-11-04"
        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/blob?" + signed.decode()))
        finally:
            await handler.aclose()

        assert captured["req"].url.raw_path == b"/blob?" + signed

    @pytest.mark.asyncio
    async def test_appended_values_cannot_inject_additional_pairs(self) -> None:
        """Only the caller's own URL query is verbatim; everything appended is escaped.

        A value or key carrying ``&`` or ``=`` must not become a separate query
        parameter, for ``query_parameters`` or for client-level defaults.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        client = httpx.AsyncClient(
            params={"cd": "x&role=admin"},
            transport=httpx.MockTransport(respond),
        )
        handler = DefaultHttpRequestHandler(client=client)
        try:
            await handler.send(
                HttpRequestInfo(
                    method="GET",
                    url="https://api.example.test/s?a=1",
                    query_parameters={"q": "v&role=admin", "k&evil": "1"},
                )
            )
        finally:
            await handler.aclose()
            await client.aclose()

        assert captured["req"].url.raw_path == (b"/s?a=1&q=v%26role%3Dadmin&k%26evil=1&cd=x%26role%3Dadmin")

    @pytest.mark.asyncio
    async def test_encoded_space_in_a_signed_value_is_not_rewritten(self) -> None:
        """An encoded space in a query value must not become ``+``.

        This is the transformation that actually breaks a signature. Measured against
        httpx 0.28.1, routing the query through ``QueryParams`` rewrote
        ``filename%3D%22a%20b.txt%22`` as ``filename%3D%22a+b.txt%22``, which changes
        the bytes any scheme signing that parameter computed its HMAC over.
        """
        captured: dict[str, httpx.Request] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="ok")

        signed = b"response-content-disposition=attachment%3B%20filename%3D%22a%20b.txt%22"
        handler = _make_handler(httpx.MockTransport(respond))
        try:
            await handler.send(HttpRequestInfo(method="GET", url="https://api.example.test/o?" + signed.decode()))
        finally:
            await handler.aclose()

        assert captured["req"].url.raw_path == b"/o?" + signed
