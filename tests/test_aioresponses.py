"""The aioresponses drop-in.

The API check compares syntax trees. aioresponses' source is fetched from GitHub
at pinned commits and parsed, never installed, imported or run. A commit never
changes, so each file is downloaded once and kept in the pytest cache.
"""

import ast
import asyncio
import io
import json
import re
import socket
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_socket
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

import aresponses.aioresponses as dropin
from aresponses import ResponsesMockServer, UnmatchedRequestError
from aresponses.aioresponses import CallbackResult, aioresponses


@pytest.mark.asyncio
async def test_payload_and_params():
    with aioresponses() as m:
        m.get("http://api.test/users?b=2&a=1", payload={"id": 1})
        async with aiohttp.ClientSession() as s:
            r = await s.get("http://api.test/users", params={"a": "1", "b": "2"})
            assert await r.json() == {"id": 1}
            assert r.content_type == "application/json"


@pytest.mark.asyncio
@pytest.mark.usefixtures("home_assistant_socket_guard")
async def test_works_while_sockets_are_blocked():
    with aioresponses() as m:
        m.get("http://api.test/", body="hi")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test/")).text() == "hi"

    # still blocked for everything else; any blocked attempt above warns, and
    # warnings are errors here
    with (
        pytest.warns(UserWarning, match="tried to use socket"),
        pytest.raises(pytest_socket.SocketBlockedError, match="tried to use socket"),
    ):
        socket.socket(socket.AF_INET)


def test_failed_start_leaves_no_thread(monkeypatch):
    async def broken(self):
        raise OSError("no sockets for you")

    monkeypatch.setattr(dropin.ResponsesMockServer, "__aenter__", broken)
    m = aioresponses()
    with pytest.raises(OSError, match="no sockets for you"):
        m.start()
    assert not [t for t in threading.enumerate() if t.name == "aresponses"]
    m.stop()  # nothing to stop: no error


def test_stop_twice():
    original = aiohttp.ClientSession._request
    m = aioresponses()
    m.start()
    m.stop()
    m.stop()
    assert aiohttp.ClientSession._request is original


@pytest.mark.asyncio
async def test_regex_and_repeat():
    with aioresponses() as m:
        m.post(re.compile(r"https://api\.test/items/\d+"), status=201, repeat=2)
        async with aiohttp.ClientSession() as s:
            for n in (1, 2):
                assert (await s.post(f"https://api.test/items/{n}")).status == 201
            with pytest.raises(aiohttp.ClientConnectionError, match="items/3"):
                await s.post("https://api.test/items/3")


@pytest.mark.asyncio
async def test_repeat_forever():
    with aioresponses() as m:
        m.get("http://api.test/", repeat=True)
        async with aiohttp.ClientSession() as s:
            for _ in range(5):
                assert (await s.get("http://api.test/")).status == 200


@pytest.mark.asyncio
async def test_unmatched_request():
    with aioresponses():
        async with aiohttp.ClientSession() as s:
            with pytest.raises(
                aiohttp.ClientConnectionError,
                match=r"Connection refused: GET http://api\.test/nope",
            ):
                await s.get("http://api.test/nope")


@pytest.mark.asyncio
async def test_exception_and_timeout():
    with aioresponses() as m:
        m.get("http://api.test/boom", exception=aiohttp.ClientPayloadError("boom"))
        m.get("http://api.test/slow", timeout=True)
        async with aiohttp.ClientSession() as s:
            with pytest.raises(aiohttp.ClientPayloadError, match="boom"):
                await s.get("http://api.test/boom")
            with pytest.raises(TimeoutError, match="Connection timeout test"):
                await s.get("http://api.test/slow")


@pytest.mark.asyncio
async def test_exceptions_are_raised_as_given():
    with aioresponses() as m:
        m.get("http://api.test/", body="warm")  # leaves a pooled connection
        m.get("http://api.test/", exception=aiohttp.ServerDisconnectedError())
        m.get("http://api.test/", exception=OSError("down"))
        m.get("http://api.test/", callback=lambda url, **kw: 1 / 0)
        m.get("http://api.test/", body="after")
        async with aiohttp.ClientSession() as s:
            await (await s.get("http://api.test/")).read()
            # aiohttp would silently retry this on the pooled connection, using
            # up the next mock
            with pytest.raises(aiohttp.ServerDisconnectedError, match="disconnected"):
                await s.get("http://api.test/")
            with pytest.raises(OSError, match="down") as raised:  # not ClientOSError
                await s.get("http://api.test/")
            assert type(raised.value) is OSError
            with pytest.raises(ZeroDivisionError, match="division by zero"):
                await s.get("http://api.test/")
            assert await (await s.get("http://api.test/")).text() == "after"


@pytest.mark.asyncio
async def test_session_outlives_the_mock():
    async with aiohttp.ClientSession() as s:
        for _ in range(2):
            with aioresponses() as m:
                m.post("http://api.test/", body="ok")
                assert await (await s.post("http://api.test/")).text() == "ok"


@pytest.mark.asyncio
async def test_callback_may_return_aioresponses_own_result():
    # what `aioresponses.CallbackResult` holds
    foreign = SimpleNamespace(
        method="GET",
        status=201,
        body="",
        content_type="application/json",
        payload={"a": 1},
        headers=None,
        response_class=None,
        reason=None,
    )

    with aioresponses() as m:
        m.get("http://api.test/", callback=lambda url, **kw: foreign)
        async with aiohttp.ClientSession() as s:
            r = await s.get("http://api.test/")
            assert (r.status, await r.json()) == (201, {"a": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header", [{"Content-Length": "100"}, {"Transfer-Encoding": "chunked"}]
)
async def test_framing_headers_follow_the_body(header):
    with aioresponses() as m:
        m.get("http://api.test/", body="hello", headers=header)
        async with aiohttp.ClientSession() as s, asyncio.timeout(2):
            r = await s.get("http://api.test/")
            assert await r.text() == "hello"
            assert r.headers.get("Content-Length") == "5"


def test_adding_mocks_leaves_uuid4_alone(monkeypatch):
    ids = iter(["first-id-the-app-expects"])
    monkeypatch.setattr("uuid.uuid4", lambda: next(ids))
    with aioresponses() as m:
        m.get("http://api.test/")
    assert next(ids) == "first-id-the-app-expects"


@pytest.mark.asyncio
async def test_proxied_request_matches():
    with aioresponses() as m:
        m.get("https://api.test/x?a=%2F", body="ok")
        async with aiohttp.ClientSession() as s:
            r = await s.get("https://api.test/x?a=%2F", proxy="http://proxy.test:3128")
            assert await r.text() == "ok"


@pytest.mark.asyncio
async def test_proxied_request_to_another_port_matches():
    with aioresponses() as m:
        m.get("http://api.test:8080/x", body="ok")
        async with aiohttp.ClientSession() as s:
            r = await s.get("http://api.test:8080/x", proxy="http://proxy.test:3128")
            assert await r.text() == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://api.test:80/x", "https://api.test:443/x"])
async def test_mock_url_with_its_default_port_matches(url):
    with aioresponses() as m:
        m.get(url, body="ok")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get(url)).text() == "ok"
        m.assert_called_once_with(url)


@pytest.mark.asyncio
async def test_requests_keep_the_method_as_given():
    """aioresponses records ("get", url) for session.request("get", ...); suites
    index requests that way, so the method isn't uppercased."""
    with aioresponses() as m:
        m.get("http://api.test/a", body="ok")
        m.post("http://api.test/b", body="ok")
        async with aiohttp.ClientSession() as s:
            assert await (await s.request("get", "http://api.test/a")).text() == "ok"
            assert await (await s.post("http://api.test/b")).text() == "ok"
        assert list(m.requests) == [
            ("get", URL("http://api.test/a")),
            ("POST", URL("http://api.test/b")),
        ]
        m.assert_called_with("http://api.test/b", method="POST")


@pytest.mark.asyncio
async def test_userinfo_and_trailing_dot_urls_match():
    with aioresponses() as m:
        m.get("http://alice:pw@api.test/x", body="alice")
        m.get("http://api.test./y", body="dot", repeat=2)
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://alice:pw@api.test/x")).text() == "alice"
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                await s.get("http://bob:pw@api.test/x")
            assert await (await s.get("http://api.test./y")).text() == "dot"
            assert (
                await (
                    await s.get("http://api.test./y", proxy="http://proxy.test:3128")
                ).text()
                == "dot"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pattern",
    [
        re.compile(r"http://exämple\.test/hi"),
        re.compile(r"http://xn--exmple-cua\.test/hi"),
    ],
)
async def test_idna_regex_matches_non_ascii_host(pattern):
    with aioresponses() as m:
        m.get(pattern, body="ok")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://exämple.test/hi")).text() == "ok"


@pytest.mark.asyncio
async def test_repeat_zero_never_runs_out():
    with aioresponses() as m:
        m.get("http://api.test/", body="ok", repeat=0)
        async with aiohttp.ClientSession() as s:
            for _ in range(3):
                assert await (await s.get("http://api.test/")).text() == "ok"


@pytest.mark.asyncio
async def test_head_mock_keeps_its_content_length():
    def callback(url, **kwargs):
        return CallbackResult(headers={"Content-Length": "77"})

    with aioresponses() as m:
        m.head("http://api.test/file", headers={"Content-Length": "1234"})
        m.head("http://api.test/other", callback=callback)
        async with aiohttp.ClientSession() as s:
            r = await s.head("http://api.test/file")
            assert r.headers["Content-Length"] == "1234"
            r = await s.head("http://api.test/other")
            assert r.headers["Content-Length"] == "77"


@pytest.mark.asyncio
async def test_path_starting_with_two_slashes_matches():
    with aioresponses() as m:
        m.get("http://api.test//x?a=1", body="ok", repeat=True)
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test//x?a=1")).text() == "ok"
            r = await s.get("http://api.test//x?a=1", proxy="http://proxy.test:3128")
            assert await r.text() == "ok"


@pytest.mark.asyncio
async def test_async_generator_upload_is_recorded_as_sent():
    async def chunks():
        yield b"a"
        yield b"b"

    with aioresponses() as m:
        m.post("http://api.test/")
        async with aiohttp.ClientSession() as s:
            await s.post("http://api.test/", data=chunks())
        m.assert_called_with("http://api.test/", "POST", data=b"ab")


@pytest.mark.asyncio
async def test_mocks_nest_and_stop_in_any_order():
    outer, inner = aioresponses(), aioresponses()
    outer.start()
    try:
        outer.get("http://api.test/a", body="outer")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test/a")).text() == "outer"
            inner.start()
            inner.get("http://api.test/b", body="inner")
            inner.get("http://api.test/c", body="inner again")
            assert await (await s.get("http://api.test/b")).text() == "inner"
            assert list(outer.requests) == [("GET", URL("http://api.test/a"))]
            assert list(inner.requests) == [("GET", URL("http://api.test/b"))]
            outer.stop()  # first in, first out: the inner mock still answers
            assert await (await s.get("http://api.test/c")).text() == "inner again"
    finally:
        outer.stop()
        inner.stop()
    assert aiohttp.ClientSession._request is not dropin._request


@pytest.mark.asyncio
async def test_core_mock_nested_inside_dropin_owns_requests():
    seen_headers = []
    with aioresponses() as outer:
        outer.get("http://api.test/outer", body="outer", repeat=True)
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test/outer")).text() == "outer"
            async with ResponsesMockServer() as inner:

                def handler(req):
                    seen_headers.append(dict(req.headers))
                    return "inner"

                inner.add("api.test", "/inner", "get", handler)
                assert await (await s.get("http://api.test/inner")).text() == "inner"
                with pytest.raises(UnmatchedRequestError, match="no route matched"):
                    await s.get("http://api.test/missing")

            assert outer._call_count() == 1
            assert dropin._CALL_HEADER not in seen_headers[0]
            assert await (await s.get("http://api.test/outer")).text() == "outer"


def test_concurrent_start_stop_across_threads_restores_patches():
    orig_request = aiohttp.ClientSession._request
    orig_connect = aiohttp.TCPConnector._create_connection
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(25):
            barrier = threading.Barrier(4)
            errors: list[BaseException] = []

            def worker(b=barrier, errs=errors):
                try:
                    b.wait(timeout=5)
                    m = aioresponses()
                    m.start()
                    m.stop()
                except BaseException as exc:  # noqa: BLE001
                    errs.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            assert not errors, errors
            assert aiohttp.ClientSession._request is orig_request
            assert aiohttp.TCPConnector._create_connection is orig_connect
    finally:
        sys.setswitchinterval(prev_interval)


@pytest.mark.asyncio
async def test_redirect_and_raise_for_status_are_real():
    with aioresponses() as m:
        m.get("http://api.test/old", status=302, headers={"Location": "/new"})
        m.get("http://api.test/new", status=418)
        async with aiohttp.ClientSession() as s:
            r = await s.get("http://api.test/old")
            assert (r.status, str(r.url), len(r.history)) == (
                418,
                "http://api.test/new",
                1,
            )
            with pytest.raises(aiohttp.ClientResponseError, match="418"):
                r.raise_for_status()


@pytest.mark.asyncio
async def test_callback_runs_on_the_test_loop():
    loop = asyncio.get_running_loop()

    async def callback(url, **kwargs):
        assert asyncio.get_running_loop() is loop
        return CallbackResult(status=202, payload={"url": str(url), **kwargs["json"]})

    with aioresponses() as m:
        m.put("http://api.test/cb#top", callback=callback)
        async with aiohttp.ClientSession() as s:
            r = await s.put("http://api.test/cb#top", json={"x": 1})
            assert r.status == 202
            assert await r.json() == {"url": "http://api.test/cb#top", "x": 1}


@pytest.mark.asyncio
async def test_assertions_see_the_call_arguments():
    with aioresponses() as m:
        m.post("https://api.test/items", repeat=True)
        async with aiohttp.ClientSession(
            base_url="https://api.test", headers={"X-App": "t"}
        ) as s:
            await s.post("/items", json={"n": 1})
            await s.post("/items", json={"n": 2})
        m.assert_called()
        m.assert_any_call("https://api.test/items", "POST", json={"n": 1})
        m.assert_called_with(
            "https://api.test/items", "POST", json={"n": 2}, headers={"X-App": "t"}
        )
        with pytest.raises(AssertionError, match=r"'n': 2.* != .*'n': 3"):
            m.assert_called_with("https://api.test/items", "POST", json={"n": 3})
        with pytest.raises(AssertionError, match="call not found"):
            m.assert_any_call("https://api.test/other")
        with pytest.raises(AssertionError, match=r"called once\. Called 2 times"):
            m.assert_called_once()


@pytest.mark.asyncio
async def test_assert_called_with_args_to_match():
    with aioresponses() as m:
        m.post("https://api.test/items")
        async with aiohttp.ClientSession() as s:
            await s.post(
                "https://api.test/items", json={"n": 1}, headers={"X-App": "t"}
            )
        m.assert_called_with(
            "https://api.test/items",
            "POST",
            args_to_match=["json"],
            json={"n": 1},
        )
        with pytest.raises(AssertionError, match=r"!='|!="):
            m.assert_called_with(
                "https://api.test/items",
                "POST",
                args_to_match=["json"],
                json={"n": 2},
            )
        with pytest.raises(AssertionError, match=r"!="):
            m.assert_called_with(
                "https://api.test/items",
                "POST",
                args_to_match=["headers"],
            )
        with pytest.raises(AssertionError, match=r"!="):
            m.assert_called_with(
                "https://api.test/items",
                "POST",
                args_to_match=["missing"],
                missing=1,
            )


@pytest.mark.asyncio
async def test_callback_can_read_an_uploaded_file(tmp_path):
    received = []
    with aioresponses() as m:
        m.post(
            "http://api.test/",
            callback=lambda url, data, **kw: received.append(json.loads(data.read())),
            repeat=2,
        )
        (tmp_path / "f.json").write_text('{"from": "file"}')
        async with aiohttp.ClientSession() as s:
            await s.post("http://api.test/", data=io.BytesIO(b'{"from": "bytesio"}'))
            with (tmp_path / "f.json").open("rb") as f:
                await s.post("http://api.test/", data=f)
    assert received == [{"from": "bytesio"}, {"from": "file"}]


@pytest.mark.asyncio
async def test_async_generator_body():
    async def chunks():
        yield b"a"
        yield b"b"

    async def failing():
        yield b"a"
        raise RuntimeError("upload broke")

    received = []

    async def callback(url, **kwargs):
        received.append(kwargs["data"])

    with aioresponses() as m:
        m.post("http://api.test/", callback=callback)
        m.post("http://api.test/", repeat=True)
        async with aiohttp.ClientSession() as s:
            # a 4xx before the upload is read must not stall the client
            assert (await s.post("http://api.test/", data=chunks())).status == 200
            assert received == [b"ab"]
            m.post("http://api.test/early", status=429)
            r = await s.post("http://api.test/early", data=chunks())
            assert r.status == 429
            # as with any real server: the upload error is the cause
            with pytest.raises(aiohttp.ClientConnectionError) as e:
                await s.post("http://api.test/", data=failing())
            assert isinstance(e.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_private_names_test_suites_use():
    """Suites replace mocks through `_matches` and count `_responses`."""
    with aioresponses() as m:
        m.get("http://api.test/", body="old")
        for key, mock in list(m._matches.items()):
            if str(mock.url_or_pattern) == "http://api.test/" and mock.method == "GET":
                del m._matches[key]
        m.get("http://api.test/", body="new")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test/")).text() == "new"
        assert len(m._responses) == 1
        m.clear()
        assert (m._matches, m._responses) == ({}, [])


@pytest.mark.asyncio
async def test_decorator():
    @aioresponses(param="mocked")
    async def check(mocked):
        mocked.get("http://api.test/", body="hi")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test/")).text() == "hi"
        mocked.assert_called_once()

    await check()


@pytest.mark.asyncio
async def test_passthrough():
    async def real(request):
        return web.Response(text="real")

    app = web.Application()
    app.router.add_get("/", real)
    async with TestServer(app) as server:
        url = str(server.make_url("/"))
        with aioresponses(passthrough=[url]) as m:
            async with aiohttp.ClientSession() as s:
                assert await (await s.get(url)).text() == "real"
            m.assert_not_called()
        with aioresponses(passthrough_unmatched=True):
            async with aiohttp.ClientSession() as s:
                assert await (await s.get(url)).text() == "real"


@pytest.mark.asyncio
async def test_passthrough_redirect_does_not_leak_to_network():
    """A passthrough upstream redirecting to a non-passthrough URL must be
    mocked or refused, never forwarded to the real server."""
    secret_hits = 0

    async def secret(request):
        nonlocal secret_hits
        secret_hits += 1
        return web.Response(text="leaked")

    app_secret = web.Application()
    app_secret.router.add_get("/secret", secret)

    async with TestServer(app_secret) as secret_srv:
        secret_url = str(secret_srv.make_url("/secret"))

        async def redir(request):
            raise web.HTTPFound(location=secret_url)

        app_redir = web.Application()
        app_redir.router.add_get("/start", redir)

        async with TestServer(app_redir) as redir_srv:
            start_url = str(redir_srv.make_url("/start"))

            with aioresponses(passthrough=[start_url]) as m:
                m.get(secret_url, body="mocked")
                async with aiohttp.ClientSession() as s:
                    assert await (await s.get(start_url)).text() == "mocked"
                    with pytest.raises(
                        aiohttp.ClientConnectionError, match="Connection refused"
                    ):
                        await s.get(start_url)

    assert secret_hits == 0


@pytest.mark.asyncio
async def test_passthrough_redirect_to_mocked_callback_runs_callback():
    loop = asyncio.get_running_loop()

    async def cb(url, **kwargs):
        assert asyncio.get_running_loop() is loop
        return CallbackResult(body=f"cb:{url.path}")

    async def redir(request):
        raise web.HTTPFound(location="http://mocked.test/after-redirect")

    app = web.Application()
    app.router.add_get("/start", redir)
    async with TestServer(app) as srv:
        start_url = str(srv.make_url("/start"))
        with aioresponses(passthrough=[start_url]) as m:
            m.get("http://mocked.test/after-redirect", callback=cb)
            async with aiohttp.ClientSession() as s:
                assert await (await s.get(start_url)).text() == "cb:/after-redirect"


@pytest.mark.asyncio
async def test_method_and_port_mismatches_do_not_match():
    with aioresponses() as m:
        m.get("http://api.test:8080/x", body="ok", repeat=True)
        async with aiohttp.ClientSession() as s:
            assert await (await s.get("http://api.test:8080/x")).text() == "ok"
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                await s.post("http://api.test:8080/x")
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                await s.get("http://api.test:8081/x")
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                await s.get("http://api.test/x")


def test_response_class_raises_not_implemented():
    with aioresponses() as m:
        with pytest.raises(NotImplementedError, match="response_class"):
            m.get("http://api.test/", response_class=object)


@pytest.mark.asyncio
async def test_get_does_not_add_default_data_kwarg():
    with aioresponses() as m:
        m.get("http://api.test/", body="ok")
        m.post("http://api.test/", body="ok")
        async with aiohttp.ClientSession() as s:
            await s.get("http://api.test/")
            await s.post("http://api.test/")
        assert "data" not in m.requests[("GET", URL("http://api.test/"))][0].kwargs
        assert m.requests[("POST", URL("http://api.test/"))][0].kwargs["data"] is None


@pytest.mark.asyncio
async def test_mock_redirect_to_passthrough_succeeds():
    """A mocked URL redirecting to a passthrough prefix reaches the upstream
    without leaking aresponses headers."""
    seen_headers = []

    async def real(request):
        seen_headers.append(dict(request.headers))
        return web.Response(text="from-upstream")

    app = web.Application()
    app.router.add_get("/target", real)

    async with TestServer(app) as server:
        target_url = str(server.make_url("/target"))
        with aioresponses(passthrough=[target_url]) as m:
            m.get("http://api.test/go", status=302, headers={"Location": target_url})
            async with aiohttp.ClientSession() as s:
                assert (
                    await (await s.get("http://api.test/go")).text() == "from-upstream"
                )

    assert not [k for k in seen_headers[0] if k.lower().startswith("aresponses")]


@pytest.mark.asyncio
async def test_abandoned_request_never_passes_through():
    """A mocked request the client gave up on (say its upload failed) can reach
    the server after its record is gone; it was once sent to the real host."""

    async def real(request):
        return web.Response(text="real")

    app = web.Application()
    app.router.add_get("/", real)
    async with TestServer(app) as server:
        url = str(server.make_url("/"))
        with aioresponses(passthrough=[url]):  # skips tagging, so the stale tag stays
            async with aiohttp.ClientSession() as s:
                with pytest.raises(aiohttp.ClientConnectionError, match="abandoned"):
                    await s.get(url, headers={dropin._CALL_HEADER: "gone"})


@pytest.mark.asyncio
async def test_passthrough_unmatched_forwards_the_request_as_sent():
    seen = []

    async def real(request):
        seen.append((request.method, await request.read(), dict(request.headers)))
        return web.Response(text="real")

    app = web.Application()
    app.router.add_post("/", real)
    async with TestServer(app) as server:
        url = str(server.make_url("/"))
        with aioresponses(passthrough_unmatched=True) as m:
            async with aiohttp.ClientSession() as s:
                assert await (await s.post(url, data=b"body")).text() == "real"
            m.assert_called_once()
    method, body, headers = seen[0]
    assert (method, body) == ("POST", b"body")
    assert not [k for k in headers if k.lower().startswith("aresponses")]


@pytest.mark.asyncio
async def test_passthrough_keeps_https(monkeypatch):
    schemes = []

    async def spy(self, request):
        schemes.append(request.scheme)
        return web.Response(text="spy")

    monkeypatch.setattr(dropin.ResponsesMockServer, "passthrough", spy)
    with aioresponses(
        passthrough=["https://secure.test/x"], passthrough_unmatched=True
    ):
        async with aiohttp.ClientSession() as s:
            await s.get("https://secure.test/x")  # a prefix
            await s.get("https://secure.test/y")  # unmatched
    assert schemes == ["https", "https"]


@pytest.mark.asyncio
async def test_streamed_passthrough_leaves_the_session_usable():
    async def stream(request):
        response = web.StreamResponse()  # no Content-Length: sent chunked
        await response.prepare(request)
        await response.write(b"ab")
        return response

    async def post(request):
        return web.Response(text="posted")

    app = web.Application()
    app.router.add_get("/stream", stream)
    app.router.add_post("/post", post)
    async with TestServer(app) as server:
        with aioresponses(passthrough=[str(server.make_url("/"))]):
            async with aiohttp.ClientSession() as s:
                for _ in range(3):  # POSTs aren't retried on a dead pooled connection
                    assert (
                        await (await s.get(server.make_url("/stream"))).read() == b"ab"
                    )
                    r = await s.post(server.make_url("/post"))
                    assert await r.text() == "posted"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [pytest.fail, pytest.skip])
async def test_pytest_outcome_in_a_callback_reaches_the_test(outcome):
    def callback(url, **kwargs):
        outcome("asked for the wrong page")

    with aioresponses() as m:
        m.get("http://api.test/items", callback=callback)
        m.get("http://api.test/items", body="what a retry would get")
        async with aiohttp.ClientSession() as s:
            with pytest.raises(outcome.Exception, match="asked for the wrong page"):
                await s.get("http://api.test/items")


def test_outlives_the_event_loop():
    """Started outside any loop, like a sync pytest fixture."""
    m = aioresponses()
    m.start()
    try:
        m.get("http://api.test/", body="sync")

        async def fetch():
            async with aiohttp.ClientSession() as s:
                return await (await s.get("http://api.test/")).text()

        # not asyncio.run: it would drop (unclosed) the loop pytest-asyncio 0.23 parks
        loop = asyncio.new_event_loop()
        try:
            assert loop.run_until_complete(fetch()) == "sync"
        finally:
            loop.close()
    finally:
        m.stop()


# aioresponses commits whose public API the drop-in must match. Add new releases here.
AIORESPONSES_COMMITS = {
    "0.7.9": "f95f26bdf226b0c8329e7d4e96b623a3dc33ab22",
}

# Deliberate differences: (class, member) -> why
ALLOWED = {
    ("aioresponses", "__init__"): "explicit keyword args instead of popping **kwargs",
    ("aioresponses", "patcher"): "there is no unittest.mock patcher",
    ("aioresponses", "match"): "matching happens in the server",
    ("CallbackResult", "response_class"): "responses are real; response_class raises",
}


def _fetch(pytestconfig: pytest.Config, commit: str, path: str) -> Path:
    assert pytestconfig.cache is not None
    cached = pytestconfig.cache.mkdir("aioresponses-source") / (
        f"{commit}-{path.replace('/', '-')}"
    )
    if not cached.exists():
        url = (
            f"https://raw.githubusercontent.com/pnuckowski/aioresponses/{commit}/{path}"
        )
        with urllib.request.urlopen(url, timeout=30) as r:
            cached.write_bytes(r.read())
    return cached


@pytest.mark.parametrize(
    "commit", AIORESPONSES_COMMITS.values(), ids=AIORESPONSES_COMMITS.keys()
)
def test_matches_aioresponses_api(pytestconfig, commit):
    def fetch(name: str) -> ast.Module:
        return ast.parse(
            _fetch(pytestconfig, commit, f"aioresponses/{name}").read_text()
        )

    theirs_module, theirs_core = fetch("__init__.py"), fetch("core.py")
    ours_module = ast.parse(Path(dropin.__file__).read_text())
    theirs, ours = _classes(theirs_core), _classes(ours_module)

    problems = [
        f"missing export: {name}"
        for name in sorted(_exports(theirs_module) - _exports(ours_module))
    ]
    for cls_name in sorted(_exports(theirs_module) & theirs.keys() & ours.keys()):
        mine = _members(ours[cls_name])
        for member, sig in _members(theirs[cls_name]).items():
            if (cls_name, member) in ALLOWED:
                continue
            if member not in mine:
                problems.append(f"{cls_name}.{member} missing (theirs: {sig})")
            elif mine[member] != sig:
                problems.append(
                    f"{cls_name}.{member} differs\n  theirs: {sig}\n  ours:   {mine[member]}"
                )
    assert not problems, "\n".join(problems)


def _exports(module: ast.Module) -> set[str]:
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return set(ast.literal_eval(node.value))
    return set()


def _classes(module: ast.Module) -> dict[str, ast.ClassDef]:
    return {n.name: n for n in module.body if isinstance(n, ast.ClassDef)}


def _members(cls: ast.ClassDef) -> dict[str, str]:
    """Public methods (by signature) and attributes of a class."""
    found: dict[str, str] = {}
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found[node.target.id] = "attribute"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = _signature(node)
            if node.name == "__init__":  # self.x = ... attributes
                for sub in ast.walk(node):
                    targets = sub.targets if isinstance(sub, ast.Assign) else []
                    if isinstance(sub, ast.AnnAssign):
                        targets = [sub.target]
                    for t in targets:
                        if (
                            isinstance(t, ast.Attribute)
                            and isinstance(t.value, ast.Name)
                            and t.value.id == "self"
                        ):
                            found.setdefault(t.attr, "attribute")
    dunders = {"__init__", "__enter__", "__exit__", "__call__"}
    return {
        name: sig
        for name, sig in found.items()
        if not name.startswith("_") or name in dunders
    }


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Parameter names, kinds and defaults; annotations are ignored."""
    a = fn.args

    def param(arg: ast.arg, default: ast.expr | None) -> str:
        return arg.arg + (f"={ast.unparse(default)}" if default else "")

    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    params = [param(p, d) for p, d in zip(positional, defaults, strict=True)]
    if a.posonlyargs:
        params.insert(len(a.posonlyargs), "/")
    if a.vararg:
        params.append(f"*{a.vararg.arg}")
    elif a.kwonlyargs:
        params.append("*")
    params += [param(p, d) for p, d in zip(a.kwonlyargs, a.kw_defaults, strict=True)]
    if a.kwarg:
        params.append(f"**{a.kwarg.arg}")
    prefix = "async " if isinstance(fn, ast.AsyncFunctionDef) else ""
    return f"{prefix}{fn.name}({', '.join(params)})"
