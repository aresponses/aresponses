"""Property-based, concurrency, nesting, and fault-injection gauntlet tests."""

import asyncio
import concurrent.futures
import gzip
import os
import random
import time
import zlib
from dataclasses import dataclass

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp.tracing import Trace
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)
from yarl import URL

import aresponses.aioresponses as dropin
import aresponses.main as main_mod
from aresponses import (
    NoRouteFoundError,
    ResponsesMockServer,
    UnmatchedRequestError,
    UnorderedRouteCallError,
    UnusedRouteError,
)
from aresponses.aioresponses import CallbackResult, aioresponses

# --- Strategies for URL/route property tests ---

_SCHEMES = st.sampled_from(["http", "https"])
_ASCII_HOSTS = st.sampled_from(
    [
        "api.test",
        "API.TEST",
        "sub.api.test",
        "api.test.",
        "127.0.0.1",
        "[::1]",
        "[2001:db8::1]",
        "localhost",
    ]
)
_IDNA_HOSTS = st.sampled_from(
    [
        "exämple.test",
        "EXÄMPLE.TEST",
        "straße.test",
        "xn--exmple-cua.test",
    ]
)
_ALL_HOSTS = st.one_of(_ASCII_HOSTS, _IDNA_HOSTS)
_PORTS = st.sampled_from([None, 80, 443, 8080, 8443])
_PATH_SEGMENTS = st.sampled_from(
    ["", "a", "foo-bar", "a%20b", "a%2Fb", "a%3Fb", "café", "a+b", "dot.seg"]
)


@st.composite
def _paths(draw):
    style = draw(
        st.sampled_from(
            ["normal", "root", "double_slash", "empty", "dot_parent", "dot_cur"]
        )
    )
    if style == "empty":
        return ""
    if style == "root":
        return "/"
    if style == "dot_parent":
        return "/a/../b"
    if style == "dot_cur":
        return "/a/./b"
    segs = draw(st.lists(_PATH_SEGMENTS, min_size=1, max_size=3))
    prefix = "//" if style == "double_slash" else "/"
    return prefix + "/".join(segs)


_QUERY_KEYS = st.sampled_from(["a", "b", "q", "k", "café"])
_QUERY_VALS = st.sampled_from(["", "1", "hello world", "a/b", "a+b", "a%2Fb", "100%"])
_QUERY_ITEMS = st.lists(st.tuples(_QUERY_KEYS, _QUERY_VALS), min_size=0, max_size=3)
_METHODS = st.sampled_from(
    ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "get", "head"]
)


def _run_loop(coro):
    # avoid asyncio.run(), which drops pytest-asyncio 0.23's parked loop unclosed
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _open_fd_count() -> int | None:
    if not os.path.isdir("/dev/fd"):
        return None
    return len(os.listdir("/dev/fd"))


def _build_url(scheme, host, port, path, q_items) -> URL:
    port_str = f":{port}" if port is not None else ""
    url = URL(f"{scheme}://{host}{port_str}{path}")
    return url.with_query(q_items) if q_items else url


def _snapshot_aiohttp_attrs() -> dict[str, object]:
    attrs: dict[str, object] = {
        "create_connection": aiohttp.TCPConnector._create_connection,
        "is_ssl": aiohttp.ClientRequest.is_ssl,
        "connection_key": aiohttp.ClientRequest.connection_key,
        "init": aiohttp.ClientRequest.__init__,
        "start": aiohttp.ClientResponse.start,
        "request": aiohttp.ClientSession._request,
        "trace": Trace.send_request_exception,
    }
    if hasattr(aiohttp.client, "build_client_middlewares"):
        attrs["middlewares"] = aiohttp.client.build_client_middlewares
    return attrs


# --- 1. Property-based & differential URL/route matching ---


@settings(
    max_examples=35,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    scheme=_SCHEMES,
    host=_ALL_HOSTS,
    port=_PORTS,
    path=_paths(),
    q_items=_QUERY_ITEMS,
    method=_METHODS,
    use_proxy=st.booleans(),
    pass_as_str=st.booleans(),
)
def test_property_dropin_url_roundtrip_and_assertions(
    scheme, host, port, path, q_items, method, use_proxy, pass_as_str
):
    url = _build_url(scheme, host, port, path, q_items)
    arg = str(url) if pass_as_str else url

    async def run():
        with aioresponses() as m:
            m.add(arg, method=method, body="ok")
            # assertions find calls by the uppercase method, as in aioresponses
            method_sent = method.upper()
            async with aiohttp.ClientSession() as s:
                req = (
                    s.request(method_sent, arg, proxy="http://proxy.test:3128")
                    if use_proxy
                    else s.request(method_sent, arg)
                )
                async with req as r:
                    assert r.status == 200
                    if method.upper() != "HEAD":
                        assert await r.text() == "ok"
            if use_proxy:
                m.assert_called_once_with(
                    arg, method=method, proxy="http://proxy.test:3128"
                )
            else:
                m.assert_called_once_with(arg, method=method)

    _run_loop(run())


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    scheme=_SCHEMES,
    host=_ASCII_HOSTS,
    port=_PORTS,
    path=_paths(),
    q_items=st.lists(st.tuples(_QUERY_KEYS, _QUERY_VALS), min_size=1, max_size=3),
)
def test_property_dropin_params_merge_and_query_order(
    scheme, host, port, path, q_items
):
    base = _build_url(scheme, host, port, path, [])
    full = base.with_query(q_items)
    split = len(q_items) // 2
    part = base.with_query(q_items[:split]) if split else base
    extra = list(reversed(q_items[split:]))

    async def run():
        with aioresponses() as m:
            m.get(full, body="matched")
            async with aiohttp.ClientSession() as s:
                async with s.get(part, params=extra) as r:
                    assert await r.text() == "matched"

    _run_loop(run())


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    scheme=_SCHEMES,
    host=_ALL_HOSTS,
    port=_PORTS,
    path=_paths(),
    q_items=_QUERY_ITEMS,
    use_proxy=st.booleans(),
)
def test_property_core_route_matches_real_aiohttp_server(
    scheme, host, port, path, q_items, use_proxy
):
    url = _build_url(scheme, host, port, path, q_items)
    proxy = "http://proxy.test:3128" if use_proxy else None

    async def run():
        real_seen = []
        mock_seen = []

        async def real_handler(req):
            real_seen.append(
                (req.path, req.path_qs, req.query_string, req.rel_url.raw_path_qs)
            )
            return web.Response(text="real")

        async def mock_handler(req):
            mock_seen.append(
                (
                    req.scheme,
                    req.path,
                    req.path_qs,
                    req.query_string,
                    req.rel_url.raw_path_qs,
                )
            )
            return "mock"

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", real_handler)
        async with TestServer(app) as srv:
            real_url = URL(f"http://127.0.0.1:{srv.port}{path}")
            if q_items:
                real_url = real_url.with_query(q_items)
            async with aiohttp.ClientSession() as s:
                async with s.get(real_url) as r:
                    assert await r.text() == "real"

        async with ResponsesMockServer() as mock:
            mock.add(response=mock_handler)
            async with aiohttp.ClientSession() as s:
                async with s.get(url, proxy=proxy) as r:
                    assert await r.text() == "mock"

        m_scheme, *m_parts = mock_seen[0]
        assert m_scheme == scheme
        assert tuple(m_parts) == real_seen[0]

        default_port = 80 if scheme == "http" else 443
        expected_port = f":{port}" if port is not None and port != default_port else ""
        expected_host = f"{host.lower().rstrip('.')}{expected_port}"
        r_path, r_path_qs, _, _ = real_seen[0]
        async with ResponsesMockServer() as mock:
            mock.add(
                expected_host,
                r_path_qs if q_items else r_path,
                "get",
                "ok",
                match_querystring=bool(q_items),
            )
            async with aiohttp.ClientSession() as s:
                async with s.get(url, proxy=proxy) as r:
                    assert await r.text() == "ok"

    _run_loop(run())


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    path=_paths(),
    q_items=_QUERY_ITEMS,
    method=st.sampled_from(["GET", "POST", "PUT", "DELETE", "HEAD"]),
)
def test_property_passthrough_preserves_wire_request(path, q_items, method):
    async def run():
        received = []

        async def handler(request):
            received.append(
                (
                    request.method,
                    request.path,
                    request.raw_path,
                    request.query_string,
                    request.rel_url.raw_path_qs,
                )
            )
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        async with TestServer(app) as srv:
            base = URL(f"http://127.0.0.1:{srv.port}{path}")
            url = base.with_query(q_items) if q_items else base
            async with aiohttp.ClientSession() as s:
                async with s.request(method, url) as r:
                    assert r.status == 200
            async with ResponsesMockServer() as mock:
                mock.add_local_passthrough()
                async with aiohttp.ClientSession() as s:
                    async with s.request(method, url) as r:
                        assert r.status == 200
            with aioresponses(passthrough_unmatched=True):
                async with aiohttp.ClientSession() as s:
                    async with s.request(method, url) as r:
                        assert r.status == 200

        assert received[0] == received[1] == received[2]

    _run_loop(run())


# --- 2. Concurrency, nesting, and session reuse ---


@pytest.mark.asyncio
async def test_core_concurrent_requests():
    n = 100
    async with ResponsesMockServer() as srv:
        for i in range(n):
            srv.add(
                "api.test",
                f"/item/{i}",
                "post",
                f"resp-{i}",
                body_pattern=f"body-{i}",
            )
        srv.add("api.test", "/shared", "get", "shared", repeat=40)

        async def cb(req):
            await asyncio.sleep(0)
            return f"cb-{req.query['id']}"

        srv.add("api.test", "/cb", "get", cb, repeat=srv.INFINITY)

        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=32)
        ) as session:

            async def hit_item(i):
                async with session.post(
                    f"http://api.test/item/{i}", data=f"body-{i}"
                ) as r:
                    assert await r.text() == f"resp-{i}"

            async def hit_shared():
                async with session.get("http://api.test/shared") as r:
                    assert await r.text() == "shared"

            async def hit_cb(i):
                async with session.get(f"http://api.test/cb?id={i}") as r:
                    assert await r.text() == f"cb-{i}"

            tasks = (
                [hit_item(i) for i in range(n)]
                + [hit_shared() for _ in range(40)]
                + [hit_cb(i) for i in range(40)]
            )
            random.shuffle(tasks)
            await asyncio.gather(*tasks)

        srv.assert_no_unused_routes()
        srv.assert_all_requests_matched()


@pytest.mark.asyncio
async def test_dropin_concurrent_requests():
    n = 80
    with aioresponses() as m:
        for i in range(n):
            m.post(f"http://api.test/item/{i}", body=f"resp-{i}")

        async def async_cb(url, **kwargs):
            await asyncio.sleep(0)
            return CallbackResult(
                body=f"cb-{url.query['id']}-{kwargs.get('data', b'').decode()}"
            )

        for i in range(25):
            m.post(f"http://api.test/cb?id={i}", callback=async_cb)
            m.get(f"http://api.test/err/{i}", exception=ValueError(f"boom-{i}"))

        async def gen_body(i):
            yield f"a-{i}-".encode()
            await asyncio.sleep(0)
            yield f"b-{i}".encode()

        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=32)
        ) as session:

            async def hit_item(i):
                async with session.post(f"http://api.test/item/{i}") as r:
                    assert await r.text() == f"resp-{i}"

            async def hit_cb(i):
                async with session.post(
                    f"http://api.test/cb?id={i}", data=gen_body(i)
                ) as r:
                    assert await r.text() == f"cb-{i}-a-{i}-b-{i}"

            async def hit_err(i):
                with pytest.raises(ValueError, match=f"boom-{i}"):
                    await session.get(f"http://api.test/err/{i}")

            tasks = (
                [hit_item(i) for i in range(n)]
                + [hit_cb(i) for i in range(25)]
                + [hit_err(i) for i in range(25)]
            )
            random.shuffle(tasks)
            await asyncio.gather(*tasks)

        assert m._call_count() == n + 50


def test_dropin_multithreaded_requests_on_shared_mock():
    with aioresponses() as m:
        m.get("http://api.test/ping", body="pong", repeat=True)
        m.post(
            "http://api.test/echo",
            callback=lambda url, **kw: CallbackResult(body=kw["data"]),
            repeat=True,
        )

        def worker(tid):
            async def run():
                async with aiohttp.ClientSession() as s:
                    for i in range(15):
                        async with s.get("http://api.test/ping") as r:
                            assert await r.text() == "pong"
                        payload = f"t{tid}-{i}".encode()
                        async with s.post("http://api.test/echo", data=payload) as r:
                            assert await r.read() == payload

            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(run())
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            for fut in [ex.submit(worker, t) for t in range(4)]:
                fut.result()

        assert m._call_count() == 4 * 15 * 2


@pytest.mark.asyncio
async def test_mixed_nesting_out_of_order_and_session_reuse():
    before = _snapshot_aiohttp_attrs()

    async def ping(req):
        return web.Response(text="real")

    app = web.Application()
    app.router.add_get("/ping", ping)

    async with TestServer(app) as srv, aiohttp.ClientSession() as s:
        url = srv.make_url("/ping")
        host = f"127.0.0.1:{srv.port}"

        assert await (await s.get(url)).text() == "real"

        core = ResponsesMockServer()
        await core.__aenter__()
        drop = aioresponses()
        try:
            core.add(host, "/ping", "get", "core", repeat=2)
            assert await (await s.get(url)).text() == "core"

            drop.start()
            drop.get(url, body="drop", repeat=2)
            assert await (await s.get(url)).text() == "drop"

            # Exit outer core first; inner drop-in stays active
            await core.__aexit__(None, None, None)
            assert await (await s.get(url)).text() == "drop"
        finally:
            drop.stop()
            if core in main_mod._ACTIVE_SERVERS:
                await core.__aexit__(None, None, None)

        # Back to real server on the same keep-alive session
        assert await (await s.get(url)).text() == "real"

    assert not dropin._ACTIVE
    assert not main_mod._ACTIVE_SERVERS
    assert _snapshot_aiohttp_attrs() == before


# --- 3. Fault injection & lifecycle ---


@pytest.mark.asyncio
async def test_cancel_at_upload_headers_body_and_streaming_passthrough():
    upstream_started = asyncio.Event()

    async def stream_upstream(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        await resp.write(b"first\n")
        upstream_started.set()
        await asyncio.sleep(10)
        return resp

    async def ok_upstream(request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/stream", stream_upstream)
    app.router.add_get("/ok", ok_upstream)

    async with TestServer(app) as upstream, ResponsesMockServer() as srv:
        upload_started = asyncio.Event()

        async def slow_upload():
            yield b"part1"
            upload_started.set()
            await asyncio.sleep(10)

        hdr_started = asyncio.Event()

        async def slow_headers(req):
            hdr_started.set()
            await asyncio.sleep(10)
            return "late"

        body_started = asyncio.Event()

        async def slow_body(req):
            resp = web.StreamResponse()
            await resp.prepare(req)
            await resp.write(b"chunk1")
            body_started.set()
            await asyncio.sleep(10)
            await resp.write_eof()
            return resp

        srv.add("api.test", "/upload", "post", "done")
        srv.add("api.test", "/headers", "get", slow_headers)
        srv.add("api.test", "/body", "get", slow_body)
        srv.add_local_passthrough()
        srv.add("api.test", "/after", "get", "healthy")

        async with aiohttp.ClientSession() as s:
            t1 = asyncio.create_task(
                s.post("http://api.test/upload", data=slow_upload())
            )
            await upload_started.wait()
            t1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t1

            t2 = asyncio.create_task(s.get("http://api.test/headers"))
            await hdr_started.wait()
            t2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t2

            async def read_body():
                async with s.get("http://api.test/body") as r:
                    assert await r.content.read(6) == b"chunk1"
                    await r.content.read()

            t3 = asyncio.create_task(read_body())
            await body_started.wait()
            await asyncio.sleep(0.01)
            t3.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t3

            async def read_stream():
                async with s.get(upstream.make_url("/stream")) as r:
                    assert await r.content.read(6) == b"first\n"
                    await r.content.read()

            t4 = asyncio.create_task(read_stream())
            await upstream_started.wait()
            await asyncio.sleep(0.01)
            t4.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t4

            assert await (await s.get("http://api.test/after")).text() == "healthy"
            assert await (await s.get(upstream.make_url("/ok"))).text() == "ok"


@pytest.mark.asyncio
async def test_cancel_during_dropin_callback_and_upload():
    cb_started = asyncio.Event()

    async def slow_cb(url, **kwargs):
        cb_started.set()
        await asyncio.sleep(10)
        return CallbackResult(body="late")

    with aioresponses() as m:
        m.get("http://api.test/cb", callback=slow_cb)
        m.post("http://api.test/up", body="ok")
        m.get("http://api.test/after", body="healthy")

        async with aiohttp.ClientSession() as s:
            t1 = asyncio.create_task(s.get("http://api.test/cb"))
            await cb_started.wait()
            t1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t1
            assert not m._calls

            up_started = asyncio.Event()

            async def slow_up():
                yield b"abc"
                up_started.set()
                await asyncio.sleep(10)

            t2 = asyncio.create_task(s.post("http://api.test/up", data=slow_up()))
            await up_started.wait()
            t2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t2
            assert not m._calls

            assert await (await s.get("http://api.test/after")).text() == "healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["core_passthrough", "dropin_passthrough", "dropin_unmatched"]
)
async def test_upstream_drops_mid_response(mode):
    scenario = {"kind": ""}

    async def raw_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.read(4096)
        kind = scenario["kind"]
        if kind == "eof_immediately":
            writer.transport.abort()
            return
        if kind == "mid_headers":
            writer.write(b"HTTP/1.1 200 OK\r\nX-Part: 1")
            await writer.drain()
            writer.transport.abort()
            return
        if kind == "mid_content_length":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10000\r\n\r\nhello")
            await writer.drain()
            writer.transport.abort()
            return
        if kind == "mid_chunked":
            writer.write(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n"
            )
            await writer.drain()
            await asyncio.sleep(0.01)
            writer.transport.abort()
            return
        if kind == "http10_eof":
            writer.write(b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nfull-eof-body")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    tcp_srv = await asyncio.start_server(raw_handler, "127.0.0.1", 0)
    port = tcp_srv.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/test"

    async def run_checks():
        async with aiohttp.ClientSession() as s:
            for kind in (
                "eof_immediately",
                "mid_headers",
                "mid_content_length",
                "mid_chunked",
            ):
                scenario["kind"] = kind
                with pytest.raises(aiohttp.ClientError, match=r"."):
                    async with s.get(url) as r:
                        await r.read()

            scenario["kind"] = "http10_eof"
            async with s.get(url) as r:
                assert await r.text() == "full-eof-body"

            scenario["kind"] = "healthy"
            async with s.get(url) as r:
                assert await r.text() == "ok"

    try:
        if mode == "core_passthrough":
            async with ResponsesMockServer() as srv:
                srv.add_local_passthrough()
                await run_checks()
        elif mode == "dropin_passthrough":
            with aioresponses(passthrough=[f"http://127.0.0.1:{port}/"]):
                await run_checks()
        else:
            with aioresponses(passthrough_unmatched=True):
                await run_checks()
    finally:
        tcp_srv.close()
        await tcp_srv.wait_closed()


@pytest.mark.asyncio
async def test_slow_reader_and_early_close():
    chunk = b"x" * 32768
    total_chunks = 16

    async def big_stream(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        for _ in range(total_chunks):
            await resp.write(chunk)
        await resp.write_eof()
        return resp

    async def ok(request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/big", big_stream)
    app.router.add_get("/ok", ok)

    async with TestServer(app) as upstream, ResponsesMockServer() as srv:
        srv.add_local_passthrough()
        async with aiohttp.ClientSession() as s:
            got = 0
            async with s.get(upstream.make_url("/big")) as r:
                async for piece in r.content.iter_chunked(16384):
                    got += len(piece)
                    await asyncio.sleep(0)
            assert got == len(chunk) * total_chunks

            async with s.get(upstream.make_url("/big")) as r:
                assert len(await r.content.read(1024)) == 1024
                r.close()

            assert await (await s.get(upstream.make_url("/ok"))).text() == "ok"


@pytest.mark.asyncio
async def test_exit_core_mock_while_handler_in_flight():
    handler_started = asyncio.Event()

    async def hang_handler(req):
        handler_started.set()
        await asyncio.sleep(30)
        return "never"

    srv = ResponsesMockServer()
    await srv.__aenter__()
    srv.add("api.test", "/hang", "get", hang_handler)

    async with aiohttp.ClientSession() as s:
        task = asyncio.create_task(s.get("http://api.test/hang"))
        await handler_started.wait()
        t0 = time.monotonic()
        await srv.__aexit__(None, None, None)
        assert time.monotonic() - t0 < 3.0
        with pytest.raises((aiohttp.ClientError, asyncio.CancelledError), match=r"."):
            async with await asyncio.wait_for(task, timeout=2.0):
                pass


# --- 4. Heavy stress tests (run with `pytest -m stress`) ---


@pytest.mark.stress
@pytest.mark.asyncio
async def test_stress_500_concurrent_requests_and_random_cancellations():
    fd_before = _open_fd_count()

    async with ResponsesMockServer() as srv:

        async def jitter(req):
            await asyncio.sleep(random.uniform(0, 0.015))
            return "ok"

        srv.add("api.test", "/jitter", "get", jitter, repeat=srv.INFINITY)
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=100)
        ) as s:

            async def one(i):
                t = asyncio.create_task(s.get("http://api.test/jitter"))
                if i % 3 == 0:
                    await asyncio.sleep(random.uniform(0, 0.01))
                    t.cancel()
                try:
                    async with await t as r:
                        assert await r.text() == "ok"
                except (asyncio.CancelledError, aiohttp.ClientError):
                    pass

            await asyncio.gather(*(one(i) for i in range(500)))
            assert await (await s.get("http://api.test/jitter")).text() == "ok"

    if fd_before is not None:
        await asyncio.sleep(0.05)
        fd_after = _open_fd_count()
        assert fd_after is not None
        assert fd_after - fd_before < 15


@pytest.mark.stress
@pytest.mark.asyncio
async def test_stress_exit_dropin_while_callback_in_flight():
    cb_started = asyncio.Event()

    async def hang_cb(url, **kwargs):
        cb_started.set()
        await asyncio.sleep(30)
        return CallbackResult(body="never")

    m = aioresponses()
    m.start()
    m.get("http://api.test/hang", callback=hang_cb)

    async with aiohttp.ClientSession() as s:
        t = asyncio.create_task(s.get("http://api.test/hang"))
        await cb_started.wait()
        t0 = time.monotonic()
        m.stop()
        assert time.monotonic() - t0 < 3.5
        t.cancel()
        with pytest.raises((asyncio.CancelledError, aiohttp.ClientError)):
            await t


# --- 5. Stateful Hypothesis machines ---


@dataclass
class _CoreModelRoute:
    path: str
    method: str
    body: str
    remaining: float
    calls: int = 0


class _CoreMockStateMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.server = ResponsesMockServer()
        self.loop.run_until_complete(self.server.__aenter__())
        self.session = self.loop.run_until_complete(self._make_session())
        self.routes: list[_CoreModelRoute] = []
        self.unmatched_count = 0
        self.unordered = False
        self.history_count = 0

    async def _make_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession()

    def teardown(self) -> None:
        try:
            self.loop.run_until_complete(self.session.close())
            self.loop.run_until_complete(self.server.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(
        path=st.sampled_from(["/a", "/b", "/a?x=1"]),
        method=st.sampled_from(["get", "post"]),
        repeat=st.sampled_from([1, 2, float("inf")]),
        body=st.sampled_from(["r1", "r2"]),
    )
    def add_route(self, path: str, method: str, repeat: float, body: str) -> None:
        self.server.add("api.test", path, method, body, repeat=repeat)
        self.routes.append(
            _CoreModelRoute(path=path, method=method, body=body, remaining=repeat)
        )

    @rule(
        path=st.sampled_from(["/a", "/b", "/a?x=1", "/miss"]),
        method=st.sampled_from(["get", "post"]),
    )
    def send_request(self, path: str, method: str) -> None:
        matched_idx = None
        for idx, r in enumerate(self.routes):
            if r.method != method:
                continue
            target = path if "?" in r.path else path.split("?", 1)[0]
            if r.path == target:
                matched_idx = idx
                break

        async def do_req() -> tuple[int, str]:
            async with self.session.request(method, f"http://api.test{path}") as resp:
                return resp.status, await resp.text()

        self.history_count += 1
        if matched_idx is None:
            self.unmatched_count += 1
            with pytest.raises(UnmatchedRequestError, match="no route matched"):
                self.loop.run_until_complete(do_req())
        else:
            r = self.routes[matched_idx]
            if not self.unordered and any(
                prev.remaining != float("inf") for prev in self.routes[:matched_idx]
            ):
                self.unordered = True
            r.calls += 1
            r.remaining -= 1
            if r.remaining <= 0:
                del self.routes[matched_idx]
            status, text = self.loop.run_until_complete(do_req())
            assert (status, text) == (200, r.body)

    @rule()
    def clear_mock(self) -> None:
        self.server.clear()
        self.routes.clear()
        self.unmatched_count = 0
        self.unordered = False
        self.history_count = 0

    @invariant()
    def check_model(self) -> None:
        assert len(self.server.history) == self.history_count
        if self.unmatched_count > 0:
            with pytest.raises(NoRouteFoundError, match="No match found"):
                self.server.assert_all_requests_matched()
        else:
            self.server.assert_all_requests_matched()
        if self.unordered:
            with pytest.raises(UnorderedRouteCallError, match="out of order"):
                self.server.assert_called_in_order()
        else:
            self.server.assert_called_in_order()
        has_unused = any(
            not (r.remaining == float("inf") and r.calls > 0) for r in self.routes
        )
        if has_unused:
            with pytest.raises(UnusedRouteError, match="Unused Route"):
                self.server.assert_no_unused_routes()
        else:
            self.server.assert_no_unused_routes()


@dataclass
class _DropinModelMock:
    url: str
    method: str
    body: str
    repeat: bool | int
    is_exc: bool = False


class _DropinStateMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.mock = aioresponses()
        self.mock.start()
        self.session = self.loop.run_until_complete(self._make_session())
        self.mocks: list[_DropinModelMock] = []
        self.total_calls = 0
        self.calls_by_key: dict[tuple[str, URL], int] = {}

    async def _make_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession()

    def teardown(self) -> None:
        try:
            self.loop.run_until_complete(self.session.close())
        finally:
            self.mock.stop()
            self.loop.close()

    @rule(
        path=st.sampled_from(["/a", "/b", "/a?k=1"]),
        method=st.sampled_from(["GET", "POST", "get"]),
        repeat=st.sampled_from([False, True, 0, 2]),
        body=st.sampled_from(["x", "y"]),
        is_exc=st.booleans(),
    )
    def add_mock(
        self, path: str, method: str, repeat: bool | int, body: str, is_exc: bool
    ) -> None:
        url = f"http://api.test{path}"
        if is_exc:
            self.mock.add(
                url, method=method, exception=ValueError(f"err-{body}"), repeat=repeat
            )
        else:
            self.mock.add(url, method=method, body=body, repeat=repeat)
        self.mocks.append(
            _DropinModelMock(
                url=url, method=method.upper(), body=body, repeat=repeat, is_exc=is_exc
            )
        )

    @rule(
        path=st.sampled_from(["/a", "/b", "/a?k=1", "/miss"]),
        method=st.sampled_from(["GET", "POST", "get"]),
    )
    def send_request(self, path: str, method: str) -> None:
        url = f"http://api.test{path}"
        m_upper = method.upper()
        key = (method, URL(url))  # aioresponses records the method as given
        self.total_calls += 1
        self.calls_by_key[key] = self.calls_by_key.get(key, 0) + 1

        matched_idx = None
        for idx, mk in enumerate(self.mocks):
            if mk.method == m_upper and mk.url == url:
                matched_idx = idx
                break

        async def do_req() -> tuple[int, str]:
            async with self.session.request(method, url) as resp:
                return resp.status, await resp.text()

        if matched_idx is None:
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                self.loop.run_until_complete(do_req())
        else:
            mk = self.mocks[matched_idx]
            if isinstance(mk.repeat, bool):
                exhausted = not mk.repeat
            else:
                mk.repeat -= 1
                exhausted = mk.repeat == 0
            if exhausted:
                del self.mocks[matched_idx]
            if mk.is_exc:
                with pytest.raises(ValueError, match=f"err-{mk.body}"):
                    self.loop.run_until_complete(do_req())
            else:
                status, text = self.loop.run_until_complete(do_req())
                assert (status, text) == (200, mk.body)

    @rule()
    def clear_mocks(self) -> None:
        self.mock.clear()
        self.mocks.clear()

    @invariant()
    def check_model(self) -> None:
        assert self.mock._call_count() == self.total_calls
        if self.total_calls == 0:
            self.mock.assert_not_called()
        else:
            self.mock.assert_called()
            if self.total_calls == 1:
                self.mock.assert_called_once()
            else:
                with pytest.raises(AssertionError, match="called once"):
                    self.mock.assert_called_once()
        for method, u in self.calls_by_key:
            assert (method, u) in self.mock.requests
            if method.isupper():  # aioresponses looks calls up by the uppercase method
                self.mock.assert_any_call(u, method=method)


def test_stateful_core_mock_server():
    run_state_machine_as_test(
        _CoreMockStateMachine,
        settings=settings(
            max_examples=15,
            stateful_step_count=12,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )


def test_stateful_dropin_aioresponses():
    run_state_machine_as_test(
        _DropinStateMachine,
        settings=settings(
            max_examples=15,
            stateful_step_count=12,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )


# --- 6. aiohttp feature matrix & network-escape checks ---


@pytest.mark.asyncio
async def test_secure_cookies_over_https_core_and_dropin():
    seen: list[dict[str, str]] = []

    async def set_cookie(req):
        resp = web.Response(text="set")
        resp.set_cookie("sid", "secret123", secure=True, path="/")
        return resp

    async def check_cookie(req):
        seen.append(dict(req.cookies))
        return "ok"

    async with ResponsesMockServer() as srv:
        srv.add("secure.test", "/login", "get", set_cookie)
        srv.add("secure.test", "/profile", "get", check_cookie)
        srv.add("secure.test", "/insecure", "get", check_cookie)
        async with aiohttp.ClientSession() as s:
            await (await s.get("https://secure.test/login")).read()
            await (await s.get("https://secure.test/profile")).read()
            await (await s.get("http://secure.test/insecure")).read()

    assert seen[0].get("sid") == "secret123"
    assert "sid" not in seen[1]

    with aioresponses() as m:
        m.get(
            "https://secure.test/login",
            headers={"Set-Cookie": "sid=secret456; Path=/; Secure"},
        )
        async with aiohttp.ClientSession() as s:
            await (await s.get("https://secure.test/login")).read()
            https_cookies = s.cookie_jar.filter_cookies(
                URL("https://secure.test/profile")
            )
            http_cookies = s.cookie_jar.filter_cookies(
                URL("http://secure.test/profile")
            )
            assert https_cookies["sid"].value == "secret456"
            assert "sid" not in http_cookies


@pytest.mark.asyncio
@pytest.mark.usefixtures("home_assistant_socket_guard")
async def test_trust_env_proxy_and_websocket_never_escape_network(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.1:8443")

    async with ResponsesMockServer() as srv:
        srv.add("api.test", "/env-http", "get", "http-ok")
        srv.add("api.test", "/env-https", "get", "https-ok")
        async with aiohttp.ClientSession(trust_env=True) as s:
            assert await (await s.get("http://api.test/env-http")).text() == "http-ok"
            assert (
                await (await s.get("https://api.test/env-https")).text() == "https-ok"
            )

    with aioresponses() as m:
        m.get("http://api.test/env-http", body="http-ok")
        m.get("https://api.test/env-https", body="https-ok")
        async with aiohttp.ClientSession(trust_env=True) as s:
            assert await (await s.get("http://api.test/env-http")).text() == "http-ok"
            assert (
                await (await s.get("https://api.test/env-https")).text() == "https-ok"
            )
            with pytest.raises(
                aiohttp.ClientConnectionError, match="Connection refused"
            ):
                await s.ws_connect("wss://ws.test/chat")

    async with ResponsesMockServer() as srv:

        async def ws_handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            msg = await ws.receive_str()
            await ws.send_str(f"echo:{msg}")
            await ws.close()
            return ws

        srv.add("ws.test", "/chat", "get", ws_handler)
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect("wss://ws.test/chat") as ws:
                await ws.send_str("hi")
                assert await ws.receive_str() == "echo:hi"


@pytest.mark.asyncio
async def test_redirect_matrix_302_307_308_and_relative_location():
    async with ResponsesMockServer() as srv:
        srv.add("api.test", "/302", "post", status=302, headers={"Location": "/dest"})
        srv.add("api.test", "/dest", "get", "got-get")
        srv.add(
            "api.test",
            "/307",
            "post",
            status=307,
            headers={"Location": "https://api.test/dest-post"},
        )
        srv.add(
            "api.test",
            "/dest-post",
            "post",
            lambda r: r.read(),
            body_pattern="keep-me",
        )
        async with aiohttp.ClientSession() as s:
            assert (
                await (await s.post("http://api.test/302", data=b"drop")).text()
                == "got-get"
            )
            r2 = await s.post("http://api.test/307", data=b"keep-me")
            assert (r2.url.scheme, await r2.text()) == ("https", "keep-me")

    with aioresponses() as m:
        m.post("http://api.test/308", status=308, headers={"Location": "/dest"})
        m.post(
            "http://api.test/dest",
            callback=lambda u, **kw: CallbackResult(body=kw["data"]),
        )
        m.get("http://api.test/sub/a", status=302, headers={"Location": "../b"})
        m.get("http://api.test/b", body="rel-ok")
        async with aiohttp.ClientSession() as s:
            assert (
                await (await s.post("http://api.test/308", data=b"payload")).text()
                == "payload"
            )
            assert await (await s.get("http://api.test/sub/a")).text() == "rel-ok"


@pytest.mark.asyncio
async def test_multipart_expect100_compression_and_sock_read_timeout():
    received: list[dict[str, bytes]] = []

    async def upload_handler(req):
        reader = await req.multipart()
        parts: dict[str, bytes] = {}
        while (part := await reader.next()) is not None:
            assert part.name is not None
            parts[part.name] = await part.read()
        received.append(parts)
        return web.Response(text="uploaded")

    async def zip_handler(req):
        raw = await req.read()
        enc = req.query.get("enc", "gzip")
        body = (
            gzip.compress(b"resp:" + raw)
            if enc == "gzip"
            else zlib.compress(b"resp:" + raw)
        )
        return web.Response(body=body, headers={"Content-Encoding": enc})

    app = web.Application()
    app.router.add_post("/up", upload_handler)
    app.router.add_post("/zip", zip_handler)

    async with TestServer(app) as srv, ResponsesMockServer() as mock:
        mock.add_local_passthrough()
        async with aiohttp.ClientSession() as s:
            form = aiohttp.FormData()
            form.add_field("field", "hello")
            form.add_field(
                "file",
                b"\x00\x01\x02bin",
                filename="a.bin",
                content_type="application/octet-stream",
            )
            assert (
                await (await s.post(srv.make_url("/up"), data=form)).text()
                == "uploaded"
            )
            assert received[-1] == {"field": b"hello", "file": b"\x00\x01\x02bin"}

            r = await s.post(
                srv.make_url("/zip").with_query(enc="gzip"),
                data=gzip.compress(b"hello"),
                headers={"Content-Encoding": "gzip"},
            )
            assert await r.read() == b"resp:hello"

        async with aiohttp.ClientSession(auto_decompress=False) as s_raw:
            r2 = await s_raw.post(
                srv.make_url("/zip").with_query(enc="deflate"), data=b"world"
            )
            assert r2.headers.get("Content-Encoding") == "deflate"
            assert zlib.decompress(await r2.read()) == b"resp:world"

    async with ResponsesMockServer() as mock:

        async def echo_len(req):
            return str(len(await req.read()))

        async def slow_stream(req):
            resp = web.StreamResponse()
            await resp.prepare(req)
            await resp.write(b"hi")
            await asyncio.sleep(5)
            return resp

        mock.add("api.test", "/100", "post", echo_len)
        mock.add("api.test", "/slow", "get", slow_stream)

        async def chunks():
            yield b"a" * 1024
            yield b"b" * 1024

        async with aiohttp.ClientSession() as s:
            r = await s.post("http://api.test/100", data=chunks(), expect100=True)
            assert await r.text() == "2048"

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(sock_read=0.05)
        ) as s:
            with pytest.raises(TimeoutError):
                async with s.get("http://api.test/slow") as r:
                    await r.read()


@pytest.mark.parametrize(
    "raw_qs",
    ["a", "a=", "=1", "a=1&a=2", "a[]=1&a[]=2", "a=1&", "&a=1", "k=v%26w%3Dx", "q=%00"],
)
@pytest.mark.asyncio
async def test_odd_query_strings_match_in_dropin(raw_qs):
    url = f"http://api.test/p?{raw_qs}"
    with aioresponses() as m:
        m.get(url, body="ok")
        async with aiohttp.ClientSession() as s:
            assert await (await s.get(url)).text() == "ok"


@pytest.mark.stress
@pytest.mark.asyncio
async def test_stress_churn_soak_fds_and_client_errors():
    fd_before = _open_fd_count()
    for _ in range(50):
        async with ResponsesMockServer() as srv:
            srv.add("api.test", "/err", "get", ValueError("boom"), repeat=srv.INFINITY)
            async with aiohttp.ClientSession() as s:
                for _ in range(4):
                    with pytest.raises(ValueError, match="boom"):
                        await s.get("http://api.test/err")
            assert not srv._client_errors
    if fd_before is not None:
        await asyncio.sleep(0.05)
        fd_after = _open_fd_count()
        assert fd_after is not None
        assert fd_after - fd_before < 10
