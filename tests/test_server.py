import asyncio
import io
import math
import re
import socket
import sys

import aiohttp
import pytest
import pytest_socket
from aiohttp import ServerDisconnectedError, web
from aiohttp.test_utils import TestServer as AiohttpTestServer
from multidict import CIMultiDict
from yarl import URL

import aresponses as aresponses_mod

# example test in readme.md
from aresponses.errors import (
    NoRouteFoundError,
    UnmatchedRequestError,
    UnorderedRouteCallError,
    UnusedRouteError,
)
from aresponses.utils import ANY, _text_matches_pattern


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
                "ssl_header": request.headers.getall("AResponsesIsSSL", []),
                "scheme": request.scheme,
                "url": str(request.url),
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
                "ssl_header": [],
                "scheme": scheme,
                "url": f"{scheme}://foo.com/",
            }

    actual_headers = list(headers.items()) if hasattr(headers, "items") else headers
    assert actual_headers == original_headers
    assert aresponses.history[0].request.scheme == scheme
    assert "AResponsesIsSSL" not in aresponses.history[0].request.headers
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
    assert len(aresponses.history) == 1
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


@pytest.mark.asyncio
async def test_unmatched_idempotent_request_is_not_retried(aresponses):
    aresponses.add("foo.com", "/", "get", "hi")
    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/") as response:
            assert await response.text() == "hi"
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://foo.com/nope")
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.head("http://foo.com/nope-head")

    assert len(aresponses.history) == 3
    assert len(aresponses._unmatched_requests) == 2


@pytest.mark.asyncio
async def test_handler_oserror_is_not_wrapped_as_client_oserror(aresponses):
    def handler(request):
        raise FileNotFoundError("fixture file missing")

    aresponses.add("foo.com", response=handler)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(FileNotFoundError, match="fixture file missing"):
            await session.get("http://foo.com/")

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_concurrent_requests_with_body_pattern(aresponses):
    aresponses.add("foo.com", "/", "post", "first", body_pattern="aa")
    aresponses.add("foo.com", "/", "post", "second", body_pattern="bb")

    async def slow_body(data: bytes):
        yield data[:1]
        await asyncio.sleep(0.03)
        yield data[1:]

    async with aiohttp.ClientSession() as session:
        r1, r2 = await asyncio.gather(
            session.post("http://foo.com/", data=slow_body(b"aa")),
            session.post("http://foo.com/", data=slow_body(b"bb")),
        )
        assert await r1.text() == "first"
        assert await r2.text() == "second"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_concurrent_same_body_does_not_delete_other_route(aresponses):
    aresponses.add("foo.com", "/", "post", "first", body_pattern="aa")
    aresponses.add("foo.com", "/", "post", "second", body_pattern="bb")

    async def slow_body(data: bytes):
        yield data[:1]
        await asyncio.sleep(0.03)
        yield data[1:]

    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(
            session.post("http://foo.com/", data=slow_body(b"aa")),
            session.post("http://foo.com/", data=slow_body(b"aa")),
            return_exceptions=True,
        )
        ok = [r for r in results if isinstance(r, aiohttp.ClientResponse)]
        errs = [r for r in results if isinstance(r, UnmatchedRequestError)]
        assert len(ok) == 1
        assert await ok[0].text() == "first"
        assert len(errs) == 1

        async with session.post("http://foo.com/", data="bb") as response:
            assert await response.text() == "second"

    aresponses.assert_no_unused_routes()


@pytest.mark.asyncio
async def test_repeated_response_does_not_duplicate_cookies(aresponses):
    resp = aresponses.Response(text="hi", headers={"X-Custom": "1"})
    resp.set_cookie("sid", "123")
    aresponses.add("foo.com", "/", "get", resp, repeat=3)

    async with aiohttp.ClientSession() as session:
        for _ in range(3):
            async with session.get("http://foo.com/") as response:
                assert await response.text() == "hi"
                assert response.headers.getall("Set-Cookie") == ["sid=123; Path=/"]
                assert response.headers.getall("X-Custom") == ["1"]

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough_preserves_redirects_chunked_and_compression(aresponses):
    async def redir(request):
        raise web.HTTPFound("/dest")

    async def dest(request):
        return web.Response(text="destination")

    async def echo(request):
        return web.Response(text=await request.text())

    async def compressed(request):
        r = web.Response(text="hello compressed world " * 20)
        r.enable_compression(web.ContentCoding.gzip)
        return r

    async def set_cookie(request):
        r = web.Response(text=request.headers.get("Cookie", ""))
        r.set_cookie("session", "secret")
        return r

    app = web.Application()
    app.router.add_get("/redir", redir)
    app.router.add_get("/dest", dest)
    app.router.add_post("/echo", echo)
    app.router.add_get("/gz", compressed)
    app.router.add_get("/cookie", set_cookie)

    async def chunked():
        yield b"hello "
        yield b"world"

    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough()
        async with aiohttp.ClientSession() as session:
            async with session.get(
                server.make_url("/redir"), allow_redirects=False
            ) as response:
                assert response.status == 302
                assert response.headers["Location"] == "/dest"

            async with session.get(
                server.make_url("/redir"), allow_redirects=True
            ) as response:
                assert response.status == 200
                assert await response.text() == "destination"
                assert len(response.history) == 1

            async with session.post(
                server.make_url("/echo"), data=chunked()
            ) as response:
                assert response.status == 200
                assert await response.text() == "hello world"

            async with session.get(server.make_url("/gz")) as response:
                assert response.status == 200
                assert await response.text() == "hello compressed world " * 20

        async with aiohttp.ClientSession(auto_decompress=False) as session:
            async with session.get(server.make_url("/gz")) as response:
                raw = await response.read()
                assert response.headers.get("Content-Encoding") == "gzip"
                assert raw[:2] == b"\x1f\x8b"

        # cookies must not leak across independent caller sessions via passthrough
        async with aiohttp.ClientSession() as session1:
            async with session1.get(server.make_url("/cookie")) as response:
                assert await response.text() == ""
        async with aiohttp.ClientSession() as session2:
            async with session2.get(server.make_url("/cookie")) as response:
                assert await response.text() == ""

        # passthrough reuses a single session
        assert aresponses._passthrough_session is not None


@pytest.mark.asyncio
async def test_ipv6_connector_and_ipv6_mock_server():
    async with aresponses_mod.ResponsesMockServer() as arsps:
        arsps.add("foo.com", "/", "get", "v4-server")
        connector = aiohttp.TCPConnector(family=socket.AF_INET6)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get("http://foo.com/") as response:
                assert await response.text() == "v4-server"
        arsps.assert_plan_strictly_followed()

    async with aresponses_mod.ResponsesMockServer(host="::1") as arsps:
        arsps.add("foo.com", "/", "get", "v6-server")
        async with aiohttp.ClientSession() as session:
            async with session.get("http://foo.com/") as response:
                assert await response.text() == "v6-server"
        arsps.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_route_case_insensitivity_and_repeat_validation(aresponses):
    route = aresponses_mod.Route(
        method_pattern="GET", host_pattern="FOO.COM", path_pattern="/"
    )
    returned = aresponses.add(route=route, response="ok")
    assert returned is route

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/", headers={"Host": "FOO.COM"}) as r:
            assert await r.text() == "ok"

    assert route.calls == 1
    aresponses.assert_plan_strictly_followed()

    for bad_repeat in (0, -1, math.nan):
        with pytest.raises(ValueError, match="repeat must be > 0"):
            aresponses.add("foo.com", repeat=bad_repeat)


@pytest.mark.asyncio
async def test_infinite_route_before_finite_route_preserves_ordering(aresponses):
    aresponses.add_local_passthrough()
    aresponses.add("foo.com", "/a", "get", "a")
    aresponses.add("foo.com", "/b", "get", "b")

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/a") as response:
            assert await response.text() == "a"
        async with session.get("http://foo.com/b") as response:
            assert await response.text() == "b"

    aresponses.assert_called_in_order()
    aresponses.assert_no_unused_routes(ignore_infinite_repeats=True)
    aresponses.assert_all_requests_matched()


@pytest.mark.asyncio
async def test_exception_response_shorthand(aresponses):
    aresponses.add(
        "foo.com", "/inst", "get", aiohttp.ClientConnectionError("conn refused")
    )
    aresponses.add("foo.com", "/cls", "get", TimeoutError)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError, match="conn refused"):
            await session.get("http://foo.com/inst")
        with pytest.raises(TimeoutError, match=r"^$"):
            await session.get("http://foo.com/cls")

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_status_and_headers_shorthand(aresponses):
    aresponses.add(
        "foo.com",
        "/json",
        "get",
        {"error": "not found"},
        status=404,
        headers={"X-Reason": "missing"},
    )
    aresponses.add(
        "foo.com",
        "/text",
        "get",
        "created",
        status=201,
        headers={"X-Id": "42"},
    )
    aresponses.add(
        "foo.com",
        "/callable",
        "get",
        lambda req: {"path": req.path},
        status=202,
    )
    aresponses.add(
        "foo.com",
        "/helper",
        "get",
        aresponses.json_response({"ok": True}, status=206),
    )

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/json") as r:
            assert r.status == 404
            assert r.headers["X-Reason"] == "missing"
            assert await r.json() == {"error": "not found"}

        async with session.get("http://foo.com/text") as r:
            assert r.status == 201
            assert r.headers["X-Id"] == "42"
            assert await r.text() == "created"

        async with session.get("http://foo.com/callable") as r:
            assert r.status == 202
            assert await r.json() == {"path": "/callable"}

        async with session.get("http://foo.com/helper") as r:
            assert r.status == 206
            assert await r.json() == {"ok": True}

    aresponses.assert_plan_strictly_followed()

    with pytest.raises(TypeError, match="cannot be combined"):
        aresponses.add("foo.com", response=aresponses.Response(text="x"), status=201)
    with pytest.raises(TypeError, match="cannot be combined"):
        aresponses.add("foo.com", response=ValueError("x"), headers={"A": "1"})


@pytest.mark.asyncio
async def test_querystring_auto_detected_for_string_path(aresponses):
    aresponses.add("foo.com", "/items?page=1", "get", "page1")

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/items?page=1") as response:
            assert await response.text() == "page1"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_headers_pattern_and_match_fn(aresponses):
    aresponses.add(
        "foo.com",
        "/secure",
        "get",
        "authorized",
        headers_pattern={"Authorization": re.compile(r"^Bearer \w+$")},
    )
    aresponses.add(
        "foo.com",
        "/query",
        "get",
        "matched",
        match_fn=lambda req: req.query.get("k") == "v",
    )

    async with aiohttp.ClientSession() as session:
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://foo.com/secure")

        async with session.get(
            "http://foo.com/secure", headers={"authorization": "Bearer tok123"}
        ) as r:
            assert await r.text() == "authorized"

        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://foo.com/query?k=wrong")

        async with session.get("http://foo.com/query?k=v") as r:
            assert await r.text() == "matched"

    aresponses.assert_no_unused_routes()


@pytest.mark.asyncio
async def test_clear_and_strict_mode():
    async with aresponses_mod.ResponsesMockServer(strict=True) as arsps:
        arsps.add("foo.com", "/unused", "get", "nope")
        arsps.clear()
        arsps.add("foo.com", "/used", "get", "yes")
        async with aiohttp.ClientSession() as session:
            async with session.get("http://foo.com/used") as r:
                assert await r.text() == "yes"

    with pytest.raises(UnusedRouteError, match="Unused Route"):
        async with aresponses_mod.ResponsesMockServer(strict=True) as arsps:
            arsps.add("foo.com", "/unused", "get", "nope")

    # strict mode does not mask exceptions already raised inside the block
    async def fail_inside_strict() -> None:
        async with aresponses_mod.ResponsesMockServer(strict=True) as arsps:
            arsps.add("foo.com", "/unused", "get", "nope")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await fail_inside_strict()


@pytest.mark.asyncio
async def test_body_decoded_once_across_multiple_routes(aresponses, monkeypatch):
    decode_calls = 0
    real_decode = aresponses_mod.main._decode

    def counting_decode(request, body):
        nonlocal decode_calls
        decode_calls += 1
        return real_decode(request, body)

    monkeypatch.setattr(aresponses_mod.main, "_decode", counting_decode)

    aresponses.add("foo.com", "/", "post", "1", body_pattern="one")
    aresponses.add("foo.com", "/", "post", "2", body_pattern="two")
    aresponses.add("foo.com", "/", "post", "3", body_pattern="three")

    async with aiohttp.ClientSession() as session:
        async with session.post("http://foo.com/", data="three") as r:
            assert await r.text() == "3"

    assert decode_calls == 1


def test_top_level_exports_and_any_fast_path():
    for name in (
        "ANY",
        "AresponsesAssertionError",
        "NoRouteFoundError",
        "RawResponse",
        "Response",
        "ResponsesMockServer",
        "Route",
        "RoutingLog",
        "UnmatchedRequestError",
        "UnorderedRouteCallError",
        "UnusedRouteError",
        "aresponses",
        "json_response",
    ):
        assert hasattr(aresponses_mod, name)

    assert _text_matches_pattern(ANY, "line1\nline2")


@pytest.mark.asyncio
async def test_runner_defaults():
    async with aresponses_mod.ResponsesMockServer() as arsps:
        assert arsps.runner is not None
        assert arsps.runner._kwargs["debug"] is False
        assert arsps.runner._shutdown_timeout == 1.0
        assert arsps.runner.server is not None
        assert arsps.runner.server._kwargs["debug"] is False
        assert arsps.runner.server._kwargs["access_log"] is None


@pytest.mark.asyncio
async def test_http_exception_responses(aresponses):
    def raise_redirect(request):
        raise web.HTTPFound("/dest")

    aresponses.add(
        "foo.com", "/not-found", "get", web.HTTPNotFound(text="missing"), repeat=2
    )
    aresponses.add("foo.com", "/class", "get", web.HTTPNoContent)
    aresponses.add("foo.com", "/redir", "get", raise_redirect)

    async with aiohttp.ClientSession() as session:
        for _ in range(2):
            async with session.get("http://foo.com/not-found") as r:
                assert r.status == 404
                assert await r.text() == "missing"

        async with session.get("http://foo.com/class") as r:
            assert r.status == 204

        async with session.get("http://foo.com/redir", allow_redirects=False) as r:
            assert r.status == 302
            assert r.headers["Location"] == "/dest"

    aresponses.assert_plan_strictly_followed()

    with pytest.raises(TypeError, match="cannot be combined"):
        aresponses.add("foo.com", response=web.HTTPNotFound(), status=404)
    with pytest.raises(TypeError, match="cannot be combined"):
        aresponses.add("foo.com", response=web.HTTPNotFound, headers={"A": "1"})


@pytest.mark.asyncio
async def test_large_request_body_allowed_by_default(aresponses):
    payload = b"x" * (2 * 1024 * 1024)
    aresponses.add(
        "foo.com",
        "/upload",
        "post",
        lambda req: aresponses.Response(text=str(req.content_length)),
    )

    async with aiohttp.ClientSession() as session:
        async with session.post("http://foo.com/upload", data=io.BytesIO(payload)) as r:
            assert r.status == 200
            assert await r.text() == str(len(payload))

    assert len(await aresponses.history[0].request.read()) == len(payload)
    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough_compressed_request_body(aresponses):
    async def echo(request):
        return web.Response(text=await request.text())

    app = web.Application()
    app.router.add_post("/echo", echo)
    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough(repeat=1)
        async with aiohttp.ClientSession() as session:
            async with session.post(
                server.make_url("/echo"), data="hello compressed", compress="gzip"
            ) as r:
                assert r.status == 200
                assert await r.text() == "hello compressed"

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_reused_response_across_multiple_routes(aresponses):
    shared = aresponses.Response(text="shared", headers={"X-Shared": "1"})
    shared.set_cookie("k", "v")
    aresponses.add("foo.com", "/a", "get", shared)
    aresponses.add("foo.com", "/b", "get", shared)

    async with aiohttp.ClientSession() as session:
        for path in ("/a", "/b"):
            async with session.get(f"http://foo.com{path}") as r:
                assert r.status == 200
                assert await r.text() == "shared"
                assert r.headers.getall("Set-Cookie") == ["k=v; Path=/"]

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_async_match_fn_and_called_once_on_miss(aresponses):
    calls = 0

    async def match_json(request):
        nonlocal calls
        calls += 1
        data = await request.json()
        return data.get("ok") is True

    aresponses.add("foo.com", "/hook", "post", "accepted", match_fn=match_json)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.post("http://foo.com/hook", json={"ok": False})
        assert calls == 1

        async with session.post("http://foo.com/hook", json={"ok": True}) as r:
            assert await r.text() == "accepted"
        assert calls == 2

    aresponses.assert_no_unused_routes()


@pytest.mark.asyncio
async def test_lazy_body_read_does_not_buffer_unrelated_routes(aresponses):
    was_buffered_before_handler: bool | None = None

    async def streaming_handler(request):
        nonlocal was_buffered_before_handler
        was_buffered_before_handler = request._read_bytes is not None
        chunks = [chunk async for chunk in request.content.iter_any()]
        return web.Response(body=b"".join(chunks))

    aresponses.add("foo.com", "/stream", "post", streaming_handler)
    aresponses.add("bar.com", "/other", "post", "other", body_pattern="needle")

    async with aiohttp.ClientSession() as session:
        async with session.post("http://foo.com/stream", data=b"chunked-body") as r:
            assert await r.text() == "chunked-body"

    assert was_buffered_before_handler is False


@pytest.mark.asyncio
async def test_aexit_closes_server_even_if_passthrough_session_close_fails(monkeypatch):
    class BrokenSession:
        async def close(self):
            raise RuntimeError("close boom")

    arsps = aresponses_mod.ResponsesMockServer()
    with pytest.raises(RuntimeError, match="close boom"):
        async with arsps:
            monkeypatch.setattr(arsps, "_passthrough_session", BrokenSession())

    assert arsps.closed is True


@pytest.mark.asyncio
async def test_unused_routes_and_exhausted_route_diagnostics(aresponses):
    aresponses.add("foo.com", "/once", "get", "ok", repeat=1)
    aresponses.add("foo.com", "/unused-1", "get", "1")
    aresponses.add("foo.com", "/unused-2", "get", "2")

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/once") as r:
            assert await r.text() == "ok"

        with pytest.raises(
            UnmatchedRequestError, match="Exhausted routes:"
        ) as exc_info:
            await session.get("http://foo.com/once")
        assert "/once" in str(exc_info.value)
        assert "(used 1x)" in str(exc_info.value)

    with pytest.raises(UnusedRouteError, match=r"Unused Routes \(2\):") as exc_info:
        aresponses.assert_plan_strictly_followed()
    msg = str(exc_info.value)
    assert "/unused-1" in msg
    assert "/unused-2" in msg
    assert "Unmatched request(s) also received:" in msg
    assert "GET foo.com/once" in msg


@pytest.mark.asyncio
async def test_body_pattern_uses_identity_for_any(aresponses, monkeypatch):
    decode_calls = 0
    real_decode = aresponses_mod.main._decode

    def counting_decode(request, body):
        nonlocal decode_calls
        decode_calls += 1
        return real_decode(request, body)

    monkeypatch.setattr(aresponses_mod.main, "_decode", counting_decode)

    aresponses.add("foo.com", "/any", "post", "ok", body_pattern=ANY)
    aresponses.add("foo.com", "/regex", "post", "ok", body_pattern=re.compile(r"\w+"))

    async with aiohttp.ClientSession() as session:
        async with session.post("http://foo.com/any", data="hello") as r:
            assert await r.text() == "ok"
        assert decode_calls == 0

        async with session.post("http://foo.com/regex", data="hello") as r:
            assert await r.text() == "ok"
        assert decode_calls == 1

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_cls"),
    [
        (
            lambda: aiohttp.ClientConnectionError("refused"),
            aiohttp.ClientConnectionError,
        ),
        (lambda: aiohttp.ClientOSError("os err"), aiohttp.ClientOSError),
        (lambda: FileNotFoundError("missing"), FileNotFoundError),
        (lambda: ValueError("bad"), ValueError),
        (lambda: TimeoutError("slow"), TimeoutError),
    ],
)
async def test_error_propagation_preserves_traces_and_middlewares(
    aresponses, exc_factory, expected_cls
):
    trace_excs: list[Exception] = []
    trace_config = aiohttp.TraceConfig()

    async def on_exc(session, ctx, params):
        trace_excs.append(params.exception)

    trace_config.on_request_exception.append(on_exc)

    mw_excs: list[Exception] = []
    supports_mw = "middlewares" in aiohttp.ClientSession.__init__.__code__.co_varnames
    if supports_mw:

        async def record_mw(req, handler):
            try:
                return await handler(req)
            except Exception as exc:
                mw_excs.append(exc)
                raise

        session = aiohttp.ClientSession(
            trace_configs=[trace_config], middlewares=(record_mw,)
        )
    else:
        session = aiohttp.ClientSession(trace_configs=[trace_config])

    aresponses.add("foo.com", "/err", "get", exc_factory())

    async with session:
        with pytest.raises(expected_cls, match=r".+"):
            await session.get("http://foo.com/err")
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://foo.com/unmatched")

    assert [type(e) for e in trace_excs] == [expected_cls, UnmatchedRequestError]
    if supports_mw:
        assert [type(e) for e in mw_excs] == [expected_cls, UnmatchedRequestError]


@pytest.mark.asyncio
async def test_handler_exception_preserves_implicit_and_explicit_chaining(aresponses):
    def implicit_value_error(request):
        try:
            raise ZeroDivisionError("root")
        except ZeroDivisionError:
            raise ValueError("implicit-val")  # noqa: B904

    def implicit_os_error(request):
        try:
            raise ZeroDivisionError("root")
        except ZeroDivisionError:
            raise FileNotFoundError("implicit-os")  # noqa: B904

    def explicit_os_error(request):
        try:
            raise ZeroDivisionError("root")
        except ZeroDivisionError as err:
            raise FileNotFoundError("explicit-os") from err

    aresponses.add("foo.com", "/iv", "get", implicit_value_error)
    aresponses.add("foo.com", "/io", "get", implicit_os_error)
    aresponses.add("foo.com", "/eo", "get", explicit_os_error)

    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="implicit-val") as iv_info:
            await session.get("http://foo.com/iv")
        assert isinstance(iv_info.value.__context__, ZeroDivisionError)
        assert iv_info.value.__suppress_context__ is False

        with pytest.raises(FileNotFoundError, match="implicit-os") as io_info:
            await session.get("http://foo.com/io")
        assert isinstance(io_info.value.__context__, ZeroDivisionError)
        assert io_info.value.__suppress_context__ is False

        with pytest.raises(FileNotFoundError, match="explicit-os") as eo_info:
            await session.get("http://foo.com/eo")
        assert isinstance(eo_info.value.__cause__, ZeroDivisionError)

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_passthrough_header_fidelity(aresponses):
    seen_headers: list[dict[str, str]] = []

    async def inspect_headers(request):
        seen_headers.append(dict(request.headers))
        return web.Response(
            text="ok",
            headers={
                "Connection": "X-Hop-Resp",
                "X-Hop-Resp": "drop-me",
                "X-End-To-End": "keep-me",
            },
        )

    async def head_handler(request):
        return web.Response(headers={"Content-Length": "4321"})

    async def echo_encoding(request):
        return web.json_response(
            {
                "ce": request.headers.get("Content-Encoding"),
                "body": (await request.read()).decode("latin1"),
            }
        )

    app = web.Application()
    app.router.add_route("*", "/inspect", inspect_headers)
    app.router.add_head("/head", head_handler)
    app.router.add_post("/enc", echo_encoding)

    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough()
        async with aiohttp.ClientSession() as session:
            for method in ("GET", "OPTIONS", "DELETE"):
                seen_headers.clear()
                async with session.request(
                    method,
                    server.make_url("/inspect"),
                    headers={"Connection": "X-Hop-Req", "X-Hop-Req": "drop-me"},
                ) as r:
                    assert r.status == 200
                    assert r.headers.get("X-End-To-End") == "keep-me"
                    assert "X-Hop-Resp" not in r.headers
                if method != "DELETE":
                    assert "Content-Length" not in seen_headers[0]
                assert "Content-Type" not in seen_headers[0]
                assert "X-Hop-Req" not in seen_headers[0]

            async with session.head(server.make_url("/head")) as r:
                assert r.status == 200
                assert r.headers.get("Content-Length") == "4321"

            async with session.post(
                server.make_url("/enc"),
                data=b"opaque-bytes",
                headers={"Content-Encoding": "x-custom"},
            ) as r:
                assert await r.json() == {"ce": "x-custom", "body": "opaque-bytes"}

        async with aiohttp.ClientSession(auto_decompress=False) as session:
            seen_headers.clear()
            async with session.get(
                server.make_url("/inspect"),
                skip_auto_headers=("Accept-Encoding", "User-Agent"),
            ) as r:
                assert r.status == 200
            assert "Accept-Encoding" not in seen_headers[0]
            assert "User-Agent" not in seen_headers[0]


@pytest.mark.asyncio
async def test_json_shorthand_with_custom_content_type_header(aresponses):
    aresponses.add(
        "foo.com",
        "/problem",
        "get",
        {"title": "bad"},
        status=400,
        headers={"Content-Type": "application/problem+json"},
    )
    aresponses.add(
        "foo.com",
        "/vnd",
        "get",
        [1, 2],
        status=200,
        headers=iter([("content-type", "application/vnd.api+json"), ("X-Iter", "1")]),
    )

    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/problem") as r:
            assert r.status == 400
            assert r.headers["Content-Type"] == "application/problem+json"
            assert await r.json(content_type=None) == {"title": "bad"}

        async with session.get("http://foo.com/vnd") as r:
            assert r.status == 200
            assert r.headers["Content-Type"] == "application/vnd.api+json"
            assert r.headers["X-Iter"] == "1"
            assert await r.json(content_type=None) == [1, 2]

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_client_max_size_and_streaming_handler_midstream_error():
    async with aresponses_mod.ResponsesMockServer(client_max_size=10) as arsps:
        arsps.add("foo.com", "/ok", "post", "ok")
        arsps.add(
            "foo.com",
            "/reads",
            "post",
            lambda req: req.read(),
        )
        arsps.add("foo.com", "/bp", "post", "ok", body_pattern="hello")

        async with aiohttp.ClientSession() as session:
            async with session.post("http://foo.com/ok", data=b"x" * 100) as r:
                assert r.status == 200
                assert await r.text() == "ok"

            with pytest.raises(UnmatchedRequestError, match="no route matched"):
                await session.post("http://foo.com/unmatched", data=b"x" * 100)

            async with session.post("http://foo.com/reads", data=b"x" * 100) as r:
                assert r.status == 413

            async with session.post("http://foo.com/bp", data=b"x" * 100) as r:
                assert r.status == 413

        assert len(arsps.history) == 4

    async with aresponses_mod.ResponsesMockServer() as arsps:

        async def broken_stream(request):
            resp = web.StreamResponse()
            await resp.prepare(request)
            await resp.write(b"partial ")
            raise RuntimeError("mid-stream boom")

        arsps.add("foo.com", "/stream", "get", broken_stream)

        async with aiohttp.ClientSession() as session:
            async with session.get("http://foo.com/stream") as r:
                assert r.status == 200
                with pytest.raises(aiohttp.ClientError, match=r".+"):
                    await r.read()

        assert arsps._client_errors == {}


@pytest.mark.asyncio
async def test_expect_100_continue(aresponses):
    async def echo(request):
        return web.Response(text=await request.text())

    app = web.Application()
    app.router.add_post("/echo", echo)

    aresponses.add("foo.com", "/mock", "post", lambda req: req.text())

    async with AiohttpTestServer(app) as server:
        aresponses.add_local_passthrough(repeat=1)
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=2)
        ) as session:
            async with session.post(
                "http://foo.com/mock", data=b"hello 100", expect100=True
            ) as r:
                assert r.status == 200
                assert await r.text() == "hello 100"

            async with session.post(
                server.make_url("/echo"), data=b"passthrough 100", expect100=True
            ) as r:
                assert r.status == 200
                assert await r.text() == "passthrough 100"

            async with session.post(
                "http://foo.com/bad-expect",
                data=b"x",
                headers={"Expect": "unknown-expectation"},
            ) as r:
                assert r.status == 417

    aresponses.assert_plan_strictly_followed()


@pytest.mark.asyncio
async def test_nested_reentered_and_out_of_order_servers():
    orig_connect = aiohttp.TCPConnector._create_connection
    orig_is_ssl = aiohttp.ClientRequest.is_ssl
    orig_init = aiohttp.ClientRequest.__init__
    orig_start = aiohttp.ClientResponse.start
    orig_request = aiohttp.ClientSession._request

    async def ping(request):
        return web.Response(text="pong")

    app = web.Application()
    app.router.add_get("/ping", ping)

    # nested servers preserve https scheme and passthrough
    async with AiohttpTestServer(app) as server:
        async with aresponses_mod.ResponsesMockServer() as outer:
            outer.add("outer.com", "/", "get", "outer-ok")
            async with aresponses_mod.ResponsesMockServer() as inner:
                inner.add("inner.com", "/", "get", lambda req: req.scheme)
                inner.add_local_passthrough(repeat=1)
                async with aiohttp.ClientSession() as session:
                    async with session.get("https://inner.com/") as r:
                        assert await r.text() == "https"
                    async with session.get(server.make_url("/ping")) as r:
                        assert await r.text() == "pong"
                inner.assert_plan_strictly_followed()

            async with aiohttp.ClientSession() as session:
                async with session.get("https://outer.com/") as r:
                    assert await r.text() == "outer-ok"
            outer.assert_plan_strictly_followed()

    # re-entering the same server is rejected both nested and sequentially
    reused = aresponses_mod.ResponsesMockServer()
    async with reused:
        with pytest.raises(RuntimeError, match="more than once"):
            await reused.__aenter__()
    with pytest.raises(RuntimeError, match="more than once"):
        async with reused:
            pass

    # out-of-order exit restores original aiohttp methods cleanly
    s1 = aresponses_mod.ResponsesMockServer()
    s2 = aresponses_mod.ResponsesMockServer()
    await s1.__aenter__()
    await s2.__aenter__()
    await s1.__aexit__(None, None, None)
    await s2.__aexit__(None, None, None)

    assert aiohttp.TCPConnector._create_connection is orig_connect
    assert aiohttp.ClientRequest.is_ssl is orig_is_ssl
    assert aiohttp.ClientRequest.__init__ is orig_init
    assert aiohttp.ClientResponse.start is orig_start
    assert aiohttp.ClientSession._request is orig_request


@pytest.mark.asyncio
async def test_question_mark_in_path_matches_a_querystring_route(aresponses):
    # some clients put the query in the path, which aiohttp sends as %3F
    aresponses.add("foo.com", "/prices?days=1", "get", "hi")
    url = URL.build(scheme="http", host="foo.com", path="/prices?days=1")
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        assert str(response.url).endswith("/prices%3Fdays=1")
        assert await response.text() == "hi"


@pytest.mark.asyncio
async def test_suites_can_unpack_and_rewrite_routes(aresponses):
    # test suites read `_responses` as (route, response) pairs and write pairs back
    aresponses.add("foo.com", "/drop", "get", "dropped")
    aresponses.add("foo.com", "/keep", "get", "kept", status=201, headers={"X-A": "1"})
    aresponses._responses[:] = [
        (route, response)
        for route, response in aresponses._responses
        if route.path_pattern != "/drop"
    ]
    async with aiohttp.ClientSession() as session:
        async with session.get("http://foo.com/keep") as response:
            assert (response.status, response.headers["X-A"]) == (201, "1")
            assert await response.text() == "kept"
        with pytest.raises(
            UnmatchedRequestError, match=r"no route matched GET foo\.com/drop"
        ):
            await session.get("http://foo.com/drop")


def _real_app() -> web.Application:
    async def hello(request):
        return web.Response(text="real")

    app = web.Application()
    app.router.add_get("/hello", hello)
    return app


@pytest.mark.asyncio
async def test_connections_kept_alive_from_before_the_mock_are_not_reused():
    async with AiohttpTestServer(_real_app()) as server, aiohttp.ClientSession() as s:
        url = server.make_url("/hello")
        assert await (await s.get(url)).text() == "real"  # now pooled
        async with aresponses_mod.ResponsesMockServer() as arsps:
            arsps.add(f"{url.host}:{url.port}", "/hello", "get", "mock")
            assert await (await s.get(url)).text() == "mock"
        assert await (await s.get(url)).text() == "real"  # not the mock's connection


@pytest.mark.asyncio
async def test_nested_mock_gets_its_own_connections():
    async with (
        aiohttp.ClientSession() as s,
        aresponses_mod.ResponsesMockServer() as outer,
    ):
        outer.add("foo.com", "/", "get", "outer", repeat=math.inf)
        assert await (await s.get("http://foo.com/")).text() == "outer"
        async with aresponses_mod.ResponsesMockServer() as inner:
            inner.add("foo.com", "/", "get", "inner")
            assert await (await s.get("http://foo.com/")).text() == "inner"
        assert await (await s.get("http://foo.com/")).text() == "outer"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        ("exämple.com", "http://exämple.com/"),
        ("xn--exmple-cua.com", "http://exämple.com/"),
        (re.compile(r".*\.exämple\.com"), "http://api.exämple.com/"),
        ("exämple.com:8080", "http://exämple.com:8080/"),
        ("straße.de", "http://straße.de/"),  # IDNA 2008, unlike Python's codec
    ],
)
async def test_non_ascii_hosts_match(aresponses, pattern, url):
    aresponses.add(pattern, "/", "get", "x")
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        assert await response.text() == "x"


@pytest.mark.asyncio
async def test_passthrough_streams_a_response_without_a_length():
    """Server-sent events and long polls reach the client as they arrive."""
    release = asyncio.Event()

    async def events(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b"data: first\n\n")
        await release.wait()
        await response.write(b"data: second\n\n")
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/events", events)
    async with AiohttpTestServer(app) as server:
        url = server.make_url("/events")
        async with (
            aresponses_mod.ResponsesMockServer() as arsps,
            aiohttp.ClientSession() as session,
        ):
            arsps.add(f"{url.host}:{url.port}", "/events", "get", arsps.passthrough)
            async with await asyncio.wait_for(session.get(url), 5) as response:
                first = await asyncio.wait_for(response.content.readany(), 5)
                assert first == b"data: first\n\n"
                release.set()
                assert await response.read() == b"data: second\n\n"
            assert response.headers["Content-Type"] == "text/event-stream"


@pytest.mark.asyncio
async def test_proxied_request_routes_on_its_target(aresponses):
    aresponses.add("api.test:8080", "/x", "get", "mock")
    async with aiohttp.ClientSession() as session:
        r = await session.get("http://api.test:8080/x", proxy="http://proxy.test:3128")
        assert await r.text() == "mock"


@pytest.mark.asyncio
async def test_proxied_request_with_empty_path_routes_as_root(aresponses):
    aresponses.add("api.test", "/", "get", "root")
    aresponses.add("api.test", "/?a=1", "get", "root-qs")
    async with aiohttp.ClientSession() as session:
        r = await session.get("http://api.test", proxy="http://proxy.test:3128")
        assert await r.text() == "root"
        r = await session.get("http://api.test?a=1", proxy="http://proxy.test:3128")
        assert await r.text() == "root-qs"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/hello", "//hello"])
async def test_proxied_request_passes_through_to_its_target(path):
    async def hello(request):
        return web.Response(text=request.raw_path)

    app = web.Application()
    app.router.add_get("/{tail:.*}", hello)
    async with AiohttpTestServer(app) as server, aiohttp.ClientSession() as s:
        url = server.make_url("/").with_path(path).with_query(a="1")
        async with aresponses_mod.ResponsesMockServer() as arsps:
            arsps.add(response=arsps.passthrough, repeat=math.inf)
            assert await (await s.get(url)).text() == f"{path}?a=1"
            r = await s.get(url, proxy="http://proxy.test:3128")
            assert await r.text() == f"{path}?a=1"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [pytest.fail, pytest.skip])
async def test_pytest_outcome_in_a_handler_reaches_the_test(aresponses, outcome):
    """pytest.fail/skip aren't Exceptions; they must still reach the test, not be
    swallowed (aiohttp 3.10+ then retried the request into the next route)."""

    def handler(request):
        outcome("asked for the wrong page")

    aresponses.add("api.test", "/items", "get", handler)
    aresponses.add("api.test", "/items", "get", "what a retry would get")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(outcome.Exception, match="asked for the wrong page"):
            await session.get("http://api.test/items")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["accept", "client_connect"])
async def test_cancel_during_connect_does_not_leak_sockets(monkeypatch, stage):
    """Cancelling a request during _connect must close both socketpair ends."""
    async with aresponses_mod.ResponsesMockServer() as arsps:
        arsps.add("api.test", "/", "get", "ok", repeat=math.inf)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = asyncio.Event()

        if stage == "accept":
            orig = loop.connect_accepted_socket

            async def slow(*args, **kwargs):
                entered.set()
                await release.wait()
                return await orig(*args, **kwargs)

            monkeypatch.setattr(loop, "connect_accepted_socket", slow)
        else:
            orig = loop.create_connection

            async def slow(*args, **kwargs):
                entered.set()
                await release.wait()
                return await orig(*args, **kwargs)

            monkeypatch.setattr(loop, "create_connection", slow)

        async with aiohttp.ClientSession() as session:
            task = asyncio.create_task(session.get("http://api.test/"))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            await asyncio.sleep(0)

        monkeypatch.undo()
        async with aiohttp.ClientSession() as session:
            assert await (await session.get("http://api.test/")).text() == "ok"


@pytest.mark.asyncio
async def test_custom_route_subclass_uses_overridden_matches(aresponses):
    class PrefixRoute(aresponses_mod.Route):
        async def matches(self, request):
            return request.path.startswith("/custom/")

    aresponses.add(route=PrefixRoute(), response="from-custom")
    async with aiohttp.ClientSession() as session:
        assert (
            await (await session.get("http://api.test/custom/123")).text()
            == "from-custom"
        )
        with pytest.raises(UnmatchedRequestError, match="no route matched"):
            await session.get("http://api.test/other")


@pytest.mark.asyncio
async def test_add_rejects_headers_with_stream_response_and_callable_stream(aresponses):
    with pytest.raises(TypeError, match="cannot be combined"):
        aresponses.add(
            "api.test", "/", "get", web.Response(text="x"), headers={"X": "1"}
        )

    aresponses.add(
        "api.test",
        "/cb",
        "get",
        lambda req: web.Response(text="x"),
        headers={"X": "1"},
    )
    async with aiohttp.ClientSession() as session:
        with pytest.raises(TypeError, match="cannot be combined"):
            await session.get("http://api.test/cb")


@pytest.mark.asyncio
async def test_assert_called_in_order_reports_first_unordered_route(aresponses):
    aresponses.add("api.test", "/a", "get", "a")
    aresponses.add("api.test", "/b", "get", "b")
    aresponses.add("api.test", "/c", "get", "c")
    async with aiohttp.ClientSession() as session:
        assert await (await session.get("http://api.test/b")).text() == "b"
        assert await (await session.get("http://api.test/c")).text() == "c"
        assert await (await session.get("http://api.test/a")).text() == "a"
    with pytest.raises(UnorderedRouteCallError, match=r"path=/b"):
        aresponses.assert_called_in_order()


@pytest.mark.asyncio
async def test_explicit_match_querystring_false_ignores_query(aresponses):
    aresponses.add("api.test", "/items?raw", "get", "ok", match_querystring=False)
    async with aiohttp.ClientSession() as session:
        # literal %3F in path decodes to "?" in request.path; query string is ignored
        r = await session.get("http://api.test/items%3Fraw?ignored=1")
        assert await r.text() == "ok"


@pytest.mark.asyncio
async def test_timeout_error_with_and_without_errno(aresponses):
    aresponses.add("api.test", "/plain", "get", TimeoutError("plain timeout"))
    aresponses.add("api.test", "/errno", "get", TimeoutError(110, "ETIMEDOUT"))
    async with aiohttp.ClientSession() as session:
        with pytest.raises(TimeoutError, match="plain timeout") as exc1:
            await session.get("http://api.test/plain")
        assert type(exc1.value) is TimeoutError
        with pytest.raises(TimeoutError, match="ETIMEDOUT") as exc2:
            await session.get("http://api.test/errno")
        assert type(exc2.value) is TimeoutError


@pytest.mark.asyncio
async def test_build_client_middlewares_restored_after_exit():
    orig = getattr(aiohttp.client, "build_client_middlewares", None)
    async with aresponses_mod.ResponsesMockServer() as arsps:
        if orig is not None:
            assert aiohttp.client.build_client_middlewares is not orig
            arsps.add("api.test", "/ok", "get", "ok")

            async def failing_middleware(req, handler):
                await handler(req)
                raise OSError("middleware-own-error")

            async with aiohttp.ClientSession(
                middlewares=(failing_middleware,)
            ) as session:
                with pytest.raises(OSError, match="middleware-own-error"):
                    await session.get("http://api.test/ok")
    assert getattr(aiohttp.client, "build_client_middlewares", None) is orig


@pytest.mark.asyncio
async def test_unknown_request_charset_falls_back_to_utf8(aresponses):
    aresponses.add("api.test", "/bin", "post", "ok", body_pattern="expected")
    async with aiohttp.ClientSession() as session:
        with pytest.raises(UnmatchedRequestError, match="Received body"):
            await session.post(
                "http://api.test/bin",
                data=b"actual-\xff",
                headers={"Content-Type": "text/plain; charset=not-a-real-charset"},
            )
