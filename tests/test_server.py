import asyncio
import io
import re
import socket
import sys

import aiohttp
import pytest
import pytest_socket
from aiohttp import ServerDisconnectedError, web
from aiohttp.test_utils import TestServer as AiohttpTestServer
from multidict import CIMultiDict

import aresponses as aresponses_mod

# example test in readme.md
from aresponses.errors import (
    NoRouteFoundError,
    UnmatchedRequestError,
    UnorderedRouteCallError,
    UnusedRouteError,
)


@pytest.mark.asyncio
async def test_foo(aresponses):
    # text as response (defaults to status 200 response)
    aresponses.add("foo.com", "/", "get", "hi there!!")

    # custom status code response
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="error", status=500))

    # JSON response
    aresponses.add("foo.com", "/", "get", {"status": "ok"})

    # custom handler response
    def my_handler(request):
        return aresponses.Response(status=200, text=str(request.url))

    aresponses.add("foo.com", "/", "get", my_handler)

    url = "http://foo.com"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            text = await response.text()
            assert text == "hi there!!"

        async with session.get(url) as response:
            text = await response.text()
            assert text == "error"
            assert response.status == 500

        async with session.get(url) as response:
            text = await response.text()
            assert text == '{"status": "ok"}'

        async with session.get(url) as response:
            text = await response.text()
            assert text == "http://foo.com/"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_fixture(aresponses):
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="hi"))

    url = "http://foo.com"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "hi"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_body_match(aresponses):
    aresponses.add(
        "foo.com",
        "/",
        "get",
        aresponses.Response(text="hi"),
        body_pattern=re.compile(r".*?apple.*"),
    )

    url = "http://foo.com"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, data={"fruit": "pineapple"}) as response:
            text = await response.text()
            assert text == "hi"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_https(aresponses):
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="hi"))

    url = "https://foo.com"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "hi"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("header_factory", [list, CIMultiDict])
@pytest.mark.parametrize("header_name", ["X-Value", "x-value"])
async def test_repeated_request_headers(
    aresponses, scheme, header_factory, header_name
):
    def handler(request):
        return web.json_response(
            {
                "values": request.headers.getall("X-Value"),
                "ssl": request.headers.getall("AResponsesIsSSL"),
            }
        )

    aresponses.add("foo.com", "/", "get", handler)
    headers = header_factory(
        [
            (header_name, "first"),
            (header_name, "second"),
            ("AResponsesIsSSL", "caller"),
            ("aresponsesisssl", "other"),
        ]
    )
    original_headers = (
        list(headers.items()) if hasattr(headers, "items") else headers[:]
    )

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{scheme}://foo.com", headers=headers) as response:
            assert await response.json() == {
                "values": ["first", "second"],
                "ssl": ["1" if scheme == "https" else ""],
            }

    actual_headers = list(headers.items()) if hasattr(headers, "items") else headers
    assert actual_headers == original_headers
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
@pytest.mark.parametrize("header_factory", [list, CIMultiDict])
@pytest.mark.parametrize("header_name", ["X-Value", "x-value"])
async def test_passthrough_repeated_request_headers(
    aresponses, header_factory, header_name
):
    async def handler(request):
        return web.json_response(
            {
                "values": request.headers.getall("X-Value"),
                "ssl": request.headers.getall("AResponsesIsSSL", []),
                "body": await request.text(),
            }
        )

    app = web.Application()
    app.router.add_post("/", handler)
    async with AiohttpTestServer(app) as server:
        aresponses.add(response=aresponses.passthrough)
        headers = header_factory([(header_name, "first"), (header_name, "second")])
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                server.make_url("/"), headers=headers, data="body"
            ) as response,
        ):
            assert await response.json() == {
                "values": ["first", "second"],
                "ssl": [],
                "body": "body",
            }

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_context_manager():
    async with aresponses_mod.ResponsesMockServer() as arsps:
        arsps.add("foo.com", "/", "get", aresponses_mod.Response(text="hi"))

        url = "http://foo.com"
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                text = await response.text()
        assert text == "hi"

    arsps.assert_plan_strictly_followed()


@pytest.mark.asyncio
@pytest.mark.usefixtures("home_assistant_socket_guard")
async def test_works_while_sockets_are_blocked():
    async with aresponses_mod.ResponsesMockServer() as arsps:
        arsps.add("foo.com", "/", "post", "hi", repeat=2)
        async with aiohttp.ClientSession() as session:
            for _ in range(2):
                async with session.post("http://foo.com", data="x") as response:
                    assert await response.text() == "hi"

    # still blocked for everything else; any blocked attempt above warns, and
    # warnings are errors here
    with (
        pytest.warns(UserWarning, match="tried to use socket"),
        pytest.raises(pytest_socket.SocketBlockedError, match="tried to use socket"),
    ):
        socket.socket(socket.AF_INET)


@pytest.mark.asyncio
async def test_large_upload(aresponses):
    async def size(request):
        return aresponses.Response(text=str(len(await request.read())))

    aresponses.add("foo.com", "/", "post", size)
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "http://foo.com", data=io.BytesIO(b"x" * 5 * 2**20)
        ) as response:
            assert await response.text() == str(5 * 2**20)


@pytest.mark.asyncio
async def test_bad_redirect(aresponses):
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="hi", status=301))
    url = "http://foo.com"
    async with aiohttp.ClientSession() as session:
        response = await session.get(url)
        await response.text()

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_regex(aresponses):
    aresponses.add(
        aresponses.ANY, aresponses.ANY, aresponses.ANY, aresponses.Response(text="hi")
    )
    aresponses.add(
        aresponses.ANY,
        aresponses.ANY,
        aresponses.ANY,
        aresponses.Response(text="there"),
    )

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com") as response:
            text = await response.text()
            assert text == "hi"

        async with session.get("http://bar.com") as response:
            text = await response.text()
            assert text == "there"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_callable(aresponses):
    def handler(request):
        return aresponses.Response(body=request.host)

    aresponses.add(aresponses.ANY, aresponses.ANY, aresponses.ANY, handler)
    aresponses.add(aresponses.ANY, aresponses.ANY, aresponses.ANY, handler)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com") as response:
            text = await response.text()
            assert text == "foo.com"

        async with session.get("http://bar.com") as response:
            text = await response.text()
            assert text == "bar.com"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_raw_response(aresponses):
    raw_response = b"""HTTP/1.1 200 OK\r
Date: Tue, 26 Dec 2017 05:47:50 GMT\r
\r
<html><body><h1>It works!</h1></body></html>
"""
    aresponses.add(
        aresponses.ANY,
        aresponses.ANY,
        aresponses.ANY,
        aresponses.RawResponse(raw_response),
    )

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com") as response:
            text = await response.text()
            assert "It works!" in text

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_querystring(aresponses):
    aresponses.add("foo.com", "/path", "get", aresponses.Response(text="hi"))

    url = "http://foo.com/path?reply=42"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "hi"

    aresponses.add(
        "foo.com",
        "/path2?reply=42",
        "get",
        aresponses.Response(text="hi"),
        match_querystring=True,
    )

    url = "http://foo.com/path2?reply=42"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "hi"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_querystring_not_match(aresponses):
    aresponses.add(
        "foo.com",
        "/path",
        "get",
        aresponses.Response(text="hi"),
        match_querystring=True,
    )
    aresponses.add(
        "foo.com",
        aresponses.ANY,
        "get",
        aresponses.Response(text="miss"),
        match_querystring=True,
    )
    aresponses.add(
        "foo.com",
        aresponses.ANY,
        "get",
        aresponses.Response(text="miss"),
        match_querystring=True,
    )

    url = "http://foo.com/path"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "hi"

    url = "http://foo.com/path?reply=42"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "miss"

    url = "http://foo.com/path?reply=43"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        text = await response.text()
    assert text == "miss"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough(aresponses):
    """Makes a real https request."""
    aresponses.add("example.com", "/", "get", aresponses.passthrough)

    async with aiohttp.ClientSession() as session:
        async with session.get("https://example.com/") as response:
            text = await response.text()
    assert response.status == 200
    assert "Example Domain" in text

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_failure_not_called(aresponses):
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="hi"))
    with pytest.raises(UnusedRouteError, match="Unused Route"):
        aresponses.assert_no_unused_routes()

    with pytest.raises(UnusedRouteError, match="Unused Route"):
        aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_failure_no_match(aresponses, caplog):
    aresponses.add("gogle.com", "/api", "get", "hi")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(
            UnmatchedRequestError, match=r"no route matched GET google\.com/api\?q=1"
        ) as exc_info:
            await session.get("http://google.com/api?q=1")

    # still the error unmatched requests have always caused
    assert isinstance(exc_info.value, ServerDisconnectedError)
    assert "host_pattern=gogle.com" in str(exc_info.value)
    assert "no route matched GET google.com/api?q=1" in caplog.text
    assert aresponses.history[0].route is None

    with pytest.raises(NoRouteFoundError, match=r"GET google\.com/api\?q=1"):
        aresponses.assert_all_requests_matched()

    with pytest.raises(UnusedRouteError, match=r"gogle\.com"):
        aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_unmatched_body_is_shown_truncated(aresponses):
    aresponses.add("foo.com", "/", "post", "hi", body_pattern="expected")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(UnmatchedRequestError, match=r"Received body: 'actual'$"):
            await session.post("http://foo.com/", data="actual")

        with pytest.raises(
            UnmatchedRequestError,
            match=r"Received body: 'x{200}'\.\.\. \(5,000 bytes total\)$",
        ):
            await session.post("http://foo.com/", data="x" * 5000)

        # the body isn't why this one didn't match
        with pytest.raises(UnmatchedRequestError, match="no route") as exc_info:
            await session.post("http://foo.com/nope", data="actual")
        assert "Received body" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_unmatched_request_does_not_break_later_requests(aresponses):
    aresponses.add("foo.com", "/", "get", "hi", repeat=2)
    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/") as response:
            assert await response.text() == "hi"
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://foo.com/nope")
        async with session.get("http://foo.com/") as response:
            assert await response.text() == "hi"

    with pytest.raises(NoRouteFoundError, match="nope"):
        aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_failure_bad_ordering(aresponses):
    aresponses.add("foo.com", "/a", "get", aresponses.Response(text="hi"))
    aresponses.add("foo.com", "/b", "get", aresponses.Response(text="hi"))

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/b") as response:
            await response.text()
        async with session.get("http://foo.com/a") as response:
            await response.text()

    aresponses.assert_all_requests_matched()
    aresponses.assert_no_unused_routes()
    with pytest.raises(UnorderedRouteCallError, match="out of order"):
        aresponses.assert_called_in_order()

    with pytest.raises(UnorderedRouteCallError, match="out of order"):
        aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_failure_not_called_enough_times(aresponses):
    aresponses.add("foo.com", "/", "get", aresponses.Response(text="hi"), repeat=2)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/") as response:
            await response.text()

    with pytest.raises(UnusedRouteError, match="Unused Route"):
        aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_history(aresponses):
    aresponses.add(response=aresponses.Response(text="hi"), repeat=2)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/b") as response:
            await response.text()
        async with session.get("http://bar.com/a") as response:
            await response.text()

    assert len(aresponses.history) == 2
    assert aresponses.history[0].request.host == "foo.com"
    assert aresponses.history[1].request.host == "bar.com"
    assert "Route(" in repr(aresponses.history[0].route)
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_history_post(aresponses):
    """Ensure the request contents exist in the history"""
    aresponses.add(method_pattern="POST", response={"some": "response"})

    async with (
        aiohttp.ClientSession() as session,
        session.post("http://bar.com/zzz", json={"greeting": "hello"}) as response,
    ):
        response_data = await response.json()
        assert response_data == {"some": "response"}

    assert len(aresponses.history) == 1
    assert aresponses.history[0].request.host == "bar.com"
    request_data = await aresponses.history[0].request.json()
    assert request_data == {"greeting": "hello"}
    assert "Route(" in repr(aresponses.history[0].route)
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_history_post_binary(aresponses):
    """
    Ensure the request contents exist in the history

    ...and that it can handle binary requests
    """
    binary_not_utf = b"o\xad<|6\xd2a\x116\x17\xdb\x98-60:"
    aresponses.add(method_pattern="POST", response={"some": "response"})

    async with aiohttp.ClientSession() as session:
        async with session.post("http://bar.com/zzz", data=binary_not_utf) as response:
            response_data = await response.json()
            assert response_data == {"some": "response"}

    assert len(aresponses.history) == 1
    assert aresponses.history[0].request.host == "bar.com"
    request_data = await aresponses.history[0].request.read()
    assert request_data == binary_not_utf


@pytest.fixture
def _short_recursion_limit():
    # The default is 1000, but it takes time (seconds); 100 is much faster.
    old_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(100)
    yield
    sys.setrecursionlimit(old_limit)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_short_recursion_limit")
async def test_not_exceeding_recursion_limit():
    loop = asyncio.get_running_loop()
    for _ in range(sys.getrecursionlimit()):
        async with aresponses_mod.ResponsesMockServer(loop=loop) as arsps:
            arsps.add("fake-host", "/", "get", "hello")
            async with aiohttp.ClientSession() as session:
                async with session.get("http://fake-host"):
                    pass


@pytest.mark.asyncio
async def test_callable_may_return_shorthand(aresponses):
    async def handler(request):
        return {"path": request.path}

    aresponses.add("foo.com", response=handler)

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/a") as response:
            assert await response.json() == {"path": "/a"}

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough_preserves_response(aresponses):
    async def handler(request):
        return web.Response(
            status=201,
            reason="Made It",
            text="created",
            headers=CIMultiDict([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]),
        )

    app = web.Application()
    app.router.add_put("/", handler)
    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough(repeat=1)
        async with aiohttp.ClientSession() as session:
            async with session.put(server.make_url("/"), data="x") as response:
                assert response.status == 201
                assert response.reason == "Made It"
                assert response.headers.getall("Set-Cookie") == ["a=1", "b=2"]
                assert await response.text() == "created"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_infinite_route_is_used_once_called(aresponses):
    aresponses.add("foo.com", response="hi", repeat=aresponses.INFINITY)
    with pytest.raises(UnusedRouteError, match=r"foo\.com"):
        aresponses.assert_plan_strictly_followed()
    aresponses.assert_no_unused_routes(ignore_infinite_repeats=True)

    async with aiohttp.ClientSession() as session:
        for _ in range(3):
            async with session.get("http://foo.com") as response:
                assert await response.text() == "hi"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_body_pattern_with_binary_body(aresponses):
    aresponses.add("foo.com", body_pattern=re.compile("apple"), response="hi")
    aresponses.add("foo.com", response="fallback")

    async with aiohttp.ClientSession() as session:
        async with session.post("http://foo.com", data=b"\xff\xfe") as response:
            assert await response.text() == "fallback"
        async with session.post("http://foo.com", data=b"\xffapple") as response:
            assert await response.text() == "hi"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.0.0.1:8080", True),
        ("localhost:8080", True),
        ("[::1]:8080", True),
        ("127.0.0.10:80", True),
        ("127.0.0.1.foo.com", False),
        ("foo.com", False),
    ],
)
def test_localhost_pattern(host, expected):
    pattern = aresponses_mod.ResponsesMockServer.LOCALHOST
    assert bool(pattern.search(host)) is expected


@pytest.mark.asyncio
async def test_handler_exception_is_raised_in_client(aresponses, caplog):
    def broken_mock(request):
        raise ValueError("typo in my mock")

    aresponses.add("foo.com", response=broken_mock)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="typo in my mock") as exc_info:
            await session.get("http://foo.com")

    assert any(entry.name == "broken_mock" for entry in exc_info.traceback)
    assert "typo in my mock" in caplog.text
    assert aresponses.history[0].route is not None
    assert aresponses.history[0].response is None
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_unsupported_response_type_is_raised_in_client(aresponses):
    aresponses.add("foo.com", response=lambda request: 42)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(TypeError, match="unsupported response type"):
            await session.get("http://foo.com")


@pytest.mark.asyncio
async def test_simulate_connection_error(aresponses):
    def refuse(request):
        raise aiohttp.ClientConnectionError("connection refused")

    aresponses.add("foo.com", response=refuse)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError, match="connection refused"):
            await session.get("http://foo.com")

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_simulate_dropped_connection(aresponses):
    # newer aiohttp retries idempotent requests once after a dropped connection
    aresponses.add(
        "foo.com", response=aresponses.RawResponse(b""), repeat=aresponses.INFINITY
    )

    async with aiohttp.ClientSession() as session:
        with pytest.raises(ServerDisconnectedError, match="Server disconnected"):
            await session.get("http://foo.com")

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough_to_unreachable_host_raises_real_error(
    aresponses, unused_tcp_port
):
    aresponses.add_local_passthrough()
    url = f"http://127.0.0.1:{unused_tcp_port}/"

    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectorError, match="Cannot connect"):
            await session.get(url)


@pytest.mark.asyncio
async def test_real_app_error_passes_through_as_500(aresponses):
    async def crash(request):
        raise ValueError("real service bug")

    app = web.Application()
    app.router.add_get("/", crash)
    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough(repeat=1)
        async with aiohttp.ClientSession() as session:
            async with session.get(server.make_url("/")) as response:
                assert response.status == 500

    aresponses.assert_plan_strictly_followed()
